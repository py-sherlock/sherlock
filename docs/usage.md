# Usage & Configuration

## Global Configuration

Use `sherlock.configure()` to set global defaults shared by all lock instances:

```python
import redis
import sherlock

sherlock.configure(
    backend=sherlock.backends.REDIS,
    client=redis.Redis(host="127.0.0.1", port=6379, db=0),
    namespace="my_app",
    expire=60,
    timeout=10,
    retry_interval=0.1,
)
```

If you pass `client=` without `backend=`, Sherlock automatically infers the backend from the client's type:

```python
import redis
import sherlock

sherlock.configure(client=redis.Redis(host="redis.internal", port=6379))
```

### Configuration Options

| Option | Default | Per-lock override | Description |
| :--- | :--- | :--- | :--- |
| `backend` | `None` | No (use backend-specific class) | Global backend used by `sherlock.Lock`. |
| `client` | `None` | Yes (on backend-specific locks) | Global client instance used by `sherlock.Lock`. |
| `namespace` | `None` | Yes | Prefix/namespace to isolate lock keys in a shared store. |
| `expire` | `60` | Yes | Lock TTL in seconds, or `None` for locks that never expire. |
| `timeout` | `10` | Yes | Seconds to keep retrying when `acquire(blocking=True)` is called. |
| `retry_interval` | `0.1` | Yes | Sleep interval in seconds between retry attempts. |

## Context Manager Usage

Using `with` is the recommended way to acquire and release locks so they are always released on exit:

```python
from sherlock import Lock

with Lock("critical_section") as lock:
    # Exclusive access here
    pass
```

## Blocking vs. Non-blocking Acquisition

```python
from sherlock import Lock, LockTimeoutException

lock1 = Lock("job_lock", timeout=2, retry_interval=0.1)
lock2 = Lock("job_lock", timeout=2, retry_interval=0.1)

assert lock1.acquire() is True

# Non-blocking: returns False immediately if already held
assert lock2.acquire(blocking=False) is False

# Blocking: retries until timeout elapses, then raises LockTimeoutException
try:
    lock2.acquire(blocking=True)
except LockTimeoutException:
    print("Could not acquire lock in time")

lock1.release()
```

## Renewing Locks

Long-running jobs can extend a lock's TTL before it expires by calling `renew()`. It returns `True` if the lock is still owned by this instance and was extended, or `False` if it has already expired or been acquired by another owner (see [Guarantees & API Contract](guarantees.md) for handling confirmed loss vs. indeterminate network errors):

```python
with Lock("long_job", expire=30) as lock:
    do_part_one()
    if not lock.renew():
        raise RuntimeError("Lost lock before finishing!")
    do_part_two()
```

## Fencing Tokens

Fencing tokens are **opt-in** (`fencing=True` per lock, or globally via `sherlock.configure(fencing=True)`). When enabled on backends that support monotonic counters (`RedisLock`, `ValkeyLock`, `KubernetesLock`, and `FileLock`), `lock.fencing_token` exposes an `int` after a successful `acquire()`. Pass this token to downstream datastores so they can atomically reject writes from stale lock holders (see [Guarantees & API Contract](guarantees.md#4-stale-writer-vs-durable-state-why-fencing-matters) for failover, ACL, and retention details; `MCLock` raises `ValueError` if `fencing=True`):

```python
with Lock("account_42", expire=30, fencing=True) as lock:
    token = lock.fencing_token
    save_if_newer(account_id=42, token=token, payload=data)
```

## Mixing Multiple Backends

Global configuration does not restrict you to a single backend. You can instantiate backend-specific locks directly alongside `sherlock.Lock`:

```python
import pylibmc
import redis
from sherlock import FileLock, MCLock, RedisLock

redis_lock = RedisLock("orders", client=redis.Redis(host="localhost", port=6379))
mc_lock = MCLock("cache_warmup", client=pylibmc.Client(["localhost:11211"], binary=True))
local_lock = FileLock("local_worker")
```
