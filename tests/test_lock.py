"""Unit tests for lock implementations."""

from __future__ import annotations

import concurrent.futures
import datetime
import json
import os
import pathlib
import stat
import sys
import time
from unittest.mock import Mock, patch

import kubernetes.client
import kubernetes.client.exceptions
import pytest
import redis
import valkey

import sherlock


class TestBaseLock:
    def test_init_uses_global_defaults(self) -> None:
        sherlock.configure(namespace="new_namespace", fencing=True)
        lock = sherlock.BaseLock("lockname")
        assert lock.namespace == "new_namespace"
        assert lock.fencing is True
        assert lock.fencing_token is None

        override = sherlock.BaseLock("lockname", fencing=False)
        assert override.fencing is False

    def test_init_explicit_none_namespace_overrides_global(self) -> None:
        sherlock.configure(namespace="global_namespace")
        assert sherlock.BaseLock("lockname").namespace == "global_namespace"
        assert sherlock.BaseLock("lockname", namespace=None).namespace is None
        assert sherlock.BaseLock("lockname", namespace="").namespace is None

    def test_init_does_not_use_global_default_for_client_obj(self) -> None:
        client_obj = redis.Redis()
        sherlock.configure(client=client_obj)
        lock = sherlock.BaseLock("lockname")
        assert lock.client is None

    @pytest.mark.parametrize(
        "bad_expire", [0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True]
    )
    def test_init_rejects_invalid_expire(self, bad_expire: object) -> None:
        with pytest.raises(ValueError, match="positive finite number"):
            sherlock.BaseLock("lockname", expire=bad_expire)

    def test_abstract_methods_raise_not_implemented(self) -> None:
        lock = sherlock.BaseLock("lock")
        with pytest.raises(NotImplementedError):
            _ = lock._locked
        with pytest.raises(NotImplementedError):
            lock.locked()
        with pytest.raises(NotImplementedError):
            lock._acquire()
        with pytest.raises(NotImplementedError):
            lock.acquire()
        with pytest.raises(NotImplementedError):
            lock._release()
        with pytest.raises(NotImplementedError):
            lock.release()
        with pytest.raises(NotImplementedError):
            lock._renew()
        with pytest.raises(NotImplementedError):
            lock.renew()

    def test_acquire_blocking_and_non_blocking(self) -> None:
        lock = sherlock.BaseLock("123")
        lock._acquire = Mock(return_value=True)
        assert lock.acquire(blocking=True) is True
        assert lock.acquire(blocking=False) is True

    def test_acquire_obeys_timeout_and_retry_interval(self) -> None:
        lock = sherlock.BaseLock("123", timeout=0.5, retry_interval=0.1)
        lock._acquire = Mock(return_value=False)
        now = [0.0]

        def fake_monotonic() -> float:
            return now[0]

        def fake_sleep(seconds: float) -> None:
            now[0] += seconds

        with (
            patch("sherlock.lock.time.monotonic", side_effect=fake_monotonic),
            patch("sherlock.lock.time.sleep", side_effect=fake_sleep) as mock_sleep,
            pytest.raises(sherlock.LockTimeoutException),
        ):
            lock.acquire()

        assert lock._acquire.call_count == 6
        assert mock_sleep.call_count == 5

    def test_acquire_with_zero_timeout_tries_once(self) -> None:
        lock = sherlock.BaseLock("123", timeout=0, retry_interval=0.1)
        lock._acquire = Mock(return_value=False)
        with pytest.raises(sherlock.LockTimeoutException):
            lock.acquire()
        assert lock._acquire.call_count == 1

    def test_context_manager_acquires_and_releases(self) -> None:
        lock = sherlock.BaseLock("123")
        lock._acquire = Mock(return_value=True)
        lock._release = Mock()

        with lock as acquired:
            assert acquired is lock
            assert lock._acquire.called

        assert lock._release.called

    def test_deleting_lock_object_releases_lock(self) -> None:
        lock = sherlock.BaseLock("123")
        release_func = Mock()
        lock.release = release_func
        del lock
        assert release_func.called


class TestLock:
    def test_lock_rejects_custom_client(self) -> None:
        with pytest.raises(TypeError, match="custom client"):
            sherlock.Lock("name", client=None)

    def test_lock_without_configured_backend_raises(self) -> None:
        lock = sherlock.Lock("name")
        assert lock._lock_proxy is None
        assert lock.fencing_token is None

        with pytest.raises(sherlock.LockException):
            lock.acquire()
        with pytest.raises(sherlock.LockException):
            lock.release()
        with pytest.raises(sherlock.LockException):
            lock.renew()
        with pytest.raises(sherlock.LockException):
            lock.locked()

    def test_lock_creates_proxy_for_configured_backend(self) -> None:
        sherlock.configure(backend=sherlock.backends.REDIS)
        lock = sherlock.Lock("name")
        assert isinstance(lock._lock_proxy, sherlock.RedisLock)

    def test_lock_delegates_to_proxy(self) -> None:
        sherlock.configure(backend=sherlock.backends.REDIS)
        lock = sherlock.Lock("name")
        proxy = Mock(spec=sherlock.RedisLock)
        proxy.acquire.return_value = True
        proxy.renew.return_value = True
        proxy.locked.return_value = False
        proxy.fencing_token = 7
        lock._lock_proxy = proxy

        assert lock.acquire() is True
        proxy.acquire.assert_called_once_with(False)
        assert lock.fencing_token == 7

        assert lock.renew() is True
        proxy.renew.assert_called_once()

        assert lock.locked() is False
        proxy.locked.assert_called_once()

        lock.release()
        proxy.release.assert_called_once()

    def test_lock_uses_globally_configured_client(self) -> None:
        client = redis.Redis(host="8.8.8.8")
        sherlock.configure(client=client)
        lock = sherlock.Lock("lock")
        assert lock._lock_proxy is not None
        assert lock._lock_proxy.client is client


class TestRedisLock:
    def test_key_names_without_and_with_namespace(self) -> None:
        lock = sherlock.RedisLock("lock")
        assert lock._key_name == "lock"

        lock = sherlock.RedisLock("lock", namespace="local_namespace")
        assert lock._key_name == "local_namespace_lock"

        sherlock.configure(namespace="global_namespace")
        lock = sherlock.RedisLock("lock")
        assert lock._key_name == "global_namespace_lock"

    def test_renew_with_no_expire_passes_sentinel(self) -> None:
        client = Mock()
        renew_script = Mock(return_value=1)
        client.register_script.return_value = renew_script
        lock = sherlock.RedisLock("lock", client=client, expire=None)
        lock._owner = "owner-id"

        assert lock.renew() is True
        renew_script.assert_called_once_with(keys=["lock"], args=["owner-id", -1])

    def test_backend_errors_raise_lock_backend_exception(self) -> None:
        client = Mock()
        script = Mock(side_effect=redis.RedisError("connection reset"))
        client.register_script.return_value = script
        client.set.side_effect = redis.RedisError("connection reset")
        client.get.side_effect = redis.RedisError("connection reset")
        lock = sherlock.RedisLock("lock", client=client)

        with pytest.raises(sherlock.LockBackendException) as exc_info:
            lock.acquire(blocking=False)
        assert isinstance(exc_info.value.__cause__, redis.RedisError)

        with pytest.raises(sherlock.LockBackendException):
            lock.locked()

        lock._owner = "owner-id"
        with pytest.raises(sherlock.LockBackendException):
            lock.renew()
        with pytest.raises(sherlock.LockBackendException):
            lock.release()

    def test_release_and_renew_unowned_raise_lock_not_owned(self) -> None:
        client = Mock()
        client.register_script.return_value = Mock(return_value=0)
        lock = sherlock.RedisLock("lock", client=client)

        with pytest.raises(sherlock.LockNotOwnedException):
            lock.release()
        with pytest.raises(sherlock.LockNotOwnedException):
            lock.renew()

        lock._owner = "stale-owner"
        lock._fencing_token = 9
        with pytest.raises(sherlock.LockNotOwnedException):
            lock.release()
        assert lock.fencing_token is None

    def test_fencing_token_key_uses_cluster_safe_hash_tags(self) -> None:
        plain = sherlock.RedisLock("lock", client=Mock(), fencing=True)
        assert plain._fencing_token_key == "{lock}:fencing_token"

        namespaced = sherlock.RedisLock(
            "lock", client=Mock(), namespace="ns", fencing=True
        )
        assert namespaced._fencing_token_key == "{ns_lock}:fencing_token"

        tagged = sherlock.RedisLock("{tenant}_lock", client=Mock(), fencing=True)
        assert tagged._fencing_token_key == "{tenant}_lock:fencing_token"

        # Keys with '}' outside a non-empty '{tag}' cannot be co-located in Cluster
        with pytest.raises(ValueError, match="Redis Cluster hash tags"):
            sherlock.RedisLock("foo{}bar", client=Mock(), fencing=True)
        with pytest.raises(ValueError, match="Redis Cluster hash tags"):
            sherlock.RedisLock("foo}bar", client=Mock(), fencing=True)

    @pytest.mark.parametrize("fencing", [False, True])
    @pytest.mark.parametrize(
        ("lock_name", "namespace"),
        [
            ("{job}:fencing_token", None),
            ("job:fencing_token", None),
            ("job:fencing_token", "ns"),
        ],
    )
    def test_reserved_fencing_suffix_is_rejected(
        self,
        fencing: bool,
        lock_name: str,
        namespace: str | None,
    ) -> None:
        with pytest.raises(ValueError, match="reserved suffix ':fencing_token'"):
            sherlock.RedisLock(
                lock_name, client=Mock(), namespace=namespace, fencing=fencing
            )

    def test_subsecond_expire_passes_milliseconds_and_validates_on_mutate(
        self,
    ) -> None:
        client = Mock()
        client.set.return_value = True
        release_script = Mock(return_value=1)
        renew_script = Mock(return_value=1)
        client.register_script.side_effect = [release_script, renew_script]
        lock = sherlock.RedisLock("lock", client=client, expire=0.5)

        assert lock.acquire(blocking=False) is True
        assert client.set.call_args.kwargs == {"nx": True, "px": 500}
        assert lock.renew() is True
        assert renew_script.call_args.kwargs["args"][1] == 500

        # Mutating expire to an invalid value fails before touching the backend
        client.set.reset_mock()
        renew_script.reset_mock()
        lock.expire = 0
        with pytest.raises(ValueError, match="positive finite number"):
            lock.acquire(blocking=False)
        client.set.assert_not_called()
        with pytest.raises(ValueError, match="positive finite number"):
            lock.renew()
        renew_script.assert_not_called()

    def test_acquire_without_fencing_uses_single_key_and_no_token(self) -> None:
        client = Mock()
        client.set.return_value = True
        release_script = Mock(return_value=1)
        renew_script = Mock(return_value=1)
        client.register_script.side_effect = [release_script, renew_script]
        lock = sherlock.RedisLock("lock", client=client, expire=30)

        assert lock.fencing is False
        assert lock.acquire(blocking=False) is True
        assert lock.fencing_token is None
        client.set.assert_called_once_with("lock", lock._owner, nx=True, px=30000)

    def test_acquire_records_fencing_token_and_release_clears_it(self) -> None:
        client = Mock()
        acquire_script = Mock(side_effect=[0, 42, 0])
        release_script = Mock(return_value=1)
        renew_script = Mock(return_value=1)
        client.register_script.side_effect = [
            acquire_script,
            release_script,
            renew_script,
        ]
        lock = sherlock.RedisLock("lock", client=client, expire=30, fencing=True)

        assert lock.acquire(blocking=False) is False
        assert lock.fencing_token is None

        assert lock.acquire(blocking=False) is True
        assert lock.fencing_token == 42
        call_kwargs = acquire_script.call_args.kwargs
        assert call_kwargs["keys"] == ["lock", "{lock}:fencing_token"]

        # A failed re-acquire clears any stale fencing_token from an earlier hold
        assert lock.acquire(blocking=False) is False
        assert lock.fencing_token is None

        lock._fencing_token = 42
        lock.release()
        assert lock.fencing_token is None

    def test_acquire_preserves_precision_above_2_pow_53_from_decimal_string(
        self,
    ) -> None:
        client = Mock()
        above_2_53 = (2**53) + 1
        acquire_script = Mock(return_value=str(above_2_53).encode("ascii"))
        release_script = Mock(return_value=1)
        renew_script = Mock(return_value=1)
        client.register_script.side_effect = [
            acquire_script,
            release_script,
            renew_script,
        ]
        lock = sherlock.RedisLock("lock", client=client, expire=30, fencing=True)

        assert lock.acquire(blocking=False) is True
        assert lock.fencing_token == above_2_53


class TestValkeyLock:
    def test_key_names_without_and_with_namespace(self) -> None:
        lock = sherlock.ValkeyLock("lock")
        assert lock._key_name == "lock"

        lock = sherlock.ValkeyLock("lock", namespace="local_namespace")
        assert lock._key_name == "local_namespace_lock"

        sherlock.configure(namespace="global_namespace")
        lock = sherlock.ValkeyLock("lock")
        assert lock._key_name == "global_namespace_lock"

    def test_renew_with_no_expire_passes_sentinel(self) -> None:
        client = Mock()
        renew_script = Mock(return_value=1)
        client.register_script.return_value = renew_script
        lock = sherlock.ValkeyLock("lock", client=client, expire=None)
        lock._owner = "owner-id"

        assert lock.renew() is True
        renew_script.assert_called_once_with(keys=["lock"], args=["owner-id", -1])

    def test_backend_errors_raise_lock_backend_exception(self) -> None:
        client = Mock()
        client.register_script.return_value = Mock(
            side_effect=valkey.ValkeyError("timeout")
        )
        client.set.side_effect = valkey.ValkeyError("timeout")
        client.get.side_effect = valkey.ValkeyError("timeout")
        lock = sherlock.ValkeyLock("lock", client=client)

        with pytest.raises(sherlock.LockBackendException) as exc_info:
            lock.acquire(blocking=False)
        assert isinstance(exc_info.value.__cause__, valkey.ValkeyError)

        with pytest.raises(sherlock.LockBackendException):
            lock.locked()

    def test_acquire_records_fencing_token_and_release_clears_it(self) -> None:
        client = Mock()
        acquire_script = Mock(return_value=5)
        release_script = Mock(return_value=1)
        renew_script = Mock(return_value=1)
        client.register_script.side_effect = [
            acquire_script,
            release_script,
            renew_script,
        ]
        lock = sherlock.ValkeyLock("lock", client=client, expire=30, fencing=True)

        assert lock.acquire(blocking=False) is True
        assert lock.fencing_token == 5
        assert acquire_script.call_args.kwargs["keys"] == [
            "lock",
            "{lock}:fencing_token",
        ]

        lock.release()
        assert lock.fencing_token is None


class TestMCLock:
    def test_key_names_without_and_with_namespace(self) -> None:
        pytest.importorskip("pylibmc")
        lock = sherlock.MCLock("lock")
        assert lock._key_name == "lock"

        lock = sherlock.MCLock("lock", namespace="local_namespace")
        assert lock._key_name == "local_namespace_lock"

        sherlock.configure(namespace="global_namespace")
        lock = sherlock.MCLock("lock")
        assert lock._key_name == "global_namespace_lock"

    def test_fencing_true_raises_value_error(self) -> None:
        pytest.importorskip("pylibmc")
        with pytest.raises(ValueError, match="does not support fencing tokens"):
            sherlock.MCLock("lock", client=Mock(), fencing=True)

    def test_subsecond_expire_rounds_up_to_one_second(self) -> None:
        pytest.importorskip("pylibmc")
        client = Mock()
        client.add.return_value = True
        lock = sherlock.MCLock("lock", client=client, expire=0.5)
        assert lock.acquire(blocking=False) is True
        assert client.add.call_args.args[2] == 1

    def test_acquire_release_and_cas_renew(self) -> None:
        pytest.importorskip("pylibmc")
        client = Mock()
        client.behaviors = {"cas": 1}
        client.add.return_value = True
        lock = sherlock.MCLock("lock", client=client, expire=30)

        assert lock.acquire(blocking=False) is True
        assert lock.fencing_token is None
        owner = lock._owner
        assert owner is not None
        client.add.assert_called_once_with("lock", owner, 30)

        # Renew uses atomic gets + cas when CAS behavior is enabled
        client.gets.return_value = (owner, 12345)
        client.cas.return_value = True
        assert lock.renew() is True
        client.cas.assert_called_once_with("lock", owner, 12345, time=30)

        # Release validates owner and deletes
        client.get.return_value = owner
        lock.release()
        client.delete.assert_called_once_with("lock")
        assert lock._owner is None

    def test_renew_cas_conflict_returns_false(self) -> None:
        pytest.importorskip("pylibmc")
        client = Mock()
        client.behaviors = {"cas": 1}
        lock = sherlock.MCLock("lock", client=client, expire=30)
        lock._owner = "owner-id"
        client.gets.return_value = ("owner-id", 12345)
        client.cas.return_value = False

        assert lock.renew() is False

    def test_renew_falls_back_to_set_when_cas_disabled(self) -> None:
        pytest.importorskip("pylibmc")
        client = Mock()
        client.behaviors = {}
        lock = sherlock.MCLock("lock", client=client, expire=30)
        lock._owner = "owner-id"
        client.get.return_value = "owner-id"

        assert lock.renew() is True
        client.set.assert_called_once_with("lock", "owner-id", 30)

    def test_renew_returns_false_when_owned_by_another(self) -> None:
        pytest.importorskip("pylibmc")
        client = Mock()
        client.behaviors = {"cas": 1}
        lock = sherlock.MCLock("lock", client=client, expire=30)
        lock._owner = "owner-id"
        client.gets.return_value = ("other-owner", 99)

        assert lock.renew() is False

    def test_backend_errors_raise_lock_backend_exception(self) -> None:
        pylibmc = pytest.importorskip("pylibmc")
        client = Mock()
        client.add.side_effect = pylibmc.Error("server down")
        client.get.side_effect = pylibmc.Error("server down")
        lock = sherlock.MCLock("lock", client=client)

        with pytest.raises(sherlock.LockBackendException) as exc_info:
            lock.acquire(blocking=False)
        assert isinstance(exc_info.value.__cause__, pylibmc.Error)

        with pytest.raises(sherlock.LockBackendException):
            lock.locked()

        lock._owner = "owner-id"
        with pytest.raises(sherlock.LockBackendException):
            lock.renew()
        with pytest.raises(sherlock.LockBackendException):
            lock.release()

        client.behaviors = {"cas": 1}
        client.gets.side_effect = pylibmc.Error("server down")
        with pytest.raises(sherlock.LockBackendException):
            lock.renew()

        client.gets.side_effect = None
        client.gets.return_value = ("owner-id", 12345)
        client.cas.side_effect = pylibmc.Error("server down")
        with pytest.raises(sherlock.LockBackendException):
            lock.renew()

    def test_release_when_delete_returns_false_raises_lock_not_owned(self) -> None:
        pytest.importorskip("pylibmc")
        client = Mock()
        client.get.return_value = "owner-id"
        client.delete.return_value = False
        lock = sherlock.MCLock("lock", client=client, expire=30)
        lock._owner = "owner-id"

        with pytest.raises(sherlock.LockNotOwnedException):
            lock.release()
        assert lock._owner is None


class TestKubernetesLock:
    def test_key_names_without_and_with_namespace(self) -> None:
        lock = sherlock.KubernetesLock("lock", "default", client=Mock())
        assert lock._key_name == "lock"

        lock = sherlock.KubernetesLock(
            "lock", "default", client=Mock(), namespace="local-namespace"
        )
        assert lock._key_name == "local-namespace-lock"

        sherlock.configure(namespace="global-namespace")
        lock = sherlock.KubernetesLock("lock", "default", client=Mock())
        assert lock._key_name == "global-namespace-lock"

    @pytest.mark.parametrize(
        ("lock_name", "k8s_namespace", "namespace", "bad_field"),
        [
            ("lock_name", "my-k8s-namespace", "my-namespace", "lock_name"),
            ("lock-name", "my_k8s_namespace", "my-namespace", "k8s_namespace"),
            ("lock-name", "my-k8s-namespace", "my_namespace", "namespace"),
        ],
    )
    def test_invalid_rfc1123_names_raise_value_error(
        self,
        lock_name: str,
        k8s_namespace: str,
        namespace: str,
        bad_field: str,
    ) -> None:
        expected = (
            f"{bad_field} must conform to RFC1123's definition of a DNS label "
            "for KubernetesLock"
        )
        with pytest.raises(ValueError, match=expected):
            sherlock.KubernetesLock(
                lock_name, k8s_namespace, client=Mock(), namespace=namespace
            )

    def test_acquire_create_race_condition(self) -> None:
        client = Mock()
        client.read_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Not Found")
        )
        client.create_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Conflict")
        )
        lock = sherlock.KubernetesLock("lock", "default", client=client)
        assert lock._acquire() is False

    def test_acquire_create_failed(self) -> None:
        client = Mock()
        client.read_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Not Found")
        )
        client.create_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Forbidden")
        )
        lock = sherlock.KubernetesLock("lock", "default", client=client)
        with pytest.raises(sherlock.LockException, match=r"Failed to create Lock\."):
            lock._acquire()

    def test_acquire_get_failed(self) -> None:
        client = Mock()
        client.read_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Unexpected")
        )
        lock = sherlock.KubernetesLock("lock", "default", client=client)
        with pytest.raises(sherlock.LockException, match=r"Failed to read Lock\."):
            lock._acquire()

    def test_acquire_replace_race_condition(self) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock("lock", "default", client=client)
        expired_time = lock._now() - datetime.timedelta(seconds=10)
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(name="lock", namespace="default"),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=expired_time,
                holder_identity="test-identity",
                lease_duration_seconds=1,
                renew_time=expired_time,
            ),
        )
        client.replace_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Conflict")
        )
        assert lock._acquire() is False

    def test_acquire_replace_failed(self) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock("lock", "default", client=client)
        expired_time = lock._now() - datetime.timedelta(seconds=10)
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(name="lock", namespace="default"),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=expired_time,
                holder_identity="test-identity",
                lease_duration_seconds=1,
                renew_time=expired_time,
            ),
        )
        client.replace_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Unexpected")
        )
        with pytest.raises(sherlock.LockException, match=r"Failed to update Lock\."):
            lock._acquire()

    def test_release_delete_race_condition(self) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock("lock", "default", client=client)
        lock._owner = "test-identity"
        now = lock._now()
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(name="lock", namespace="default"),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=now,
                holder_identity=lock._owner,
                lease_duration_seconds=60,
                renew_time=now,
            ),
        )
        client.delete_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Not Found")
        )
        with pytest.raises(sherlock.LockNotOwnedException):
            lock.release()
        assert lock._owner is None

    def test_release_delete_failed(self) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock("lock", "default", client=client)
        lock._owner = "test-identity"
        now = lock._now()
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(name="lock", namespace="default"),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=now,
                holder_identity=lock._owner,
                lease_duration_seconds=60,
                renew_time=now,
            ),
        )
        client.delete_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Unexpected")
        )
        with pytest.raises(sherlock.LockException, match=r"Failed to release Lock\."):
            lock.release()

    def test_renew_replace_conflict_returns_false(self) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock("lock", "default", client=client)
        lock._owner = "test-identity"
        now = lock._now()
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(
                name="lock", namespace="default", resource_version="42"
            ),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=now,
                holder_identity=lock._owner,
                lease_duration_seconds=60,
                renew_time=now,
            ),
        )
        client.replace_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Conflict")
        )
        assert lock.renew() is False
        body = client.replace_namespaced_lease.call_args.kwargs["body"]
        assert body.metadata.resource_version == "42"

    def test_release_precondition_conflict_between_read_and_delete(self) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock("lock", "default", client=client)
        lock._owner = "worker-a"
        now = lock._now()
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(
                name="lock", namespace="default", resource_version="42"
            ),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=now,
                holder_identity="worker-a",
                lease_duration_seconds=60,
                renew_time=now,
            ),
        )
        # Simulate Worker B taking over the Lease (bumping resource_version)
        # between read_namespaced_lease and delete_namespaced_lease.
        client.delete_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Conflict")
        )

        with pytest.raises(sherlock.LockNotOwnedException):
            lock.release()

        assert lock._owner is None
        delete_options = client.delete_namespaced_lease.call_args.kwargs["body"]
        assert delete_options.preconditions.resource_version == "42"

    def test_transport_errors_raise_lock_backend_exception(self) -> None:
        urllib3_exceptions = pytest.importorskip("urllib3.exceptions")
        client = Mock()
        lock = sherlock.KubernetesLock("lock", "default", client=client)

        timeout_exc = urllib3_exceptions.ReadTimeoutError(
            pool=Mock(), url="/apis/coordination.k8s.io/v1", message="read timed out"
        )
        client.read_namespaced_lease.side_effect = timeout_exc
        with pytest.raises(sherlock.LockBackendException) as exc_info:
            lock.acquire(blocking=False)
        assert exc_info.value.__cause__ is timeout_exc

        with pytest.raises(sherlock.LockBackendException):
            lock.locked()

        # Error during create_namespaced_lease
        client.read_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(status=404, reason="")
        )
        client.create_namespaced_lease.side_effect = OSError("connection reset")
        with pytest.raises(sherlock.LockBackendException) as exc_info:
            lock.acquire(blocking=False)
        assert isinstance(exc_info.value.__cause__, OSError)

        # Error during replace_namespaced_lease and delete_namespaced_lease
        now = lock._now()
        lock._owner = "worker-a"
        client.read_namespaced_lease.side_effect = None
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(
                name="lock", namespace="default", resource_version="7"
            ),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=now,
                holder_identity="worker-a",
                lease_duration_seconds=60,
                renew_time=now,
            ),
        )
        client.replace_namespaced_lease.side_effect = timeout_exc
        with pytest.raises(sherlock.LockBackendException) as exc_info:
            lock.renew()
        assert exc_info.value.__cause__ is timeout_exc

        client.delete_namespaced_lease.side_effect = timeout_exc
        with pytest.raises(sherlock.LockBackendException) as exc_info:
            lock.release()
        assert exc_info.value.__cause__ is timeout_exc

    def test_http2_status_only_api_exceptions_are_classified(self) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock("lock", "default", client=client)

        # HTTP/2 responses may omit reason phrases; status 404/409 must still match.
        client.read_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(status=404, reason="")
        )
        client.create_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(status=409, reason="")
        )
        assert lock.acquire(blocking=False) is False

        client.read_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(status=404, reason="")
        )
        assert lock.locked() is False

    def test_release_expired_unclaimed_lease_cleans_up_and_raises_not_owned(
        self,
    ) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock(
            "lock", "default", client=client, expire=5, fencing=True
        )
        lock._owner = "worker-a"
        lock._fencing_token = 19
        expired = lock._now() - datetime.timedelta(seconds=60)
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(
                name="lock", namespace="default", resource_version="19"
            ),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=expired,
                holder_identity="worker-a",
                lease_duration_seconds=5,
                renew_time=expired,
            ),
        )

        with pytest.raises(sherlock.LockNotOwnedException):
            lock.release()

        assert lock._owner is None
        assert lock.fencing_token is None
        delete_options = client.delete_namespaced_lease.call_args.kwargs["body"]
        assert delete_options.preconditions.resource_version == "19"

    def test_fencing_token_disabled_by_default(self) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock("lock", "default", client=client, expire=30)
        client.read_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Not Found")
        )
        client.create_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(
                name="lock", namespace="default", resource_version="10"
            ),
            spec=kubernetes.client.V1LeaseSpec(lease_transitions=0),
        )

        assert lock.acquire(blocking=False) is True
        assert lock.fencing_token is None

    def test_fencing_token_from_create_and_takeover(self) -> None:
        client = Mock()
        lock = sherlock.KubernetesLock(
            "lock", "default", client=client, expire=30, fencing=True
        )
        client.read_namespaced_lease.side_effect = (
            kubernetes.client.exceptions.ApiException(reason="Not Found")
        )
        client.create_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(
                name="lock", namespace="default", resource_version="10"
            ),
            spec=kubernetes.client.V1LeaseSpec(lease_transitions=0),
        )

        assert lock.acquire(blocking=False) is True
        assert lock.fencing_token == 10
        created_body = client.create_namespaced_lease.call_args.kwargs["body"]
        assert created_body.spec.lease_transitions == 0

        # Release clears fencing_token
        client.read_namespaced_lease.side_effect = None
        now = lock._now()
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(
                name="lock", namespace="default", resource_version="10"
            ),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=now,
                holder_identity=lock._owner,
                lease_duration_seconds=30,
                renew_time=now,
                lease_transitions=0,
            ),
        )
        lock.release()
        assert lock.fencing_token is None

        # Takeover of expired Lease bumps lease_transitions and captures new RV
        expired = now - datetime.timedelta(seconds=60)
        client.read_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(
                name="lock", namespace="default", resource_version="14"
            ),
            spec=kubernetes.client.V1LeaseSpec(
                acquire_time=expired,
                holder_identity="stale-holder",
                lease_duration_seconds=5,
                renew_time=expired,
                lease_transitions=0,
            ),
        )
        client.replace_namespaced_lease.return_value = kubernetes.client.V1Lease(
            metadata=kubernetes.client.V1ObjectMeta(
                name="lock", namespace="default", resource_version="15"
            ),
            spec=kubernetes.client.V1LeaseSpec(lease_transitions=1),
        )

        assert lock.acquire(blocking=False) is True
        assert lock.fencing_token == 15
        replaced_body = client.replace_namespaced_lease.call_args.kwargs["body"]
        assert replaced_body.spec.lease_transitions == 1

        # Non-numeric and non-ASCII digit resourceVersion degrade gracefully to None
        for rv in ("opaque-token", "²"):
            opaque_lease = kubernetes.client.V1Lease(
                metadata=kubernetes.client.V1ObjectMeta(
                    name="lock", namespace="default", resource_version=rv
                )
            )
            assert sherlock.KubernetesLock._extract_fencing_token(opaque_lease) is None


class TestFileLock:
    """Unit and filesystem tests for FileLock (no external services required)."""

    def test_key_names_and_dots_preserved(self, tmp_path: pathlib.Path) -> None:
        lock = sherlock.FileLock("lock", client=tmp_path)
        assert lock._key_name == "lock"

        lock = sherlock.FileLock("lock", client=tmp_path, namespace="local_ns")
        assert lock._key_name == "local_ns_lock"

        sherlock.configure(namespace="global_ns")
        lock = sherlock.FileLock("lock", client=tmp_path)
        assert lock._key_name == "global_ns_lock"

        lock_a = sherlock.FileLock("svc.a", client=tmp_path)
        lock_b = sherlock.FileLock("svc.b", client=tmp_path)
        assert lock_a._data_file != lock_b._data_file
        assert lock_a._data_file.name == "global_ns_svc.a.json"
        assert lock_b._data_file.name == "global_ns_svc.b.json"

    def test_acquire_locked_and_release(self, tmp_path: pathlib.Path) -> None:
        lock = sherlock.FileLock("test-lock", client=tmp_path)
        assert lock.locked() is False
        assert lock.acquire(blocking=False) is True
        assert lock.locked() is True

        data = json.loads((tmp_path / "test-lock.json").read_text())
        assert data["owner"] == lock._owner

        lock.release()
        assert lock.locked() is False
        assert not (tmp_path / "test-lock.json").exists()

    def test_acquire_once_and_release_own_only(self, tmp_path: pathlib.Path) -> None:
        lock1 = sherlock.FileLock("test-lock", client=tmp_path)
        lock2 = sherlock.FileLock("test-lock", client=tmp_path)
        assert lock1.acquire(blocking=False) is True
        assert lock2.acquire(blocking=False) is False

        with pytest.raises(sherlock.LockException):
            lock2.release()
        lock1.release()

    def test_acquire_expiry_and_reacquire(self, tmp_path: pathlib.Path) -> None:
        lock = sherlock.FileLock("test-lock", client=tmp_path, expire=0.1)
        assert lock.acquire() is True
        first_owner = lock._owner
        time.sleep(0.15)
        assert lock.locked() is False

        lock.expire = 30
        assert lock.acquire() is True
        assert lock._owner != first_owner
        lock.release()

    def test_acquire_no_expiry_uses_utc_max(self, tmp_path: pathlib.Path) -> None:
        lock = sherlock.FileLock("test-lock", client=tmp_path, expire=None)
        assert lock.acquire() is True
        data = json.loads((tmp_path / "test-lock.json").read_text())
        assert (
            data["expiry_time"]
            == datetime.datetime.max.replace(tzinfo=datetime.UTC).isoformat()
        )
        assert lock.locked() is True
        lock.release()

    def test_renew_active_expired_and_before_acquire(
        self, tmp_path: pathlib.Path
    ) -> None:
        unacquired = sherlock.FileLock("test-lock", client=tmp_path, expire=1)
        with pytest.raises(
            sherlock.LockException, match=r"Lock was not set by this process\."
        ):
            unacquired.renew()

        lock = sherlock.FileLock("test-lock", client=tmp_path, expire=3600)
        assert lock.acquire() is True
        first_expiry = datetime.datetime.fromisoformat(
            json.loads((tmp_path / "test-lock.json").read_text())["expiry_time"]
        )
        time.sleep(0.01)
        assert lock.renew() is True
        second_expiry = datetime.datetime.fromisoformat(
            json.loads((tmp_path / "test-lock.json").read_text())["expiry_time"]
        )
        assert second_expiry > first_expiry
        lock.release()

        short_lock = sherlock.FileLock("short-lock", client=tmp_path, expire=0.1)
        assert short_lock.acquire() is True
        time.sleep(0.15)
        assert short_lock.renew() is False

    def test_deleting_lock_object_releases_file(self, tmp_path: pathlib.Path) -> None:
        lock = sherlock.FileLock("del-lock", client=tmp_path)
        assert lock.acquire() is True
        data_file = lock._data_file
        assert data_file.exists()
        del lock
        assert not data_file.exists()

    def test_concurrent_threads_mutual_exclusion(self, tmp_path: pathlib.Path) -> None:
        active = 0
        max_active = 0
        counter = 0

        def worker() -> None:
            nonlocal active, max_active, counter
            for _ in range(5):
                with sherlock.FileLock(
                    "concurrent-lock",
                    client=tmp_path,
                    timeout=10,
                    retry_interval=0.005,
                ):
                    active += 1
                    max_active = max(max_active, active)
                    current = counter
                    time.sleep(0.002)
                    counter = current + 1
                    active -= 1

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(worker) for _ in range(6)]
            for future in futures:
                future.result()

        assert max_active == 1
        assert counter == 30

    def test_stale_holder_cannot_renew_or_release_successor_lock(
        self, tmp_path: pathlib.Path
    ) -> None:
        lock_a = sherlock.FileLock("shared-lock", client=tmp_path, expire=0.1)
        lock_b = sherlock.FileLock("shared-lock", client=tmp_path, expire=30)

        assert lock_a.acquire() is True
        # Pause Worker A beyond its lease expiry
        time.sleep(0.15)
        assert lock_b.acquire() is True

        # Worker A resumes: cannot renew or release Worker B's lock
        assert lock_a.renew() is False
        with pytest.raises(sherlock.LockNotOwnedException):
            lock_a.release()

        assert lock_b.locked() is True
        assert lock_b.renew() is True
        lock_b.release()
        assert lock_b.locked() is False

    def test_release_when_file_deleted_raises_lock_not_owned(
        self, tmp_path: pathlib.Path
    ) -> None:
        lock = sherlock.FileLock("missing-lock", client=tmp_path, expire=30)
        assert lock.acquire() is True
        lock._data_file.unlink()
        with pytest.raises(sherlock.LockNotOwnedException):
            lock.release()
        assert lock._owner is None

    def test_release_expired_unclaimed_file_cleans_up_and_raises_not_owned(
        self, tmp_path: pathlib.Path
    ) -> None:
        lock = sherlock.FileLock("expired-lock", client=tmp_path, expire=0.05)
        assert lock.acquire() is True
        time.sleep(0.1)
        with pytest.raises(sherlock.LockNotOwnedException):
            lock.release()
        assert lock._owner is None
        assert not lock._data_file.exists()

    def test_metadata_write_is_atomic_and_cleans_up_temp_files(
        self, tmp_path: pathlib.Path
    ) -> None:
        lock = sherlock.FileLock("atomic-lock", client=tmp_path, expire=30)
        assert lock.acquire() is True
        assert lock.renew() is True

        # No stray .tmp files left in directory
        assert list(tmp_path.glob("*.tmp")) == []

        # Simulated failure during os.replace preserves existing valid metadata
        before = lock._data_file.read_text()
        with (
            patch("sherlock.lock.os.replace", side_effect=OSError("disk full")),
            pytest.raises(sherlock.LockBackendException) as exc_info,
        ):
            lock.renew()

        assert isinstance(exc_info.value.__cause__, OSError)
        assert lock._data_file.read_text() == before
        assert list(tmp_path.glob("*.tmp")) == []
        lock.release()

    def test_nested_key_long_key_and_umask_permissions(
        self, tmp_path: pathlib.Path
    ) -> None:
        # Nested lock key (e.g. "team/job") places temp file in parent directory
        (tmp_path / "team").mkdir()
        nested = sherlock.FileLock("team/job", client=tmp_path, expire=30)
        assert nested.acquire() is True
        assert nested.renew() is True
        assert list((tmp_path / "team").glob("*.tmp")) == []
        nested.release()

        # Near-255-byte key still fits within filesystem filename limits
        long_key = "k" * 245
        long_lock = sherlock.FileLock(long_key, client=tmp_path, expire=30)
        assert long_lock.acquire() is True
        assert long_lock.renew() is True
        assert list(tmp_path.glob("*.tmp")) == []

        # Metadata permissions follow process umask (matching standard open/write_text)
        if os.name == "posix":
            baseline = tmp_path / "baseline"
            baseline.write_text("", encoding="utf-8")
            assert stat.S_IMODE(long_lock._data_file.stat().st_mode) == stat.S_IMODE(
                baseline.stat().st_mode
            )

        long_lock.release()

    def test_fencing_disabled_by_default_creates_no_token_file(
        self, tmp_path: pathlib.Path
    ) -> None:
        lock = sherlock.FileLock("plain-lock", client=tmp_path, expire=30)
        assert lock.fencing is False
        assert lock.acquire() is True
        assert lock.fencing_token is None
        assert not lock._token_file.exists()
        lock.release()

    def test_fencing_token_monotonic_and_rejects_stale_writer(
        self, tmp_path: pathlib.Path
    ) -> None:
        highest_seen = 0
        stored_value: str | None = None

        def fenced_write(value: str, token: int) -> bool:
            nonlocal highest_seen, stored_value
            if token < highest_seen:
                return False
            highest_seen = token
            stored_value = value
            return True

        lock_a = sherlock.FileLock(
            "fenced-lock", client=tmp_path, expire=30, fencing=True
        )
        lock_b = sherlock.FileLock(
            "fenced-lock", client=tmp_path, expire=30, fencing=True
        )

        assert lock_a.fencing_token is None
        assert lock_a.acquire() is True
        t1 = lock_a.fencing_token
        assert t1 == 1
        lock_a.release()
        assert lock_a.fencing_token is None

        # Re-acquire increments monotonically across release; use short expiry
        # so Worker B can take over after the pause below.
        lock_a.expire = 0.1
        assert lock_a.acquire() is True
        t2 = lock_a.fencing_token
        assert t2 == 2

        # Pause Worker A beyond expiry; Worker B takes over with a strictly higher token
        time.sleep(0.15)
        assert lock_b.acquire() is True
        t3 = lock_b.fencing_token
        assert t3 == 3
        assert t3 > t2

        # Worker B writes first with token 3; Worker A's stale write (token 2)
        # is rejected by the fenced resource.
        assert fenced_write("from-b", t3) is True
        assert fenced_write("stale-from-a", t2) is False
        assert stored_value == "from-b"

        # A failed re-acquire by Worker A clears its stale fencing_token
        assert lock_a.acquire(blocking=False) is False
        assert lock_a.fencing_token is None

        lock_b.release()
        assert lock_b.fencing_token is None

    def test_corrupt_or_empty_token_file_fails_closed(
        self, tmp_path: pathlib.Path
    ) -> None:
        lock = sherlock.FileLock(
            "corrupt-token", client=tmp_path, expire=30, fencing=True
        )
        for bad_content in ("", "   \n", "-5", "not-an-int"):
            lock._token_file.write_text(bad_content, encoding="utf-8")
            with pytest.raises(sherlock.LockBackendException):
                lock.acquire(blocking=False)
            assert lock.fencing_token is None


@pytest.mark.parametrize(
    ("lock_cls", "args", "missing_module", "expected_extra"),
    [
        (sherlock.RedisLock, ("lock",), "redis", "redis"),
        (sherlock.ValkeyLock, ("lock",), "valkey", "valkey"),
        (sherlock.MCLock, ("lock",), "pylibmc", "memcached"),
        (sherlock.KubernetesLock, ("lock", "default"), "kubernetes", "kubernetes"),
        (sherlock.FileLock, ("lock",), "filelock", "filelock"),
    ],
)
def test_missing_extra_raises_helpful_import_error(
    monkeypatch: pytest.MonkeyPatch,
    lock_cls: type[sherlock.BaseLock],
    args: tuple[str, ...],
    missing_module: str,
    expected_extra: str,
) -> None:
    monkeypatch.setitem(sys.modules, missing_module, None)
    with pytest.raises(ImportError, match=expected_extra):
        lock_cls(*args)
