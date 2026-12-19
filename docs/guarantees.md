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

**Stop relying on the lock immediately.** Treat both a failed renewal (`renew()` returning `False`) and an indeterminate backend error (network timeout, dropped connection, or API error during `acquire()` or `renew()`) as loss of mutual exclusion:

- **Stop** starting new protected steps and abort in-progress work if possible.
- **Renewal failed (`renew() -> False`):** The backend rejected the renewal (for example, the lock expired, was taken over by a successor, or hit a concurrent lease update conflict). Stop relying on the lock; do not assume you still own it, and re-acquire from scratch before retrying.
- **Indeterminate outcome (timeout / transport error):** The backend *may* have applied your `acquire()` or `renew()` before the response was lost.
  - Do **not** assume the lock is free.
  - Do **not** blindly retry with the same instance as if nothing happened.
  - Let the lease expire before retrying (and note that replaying the *same* operation safely requires idempotency, while preventing a stale worker from overwriting newer state requires version-checked writes, fencing, or a database constraint).

---

## Explicit API Contract

Sherlock's common API (`BaseLock` and all built-in backends) distinguishes between **successful outcomes**, **confirmed contention / local polling timeouts**, **failed renewals**, **programming errors**, and **indeterminate backend failures**.

| Operation | Result | Meaning | Required Caller Action |
| :--- | :--- | :--- | :--- |
| `acquire(blocking=False)` | Returns `True` | **Confirmed acquisition.** This instance holds the lock with a fresh owner ID and lease (`expire`). | Safe to start work. |
| `acquire(blocking=False)` | Returns `False` | **Confirmed contention.** Another owner held the lock when checked; this instance did not acquire it. | Do not start work; skip or retry later. |
| `acquire(blocking=True)` | Returns `True` | **Confirmed acquisition.** Note that `self.timeout` is a **local polling budget**, not a hard wall-clock cancellation deadline for an in-flight backend call: if a slow backend request succeeds after `self.timeout` has elapsed, `acquire()` still returns `True`. Configure socket/request timeouts separately on the backend client. | Safe to start work (check remaining lease margin if acquisition took unusually long). |
| `acquire(blocking=True)` | Raises `LockTimeoutException` | **Local polling budget exhausted.** `self.timeout` elapsed without a confirmed acquisition. | Do not start work; backoff or fail the job. |
| `acquire(...)` | Raises `LockBackendException` | **Indeterminate outcome.** A backend, network, API, or filesystem error occurred (chained as `__cause__`); the backend may have applied the lock before the response was lost. | Do not start work. Ownership is uncertain; allow `expire` to elapse before retrying. |
| `renew()` | Returns `True` | **Confirmed renewal.** This instance still owned the lock and its expiry was extended. | Safe to continue work. |
| `renew()` | Returns `False` | **Renewal failed.** The backend did not extend the lease (for example, the lock expired, was replaced by a successor, or failed an optimistic-concurrency conflict check). | **Stop relying on the lock immediately.** Abort or avoid further protected work. |
| `renew()` | Raises `LockNotOwnedException` | **Programming error.** Called before `acquire()` succeeded or after `release()`. | Fix caller lifecycle. |
| `renew()` | Raises `LockBackendException` | **Indeterminate outcome.** Renewal may or may not have been applied by the backend (underlying error chained as `__cause__`). | **Stop relying on the lock.** Assume ownership may expire; abort or guard downstream writes. |
| `release()` | Returns `None` | **Confirmed release.** This instance owned the lock and removed it; `self._owner` is cleared. | Lock is no longer held by this instance. |
| `release()` | Raises `LockNotOwnedException` | **Not held by this instance** (never acquired, already released, expired/deleted, or replaced by a successor across all backends). `self._owner` is cleared. | Log/investigate if unexpected; do not assume the lock was still yours before `release()`. |
| `release()` | Raises `LockBackendException` | **Indeterminate outcome** (backend/transport/API/filesystem error). | Allow `expire` to clear the lock automatically (ensure `expire` is not `None`). |

!!! note "Timeouts and exception hierarchy"
    - `timeout` in `sherlock.configure()` / `Lock(..., timeout=...)` bounds how long Sherlock keeps *retrying* failed non-blocking acquire attempts; it does **not** interrupt a hung backend socket call. Always configure client-level socket/request timeouts (e.g. `socket_timeout` on `redis.Redis` / `valkey.Valkey`, `_request_timeout` on Kubernetes, etc.).
    - Both `LockBackendException` and `LockNotOwnedException` subclass `LockException`, preserving backwards compatibility with `except LockException:` while allowing callers to catch indeterminate backend failures (`LockBackendException`) independently of ownership errors (`LockNotOwnedException`).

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
| **`MCLock`** — Memcached (single node / ephemeral LRU cache) | **Best-effort only.** Uses atomic `add`, but Memcached is an **ephemeral in-memory LRU cache**: keys can be evicted under memory pressure or lost on restart, breaking mutual exclusion. Use only for duplicate-work suppression, never for durable state protection. | **Atomic `renew()` via `gets` + `cas`** when `behaviors={"cas": True}` is enabled (default client); falls back to non-atomic `get` + `set` on custom clients without CAS. **`release()` is not atomic** (`get` then `delete`, as Memcached has no CAS-checked delete): a pause between `get` and `delete` spanning expiry + takeover can delete a successor's lock. | **Server-side TTL** (governed by the **Memcached server clock**), plus unpredictable **LRU eviction**. Renewal is **caller-driven**. | **None** in `v0.5.0`. |
| **`FileLock`** — Local filesystem (single host) | Exclusive across processes on a **single host** using OS advisory file locks (`filelock`) guarding a `.json` metadata file. **Not** safe across hosts unless the shared filesystem provides strict advisory lock semantics (most network filesystems such as NFS do not). | **Atomic on the host:** existence checks, owner verification, unlink, and metadata updates (via sibling temp file + `fsync` + `os.replace`) all run while holding the underlying `.lock` OS mutex. | **Timestamp expiry** stored in `<key>.json`, evaluated by the **host's UTC wall clock**. Atomic metadata replacement protects against truncated JSON on process crash (`SIGKILL`), though an abrupt power loss without directory fsync can still leave filesystem-level inconsistencies. Renewal is **caller-driven**; `expire=None` disables expiry. | **None** in `v0.5.0`. |

!!! tip "Choosing a backend"
    - **Suppressing duplicate work (best-effort efficiency):** Any backend fits — `RedisLock`, `ValkeyLock`, `FileLock`, or `MCLock`.
    - **Higher availability across control-plane failovers:** Prefer `KubernetesLock` (Raft-backed etcd quorum, with NTP-synced worker clocks).
    - **Protecting durable state against stale writers:** Because Sherlock `v0.5.0` does not provide fencing tokens, protect mutations on the target datastore directly with **version-checked writes (CAS / optimistic concurrency)**, **fencing**, or a **database constraint enforcing the invariant**.

---

## Documented Failure Scenarios

### 1. Paused Holder Beyond Lease Expiry (Stale-Holder Protection)

**Scenario:**

1. Worker A acquires `"job-lock"` with `expire=1`.
2. Worker A is paused (GC pause, CPU starvation, network stall) for longer than 1 second.
3. The lease expires; Worker B acquires `"job-lock"`.
4. Worker A resumes and attempts to `renew()` or `release()` the lock.

**Expected Sherlock behavior:**

- `lock_a.renew()` returns **`False`** (renewal failed). Worker A must stop relying on the lock.
- `lock_a.release()` **does not remove Worker B's lock** and raises **`LockNotOwnedException`** consistently across all five backends:
  - On `RedisLock` and `ValkeyLock`, the atomic Lua script sees a mismatched owner and raises `LockNotOwnedException`.
  - On `KubernetesLock`, whether `read_namespaced_lease` sees Worker B or Worker B takes over *between* `read_namespaced_lease` and `delete_namespaced_lease` (causing Kubernetes to reject the stale `resource_version` precondition with `Conflict`), Sherlock leaves Worker B's lease intact and raises `LockNotOwnedException`.
  - On `FileLock`, the owner check inside the OS `.lock` mutex sees Worker B's owner ID, leaves Worker B's metadata intact, and raises `LockNotOwnedException`.
  - On `MCLock`, if `get()` sees Worker B's owner ID, `release()` raises `LockNotOwnedException` (note: `MCLock`'s check-then-delete is not atomic if Worker A pauses *between* `get()` and `delete()`).
- Worker B's lock remains active (`lock_b.locked() is True` and `lock_b.renew() is True`).

**Test coverage:**

- End-to-end expiry + takeover + stale `renew()`/`release()`: `test_stale_holder_cannot_renew_or_release_successor_lock` in `tests/test_lock.py` (`FileLock`) and `tests/integration/test_lock.py` (`RedisLock`, `ValkeyLock`, `MCLock`, `KubernetesLock`).
- Deterministic read-then-mutate race on Kubernetes `resource_version` preconditions: `test_renew_replace_conflict_returns_false` and `test_release_precondition_conflict_between_read_and_delete` in `tests/test_lock.py`.

---

### 2. Holder Crash Without Release (Crash Recovery)

**Scenario:**

1. Worker A acquires `"job-lock"` with `expire=30` and crashes (`SIGKILL`, OOM, power loss) before calling `release()`.
2. No background heartbeat exists because renewal is **caller-driven**.
3. Once `expire` elapses according to the governing clock (server clock on Redis/Valkey/Memcached; caller/host UTC clock on Kubernetes/FileLock), Worker B can acquire `"job-lock"`.

**Pitfall (`expire=None`):** If a lock is acquired with `expire=None` and the holder crashes before releasing, the lock remains held indefinitely and requires **manual cleanup** in the backend store. Always set a finite `expire` and call `renew()` periodically for long-running work unless manual recovery is intentional.

**Test coverage:** Verified in `test_acquire_check_expiry`, `test_acquire_expired_lock`, `test_acquire_check_expire_is_not_set`, and `test_metadata_write_is_atomic_and_cleans_up_temp_files` across `tests/test_lock.py` and `tests/integration/test_lock.py`.

---

### 3. Indeterminate Timeout or Lost Response

**Scenario:**

1. Worker A calls `lock.acquire()` or `lock.renew()`.
2. The backend applies the write, but the network drops the reply and the client raises a timeout or connection error.

**How to recover safely:**

- Treat the exception as **indeterminate ownership** — do **not** proceed with protected work.
- Configure explicit client-level socket/request timeouts so `acquire()` and `renew()` cannot hang indefinitely.
- Because the backend may have granted or extended the lock with TTL `expire`, wait or back off before retrying. If replaying the exact same unit of work, make that operation idempotent; if mutating shared durable state, also enforce the invariant on the write itself (see Scenario 4).

```python
import redis
from sherlock import (
    LockBackendException,
    LockNotOwnedException,
    LockTimeoutException,
    RedisLock,
)

client = redis.Redis(
    host="localhost",
    port=6379,
    socket_connect_timeout=2,
    socket_timeout=2,
)
lock = RedisLock("invoice-batch", client=client, expire=30, timeout=5)

try:
    lock.acquire()
except LockTimeoutException:
    # Local polling budget exhausted without acquisition. Safe to skip/retry later.
    return
except LockBackendException:
    # Indeterminate: backend may have applied SETNX before the error.
    # Do NOT start work; let the 30s lease expire before retrying.
    raise

try:
    for chunk in work_chunks:
        apply_chunk_safely(chunk)
        try:
            if not lock.renew():
                # Renewal failed: stop relying on the lock immediately.
                return
        except LockBackendException:
            # Indeterminate renewal: stop relying on the lock immediately.
            return
finally:
    try:
        lock.release()
    except (LockNotOwnedException, LockBackendException):
        # Ownership was already lost or release outcome is unknown;
        # the 30s TTL ensures eventual cleanup.
        pass
```

---

### 4. Stale Writer vs. Durable State (Why Fencing Matters)

Even with atomic owner-only `renew()` and `release()`, **a lock alone cannot stop an already-paused process from writing to a downstream store**:

1. Worker A acquires `"account-42"` (`expire=10`) and reads state at version 1.
2. Worker A pauses for 15 seconds *after* `acquire()` returned `True`, right before writing to a database or object store.
3. The lock expires; Worker B acquires `"account-42"` and writes version 2 to the database.
4. Worker A wakes up (without calling `renew()`) and submits its stale update over Worker B's version 2.

Note that **idempotency alone does not prevent this**: idempotency suppresses a duplicate replay of the *same* operation, whereas a stale worker can submit a *different* update computed from stale state and overwrite newer data.

- **Current status (`v0.5.0`):** Sherlock does **not** issue monotonic fencing tokens (tracked for a future release in [#102](https://github.com/py-sherlock/sherlock/issues/102)).
- **How to protect durable state:** Pair Sherlock with an atomic check on the target resource itself:
  - **Version-checked writes / compare-and-swap** (e.g. `UPDATE accounts SET ... , version = version + 1 WHERE id = :id AND version = :expected_version`, or S3 `If-Match` ETag checks),
  - **Monotonic fencing tokens** checked atomically with the write (`WHERE fencing_token < :token`), or
  - **A database constraint** (unique constraint, state-transition guard, or transaction isolation) that enforces the actual invariant regardless of lock ownership.
