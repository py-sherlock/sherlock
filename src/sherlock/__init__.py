"""Distributed inter-process locks with a choice of backend."""

from __future__ import annotations

import pathlib
import tempfile
from importlib.metadata import PackageNotFoundError, version
from typing import Any, ClassVar, NotRequired, TypedDict

from . import lock
from .lock import (
    BaseLock,
    FileLock,
    KubernetesLock,
    Lock,
    LockBackendException,
    LockException,
    LockNotOwnedException,
    LockTimeoutException,
    MCLock,
    RedisLock,
    ValkeyLock,
    _validate_expire,
)

try:
    __version__ = version("sherlock")
except PackageNotFoundError:  # pragma: no cover
    __version__ = "0.0.0"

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
    "__version__",
    "backends",
    "configure",
]


class BackendSpec(TypedDict):
    """Specification dictionary describing a registered lock backend."""

    name: str
    library: str
    client_class: type[Any]
    valid_client_classes: NotRequired[tuple[type[Any], ...]]
    lock_class: str | type[BaseLock]
    default_args: tuple[Any, ...]
    default_kwargs: dict[str, Any]


def _discover_builtin_backends() -> list[BackendSpec]:
    discovered: list[BackendSpec] = []

    try:
        import redis

        discovered.append(
            {
                "name": "REDIS",
                "library": "redis",
                "client_class": redis.Redis,
                "lock_class": "RedisLock",
                "default_args": (),
                "default_kwargs": {},
            }
        )
    except ImportError:
        pass

    try:
        import valkey

        discovered.append(
            {
                "name": "VALKEY",
                "library": "valkey",
                "client_class": valkey.Valkey,
                "lock_class": "ValkeyLock",
                "default_args": (),
                "default_kwargs": {},
            }
        )
    except ImportError:
        pass

    try:
        import pylibmc

        discovered.append(
            {
                "name": "MEMCACHED",
                "library": "pylibmc",
                "client_class": pylibmc.Client,
                "lock_class": "MCLock",
                "default_args": (["localhost"],),
                "default_kwargs": {"binary": True, "behaviors": {"cas": True}},
            }
        )
    except ImportError:
        pass

    try:
        import kubernetes.client

        discovered.append(
            {
                "name": "KUBERNETES",
                "library": "kubernetes",
                "client_class": kubernetes.client.CoordinationV1Api,
                "lock_class": "KubernetesLock",
                "default_args": (),
                "default_kwargs": {},
            }
        )
    except ImportError:
        pass

    discovered.append(
        {
            "name": "FILE",
            "library": "pathlib",
            "client_class": pathlib.Path,
            "lock_class": "FileLock",
            "default_args": (pathlib.Path(tempfile.gettempdir()) / "sherlock",),
            "default_kwargs": {},
        }
    )

    return discovered


class _Backends:
    """Registry of available lock backends."""

    REDIS: BackendSpec
    VALKEY: BackendSpec
    MEMCACHED: BackendSpec
    KUBERNETES: BackendSpec
    FILE: BackendSpec

    def __init__(self) -> None:
        self._builtin_names: set[str] = set()
        self._valid_backends: tuple[BackendSpec, ...] = ()
        self._reset()

    def _reset(self) -> None:
        # Remove any dynamically registered backends.
        for spec in self._valid_backends:
            if spec["name"] not in self._builtin_names and hasattr(self, spec["name"]):
                delattr(self, spec["name"])

        builtins = _discover_builtin_backends()
        self._builtin_names = {spec["name"] for spec in builtins}
        for spec in builtins:
            setattr(self, spec["name"], spec)
        self._valid_backends = tuple(builtins)

    def register(
        self,
        name: str,
        lock_class: type[BaseLock],
        library: str,
        client_class: type[Any],
        default_args: tuple[Any, ...] = (),
        default_kwargs: dict[str, Any] | None = None,
        valid_client_classes: tuple[type[Any], ...] | None = None,
    ) -> None:
        """Register a custom lock backend.

        Args:
            name: Attribute name for referencing this backend on `sherlock.backends`.
            lock_class: Subclass of `sherlock.BaseLock` implementing the lock.
            library: Name of the underlying client library.
            client_class: Callable client class used to construct default clients.
            default_args: Positional arguments passed to `client_class` by default.
            default_kwargs: Keyword arguments passed to `client_class` by default.
            valid_client_classes: Optional tuple of client classes accepted by
                `sherlock.configure(client=...)`. Defaults to `(client_class,)`.

        Raises:
            ValueError: If `lock_class` is not a subclass of `BaseLock`.
        """
        if not (isinstance(lock_class, type) and issubclass(lock_class, BaseLock)):
            raise ValueError(
                "lock_class parameter must be a sub-class of sherlock.lock.BaseLock"
            )

        spec: BackendSpec = {
            "name": name,
            "lock_class": lock_class,
            "library": library,
            "client_class": client_class,
            "default_args": default_args,
            "default_kwargs": {} if default_kwargs is None else dict(default_kwargs),
        }
        if valid_client_classes is not None:
            spec["valid_client_classes"] = valid_client_classes

        setattr(self, name, spec)
        self._valid_backends = (*self._valid_backends, spec)

    @property
    def valid_backends(self) -> tuple[BackendSpec, ...]:
        """Return a tuple of all registered backends."""
        return self._valid_backends


class _Configuration:
    _CONFIGURABLE_KEYS: ClassVar[frozenset[str]] = frozenset(
        {
            "backend",
            "client",
            "namespace",
            "expire",
            "timeout",
            "retry_interval",
            "fencing",
        }
    )

    def __init__(self) -> None:
        self._backend: BackendSpec | None = None
        self._client: Any = None
        self.namespace: str | None = None
        self._expire: float | None = 60
        self.timeout: float = 10
        self.retry_interval: float = 0.1
        self.fencing: bool = False

    def reset(self) -> None:
        """Reset all global configuration options to their defaults."""
        self._backend = None
        self._client = None
        self.namespace = None
        self._expire = 60
        self.timeout = 10
        self.retry_interval = 0.1
        self.fencing = False

    @property
    def expire(self) -> float | None:
        return self._expire

    @expire.setter
    def expire(self, val: float | None) -> None:
        self._expire = _validate_expire(val)

    @property
    def backend(self) -> BackendSpec | None:
        return self._backend

    @backend.setter
    def backend(self, val: BackendSpec) -> None:
        if val not in backends.valid_backends:
            backend_names = [
                f"sherlock.backends.{b['name']}" for b in backends.valid_backends
            ]
            if len(backend_names) > 1:
                formatted = f"{', '.join(backend_names[:-1])} and {backend_names[-1]}"
            else:
                formatted = backend_names[0] if backend_names else "(none)"
            raise ValueError(f"Invalid backend. Valid backends are: {formatted}.")

        if self._backend != val:
            self._client = None
        self._backend = val

    @property
    def client(self) -> Any:
        if self._client is not None:
            return self._client

        if self.backend is None:
            raise ValueError(
                "Cannot create a default client object when backend is not configured."
            )

        for backend in backends.valid_backends:
            if self.backend == backend:
                self.client = self.backend["client_class"](
                    *self.backend["default_args"], **self.backend["default_kwargs"]
                )
                break
        return self._client

    @client.setter
    def client(self, val: Any) -> None:
        if self.backend is not None:
            valid_classes: type[Any] | tuple[type[Any], ...] = self.backend.get(
                "valid_client_classes", self.backend["client_class"]
            )
            if isinstance(val, valid_classes):
                self._client = val
            else:
                raise ValueError(
                    f"Only a client of the {self.backend['library']} library can be "
                    f"used when using {self.backend['name']} as the backend store "
                    "option."
                )
        else:
            for backend in backends.valid_backends:
                valid_classes = backend.get(
                    "valid_client_classes", backend["client_class"]
                )
                if isinstance(val, valid_classes):
                    self.backend = backend
                    self._client = val
                    break
            if self._client is None:
                raise ValueError("The provided object is not a valid client object.")

    def update(self, **kwargs: Any) -> None:
        """Update global configuration options."""
        for key in kwargs:
            if key not in self._CONFIGURABLE_KEYS:
                raise AttributeError(
                    f"Invalid configuration. No such configuration as {key}."
                )

        # Apply `backend` before `client` so switching both together validates
        # the new client against the new backend, and roll back on any failure.
        ordered_keys = sorted(
            kwargs,
            key=lambda k: 0 if k == "backend" else (1 if k == "client" else 2),
        )
        previous = (
            self._backend,
            self._client,
            self.namespace,
            self._expire,
            self.timeout,
            self.retry_interval,
            self.fencing,
        )
        try:
            for key in ordered_keys:
                setattr(self, key, kwargs[key])
        except Exception:
            (
                self._backend,
                self._client,
                self.namespace,
                self._expire,
                self.timeout,
                self.retry_interval,
                self.fencing,
            ) = previous
            raise


def configure(**kwargs: Any) -> None:
    """Set global default configuration for Sherlock.

    Keyword Args:
        backend (BackendSpec): Global backend choice from `sherlock.backends`
            (used by `Lock`).
        client (Any): Global backend client instance (used by `Lock`). If
            `backend` is not set, Sherlock infers the backend from the client's
            type.
        namespace (str | None): Optional namespace prefix for lock keys.
        expire (float | None): Default lock expiration time in seconds, or
            `None` for no expiry.
        timeout (float): Default timeout in seconds when acquiring a blocking
            lock.
        retry_interval (float): Default sleep interval in seconds between
            acquire retries.
        fencing (bool): Whether to issue monotonic fencing tokens on lock
            acquisition (default `False`).

    Raises:
        AttributeError: If an unknown configuration key is provided.
        ValueError: If an invalid backend or client object is provided.
    """
    _configuration.update(**kwargs)


# Module-level singletons
backends = _Backends()
_configuration = _Configuration()

# Keep `lock` imported as an attribute for backwards compatibility (`sherlock.lock`)
__all_internal__ = (lock,)
