# Guarantees & API Contract

Before using any distributed lock, callers need clear answers to two questions:

1. **When may I start work?**
2. **What should I do if I am no longer sure I hold the lock?**

This page defines Sherlock's common API contract, documents the exact guarantees each backend and deployment topology can (and cannot) provide, and walks through concrete failure scenarios backed by tests.

---

## Quick Answers

### When may I start work?

Start protected work **only** after `lock.acquire()` returns `True` (or after entering a `with lock:` block).

- Never start work after `acquire(blocking=False)` returns `False`, after `acquire(blocking=True)` raises `LockTimeoutException`, or after any backend/transport error.
- `lock.locked()` checks whether *some* owner currently holds the lock — not whether *this instance* holds it — and is always a point-in-time read subject to races. Do not use `locked()` as a precondition for starting work.

### What should I do if I am no longer sure I hold the lock?

**Stop relying on the lock immediately.** Treat both a confirmed loss of ownership (`renew()` returning `False`) and an indeterminate backend error (network timeout, dropped connection, or API error during `acquire()` or `renew()`) as loss of mutual exclusion:

- **Stop** starting new protected steps and abort in-progress work if possible.
- **Confirmed loss (`renew() -> False`):** Another caller may already hold the lock. Do not assume `release()` is needed; simply abandon work and, if appropriate, re-acquire from scratch before retrying.
- **Indeterminate outcome (timeout / transport error):** The backend *may* have applied your `acquire()` or `renew()` before the response was lost.
  - Do **not** assume the lock is free.
  - Do **not** blindly retry with the same instance as if nothing happened.
  - Let the lease expire (or, for `acquire()`, only retry after verifying/waiting out the lease or ensuring your downstream operations are idempotent).

---

## Explicit API Contract

Sherlock's common API (`BaseLock` and all built-in backends) distinguishes between **confirmed outcomes**, **programming errors**, and **indeterminate backend failures**.

| Operation | Result | Meaning | Required Caller Action |
| :--- | :--- | :--- | :--- |
| `acquire(blocking=False)` | Returns `True` | **Confirmed acquisition.** This instance holds the lock with a fresh owner ID and lease (`expire`). | Safe to start work. |
| `acquire(blocking=False)` | Returns `False` | **Confirmed contention.** Another owner held the lock when checked; this instance did not acquire it. | Do not start work; skip or retry later. |
| `acquire(blocking=True)` | Returns `True` | **Confirmed acquisition** within `timeout`. | Safe to start work. |
| `acquire(blocking=True)` | Raises `LockTimeoutException` | **Local wait timeout.** `self.timeout` elapsed without a confirmed acquisition. | Do not start work; backoff or fail the job. |
| `acquire(...)` | Raises backend / transport exception *(e.g. `RedisError`, `ValkeyError`, `pylibmc.Error`, `LockException` wrapping `ApiException`, `OSError`)* | **Indeterminate outcome.** The request may have timed out *after* the backend already created or updated the lock. | Do not start work. Ownership is uncertain; allow `expire` to elapse or rely on idempotent downstream work before retrying. |
| `renew()` | Returns `True` | **Confirmed renewal.** This instance still owned the lock and its expiry was extended. | Safe to continue work. |
| `renew()` | Returns `False` | **Confirmed loss of ownership.** The lock expired, was deleted, or was acquired by a successor. | **Stop work immediately.** Do not rely on the lock. |
| `renew()` | Raises `LockException` (`"Lock was not set by this process."`) | **Programming error.** Called before `acquire()` succeeded or after `release()`. | Fix caller lifecycle. |
| `renew()` | Raises backend / transport exception | **Indeterminate outcome.** Renewal may or may not have been applied by the backend. | **Stop relying on the lock.** Assume ownership may expire; abort or guard downstream writes. |
| `release()` | Returns `None` | **Released (or already absent on Kubernetes / FileLock).** `self._owner` is cleared. | Lock is no longer held by this instance. |
| `release()` | Raises `LockException` | **Not held by this instance** (never acquired, already released, or expired/replaced on Redis, Valkey, or Memcached), or backend delete failed on Kubernetes. | Log/investigate if unexpected; do not assume the lock was still yours before `release()`. |
| `release()` | Raises backend / transport exception | **Indeterminate outcome.** The backend may or may not have removed the lock. | Allow `expire` to clear the lock automatically (ensure `expire` is not `None`). |

!!! note "Distinguishing indeterminate timeouts"
    In `v0.5.0`, backend client exceptions (`redis.RedisError`, `valkey.ValkeyError`, `pylibmc.Error`, `OSError`, etc.) propagate directly, while unexpected Kubernetes API errors are wrapped in `LockException` with `__cause__` set to the underlying `ApiException`. Always distinguish `acquire(blocking=False) -> False` / `LockTimeoutException` (confirmed non-acquisition) from transport/API exceptions (indeterminate outcome).

---

## Backend Guarantees Comparison

No distributed lock is stronger than the datastore and topology backing it. Topology assumptions are listed directly in each row below.

| Backend & Deployment Topology | Exclusive Acquisition & Failover | Owner-Only Renew & Release | Crash Recovery, Clock & Renewal | Fencing Tokens |
| :--- | :--- | :--- | :--- | :--- |
| **`RedisLock`** — Single authoritative primary (with persistence) | Exclusive while the single primary stays up and retains state. **No** protection across uncoordinated restarts if persistence (`AOF`/`RDB`) loses recent writes. | **Atomic** on the server via Lua scripts (`GET == owner` before `DEL`, `EXPIRE`, or `PERSIST`). A stale holder cannot renew or release a successor's lock. | **Server-side TTL** (`EXPIRE`), governed by the **Redis server clock**. Renewal is **caller-driven** (`lock.renew()`). `expire=None` disables automatic crash recovery (manual cleanup required). | **None** in `v0.5.0`. |
| **`RedisLock`** — Async replication / Sentinel / Cluster failover | **Not guaranteed across failover.** Because Redis replication is asynchronous, a newly promoted primary may lack a recently acquired lock key, allowing two callers to acquire the same lock simultaneously. | **Atomic** against whichever primary serves the Lua script, but cannot reconcile split-brain holders created across failover. | **Server-side TTL** on the active primary; **caller-driven** renewal. | **None** in `v0.5.0`. |
| **`ValkeyLock`** — Single authoritative primary (with persistence) | Same as single-primary `RedisLock`: exclusive on the single primary; state loss on crash without durable persistence breaks exclusivity. | **Atomic** on the server via Lua scripts (`GET == owner` before `DEL`, `EXPIRE`, or `PERSIST`). | **Server-side TTL**, governed by the **Valkey server clock**; **caller-driven** renewal (`expire=None` requires manual cleanup). | **None** in `v0.5.0`. |
| **`ValkeyLock`** — Async replication / Cluster failover | **Not guaranteed across failover** (asynchronous replication can lose a lock write during primary promotion). | **Atomic** per primary; does not resolve split-brain across failover. | **Server-side TTL**; **caller-driven** renewal. | **None** in `v0.5.0`. |
| **`KubernetesLock`** — Kubernetes API + etcd Raft quorum | **Survives control-plane leader failover** and single-node failures while etcd maintains Raft quorum. Uses `create_namespaced_lease` (`Conflict`) and `replace_namespaced_lease` optimistic concurrency (`resource_version`). | **Atomic** via Kubernetes `metadata.resource_version` preconditions on both `replace` (renew) and `delete` (release). A stale holder cannot overwrite or delete a successor's lease. | **Lease expiry** (`renew_time + lease_duration_seconds`), evaluated by the **acquiring/checking caller's UTC wall clock** (requires NTP-synchronized clocks across nodes). Renewal is **caller-driven**. `expire=None` disables expiry (manual cleanup required). | **None** in `v0.5.0`. |
| **`MCLock`** — Memcached (single node / ephemeral LRU cache) | **Best-effort only.** Uses atomic `add`, but Memcached is an **ephemeral in-memory LRU cache**: keys can be evicted under memory pressure or lost on restart, breaking mutual exclusion. Use only for duplicate-work suppression, never for durable state protection. | **Not atomic.** `_release()` performs `get()` then `delete()`, and `_renew()` performs `get()` then `set()`. A process pause between `get()` and the write spanning expiry + takeover can disturb a successor's lock. | **Server-side TTL** (governed by the **Memcached server clock**), plus unpredictable **LRU eviction**. Renewal is **caller-driven**. | **None** in `v0.5.0`. |
| **`FileLock`** — Local filesystem (single host) | Exclusive across processes on a **single host** using OS advisory file locks (`filelock`) guarding a `.json` metadata file. **Not** safe across hosts unless the shared filesystem provides strict advisory lock semantics (most network filesystems such as NFS do not). | **Atomic on the host:** existence checks, owner verification, unlink, and expiry updates all run while holding the underlying `.lock` OS mutex. | **Timestamp expiry** stored in `<key>.json`, evaluated by the **host's UTC wall clock**. Renewal is **caller-driven**. `expire=None` disables expiry (manual cleanup required). | **None** in `v0.5.0`. |

!!! tip "Choosing a backend"
    - **Suppressing duplicate work (best-effort efficiency):** Any backend fits — `RedisLock`, `ValkeyLock`, `FileLock`, or `MCLock`.
    - **Higher availability across control-plane failovers:** Prefer `KubernetesLock` (Raft-backed etcd quorum, with NTP-synced worker clocks).
    - **Protecting durable state against stale writers:** Because Sherlock `v0.5.0` does not provide fencing tokens, pair Sherlock with **idempotent writes** or **optimistic concurrency / compare-and-swap (CAS)** on the protected resource itself.

---

## Documented Failure Scenarios

### 1. Paused Holder Beyond Lease Expiry (Stale-Holder Protection)

**Scenario:**

1. Worker A acquires `"job-lock"` with `expire=1`.
2. Worker A is paused (GC pause, CPU starvation, network stall) for longer than 1 second.
3. The lease expires; Worker B acquires `"job-lock"`.
4. Worker A resumes and attempts to `renew()` or `release()` the lock.

**Expected Sherlock behavior:**

- `lock_a.renew()` returns **`False`** (confirmed loss of ownership). Worker A must stop work.
- `lock_a.release()` **does not remove Worker B's lock**:
  - On `RedisLock` and `ValkeyLock`, the atomic Lua script sees a mismatched owner and raises `LockException`.
  - On `KubernetesLock` and `FileLock`, the owner check sees Worker B's identity and leaves Worker B's lease/file intact.
  - On `MCLock`, if `get()` sees Worker B's owner ID, `release()` raises `LockException` (note: as documented above, `MCLock`'s check-then-delete is not atomic if Worker A pauses *between* `get()` and `delete()`).
- Worker B's lock remains active (`lock_b.locked() is True` and `lock_b.renew() is True`).

**Test coverage:** Verified in `test_stale_holder_cannot_renew_or_release_successor_lock` in `tests/test_lock.py` (`FileLock`) and `tests/integration/test_lock.py` (`RedisLock`, `ValkeyLock`, `MCLock`, `KubernetesLock`).

---

### 2. Holder Crash Without Release (Crash Recovery)

**Scenario:**

1. Worker A acquires `"job-lock"` with `expire=30` and crashes (`SIGKILL`, OOM, power loss) before calling `release()`.
2. No background heartbeat exists because renewal is **caller-driven**.
3. Once `expire` elapses according to the governing clock (server clock on Redis/Valkey/Memcached; caller/host UTC clock on Kubernetes/FileLock), Worker B can acquire `"job-lock"`.

**Pitfall (`expire=None`):** If a lock is acquired with `expire=None` and the holder crashes before releasing, the lock remains held indefinitely and requires **manual cleanup** in the backend store. Always set a finite `expire` and call `renew()` periodically for long-running work unless manual recovery is intentional.

**Test coverage:** Verified in `test_acquire_check_expiry`, `test_acquire_expired_lock`, and `test_acquire_check_expire_is_not_set` across `tests/test_lock.py` and `tests/integration/test_lock.py`.

---

### 3. Indeterminate Timeout or Lost Response

**Scenario:**

1. Worker A calls `lock.acquire()` or `lock.renew()`.
2. The backend applies the write, but the network drops the reply and the client raises a timeout or connection error.

**How to recover safely:**

- Treat the exception as **indeterminate ownership** — do **not** proceed with protected work.
- Because the backend may have granted the lock with TTL `expire`, wait or use backoff before retrying, and ensure the protected operation is **idempotent** in case work started before a failed `renew()`.

```python
import redis
from sherlock import LockException, LockTimeoutException, RedisLock

lock = RedisLock("invoice-batch", client=client, expire=30, timeout=5)

try:
    lock.acquire()
except LockTimeoutException:
    # Confirmed: did not acquire within 5s. Safe to skip/retry later.
    return
except redis.RedisError:
    # Indeterminate: Redis may have applied SETNX before the error.
    # Do NOT start work; let the 30s lease expire before retrying.
    raise

try:
    for chunk in work_chunks:
        process_idempotently(chunk)
        try:
            if not lock.renew():
                # Confirmed loss of ownership: stop immediately.
                return
        except redis.RedisError:
            # Indeterminate renewal: stop relying on the lock immediately.
            return
finally:
    try:
        lock.release()
    except (LockException, redis.RedisError):
        # Ownership was already lost or release outcome is unknown;
        # the 30s TTL ensures eventual cleanup.
        pass
```

---

### 4. Stale Writer vs. Durable State (Why Fencing Matters)

Even with atomic owner-only `renew()` and `release()`, **a lock alone cannot stop an already-paused process from writing to a downstream store**:

1. Worker A acquires `"account-42"` (`expire=10`).
2. Worker A pauses for 15 seconds *after* `acquire()` returned `True`, right before writing to a database or object store.
3. The lock expires; Worker B acquires `"account-42"` and writes version 2 to the database.
4. Worker A wakes up (without calling `renew()`) and writes stale version 1 over Worker B's update.

Preventing this requires **monotonic fencing tokens** checked atomically by the protected resource on every write (e.g. `UPDATE ... WHERE fencing_token < :token`).

- **Current status (`v0.5.0`):** Sherlock does **not** issue fencing tokens.
- **Guidance:** Use Sherlock on its own for **efficiency / duplicate-work suppression**. When mutating **durable state**, protect the write itself with **idempotency keys** or **optimistic concurrency control (version/ETag CAS)** in the target datastore.
