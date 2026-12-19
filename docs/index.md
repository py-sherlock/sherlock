# Sherlock

**Distributed inter-process locks for Python with a choice of backend.**

Sherlock provides a clean API modeled on Python's standard library `threading.Lock`, backed by your choice of distributed datastore or the local filesystem.

## Features

- **`threading.Lock`-like API** — `acquire()`, `release()`, `renew()`, `locked()`, and `with` context manager support.
- **Pluggable backends** — Redis, Valkey, Memcached, Kubernetes Leases, and local filesystem out of the box.
- **Optional dependencies** — Install only the backend client library you need.
- **Fully typed** — Ships inline PEP 484 type annotations and a `py.typed` marker.
- **Extensible** — Register custom backends by subclassing `sherlock.BaseLock`.

## Installation

Install Sherlock with the extra(s) for the backend(s) you plan to use:

=== "Redis"
    ```bash
    pip install "sherlock[redis]"
    ```
=== "Valkey"
    ```bash
    pip install "sherlock[valkey]"
    ```
=== "Memcached"
    ```bash
    pip install "sherlock[memcached]"
    ```
=== "Kubernetes"
    ```bash
    pip install "sherlock[kubernetes]"
    ```
=== "File"
    ```bash
    pip install "sherlock[filelock]"
    ```
=== "All"
    ```bash
    pip install "sherlock[all]"
    ```

## Quick Example

```python
import sherlock
from sherlock import Lock

sherlock.configure(
    backend=sherlock.backends.REDIS,
    expire=60,
    timeout=10,
    retry_interval=0.1,
)

with Lock("my_lock") as lock:
    assert lock.locked()
    # Renew if work takes longer than expected
    lock.renew()
```

Next steps: read [Usage & Configuration](usage.md), explore the supported [Backends](backends.md), review [Guarantees & API Contract](guarantees.md), or see how to build a custom backend in [Extending Sherlock](extending.md).
