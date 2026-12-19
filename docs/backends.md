# Backends

Sherlock supports five built-in backends via optional extras. For a detailed comparison of exclusivity, failover behavior, atomicity, crash recovery clocks, and fencing limitations across topologies, see [Guarantees & API Contract](guarantees.md).

## Redis (`RedisLock`)

- **Extra:** `sherlock[redis]` (`redis>=5.0`)
- **Backend constant:** `sherlock.backends.REDIS`
- **Default client:** `redis.Redis(host="localhost", port=6379, db=0)`

`RedisLock` uses atomic `SET ... NX [PX]` for acquisition and Lua scripts for owner-checked `DEL` and `PEXPIRE`/`PERSIST`, and is compatible with Redis Cluster via `KEYS`/`ARGV`. Pass `fencing=True` (or `sherlock.configure(fencing=True)`) to use an atomic Lua script that increments a Cluster hash-tag-aligned counter key (`{<key>}:fencing_token`) before creating the lock key. The `:fencing_token` key suffix is reserved for fencing counters and cannot be used as a lock name.

```python
import redis
from sherlock import RedisLock

client = redis.Redis(host="localhost", port=6379, db=0)
with RedisLock("my_lock", client=client, namespace="app", expire=30):
    ...
```

## Valkey (`ValkeyLock`)

- **Extra:** `sherlock[valkey]` (`valkey>=6.0`)
- **Backend constant:** `sherlock.backends.VALKEY`
- **Default client:** `valkey.Valkey(host="localhost", port=6379, db=0)`

`ValkeyLock` shares the same atomic Lua-script implementation as `RedisLock` and uses `valkey-py` natively without requiring `redis-py`.

```python
import valkey
from sherlock import ValkeyLock

client = valkey.Valkey(host="localhost", port=6379, db=0)
with ValkeyLock("my_lock", client=client, namespace="app", expire=30):
    ...
```

## Memcached (`MCLock`)

- **Extra:** `sherlock[memcached]` (`pylibmc>=1.8.0`)
- **Backend constant:** `sherlock.backends.MEMCACHED`
- **Default client:** `pylibmc.Client(["localhost"], binary=True, behaviors={"cas": True})`

`MCLock` uses Memcached's atomic `add` for acquisition, atomic `gets` + `cas` for renewal (when `behaviors={"cas": True}` is enabled on the client, falling back to `get` + `set` otherwise), and owner-verified `delete` for release. Pre-built `pylibmc` wheels bundle `libmemcached` on Linux and macOS (Python 3.11+); pass `host:port` strings in the server list for custom ports.

```python
import pylibmc
from sherlock import MCLock

client = pylibmc.Client(["localhost:11211"], binary=True, behaviors={"cas": True})
with MCLock("my_lock", client=client, expire=30):
    ...
```

## Kubernetes Leases (`KubernetesLock`)

- **Extra:** `sherlock[kubernetes]` (`kubernetes>=28.0`)
- **Backend constant:** `sherlock.backends.KUBERNETES`
- **Default client:** `kubernetes.client.CoordinationV1Api()` (loaded via `kubernetes.config.load_config()`)

`KubernetesLock` stores locks as `coordination.k8s.io/v1` `Lease` objects and uses optimistic concurrency via `.metadata.resource_version`. With `fencing=True`, it exposes the integer `resource_version` (etcd's Raft-backed revision) as `lock.fencing_token`.

!!! note "RFC 1123 Naming"
    `lock_name`, `k8s_namespace`, and `namespace` must each be valid RFC 1123 DNS labels (lowercase/uppercase alphanumeric characters and `-`, 1–63 characters, not starting/ending with `-`, not purely numeric).

```python
from sherlock import KubernetesLock

with KubernetesLock("my-lock", k8s_namespace="default", expire=30):
    ...
```

## Filesystem (`FileLock`)

- **Extra:** `sherlock[filelock]` (`filelock>=3.12`)
- **Backend constant:** `sherlock.backends.FILE`
- **Default client:** `pathlib.Path(tempfile.gettempdir()) / "sherlock"`

`FileLock` coordinates processes on the same host (or shared filesystem supporting advisory locks) using a `.lock` mutex file paired with a `.json` metadata file storing owner and UTC expiry timestamps (plus a `.token` file persisting monotonic fencing tokens when `fencing=True`).

```python
from pathlib import Path
from sherlock import FileLock

with FileLock("my_lock", client=Path("/var/run/my_app"), expire=30):
    ...
```
