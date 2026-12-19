# Sherlock

Distributed inter-process locks for Python with a choice of backend.

[![CI/CD](https://github.com/py-sherlock/sherlock/actions/workflows/ci.yml/badge.svg)](https://github.com/py-sherlock/sherlock/actions/workflows/ci.yml)
[![Coverage](https://codecov.io/gh/py-sherlock/sherlock/branch/master/graph/badge.svg?token=QJXCZVSAEF)](https://codecov.io/gh/py-sherlock/sherlock)
[![PyPI version](https://img.shields.io/pypi/v/sherlock.svg)](https://pypi.org/project/sherlock/)
[![Python versions](https://img.shields.io/pypi/pyversions/sherlock.svg)](https://pypi.org/project/sherlock/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/py-sherlock/sherlock/blob/master/LICENSE)

## Overview

When multiple processes or distributed services access shared resources, distributed locks (mutexes) coordinate exclusive access. Sherlock provides a clean API modeled on Python's `threading.Lock` with pluggable backends:

- **Redis** (`redis`)
- **Valkey** (`valkey`)
- **Memcached** (`pylibmc`)
- **Kubernetes Leases** (`kubernetes`)
- **Local Filesystem** (`filelock`)
- **Custom backends** via `sherlock.BaseLock` and `sherlock.backends.register()`

## Installation

Install Sherlock with only the backend extra(s) you need:

```bash
pip install "sherlock[redis]"
pip install "sherlock[valkey]"
pip install "sherlock[memcached]"
pip install "sherlock[kubernetes]"
pip install "sherlock[filelock]"
```

Or install all supported backends:

```bash
pip install "sherlock[all]"
```

Sherlock requires **Python 3.11+**.

## Quick Start

### Using the global `Lock` proxy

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
    lock.renew()
```

### Blocking vs. non-blocking acquisition

```python
from sherlock import Lock

lock1 = Lock("my_lock")
lock2 = Lock("my_lock")

lock1.acquire()               # Acquires the lock
lock2.acquire(blocking=False) # Returns False immediately
lock2.acquire()               # Blocks until acquired or LockTimeoutException is raised
```

### Using backend-specific locks directly

You can instantiate backend-specific lock classes directly — even mixing multiple backends in the same application:

```python
import pylibmc
import redis
import valkey
from sherlock import FileLock, KubernetesLock, MCLock, RedisLock, ValkeyLock

redis_lock = RedisLock("my_lock", client=redis.Redis(host="localhost", port=6379))
valkey_lock = ValkeyLock("my_vk_lock", client=valkey.Valkey(host="localhost", port=6379))
mc_lock = MCLock("my_mc_lock", client=pylibmc.Client(["localhost"], binary=True))
k8s_lock = KubernetesLock("my-lock", "default")
file_lock = FileLock("my_file_lock")
```

## Documentation

Full documentation (configuration, backend details, [guarantees & API contract](https://py-sherlock.github.io/sherlock/guarantees/), extending Sherlock, and API reference) is available at [py-sherlock.github.io/sherlock](https://py-sherlock.github.io/sherlock/).

## Development & Testing

Sherlock uses [uv](https://docs.astral.sh/uv/) for dependency management:

```bash
# Install all extras and dev dependencies
uv sync --locked --all-extras --all-groups

# Run unit tests (no external services required)
uv run pytest -m "not integration"

# Run full integration tests with Docker Compose
docker compose up -d --wait
KUBECONFIG=$PWD/kubeconfig.yaml uv run pytest
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for full contributor guidelines.

## License

MIT — see [LICENSE](LICENSE).
