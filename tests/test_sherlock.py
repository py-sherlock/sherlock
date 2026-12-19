"""Unit tests for package-level configuration and backend registry."""

from __future__ import annotations

import pathlib
import sys
from unittest.mock import Mock

import pytest
import redis
import valkey

import sherlock
from sherlock import _Configuration


def test_version_is_exposed() -> None:
    assert isinstance(sherlock.__version__, str)
    assert sherlock.__version__


class TestConfiguration:
    def test_update_invalid_config_raises_attribute_error(self) -> None:
        config = _Configuration()
        with pytest.raises(AttributeError, match="No such configuration"):
            config.update(invalid_arg="val")

    def test_updates_valid_settings(self) -> None:
        config = _Configuration()
        assert config.fencing is False
        config.update(
            namespace="something",
            expire=30,
            timeout=5,
            retry_interval=0.2,
            fencing=True,
        )
        assert config.namespace == "something"
        assert config.expire == 30
        assert config.timeout == 5
        assert config.retry_interval == 0.2
        assert config.fencing is True
        config.reset()
        assert config.fencing is False

    def test_backend_default_is_none(self) -> None:
        config = _Configuration()
        assert config.backend is None

    def test_backend_sets_valid_backend(self) -> None:
        config = _Configuration()
        config.backend = sherlock.backends.REDIS
        assert config.backend == sherlock.backends.REDIS

    def test_backend_raises_on_invalid_value(self) -> None:
        config = _Configuration()
        with pytest.raises(ValueError, match="Invalid backend"):
            config.backend = 0  # ty: ignore[invalid-assignment]

    def test_client_returns_explicitly_set_client(self) -> None:
        config = _Configuration()
        client = Mock()
        config._client = client
        assert config.client is client

    def test_client_raises_when_backend_not_set(self) -> None:
        config = _Configuration()
        with pytest.raises(ValueError, match="backend is not configured"):
            _ = config.client

    def test_client_creates_default_when_backend_set(self) -> None:
        config = _Configuration()
        config.backend = sherlock.backends.REDIS
        assert isinstance(config.client, redis.Redis)

    def test_client_validates_type_when_backend_set(self) -> None:
        config = _Configuration()
        config.backend = sherlock.backends.REDIS

        with pytest.raises(ValueError, match="Only a client of the redis library"):
            config.client = None

        client = redis.Redis()
        config.client = client
        assert config.client is client

    def test_client_infers_backend_when_backend_not_set(self) -> None:
        config = _Configuration()
        client = redis.Redis()
        config.client = client
        assert config.client is client
        assert config.backend == sherlock.backends.REDIS

    def test_client_rejects_unknown_object_when_backend_not_set(self) -> None:
        config = _Configuration()
        with pytest.raises(ValueError, match="not a valid client object"):
            config.client = "random"

    def test_valkey_client_inference(self) -> None:
        client = valkey.Valkey()
        sherlock.configure(client=client)
        assert sherlock._configuration.backend == sherlock.backends.VALKEY
        assert sherlock._configuration.client is client

    def test_memcached_client_inference(self) -> None:
        pylibmc = pytest.importorskip("pylibmc")
        client = pylibmc.Client(["localhost"], binary=True)
        sherlock.configure(client=client)
        assert sherlock._configuration.backend == sherlock.backends.MEMCACHED
        assert sherlock._configuration.client is client

    def test_file_backend_client_inference(self, tmp_path: pathlib.Path) -> None:
        sherlock.configure(client=tmp_path)
        assert sherlock._configuration.backend == sherlock.backends.FILE
        assert sherlock._configuration.client == tmp_path

    def test_switching_backend_invalidates_cached_client(self) -> None:
        redis_client = redis.Redis(host="redis.example.com")
        sherlock.configure(backend=sherlock.backends.REDIS, client=redis_client)
        assert sherlock.Lock("a").client is redis_client

        # Re-configuring the same backend preserves the explicit client
        sherlock.configure(backend=sherlock.backends.REDIS, expire=30)
        assert sherlock._configuration.client is redis_client

        # Switching to another backend clears the old Redis client
        sherlock.configure(backend=sherlock.backends.VALKEY)
        lock = sherlock.Lock("b")
        assert isinstance(lock.client, valkey.Valkey)
        assert isinstance(lock._lock_proxy, sherlock.ValkeyLock)
        assert lock.client is not redis_client

    def test_switching_backend_and_client_together_order_independent(self) -> None:
        redis_client = redis.Redis()
        valkey_client = valkey.Valkey()
        sherlock.configure(backend=sherlock.backends.REDIS, client=redis_client)

        # client passed before backend in kwargs still validates against new backend
        sherlock.configure(client=valkey_client, backend=sherlock.backends.VALKEY)
        assert sherlock._configuration.backend == sherlock.backends.VALKEY
        assert sherlock._configuration.client is valkey_client

        # Mismatched backend + client rolls back without clobbering existing config
        with pytest.raises(ValueError, match="Only a client of the redis library"):
            sherlock.configure(backend=sherlock.backends.REDIS, client=valkey_client)
        assert sherlock._configuration.backend == sherlock.backends.VALKEY
        assert sherlock._configuration.client is valkey_client

    @pytest.mark.parametrize(
        "bad_expire", [0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True]
    )
    def test_configure_rejects_invalid_expire(self, bad_expire: object) -> None:
        with pytest.raises(ValueError, match="positive finite number"):
            sherlock.configure(expire=bad_expire)


def test_configure_updates_global_configuration() -> None:
    sherlock.configure(namespace="namespace")
    assert sherlock._configuration.namespace == "namespace"


class TestBackends:
    def test_valid_backends_returns_tuple(self) -> None:
        assert isinstance(sherlock.backends.valid_backends, tuple)
        assert sherlock.backends.FILE in sherlock.backends.valid_backends

    def test_register_raises_when_lock_class_invalid(self) -> None:
        with pytest.raises(ValueError, match=r"sub-class of sherlock\.lock\.BaseLock"):
            sherlock.backends.register(
                "MyLock",
                object,  # ty: ignore[invalid-argument-type]
                "some_lib",
                object,
            )

    def test_register_custom_backend(self) -> None:
        class MyLock(sherlock.BaseLock):
            pass

        sherlock.backends.register(
            name="MY_BACKEND",
            lock_class=MyLock,
            library="some_lib",
            client_class=object,
            default_args=(1, 2, 3),
            default_kwargs={"somekey": "someval"},
        )

        spec = sherlock.backends.MY_BACKEND  # ty: ignore[missing-attribute]
        assert spec["name"] == "MY_BACKEND"
        assert spec["lock_class"] is MyLock
        assert spec["library"] == "some_lib"
        assert spec["client_class"] is object
        assert spec["default_args"] == (1, 2, 3)
        assert spec["default_kwargs"] == {"somekey": "someval"}
        assert spec in sherlock.backends.valid_backends

    def test_register_default_kwargs_not_shared(self) -> None:
        class LockA(sherlock.BaseLock):
            pass

        class LockB(sherlock.BaseLock):
            pass

        sherlock.backends.register("A", LockA, "lib_a", object)
        sherlock.backends.register("B", LockB, "lib_b", object)
        sherlock.backends.A["default_kwargs"]["x"] = 1  # ty: ignore[missing-attribute]
        assert sherlock.backends.B["default_kwargs"] == {}  # ty: ignore[missing-attribute]

    def test_discovery_works_without_optional_extras(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for mod in ("redis", "valkey", "pylibmc", "kubernetes", "kubernetes.client"):
            monkeypatch.setitem(sys.modules, mod, None)
        discovered = sherlock._discover_builtin_backends()
        assert [b["name"] for b in discovered] == ["FILE"]
