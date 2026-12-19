"""Integration tests for external lock backends (Redis, Memcached, Kubernetes)."""

from __future__ import annotations

import os
import time
import typing
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import kubernetes.client
import kubernetes.client.exceptions
import kubernetes.config
import pytest
import redis
import valkey

import sherlock

if typing.TYPE_CHECKING:
    import pylibmc

pytestmark = pytest.mark.integration


@pytest.fixture
def redis_client() -> Iterator[redis.Redis]:
    client = redis.Redis(
        host=os.getenv("REDIS_HOST", "127.0.0.1"),
        port=int(os.getenv("REDIS_PORT", "6379")),
    )
    yield client
    client.delete(
        "test_lock",
        "ns_test_lock",
        "{test_lock}:fencing_token",
        "{ns_test_lock}:fencing_token",
    )


@pytest.fixture
def valkey_client() -> Iterator[valkey.Valkey]:
    client = valkey.Valkey(
        host=os.getenv("VALKEY_HOST", "127.0.0.1"),
        port=int(os.getenv("VALKEY_PORT", "6380")),
    )
    yield client
    client.delete(
        "test_lock",
        "ns_test_lock",
        "{test_lock}:fencing_token",
        "{ns_test_lock}:fencing_token",
    )


@pytest.fixture
def memcached_client() -> Iterator[pylibmc.Client]:
    pylibmc = pytest.importorskip("pylibmc")
    host = os.getenv("MEMCACHED_HOST", "127.0.0.1")
    port = os.getenv("MEMCACHED_PORT", "11211")
    client = pylibmc.Client([f"{host}:{port}"], binary=True, behaviors={"cas": True})
    yield client
    client.delete("test_lock")
    client.delete("ns_test_lock")


@pytest.fixture
def k8s_client() -> Iterator[kubernetes.client.CoordinationV1Api]:
    kubernetes.config.load_kube_config(config_file=os.environ["KUBECONFIG"])
    client = kubernetes.client.CoordinationV1Api()
    yield client
    for name in ("test-lock", "ns-test-lock"):
        try:
            client.delete_namespaced_lease(name=name, namespace="default")
        except kubernetes.client.exceptions.ApiException as exc:
            if exc.reason != "Not Found":
                raise


class TestRedisLockIntegration:
    def test_acquire(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client)
        assert lock._acquire() is True
        raw = redis_client.get("test_lock")
        assert isinstance(raw, bytes)
        assert raw.decode("utf-8") == lock._owner

    def test_acquire_with_namespace(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client, namespace="ns")
        assert lock._acquire() is True
        raw = redis_client.get("ns_test_lock")
        assert isinstance(raw, bytes)
        assert raw.decode("utf-8") == lock._owner

    def test_acquire_once_only(self, redis_client: redis.Redis) -> None:
        lock1 = sherlock.RedisLock("test_lock", client=redis_client)
        lock2 = sherlock.RedisLock("test_lock", client=redis_client)
        assert lock1._acquire() is True
        assert lock2._acquire() is False

    def test_acquire_check_expiry(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client, expire=1)
        lock.acquire()
        time.sleep(2)
        assert lock.locked() is False

    def test_acquire_check_expire_is_not_set(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client, expire=None)
        lock.acquire()
        time.sleep(2)
        assert lock.locked() is True
        assert redis_client.ttl("test_lock") == -1

    def test_release(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client)
        lock._acquire()
        lock._release()
        assert redis_client.get("test_lock") is None

    def test_release_with_namespace(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client, namespace="ns")
        lock._acquire()
        lock._release()
        assert redis_client.get("ns_test_lock") is None

    def test_release_own_only(self, redis_client: redis.Redis) -> None:
        lock1 = sherlock.RedisLock("test_lock", client=redis_client)
        lock2 = sherlock.RedisLock("test_lock", client=redis_client)
        lock1._acquire()
        with pytest.raises(sherlock.LockException):
            lock2._release()
        lock1._release()

    def test_locked(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client)
        lock._acquire()
        assert lock._locked is True
        lock._release()
        assert lock._locked is False

    def test_deleting_lock_object_releases_lock(
        self, redis_client: redis.Redis
    ) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client)
        lock.acquire()
        raw = redis_client.get("test_lock")
        assert isinstance(raw, bytes)
        assert raw.decode("utf-8") == lock._owner

        del lock
        assert redis_client.get("test_lock") is None

    def test_renew(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client, expire=3600)
        assert lock.acquire() is True
        assert lock.renew() is True

    def test_renew_expire_is_not_set(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client, expire=None)
        assert lock.acquire() is True
        assert lock.renew() is True
        assert redis_client.ttl("test_lock") == -1

    def test_renew_expired(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client, expire=1)
        assert lock.acquire() is True
        time.sleep(2)
        assert lock.renew() is False

    def test_renew_owner_collision(self, redis_client: redis.Redis) -> None:
        lock1 = sherlock.RedisLock("test_lock", client=redis_client, expire=1)
        lock2 = sherlock.RedisLock("test_lock", client=redis_client)
        assert lock1.acquire() is True
        time.sleep(2)
        assert lock2.acquire() is True
        assert lock1.renew() is False

    def test_renew_before_acquire(self, redis_client: redis.Redis) -> None:
        lock = sherlock.RedisLock("test_lock", client=redis_client, expire=1)
        with pytest.raises(
            sherlock.LockException, match=r"Lock was not set by this process\."
        ):
            lock.renew()

    def test_stale_holder_cannot_renew_or_release_successor_lock(
        self, redis_client: redis.Redis
    ) -> None:
        lock_a = sherlock.RedisLock("test_lock", client=redis_client, expire=1)
        lock_b = sherlock.RedisLock("test_lock", client=redis_client, expire=30)

        assert lock_a.acquire() is True
        time.sleep(2)
        assert lock_b.acquire() is True

        assert lock_a.renew() is False
        with pytest.raises(sherlock.LockException):
            lock_a.release()

        assert lock_b.locked() is True
        assert lock_b.renew() is True
        lock_b.release()
        assert lock_b.locked() is False

    def test_fencing_token_monotonic_and_fences_stale_holder(
        self, redis_client: redis.Redis
    ) -> None:
        highest_seen = 0
        stored: str | None = None

        def fenced_write(value: str, token: int) -> bool:
            nonlocal highest_seen, stored
            if token < highest_seen:
                return False
            highest_seen = token
            stored = value
            return True

        lock_a = sherlock.RedisLock(
            "test_lock", client=redis_client, expire=1, fencing=True
        )
        lock_b = sherlock.RedisLock(
            "test_lock", client=redis_client, expire=30, fencing=True
        )

        assert lock_a.acquire() is True
        token_a = lock_a.fencing_token
        assert token_a is not None
        assert token_a >= 1

        time.sleep(2)
        assert lock_b.acquire() is True
        token_b = lock_b.fencing_token
        assert token_b is not None
        assert token_b > token_a

        assert fenced_write("from-b", token_b) is True
        assert fenced_write("stale-from-a", token_a) is False
        assert stored == "from-b"

        lock_b.release()
        assert lock_b.fencing_token is None

        assert lock_b.acquire() is True
        assert lock_b.fencing_token is not None
        assert lock_b.fencing_token > token_b
        lock_b.release()

    @pytest.mark.parametrize("fencing", [False, True])
    def test_subsecond_expire_uses_px_and_expires(
        self, redis_client: redis.Redis, fencing: bool
    ) -> None:
        with pytest.raises(ValueError, match="positive finite number"):
            sherlock.RedisLock(
                "test_lock", client=redis_client, expire=0, fencing=fencing
            )
        assert redis_client.get("test_lock") is None

        lock = sherlock.RedisLock(
            "test_lock", client=redis_client, expire=0.5, fencing=fencing
        )
        assert lock.acquire(blocking=False) is True
        pttl = redis_client.pttl("test_lock")
        assert isinstance(pttl, int)
        assert 0 < pttl <= 500
        time.sleep(0.7)
        assert lock.locked() is False

    def test_fencing_counter_error_does_not_leave_stuck_lock(
        self, redis_client: redis.Redis
    ) -> None:
        with pytest.raises(ValueError, match="reserved suffix ':fencing_token'"):
            sherlock.RedisLock("{test_lock}:fencing_token", client=redis_client)

        # Simulate an external non-integer value occupying the counter key
        redis_client.set("{test_lock}:fencing_token", "not-an-integer")
        lock = sherlock.RedisLock(
            "test_lock", client=redis_client, expire=None, fencing=True
        )
        with pytest.raises(sherlock.LockBackendException):
            lock.acquire(blocking=False)
        assert redis_client.get("test_lock") is None
        assert lock._owner is None
        assert lock.fencing_token is None

    def test_fencing_token_remains_strictly_increasing_past_2_pow_53(
        self, redis_client: redis.Redis
    ) -> None:
        boundary = 2**53
        redis_client.set("{test_lock}:fencing_token", str(boundary - 1))
        lock = sherlock.RedisLock(
            "test_lock", client=redis_client, expire=30, fencing=True
        )

        tokens: list[int] = []
        for _ in range(3):
            assert lock.acquire(blocking=False) is True
            assert lock.fencing_token is not None
            tokens.append(lock.fencing_token)
            lock.release()

        assert tokens == [boundary, boundary + 1, boundary + 2]


class TestValkeyLockIntegration:
    def test_acquire(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client)
        assert lock._acquire() is True
        raw = valkey_client.get("test_lock")
        assert isinstance(raw, bytes)
        assert raw.decode("utf-8") == lock._owner

    def test_acquire_with_namespace(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client, namespace="ns")
        assert lock._acquire() is True
        raw = valkey_client.get("ns_test_lock")
        assert isinstance(raw, bytes)
        assert raw.decode("utf-8") == lock._owner

    def test_acquire_once_only(self, valkey_client: valkey.Valkey) -> None:
        lock1 = sherlock.ValkeyLock("test_lock", client=valkey_client)
        lock2 = sherlock.ValkeyLock("test_lock", client=valkey_client)
        assert lock1._acquire() is True
        assert lock2._acquire() is False

    def test_acquire_check_expiry(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client, expire=1)
        lock.acquire()
        time.sleep(2)
        assert lock.locked() is False

    def test_acquire_check_expire_is_not_set(
        self, valkey_client: valkey.Valkey
    ) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client, expire=None)
        lock.acquire()
        time.sleep(2)
        assert lock.locked() is True
        assert valkey_client.ttl("test_lock") == -1

    def test_release(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client)
        lock._acquire()
        lock._release()
        assert valkey_client.get("test_lock") is None

    def test_release_with_namespace(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client, namespace="ns")
        lock._acquire()
        lock._release()
        assert valkey_client.get("ns_test_lock") is None

    def test_release_own_only(self, valkey_client: valkey.Valkey) -> None:
        lock1 = sherlock.ValkeyLock("test_lock", client=valkey_client)
        lock2 = sherlock.ValkeyLock("test_lock", client=valkey_client)
        lock1._acquire()
        with pytest.raises(sherlock.LockException):
            lock2._release()
        lock1._release()

    def test_locked(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client)
        lock._acquire()
        assert lock._locked is True
        lock._release()
        assert lock._locked is False

    def test_deleting_lock_object_releases_lock(
        self, valkey_client: valkey.Valkey
    ) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client)
        lock.acquire()
        raw = valkey_client.get("test_lock")
        assert isinstance(raw, bytes)
        assert raw.decode("utf-8") == lock._owner

        del lock
        assert valkey_client.get("test_lock") is None

    def test_renew(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client, expire=3600)
        assert lock.acquire() is True
        assert lock.renew() is True

    def test_renew_expire_is_not_set(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client, expire=None)
        assert lock.acquire() is True
        assert lock.renew() is True
        assert valkey_client.ttl("test_lock") == -1

    def test_renew_expired(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client, expire=1)
        assert lock.acquire() is True
        time.sleep(2)
        assert lock.renew() is False

    def test_renew_owner_collision(self, valkey_client: valkey.Valkey) -> None:
        lock1 = sherlock.ValkeyLock("test_lock", client=valkey_client, expire=1)
        lock2 = sherlock.ValkeyLock("test_lock", client=valkey_client)
        assert lock1.acquire() is True
        time.sleep(2)
        assert lock2.acquire() is True
        assert lock1.renew() is False

    def test_renew_before_acquire(self, valkey_client: valkey.Valkey) -> None:
        lock = sherlock.ValkeyLock("test_lock", client=valkey_client, expire=1)
        with pytest.raises(
            sherlock.LockException, match=r"Lock was not set by this process\."
        ):
            lock.renew()

    def test_stale_holder_cannot_renew_or_release_successor_lock(
        self, valkey_client: valkey.Valkey
    ) -> None:
        lock_a = sherlock.ValkeyLock("test_lock", client=valkey_client, expire=1)
        lock_b = sherlock.ValkeyLock("test_lock", client=valkey_client, expire=30)

        assert lock_a.acquire() is True
        time.sleep(2)
        assert lock_b.acquire() is True

        assert lock_a.renew() is False
        with pytest.raises(sherlock.LockException):
            lock_a.release()

        assert lock_b.locked() is True
        assert lock_b.renew() is True
        lock_b.release()
        assert lock_b.locked() is False

    def test_fencing_token_monotonic_and_fences_stale_holder(
        self, valkey_client: valkey.Valkey
    ) -> None:
        highest_seen = 0
        stored: str | None = None

        def fenced_write(value: str, token: int) -> bool:
            nonlocal highest_seen, stored
            if token < highest_seen:
                return False
            highest_seen = token
            stored = value
            return True

        lock_a = sherlock.ValkeyLock(
            "test_lock", client=valkey_client, expire=1, fencing=True
        )
        lock_b = sherlock.ValkeyLock(
            "test_lock", client=valkey_client, expire=30, fencing=True
        )

        assert lock_a.acquire() is True
        token_a = lock_a.fencing_token
        assert token_a is not None
        assert token_a >= 1

        time.sleep(2)
        assert lock_b.acquire() is True
        token_b = lock_b.fencing_token
        assert token_b is not None
        assert token_b > token_a

        assert fenced_write("from-b", token_b) is True
        assert fenced_write("stale-from-a", token_a) is False
        assert stored == "from-b"

        lock_b.release()
        assert lock_b.fencing_token is None

        assert lock_b.acquire() is True
        assert lock_b.fencing_token is not None
        assert lock_b.fencing_token > token_b
        lock_b.release()

    @pytest.mark.parametrize("fencing", [False, True])
    def test_subsecond_expire_uses_px_and_expires(
        self, valkey_client: valkey.Valkey, fencing: bool
    ) -> None:
        with pytest.raises(ValueError, match="positive finite number"):
            sherlock.ValkeyLock(
                "test_lock", client=valkey_client, expire=0, fencing=fencing
            )
        assert valkey_client.get("test_lock") is None

        lock = sherlock.ValkeyLock(
            "test_lock", client=valkey_client, expire=0.5, fencing=fencing
        )
        assert lock.acquire(blocking=False) is True
        pttl = valkey_client.pttl("test_lock")
        assert isinstance(pttl, int)
        assert 0 < pttl <= 500
        time.sleep(0.7)
        assert lock.locked() is False

    def test_fencing_counter_error_does_not_leave_stuck_lock(
        self, valkey_client: valkey.Valkey
    ) -> None:
        with pytest.raises(ValueError, match="reserved suffix ':fencing_token'"):
            sherlock.ValkeyLock("{test_lock}:fencing_token", client=valkey_client)

        # Simulate an external non-integer value occupying the counter key
        valkey_client.set("{test_lock}:fencing_token", "not-an-integer")
        lock = sherlock.ValkeyLock(
            "test_lock", client=valkey_client, expire=None, fencing=True
        )
        with pytest.raises(sherlock.LockBackendException):
            lock.acquire(blocking=False)
        assert valkey_client.get("test_lock") is None
        assert lock._owner is None
        assert lock.fencing_token is None

    def test_fencing_token_remains_strictly_increasing_past_2_pow_53(
        self, valkey_client: valkey.Valkey
    ) -> None:
        boundary = 2**53
        valkey_client.set("{test_lock}:fencing_token", str(boundary - 1))
        lock = sherlock.ValkeyLock(
            "test_lock", client=valkey_client, expire=30, fencing=True
        )

        tokens: list[int] = []
        for _ in range(3):
            assert lock.acquire(blocking=False) is True
            assert lock.fencing_token is not None
            tokens.append(lock.fencing_token)
            lock.release()

        assert tokens == [boundary, boundary + 1, boundary + 2]


class TestMCLockIntegration:
    def test_acquire(self, memcached_client: pylibmc.Client) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client)
        assert lock._acquire() is True
        assert memcached_client.get("test_lock") == lock._owner

    def test_acquire_with_namespace(self, memcached_client: pylibmc.Client) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client, namespace="ns")
        assert lock._acquire() is True
        assert memcached_client.get("ns_test_lock") == lock._owner

    def test_acquire_once_only(self, memcached_client: pylibmc.Client) -> None:
        lock1 = sherlock.MCLock("test_lock", client=memcached_client)
        lock2 = sherlock.MCLock("test_lock", client=memcached_client)
        assert lock1._acquire() is True
        assert lock2._acquire() is False

    def test_acquire_check_expiry(self, memcached_client: pylibmc.Client) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client, expire=1)
        lock.acquire()
        time.sleep(2)
        assert lock.locked() is False

    def test_release(self, memcached_client: pylibmc.Client) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client)
        lock._acquire()
        lock._release()
        assert memcached_client.get("test_lock") is None

    def test_release_with_namespace(self, memcached_client: pylibmc.Client) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client, namespace="ns")
        lock._acquire()
        lock._release()
        assert memcached_client.get("ns_test_lock") is None

    def test_release_own_only(self, memcached_client: pylibmc.Client) -> None:
        lock1 = sherlock.MCLock("test_lock", client=memcached_client)
        lock2 = sherlock.MCLock("test_lock", client=memcached_client)
        lock1._acquire()
        with pytest.raises(sherlock.LockException):
            lock2._release()
        lock1._release()

    def test_locked(self, memcached_client: pylibmc.Client) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client)
        lock._acquire()
        assert lock._locked is True
        lock._release()
        assert lock._locked is False

    def test_deleting_lock_object_releases_lock(
        self, memcached_client: pylibmc.Client
    ) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client)
        lock.acquire()
        assert memcached_client.get("test_lock") == lock._owner

        del lock
        assert memcached_client.get("test_lock") is None

    def test_renew(self, memcached_client: pylibmc.Client) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client, expire=3600)
        assert lock.acquire() is True
        assert lock.renew() is True

    def test_renew_expired(self, memcached_client: pylibmc.Client) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client, expire=1)
        assert lock.acquire() is True
        time.sleep(2)
        assert lock.renew() is False

    def test_renew_owner_collision(self, memcached_client: pylibmc.Client) -> None:
        lock1 = sherlock.MCLock("test_lock", client=memcached_client, expire=1)
        lock2 = sherlock.MCLock("test_lock", client=memcached_client)
        assert lock1.acquire() is True
        time.sleep(2)
        assert lock2.acquire() is True
        assert lock1.renew() is False

    def test_renew_before_acquire(self, memcached_client: pylibmc.Client) -> None:
        lock = sherlock.MCLock("test_lock", client=memcached_client, expire=1)
        with pytest.raises(
            sherlock.LockException, match=r"Lock was not set by this process\."
        ):
            lock.renew()

    def test_stale_holder_cannot_renew_or_release_successor_lock(
        self, memcached_client: pylibmc.Client
    ) -> None:
        lock_a = sherlock.MCLock("test_lock", client=memcached_client, expire=1)
        lock_b = sherlock.MCLock("test_lock", client=memcached_client, expire=30)

        assert lock_a.acquire() is True
        time.sleep(2)
        assert lock_b.acquire() is True

        assert lock_a.renew() is False
        with pytest.raises(sherlock.LockException):
            lock_a.release()

        assert lock_b.locked() is True
        assert lock_b.renew() is True
        lock_b.release()
        assert lock_b.locked() is False


class TestKubernetesLockIntegration:
    def test_acquire(self, k8s_client: kubernetes.client.CoordinationV1Api) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default")
        assert lock._acquire() is True
        lease = k8s_client.read_namespaced_lease(name="test-lock", namespace="default")
        assert lease.spec is not None
        assert lease.spec.holder_identity == lock._owner

    def test_acquire_with_namespace(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default", namespace="ns")
        assert lock._acquire() is True
        lease = k8s_client.read_namespaced_lease(
            name="ns-test-lock", namespace="default"
        )
        assert lease.spec is not None
        assert lease.spec.holder_identity == lock._owner

    def test_acquire_once_only(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock1 = sherlock.KubernetesLock("test-lock", "default")
        lock2 = sherlock.KubernetesLock("test-lock", "default")
        assert lock1._acquire() is True
        assert lock2._acquire() is False

    def test_acquire_check_expiry(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default", expire=1)
        lock.acquire()
        time.sleep(2)
        assert lock.locked() is False

    def test_acquire_expired_lock(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default", expire=1)
        lock.acquire()
        lease_1 = k8s_client.read_namespaced_lease(
            name="test-lock", namespace="default"
        )
        time.sleep(2)

        assert lock.acquire() is True
        lease_2 = k8s_client.read_namespaced_lease(
            name="test-lock", namespace="default"
        )
        assert lease_1.spec is not None
        assert lease_2.spec is not None
        assert lease_2.spec.holder_identity == lock._owner
        assert lease_1.spec.holder_identity != lease_2.spec.holder_identity

    @patch("sherlock.lock.uuid.uuid4")
    def test_acquire_owner_collision(
        self,
        mock_uuid4: MagicMock,
        k8s_client: kubernetes.client.CoordinationV1Api,
    ) -> None:
        mock_uuid4.return_value = "fake-uuid"
        lock = sherlock.KubernetesLock("test-lock", "default", expire=None)
        assert lock.acquire() is True
        assert lock.acquire(blocking=False) is False

    def test_acquire_check_expire_is_not_set(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default", expire=None)
        lock.acquire()
        time.sleep(2)
        lease = k8s_client.read_namespaced_lease(name="test-lock", namespace="default")
        assert lease.spec is not None
        assert lease.spec.lease_duration_seconds is None
        assert lock.locked() is True

    def test_release(self, k8s_client: kubernetes.client.CoordinationV1Api) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default")
        lock._acquire()
        lock._release()
        with pytest.raises(kubernetes.client.exceptions.ApiException) as exc_info:
            k8s_client.read_namespaced_lease(name="test-lock", namespace="default")
        assert exc_info.value.reason == "Not Found"

    def test_release_own_only(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock1 = sherlock.KubernetesLock("test-lock", "default")
        lock2 = sherlock.KubernetesLock("test-lock", "default")
        lock1._acquire()
        with pytest.raises(sherlock.LockException):
            lock2._release()
        lock1._release()

    def test_locked(self, k8s_client: kubernetes.client.CoordinationV1Api) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default")
        lock._acquire()
        assert lock._locked is True
        lock._release()
        assert lock._locked is False

    def test_deleting_lock_object_releases_lock(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default")
        lock.acquire()
        lease = k8s_client.read_namespaced_lease(name="test-lock", namespace="default")
        assert lease.spec is not None
        assert lease.spec.holder_identity == lock._owner

        del lock
        with pytest.raises(kubernetes.client.exceptions.ApiException) as exc_info:
            k8s_client.read_namespaced_lease(name="test-lock", namespace="default")
        assert exc_info.value.reason == "Not Found"

    def test_release_lock_that_no_longer_exists(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock1 = sherlock.KubernetesLock("test-lock", "default", expire=1)
        lock2 = sherlock.KubernetesLock("test-lock", "default")
        assert lock1.acquire() is True
        time.sleep(2)
        assert lock2.acquire() is True
        lock2.release()
        with pytest.raises(sherlock.LockNotOwnedException):
            lock1.release()

    def test_renew(self, k8s_client: kubernetes.client.CoordinationV1Api) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default", expire=3600)
        assert lock.acquire() is True
        first_lease = lock._get_lease()
        assert first_lease is not None
        first_expiry = lock._expiry_time(first_lease)
        time.sleep(1)
        assert lock.renew() is True
        second_lease = lock._get_lease()
        assert second_lease is not None
        second_expiry = lock._expiry_time(second_lease)
        assert second_expiry > first_expiry

    def test_renew_expired(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default", expire=1)
        assert lock.acquire() is True
        time.sleep(2)
        assert lock.renew() is False

    def test_renew_owner_collision(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock1 = sherlock.KubernetesLock("test-lock", "default", expire=1)
        lock2 = sherlock.KubernetesLock("test-lock", "default")
        assert lock1.acquire() is True
        time.sleep(2)
        assert lock2.acquire() is True
        assert lock1.renew() is False

    def test_renew_before_acquire(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock = sherlock.KubernetesLock("test-lock", "default", expire=1)
        with pytest.raises(
            sherlock.LockException, match=r"Lock was not set by this process\."
        ):
            lock.renew()

    def test_stale_holder_cannot_renew_or_release_successor_lock(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        lock_a = sherlock.KubernetesLock("test-lock", "default", expire=1)
        lock_b = sherlock.KubernetesLock("test-lock", "default", expire=30)

        assert lock_a.acquire() is True
        time.sleep(2)
        assert lock_b.acquire() is True

        assert lock_a.renew() is False
        with pytest.raises(sherlock.LockNotOwnedException):
            lock_a.release()

        assert lock_b.locked() is True
        assert lock_b.renew() is True
        lock_b.release()
        assert lock_b.locked() is False

    def test_fencing_token_monotonic_and_fences_stale_holder(
        self, k8s_client: kubernetes.client.CoordinationV1Api
    ) -> None:
        highest_seen = 0
        stored: str | None = None

        def fenced_write(value: str, token: int) -> bool:
            nonlocal highest_seen, stored
            if token < highest_seen:
                return False
            highest_seen = token
            stored = value
            return True

        lock_a = sherlock.KubernetesLock("test-lock", "default", expire=1, fencing=True)
        lock_b = sherlock.KubernetesLock(
            "test-lock", "default", expire=30, fencing=True
        )

        assert lock_a.acquire() is True
        token_a = lock_a.fencing_token
        assert token_a is not None
        assert token_a >= 1

        time.sleep(2)
        assert lock_b.acquire() is True
        token_b = lock_b.fencing_token
        assert token_b is not None
        assert token_b > token_a

        assert fenced_write("from-b", token_b) is True
        assert fenced_write("stale-from-a", token_a) is False
        assert stored == "from-b"

        lock_b.release()
        assert lock_b.fencing_token is None

        assert lock_b.acquire() is True
        assert lock_b.fencing_token is not None
        assert lock_b.fencing_token > token_b
        lock_b.release()
