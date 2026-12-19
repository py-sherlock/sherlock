"""Distributed lock implementations."""

from __future__ import annotations

import contextlib
import datetime
import importlib
import json
import math
import os
import pathlib
import re
import secrets
import tempfile
import time
import typing
import uuid
from typing import Any, Self

if typing.TYPE_CHECKING:
    from types import TracebackType

    import filelock
    import kubernetes


__all__ = [
    "BaseLock",
    "FileLock",
    "KubernetesLock",
    "Lock",
    "LockBackendException",
    "LockException",
    "LockNotOwnedException",
    "LockTimeoutException",
    "MCLock",
    "RedisLock",
    "ValkeyLock",
]

_RFC_1123_DNS_LABEL = re.compile(r"^(?![0-9]+$)(?!-)[a-zA-Z0-9-]{1,63}(?<!-)$")


def _validate_expire(expire: float | None) -> float | None:
    """Validate that a lock expiry duration is None or a positive finite number."""
    if expire is None:
        return None
    if isinstance(expire, bool) or not isinstance(expire, (int, float)):
        raise ValueError("expire must be a positive finite number or None.")
    if not math.isfinite(expire) or expire <= 0:
        raise ValueError("expire must be a positive finite number or None.")
    return expire


class LockException(Exception):
    """Generic base exception for Sherlock lock errors."""


class LockBackendException(LockException):
    """Raised when a backend or transport error leaves a lock operation indeterminate.

    The underlying client/OS exception is chained as ``__cause__``. Callers
    must treat ownership as uncertain and stop relying on the lock.
    """


class LockNotOwnedException(LockException):
    """Raised when an operation requires ownership that this instance does not hold."""


class LockTimeoutException(Exception):
    """Raised whenever the local polling budget elapses while acquiring a lock."""


class BaseLock:
    """Base interface for implementing lock backends.

    Subclass `BaseLock` and implement `_acquire`, `_release`, `_renew`, and
    `_locked` to create a custom lock backend.
    """

    def __init__(self, lock_name: str, **kwargs: Any) -> None:
        """Initialize a lock instance.

        Args:
            lock_name: Name uniquely identifying the lock across processes.
            **kwargs: Optional overrides for global configuration:
                `namespace` (`str | None`), `expire` (`float | None`),
                `timeout` (`float`), `retry_interval` (`float`),
                `fencing` (`bool`), and `client`.
        """
        from . import _configuration

        self.lock_name: str = lock_name
        self.namespace: str | None = (
            kwargs["namespace"] if kwargs.get("namespace") else _configuration.namespace
        )
        self.expire: float | None = _validate_expire(
            kwargs.get("expire", _configuration.expire)
        )
        self.timeout: float = kwargs.get("timeout", _configuration.timeout)
        self.retry_interval: float = kwargs.get(
            "retry_interval", _configuration.retry_interval
        )
        self.fencing: bool = bool(kwargs.get("fencing", _configuration.fencing))
        self.client: Any = kwargs["client"] if kwargs.get("client") else None
        self._fencing_token: int | None = None

    @property
    def fencing_token(self) -> int | None:
        """Monotonically increasing fencing token for the current acquisition.

        Returns an `int` assigned when this instance acquired the lock with
        `fencing=True`, or `None` if `fencing` is `False`, the lock is not
        currently held by this instance, or the backend could not produce a
        numeric token (e.g., a custom Kubernetes API server emitting an opaque
        `resourceVersion`).

        Downstream resources must validate and persist the highest seen token
        atomically alongside writes for fencing to protect against stale
        holders. Whether ordering survives backend restarts or failover
        depends on the backend and its deployment topology.
        """
        return self._fencing_token

    @property
    def _locked(self) -> bool:
        """Backend-specific check for whether the lock is currently held."""
        raise NotImplementedError("Must be implemented in the sub-class.")

    def locked(self) -> bool:
        """Return whether the lock is currently held.

        Raises:
            LockBackendException: If a backend or transport error occurs.
        """
        return self._locked

    def _acquire(self) -> bool:
        """Backend-specific non-blocking acquire implementation."""
        raise NotImplementedError("Must be implemented in the sub-class.")

    def acquire(self, blocking: bool = True) -> bool:
        """Acquire the lock in blocking or non-blocking mode.

        Args:
            blocking: If `True`, retry until acquired or `self.timeout` elapses.
                If `False`, attempt once and return immediately.

        Returns:
            `True` if the lock was acquired, `False` otherwise (non-blocking).

        Raises:
            LockTimeoutException: If `blocking=True` and the timeout elapses.
            LockBackendException: If a backend or transport error leaves the
                acquisition outcome indeterminate.
        """
        self._fencing_token = None
        if blocking is True:
            deadline = time.monotonic() + self.timeout
            while True:
                if self._acquire() is True:
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(self.retry_interval, remaining))
            raise LockTimeoutException(
                f"Timeout elapsed after {self.timeout} seconds "
                "while trying to acquire lock."
            )
        return self._acquire()

    def _release(self) -> None:
        """Backend-specific release implementation."""
        raise NotImplementedError("Must be implemented in the sub-class.")

    def release(self) -> None:
        """Release an acquired lock.

        Raises:
            LockNotOwnedException: If the lock is not currently owned by this
                instance.
            LockBackendException: If a backend or transport error leaves the
                release outcome indeterminate.
        """
        self._release()

    def _renew(self) -> bool:
        """Backend-specific renewal implementation."""
        raise NotImplementedError("Must be implemented in the sub-class.")

    def renew(self) -> bool:
        """Renew an acquired lock's expiration time.

        Returns:
            `True` if the lock was successfully renewed, `False` if it has
            expired or is now held by another owner.

        Raises:
            LockNotOwnedException: If called before acquiring or after
                releasing the lock.
            LockBackendException: If a backend or transport error leaves the
                renewal outcome indeterminate.
        """
        return self._renew()

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()

    def __del__(self) -> None:
        try:  # noqa: SIM105
            self.release()
        except (LockException, NotImplementedError, AttributeError):
            pass


class Lock(BaseLock):
    """Generic proxy lock using the globally configured Sherlock backend.

    Configure a global backend first via `sherlock.configure(...)`.
    """

    def __init__(self, lock_name: str, **kwargs: Any) -> None:
        """Initialize a generic proxy lock.

        Args:
            lock_name: Name uniquely identifying the lock across processes.
            **kwargs: Optional overrides for `namespace`, `expire`, `timeout`,
                and `retry_interval`. Passing `client` raises `TypeError`.

        Raises:
            TypeError: If a custom `client` keyword argument is provided.
        """
        from . import _configuration

        if "client" in kwargs:
            raise TypeError("Lock object does not accept a custom client object")
        super().__init__(lock_name, **kwargs)

        with contextlib.suppress(ValueError):
            self.client = _configuration.client

        self._lock_proxy: BaseLock | None
        if self.client is None or _configuration.backend is None:
            self._lock_proxy = None
        else:
            kwargs["client"] = _configuration.client
            lock_cls_ref = _configuration.backend["lock_class"]
            lock_cls: type[BaseLock] = (
                globals()[lock_cls_ref]
                if isinstance(lock_cls_ref, str)
                else lock_cls_ref
            )
            self._lock_proxy = lock_cls(lock_name, **kwargs)

    def _require_proxy(self) -> BaseLock:
        if self._lock_proxy is None:
            raise LockException(
                "Lock backend has not been configured and "
                "lock cannot be acquired or released. "
                "Configure lock backend first."
            )
        return self._lock_proxy

    @property
    def fencing_token(self) -> int | None:
        """Return the active backend proxy's fencing token, if any."""
        if self._lock_proxy is None:
            return None
        return self._lock_proxy.fencing_token

    def _acquire(self) -> bool:
        return self._require_proxy().acquire(False)

    def _release(self) -> None:
        self._require_proxy().release()

    def _renew(self) -> bool:
        return self._require_proxy().renew()

    @property
    def _locked(self) -> bool:
        return self._require_proxy().locked()


class _RedisProtocolLock(BaseLock):
    """Shared Lua-script lock implementation for Redis-protocol backends."""

    _acquire_script = """
    local expire_ms = tonumber(ARGV[2])
    local ok
    if expire_ms == -1 then
        ok = redis.call('SET', KEYS[1], ARGV[1], 'NX')
    else
        ok = redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', expire_ms)
    end
    if ok then
        return 1
    end
    return 0
    """

    _acquire_fencing_script = """
    local expire_ms = tonumber(ARGV[2])
    local ok
    if expire_ms == -1 then
        ok = redis.call('SET', KEYS[1], ARGV[1], 'NX')
    else
        ok = redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', expire_ms)
    end
    if ok then
        return redis.call('INCR', KEYS[2])
    end
    return 0
    """

    _release_script = """
    local result = 0
    if redis.call('GET', KEYS[1]) == ARGV[1] then
        redis.call('DEL', KEYS[1])
        result = 1
    end
    return result
    """

    _renew_script = """
    local result = 0
    if redis.call('GET', KEYS[1]) == ARGV[1] then
        local expire_ms = tonumber(ARGV[2])
        if expire_ms ~= -1 then
            redis.call('PEXPIRE', KEYS[1], expire_ms)
        else
            redis.call('PERSIST', KEYS[1])
        end
        result = 1
    end
    return result
    """

    def _register_scripts(
        self, backend_errors: tuple[type[BaseException], ...]
    ) -> None:
        if self.fencing:
            _ = self._fencing_token_key
        self._owner: str | None = None
        self._backend_errors = backend_errors
        acquire_script = (
            self._acquire_fencing_script if self.fencing else self._acquire_script
        )
        self._acquire_func = self.client.register_script(acquire_script)
        self._release_func = self.client.register_script(self._release_script)
        self._renew_func = self.client.register_script(self._renew_script)

    @property
    def _key_name(self) -> str:
        if self.namespace is not None:
            return f"{self.namespace}_{self.lock_name}"
        return self.lock_name

    @property
    def _fencing_token_key(self) -> str:
        """Return a Cluster hash-tag-aligned counter key for fencing tokens."""
        key = self._key_name
        start = key.find("{")
        if start != -1:
            end = key.find("}", start + 1)
            if end > start + 1:
                return f"{key}:fencing_token"
        if "}" in key:
            raise ValueError(
                "Lock key cannot contain '}' outside a non-empty '{tag}' "
                "when fencing=True (incompatible with Redis Cluster hash tags)."
            )
        return f"{{{key}}}:fencing_token"

    def _expire_ms(self) -> int:
        expire = _validate_expire(self.expire)
        if expire is None:
            return -1
        return math.ceil(expire * 1000)

    def _acquire(self) -> bool:
        self._fencing_token = None
        owner = str(uuid.uuid4())
        expire_ms = self._expire_ms()
        if self.fencing:
            try:
                token = self._acquire_func(
                    keys=[self._key_name, self._fencing_token_key],
                    args=[owner, expire_ms],
                )
            except self._backend_errors as exc:
                raise LockBackendException(
                    "Backend error while acquiring lock."
                ) from exc
            if not token or int(token) <= 0:
                return False
            self._owner = owner
            self._fencing_token = int(token)
            return True

        try:
            acquired = self._acquire_func(
                keys=[self._key_name], args=[owner, expire_ms]
            )
        except self._backend_errors as exc:
            raise LockBackendException("Backend error while acquiring lock.") from exc
        if acquired != 1:
            return False
        self._owner = owner
        return True

    def _release(self) -> None:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")

        try:
            released = self._release_func(keys=[self._key_name], args=[self._owner])
        except self._backend_errors as exc:
            raise LockBackendException("Backend error while releasing lock.") from exc

        if released != 1:
            self._owner = None
            self._fencing_token = None
            raise LockNotOwnedException(
                "Lock could not be released because it was "
                "not acquired by this instance."
            )

        self._owner = None
        self._fencing_token = None

    def _renew(self) -> bool:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")

        expire_ms = self._expire_ms()
        try:
            renewed = self._renew_func(
                keys=[self._key_name], args=[self._owner, expire_ms]
            )
        except self._backend_errors as exc:
            raise LockBackendException("Backend error while renewing lock.") from exc
        return bool(renewed == 1)

    @property
    def _locked(self) -> bool:
        try:
            return self.client.get(self._key_name) is not None
        except self._backend_errors as exc:
            raise LockBackendException("Backend error while checking lock.") from exc


class RedisLock(_RedisProtocolLock):
    """Distributed lock backed by Redis."""

    def __init__(self, lock_name: str, **kwargs: Any) -> None:
        """Initialize a Redis-backed lock.

        Requires the `redis` extra (`pip install sherlock[redis]`).
        """
        try:
            import redis
        except ImportError as exc:
            raise ImportError("Please install `sherlock` with `redis` extras.") from exc

        super().__init__(lock_name, **kwargs)

        if self.client is None:
            self.client = redis.Redis(host="localhost", port=6379, db=0)

        self._register_scripts((redis.RedisError,))


class ValkeyLock(_RedisProtocolLock):
    """Distributed lock backed by Valkey (via `valkey`)."""

    def __init__(self, lock_name: str, **kwargs: Any) -> None:
        """Initialize a Valkey-backed lock.

        Requires the `valkey` extra (`pip install sherlock[valkey]`).
        """
        try:
            import valkey
        except ImportError as exc:
            raise ImportError(
                "Please install `sherlock` with `valkey` extras."
            ) from exc

        super().__init__(lock_name, **kwargs)

        if self.client is None:
            self.client = valkey.Valkey(host="localhost", port=6379, db=0)

        self._register_scripts((valkey.ValkeyError,))


class MCLock(BaseLock):
    """Distributed lock backed by Memcached (via `pylibmc`)."""

    def __init__(self, lock_name: str, **kwargs: Any) -> None:
        """Initialize a Memcached-backed lock.

        Requires the `memcached` extra (`pip install sherlock[memcached]`).
        """
        try:
            import pylibmc
        except ImportError as exc:
            raise ImportError(
                "Please install `sherlock` with `memcached` extras."
            ) from exc

        super().__init__(lock_name, **kwargs)

        if self.fencing:
            raise ValueError(
                "MCLock does not support fencing tokens because Memcached is "
                "an ephemeral LRU cache."
            )

        if self.client is None:
            self.client = pylibmc.Client(
                ["localhost"], binary=True, behaviors={"cas": True}
            )

        self._owner: str | None = None
        self._backend_errors: tuple[type[BaseException], ...] = (pylibmc.Error,)

    @property
    def _key_name(self) -> str:
        if self.namespace is not None:
            return f"{self.namespace}_{self.lock_name}"
        return self.lock_name

    def _expire_seconds(self) -> int | None:
        expire = _validate_expire(self.expire)
        return math.ceil(expire) if expire is not None else None

    def _acquire(self) -> bool:
        owner = str(uuid.uuid4())
        args: list[Any] = [self._key_name, owner]
        expire_seconds = self._expire_seconds()
        if expire_seconds is not None:
            args.append(expire_seconds)

        try:
            added = self.client.add(*args)
        except self._backend_errors as exc:
            raise LockBackendException("Backend error while acquiring lock.") from exc

        if added is True:
            self._owner = owner
            return True
        return False

    def _release(self) -> None:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")

        try:
            resp = self.client.get(self._key_name)
        except self._backend_errors as exc:
            raise LockBackendException("Backend error while releasing lock.") from exc

        if resp is not None:
            if resp == self._owner:
                try:
                    deleted = self.client.delete(self._key_name)
                except self._backend_errors as exc:
                    raise LockBackendException(
                        "Backend error while releasing lock."
                    ) from exc
                self._owner = None
                if not deleted:
                    raise LockNotOwnedException(
                        "Lock could not be released as it no longer exists."
                    )
            else:
                self._owner = None
                raise LockNotOwnedException(
                    "Lock could not be released because it "
                    "was not acquired by this instance."
                )
        else:
            self._owner = None
            raise LockNotOwnedException(
                "Lock could not be released as it has not been acquired."
            )

    def _cas_enabled(self) -> bool:
        behaviors = getattr(self.client, "behaviors", None)
        return bool(isinstance(behaviors, dict) and behaviors.get("cas"))

    def _renew(self) -> bool:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")

        if self._cas_enabled():
            try:
                resp, cas = self.client.gets(self._key_name)
            except self._backend_errors as exc:
                raise LockBackendException(
                    "Backend error while renewing lock."
                ) from exc

            if resp is not None and cas is not None and resp == self._owner:
                expire_seconds = self._expire_seconds()
                expire = expire_seconds if expire_seconds is not None else 0
                try:
                    return bool(
                        self.client.cas(self._key_name, self._owner, cas, time=expire)
                    )
                except self._backend_errors as exc:
                    raise LockBackendException(
                        "Backend error while renewing lock."
                    ) from exc
            return False

        try:
            resp = self.client.get(self._key_name)
        except self._backend_errors as exc:
            raise LockBackendException("Backend error while renewing lock.") from exc

        if resp is not None and resp == self._owner:
            args: list[Any] = [self._key_name, self._owner]
            expire_seconds = self._expire_seconds()
            if expire_seconds is not None:
                args.append(expire_seconds)
            try:
                self.client.set(*args)
            except self._backend_errors as exc:
                raise LockBackendException(
                    "Backend error while renewing lock."
                ) from exc
            return True
        return False

    @property
    def _locked(self) -> bool:
        try:
            return self.client.get(self._key_name) is not None
        except self._backend_errors as exc:
            raise LockBackendException("Backend error while checking lock.") from exc


class KubernetesLock(BaseLock):
    """Distributed lock backed by Kubernetes `coordination.k8s.io/v1` Leases."""

    def __init__(
        self,
        lock_name: str,
        k8s_namespace: str,
        **kwargs: Any,
    ) -> None:
        """Initialize a Kubernetes Lease-backed lock.

        Requires the `kubernetes` extra (`pip install sherlock[kubernetes]`).

        Args:
            lock_name: RFC 1123 DNS label identifying the lock.
            k8s_namespace: Kubernetes namespace in which the Lease is stored.
            **kwargs: Optional overrides for `namespace`, `expire`, `timeout`,
                `retry_interval`, and `client`.

        Raises:
            ValueError: If `lock_name`, `k8s_namespace`, or `namespace` does
                not conform to RFC 1123 DNS label rules.
        """
        try:
            globals()["kubernetes"] = importlib.import_module("kubernetes")
        except ImportError as exc:
            raise ImportError(
                "Please install `sherlock` with `kubernetes` extras."
            ) from exc

        super().__init__(lock_name, **kwargs)

        self.k8s_namespace = k8s_namespace

        err_msg = (
            "{} must conform to RFC1123's definition of a DNS label for KubernetesLock"
        )
        for attr in ("lock_name", "k8s_namespace", "namespace"):
            value = getattr(self, attr)
            if value is not None and _RFC_1123_DNS_LABEL.match(value) is None:
                raise ValueError(err_msg.format(attr))

        if self.client is None:
            kubernetes.config.load_config()
            self.client = kubernetes.client.CoordinationV1Api()

        backend_errors: list[type[BaseException]] = [
            kubernetes.client.exceptions.OpenApiException,
            OSError,
        ]
        try:
            urllib3_exceptions = importlib.import_module("urllib3.exceptions")
        except ImportError:
            pass
        else:
            backend_errors.append(urllib3_exceptions.HTTPError)
        self._backend_errors: tuple[type[BaseException], ...] = tuple(backend_errors)
        self._owner: str | None = None

    @staticmethod
    def _is_conflict(exc: kubernetes.client.exceptions.ApiException) -> bool:
        return exc.status == 409 or exc.reason == "Conflict"

    @staticmethod
    def _is_not_found(exc: kubernetes.client.exceptions.ApiException) -> bool:
        return exc.status == 404 or exc.reason == "Not Found"

    @property
    def _key_name(self) -> str:
        if self.namespace is not None:
            return f"{self.namespace}-{self.lock_name}"
        return self.lock_name

    @property
    def _lease_duration_seconds(self) -> int | None:
        expire = _validate_expire(self.expire)
        return math.ceil(expire) if expire is not None else None

    def _expiry_time(self, lease: kubernetes.client.V1Lease) -> datetime.datetime:
        expiry_time = datetime.datetime.min.replace(tzinfo=datetime.UTC)
        spec = lease.spec
        if spec is None:
            return expiry_time
        if spec.renew_time is not None and spec.lease_duration_seconds is not None:
            expiry_time = spec.renew_time + datetime.timedelta(
                seconds=spec.lease_duration_seconds
            )
        elif spec.lease_duration_seconds is None:
            expiry_time = datetime.datetime.max.replace(tzinfo=datetime.UTC)
        return expiry_time.astimezone(tz=datetime.UTC)

    def _has_expired(
        self, lease: kubernetes.client.V1Lease, now: datetime.datetime
    ) -> bool:
        return now > self._expiry_time(lease)

    @staticmethod
    def _extract_fencing_token(lease: kubernetes.client.V1Lease) -> int | None:
        """Extract a numeric fencing token from Lease `metadata.resource_version`."""
        metadata = getattr(lease, "metadata", None)
        resource_version = getattr(metadata, "resource_version", None)
        if (
            isinstance(resource_version, str)
            and resource_version.isascii()
            and resource_version.isdigit()
        ):
            return int(resource_version)
        if isinstance(resource_version, int) and not isinstance(resource_version, bool):
            return resource_version
        return None

    def _create_lease(self, owner: str) -> kubernetes.client.V1Lease | None:
        now = self._now()
        try:
            lease: kubernetes.client.V1Lease = self.client.create_namespaced_lease(
                namespace=self.k8s_namespace,
                body=kubernetes.client.V1Lease(
                    metadata=kubernetes.client.V1ObjectMeta(
                        name=self._key_name,
                    ),
                    spec=kubernetes.client.V1LeaseSpec(
                        holder_identity=owner,
                        acquire_time=now,
                        renew_time=now,
                        lease_duration_seconds=self._lease_duration_seconds,
                        lease_transitions=0,
                    ),
                ),
            )
            return lease
        except kubernetes.client.exceptions.ApiException as exc:
            if self._is_conflict(exc):
                return None
            raise LockBackendException("Failed to create Lock.") from exc
        except self._backend_errors as exc:
            raise LockBackendException("Failed to create Lock.") from exc

    def _get_lease(self) -> kubernetes.client.V1Lease | None:
        try:
            lease: kubernetes.client.V1Lease = self.client.read_namespaced_lease(
                name=self._key_name,
                namespace=self.k8s_namespace,
            )
            return lease
        except kubernetes.client.exceptions.ApiException as exc:
            if self._is_not_found(exc):
                return None
            raise LockBackendException("Failed to read Lock.") from exc
        except self._backend_errors as exc:
            raise LockBackendException("Failed to read Lock.") from exc

    def _replace_lease(
        self, lease: kubernetes.client.V1Lease
    ) -> kubernetes.client.V1Lease | None:
        try:
            replaced: kubernetes.client.V1Lease = self.client.replace_namespaced_lease(
                name=self._key_name,
                namespace=self.k8s_namespace,
                body=lease,
            )
            return replaced
        except kubernetes.client.exceptions.ApiException as exc:
            if self._is_conflict(exc):
                return None
            raise LockBackendException("Failed to update Lock.") from exc
        except self._backend_errors as exc:
            raise LockBackendException("Failed to update Lock.") from exc

    def _delete_lease(self, lease: kubernetes.client.V1Lease) -> None:
        resource_version = (
            lease.metadata.resource_version if lease.metadata is not None else None
        )
        try:
            self.client.delete_namespaced_lease(
                name=self._key_name,
                namespace=self.k8s_namespace,
                body=kubernetes.client.V1DeleteOptions(
                    preconditions=kubernetes.client.V1Preconditions(
                        resource_version=resource_version
                    )
                ),
            )
        except kubernetes.client.exceptions.ApiException as exc:
            if self._is_not_found(exc):
                raise LockNotOwnedException(
                    "Lock could not be released as it no longer exists."
                ) from exc
            if self._is_conflict(exc):
                raise LockNotOwnedException(
                    "Lock could not be released because it was "
                    "not acquired by this instance."
                ) from exc
            raise LockBackendException("Failed to release Lock.") from exc
        except self._backend_errors as exc:
            raise LockBackendException("Failed to release Lock.") from exc

    def _now(self) -> datetime.datetime:
        return datetime.datetime.now(tz=datetime.UTC)

    def _acquire(self) -> bool:
        self._fencing_token = None
        owner = str(uuid.uuid4())

        # `.metadata.resource_version` guards against concurrent lease updates.
        lease = self._get_lease()
        if lease is None:
            created = self._create_lease(owner)
            if created is not None:
                self._owner = owner
                self._fencing_token = (
                    self._extract_fencing_token(created) if self.fencing else None
                )
                return True
            return False

        now = self._now()
        spec = lease.spec
        if spec is None:
            spec = kubernetes.client.V1LeaseSpec()
            lease.spec = spec

        has_expired = self._has_expired(lease, now)
        if owner != spec.holder_identity:
            if not has_expired:
                return False

            spec.holder_identity = owner
            spec.acquire_time = now
            spec.renew_time = now
            spec.lease_duration_seconds = self._lease_duration_seconds
            spec.lease_transitions = (spec.lease_transitions or 0) + 1
        else:
            return False

        replaced = self._replace_lease(lease)
        if replaced is None:
            return False
        self._owner = owner
        self._fencing_token = (
            self._extract_fencing_token(replaced) if self.fencing else None
        )
        return True

    def _release(self) -> None:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")

        lease = self._get_lease()
        if lease is None:
            self._owner = None
            self._fencing_token = None
            raise LockNotOwnedException(
                "Lock could not be released as it no longer exists."
            )
        if lease.spec is None or self._owner != lease.spec.holder_identity:
            self._owner = None
            self._fencing_token = None
            raise LockNotOwnedException(
                "Lock could not be released because it was "
                "not acquired by this instance."
            )

        expired = self._has_expired(lease, self._now())
        try:
            self._delete_lease(lease)
        except LockNotOwnedException:
            self._owner = None
            self._fencing_token = None
            raise
        self._owner = None
        self._fencing_token = None
        if expired:
            raise LockNotOwnedException("Lock could not be released as it has expired.")

    def _renew(self) -> bool:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")

        lease = self._get_lease()
        if (
            lease is not None
            and lease.spec is not None
            and self._owner == lease.spec.holder_identity
        ):
            now = self._now()
            if self._has_expired(lease, now):
                return False

            lease.spec.acquire_time = now
            lease.spec.renew_time = now
            lease.spec.lease_duration_seconds = self._lease_duration_seconds
            return self._replace_lease(lease) is not None

        return False

    @property
    def _locked(self) -> bool:
        lease = self._get_lease()
        if lease is None:
            return False
        return not self._has_expired(lease, self._now())


class FileLock(BaseLock):
    """Inter-process lock backed by the local filesystem (via `filelock`)."""

    def __init__(self, lock_name: str, **kwargs: Any) -> None:
        """Initialize a filesystem-backed lock.

        Requires the `filelock` extra (`pip install sherlock[filelock]`).
        """
        try:
            globals()["filelock"] = importlib.import_module("filelock")
        except ImportError as exc:
            raise ImportError(
                "Please install `sherlock` with `filelock` extras."
            ) from exc

        super().__init__(lock_name, **kwargs)

        if self.client is None:
            self.client = pathlib.Path(tempfile.gettempdir()) / "sherlock"
        self.client.mkdir(parents=True, exist_ok=True)

        self._owner: str | None = None
        self._data_file: pathlib.Path = self.client / f"{self._key_name}.json"
        self._token_file: pathlib.Path = self.client / f"{self._key_name}.token"
        self._lock_file: filelock.FileLock = filelock.FileLock(
            self.client / f"{self._key_name}.lock"
        )

    @property
    def _key_name(self) -> str:
        if self.namespace is not None:
            return f"{self.namespace}_{self.lock_name}"
        return self.lock_name

    def _now(self) -> datetime.datetime:
        return datetime.datetime.now(tz=datetime.UTC)

    def _expiry_time(self) -> str:
        expire = _validate_expire(self.expire)
        if expire is not None:
            expiry_time = self._now() + datetime.timedelta(seconds=expire)
        else:
            expiry_time = datetime.datetime.max.replace(tzinfo=datetime.UTC)
        return expiry_time.isoformat()

    def _has_expired(self, data: dict[str, Any], now: datetime.datetime) -> bool:
        expiry_time = datetime.datetime.fromisoformat(data["expiry_time"])
        if expiry_time.tzinfo is None:
            expiry_time = expiry_time.replace(tzinfo=datetime.UTC)
        else:
            expiry_time = expiry_time.astimezone(tz=datetime.UTC)
        return now > expiry_time

    def _write_text_atomic(self, target: pathlib.Path, payload: str) -> None:
        """Atomically write UTF-8 text via a sibling temp file and os.replace."""
        tmp_path: pathlib.Path | None = None
        try:
            while True:
                candidate = target.parent / f".sherlock.{secrets.token_hex(8)}.tmp"
                try:
                    fd = os.open(
                        candidate,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o666,
                    )
                except FileExistsError:
                    continue
                tmp_path = candidate
                break

            try:
                tmp = os.fdopen(fd, "w", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise

            with tmp:
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, target)
        except BaseException:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise

    def _write_data(self, data: dict[str, Any]) -> None:
        """Atomically write lock metadata via a sibling temp file and os.replace."""
        self._write_text_atomic(self._data_file, json.dumps(data))

    def _next_fencing_token(self) -> int:
        """Increment and persist the monotonic local fencing token."""
        current = 0
        if self._token_file.exists():
            raw = self._token_file.read_text(encoding="utf-8").strip()
            if not raw:
                raise ValueError("Fencing token file is empty.")
            current = int(raw)
            if current < 0:
                raise ValueError("Fencing token file contains a negative value.")
        next_token = current + 1
        self._write_text_atomic(self._token_file, str(next_token))
        return next_token

    def _acquire(self) -> bool:
        self._fencing_token = None
        owner = str(uuid.uuid4())

        try:
            with self._lock_file:
                if self._data_file.exists():
                    data = json.loads(self._data_file.read_text())

                    now = self._now()
                    if owner != data["owner"]:
                        if not self._has_expired(data, now):
                            return False
                        data = {"owner": owner, "expiry_time": self._expiry_time()}
                    else:
                        return False
                else:
                    data = {"owner": owner, "expiry_time": self._expiry_time()}

                token = self._next_fencing_token() if self.fencing else None
                self._write_data(data)
                self._owner = owner
                self._fencing_token = token
                return True
        except (OSError, filelock.Timeout, json.JSONDecodeError, ValueError) as exc:
            raise LockBackendException("Backend error while acquiring lock.") from exc

    def _release(self) -> None:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")

        try:
            with self._lock_file:
                if not self._data_file.exists():
                    self._owner = None
                    self._fencing_token = None
                    raise LockNotOwnedException(
                        "Lock could not be released as it no longer exists."
                    )
                data = json.loads(self._data_file.read_text())
                if self._owner != data["owner"]:
                    self._owner = None
                    self._fencing_token = None
                    raise LockNotOwnedException(
                        "Lock could not be released because it was "
                        "not acquired by this instance."
                    )
                expired = self._has_expired(data, self._now())
                self._data_file.unlink()
        except (OSError, filelock.Timeout, json.JSONDecodeError) as exc:
            raise LockBackendException("Backend error while releasing lock.") from exc
        self._owner = None
        self._fencing_token = None
        if expired:
            raise LockNotOwnedException("Lock could not be released as it has expired.")

    def _renew(self) -> bool:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")

        try:
            with self._lock_file:
                if self._data_file.exists():
                    data = json.loads(self._data_file.read_text())
                    now = self._now()
                    if self._owner == data["owner"]:
                        if self._has_expired(data, now):
                            return False
                        data["expiry_time"] = self._expiry_time()
                        self._write_data(data)
                        return True
        except (OSError, filelock.Timeout, json.JSONDecodeError) as exc:
            raise LockBackendException("Backend error while renewing lock.") from exc
        return False

    @property
    def _locked(self) -> bool:
        try:
            with self._lock_file:
                if not self._data_file.exists():
                    return False
                data = json.loads(self._data_file.read_text())
        except (OSError, filelock.Timeout, json.JSONDecodeError) as exc:
            raise LockBackendException("Backend error while checking lock.") from exc

        return not self._has_expired(data, self._now())
