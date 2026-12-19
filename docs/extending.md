# Extending Sherlock

You can add support for any custom datastore by subclassing `sherlock.BaseLock` and registering it with `sherlock.backends.register()`.

## Implementing a Custom Backend

Implement four methods on your `BaseLock` subclass:

- `_acquire(self) -> bool` — Non-blocking attempt to acquire the lock. Wrap backend/transport failures in `LockBackendException`.
- `_release(self) -> None` — Release the lock if held by this instance (otherwise raise `LockNotOwnedException`, or `LockBackendException` on backend/transport failures).
- `_renew(self) -> bool` — Extend the lock's expiration if still held by this instance (raise `LockNotOwnedException` if not currently owned, or `LockBackendException` on backend/transport failures).
- `_locked` (property returning `bool`) — Return whether the lock is currently held (raise `LockBackendException` on backend/transport failures).

If your backend supports monotonic fencing tokens, inspect `self.fencing` (`bool`, default `False`), set `self._fencing_token` to the new integer token on acquisition when `self.fencing` is `True`, and reset it to `None` whenever ownership is cleared in `_release()`. If your backend cannot support fencing tokens, raise `ValueError` in `__init__` when `self.fencing` is `True`.

`BaseLock` automatically provides blocking retries with `timeout`/`retry_interval`, `acquire()`, `release()`, `renew()`, `locked()`, and `with` context manager support.

```python
import uuid
from typing import Any

import sherlock
from sherlock import BaseLock, LockNotOwnedException


class InMemoryStore:
    def __init__(self) -> None:
        self._locks: dict[str, str] = {}

    def set_if_absent(self, key: str, owner: str) -> bool:
        if key in self._locks:
            return False
        self._locks[key] = owner
        return True

    def get(self, key: str) -> str | None:
        return self._locks.get(key)

    def delete(self, key: str) -> None:
        self._locks.pop(key, None)


class InMemoryLock(BaseLock):
    def __init__(self, lock_name: str, **kwargs: Any) -> None:
        super().__init__(lock_name, **kwargs)
        if self.client is None:
            self.client = InMemoryStore()
        self._owner: str | None = None

    @property
    def _key_name(self) -> str:
        if self.namespace is not None:
            return f"{self.namespace}_{self.lock_name}"
        return self.lock_name

    def _acquire(self) -> bool:
        owner = str(uuid.uuid4())
        if self.client.set_if_absent(self._key_name, owner):
            self._owner = owner
            return True
        return False

    def _release(self) -> None:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")
        if self.client.get(self._key_name) != self._owner:
            self._owner = None
            raise LockNotOwnedException("Lock was not acquired by this instance.")
        self.client.delete(self._key_name)
        self._owner = None

    def _renew(self) -> bool:
        if self._owner is None:
            raise LockNotOwnedException("Lock was not set by this process.")
        return self.client.get(self._key_name) == self._owner

    @property
    def _locked(self) -> bool:
        return self.client.get(self._key_name) is not None
```

## Registering with `sherlock.backends`

Register your backend so it works with `sherlock.configure()` and the generic `sherlock.Lock` proxy:

```python
sherlock.backends.register(
    name="MEMORY",
    lock_class=InMemoryLock,
    library="in_memory",
    client_class=InMemoryStore,
)

sherlock.configure(backend=sherlock.backends.MEMORY)

with sherlock.Lock("my_lock") as lock:
    assert lock.locked()
```
