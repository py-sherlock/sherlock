# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.1] - 2026-12-20

### Fixed

- Honour an explicit `namespace=None` (or `namespace=""`) passed to a lock constructor as opting out of the globally configured namespace, instead of inheriting it. This matches how `expire=None` already overrides the global configuration ([#110](https://github.com/py-sherlock/sherlock/pull/110)).

## [0.5.0] - 2026-12-19

### Breaking Changes

- Drop support for Python `< 3.11` (now supports Python 3.11–3.15).
- Drop `EtcdLock` backend and `etcd` extra (`python-etcd` only supported the deprecated etcd v2 API).
- Change default `FileLock` directory from hardcoded `/tmp/sherlock` to `Path(tempfile.gettempdir()) / "sherlock"` and store lock/data files as `<key>.lock` / `<key>.json` rather than using `.with_suffix()`.
- Unify `release()` across all backends (including `KubernetesLock` and `FileLock`) to consistently raise `LockNotOwnedException` when ownership was already lost or the lock no longer exists ([#100](https://github.com/py-sherlock/sherlock/issues/100)).

### Added

- Add `ValkeyLock` backend (`sherlock[valkey]`, `valkey>=6.0`).
- Add `LockBackendException` and `LockNotOwnedException` subclasses of `LockException` to distinguish indeterminate backend/transport failures from ownership errors ([#99](https://github.com/py-sherlock/sherlock/issues/99)).
- Use Memcached `gets` + `cas` for atomic `MCLock.renew()` when CAS behavior is enabled (default client) ([#101](https://github.com/py-sherlock/sherlock/issues/101)).
- Add opt-in monotonic fencing token support (`fencing: bool = False`, per-lock or via `sherlock.configure(fencing=True)`, exposed via `lock.fencing_token: int | None`) for `RedisLock`, `ValkeyLock` (Cluster hash-tag-aligned `INCR`), `KubernetesLock` (etcd-backed `metadata.resource_version`), and `FileLock` (atomic `.token` counter); `MCLock` raises `ValueError` when `fencing=True` ([#102](https://github.com/py-sherlock/sherlock/issues/102)).
- Support `redis>=5.0`, `kubernetes>=28.0`, `filelock>=3.12`, and `pylibmc>=1.8.0` ([#75](https://github.com/py-sherlock/sherlock/issues/75)).
- Full PEP 484/561 type annotations and `py.typed` marker; `ty` type checking in CI.
- Expose `sherlock.__version__` and `sherlock.BaseLock` at the package top level.
- `compose.yaml` for local integration tests and GitHub Actions `services:` CI pipeline (including free-threaded Python `3.14t` and `3.15t` unit tests).
- MkDocs Material + `mkdocstrings` documentation site.

### Fixed

- Cast `ARGV[2]` to a number in `RedisLock` Lua scripts and pass `-1` when `expire=None` in `RedisLock.renew()` ([#74](https://github.com/py-sherlock/sherlock/pull/74)).
- Validate `expire` (`> 0` and finite, or `None`) across `configure()` and all locks, and switch `RedisLock`/`ValkeyLock` to atomic `SET ... NX PX` / `PEXPIRE` (supporting sub-second TTLs without leaving stuck keys).
- Reserve `:fencing_token` as a disjoint counter suffix on `RedisLock`/`ValkeyLock` and run `INCR` before `SET` in fenced acquisition scripts so counter errors cannot leave a stuck lock behind.
- Invalidate the cached global client in `sherlock.configure()` when switching to a different backend (and apply `backend` before `client` with rollback on failure).
- Fix `ValueError: year 10000 is out of range` in `FileLock._expiry_time()` and `KubernetesLock._expiry_time()` on non-UTC timezones ([#71](https://github.com/py-sherlock/sherlock/issues/71)).
- Fix `KubernetesLock._renew()` raising `False` instead of returning `False` on lease replacement conflicts.
- Clear `self._owner` on release in `KubernetesLock` and `FileLock`.
- Fix TOCTOU races in `FileLock._release()`, `_renew()`, and `_locked` by performing existence checks inside `self._lock_file`.
- Use `time.monotonic()` for `BaseLock.acquire()` timeout tracking instead of decrementing by `retry_interval`.
- Guard `BaseLock.__del__` against `NotImplementedError` and `AttributeError` on uninitialized instances.
- Avoid mutable default `default_kwargs={}` in `sherlock.backends.register()`.

## [0.4.1] - 2023-02-18

### Fixed

- Fix bug in `RedisLock` where lock would be released when `renew()` is called.

## [0.4.0] - 2023-01-15

### Breaking Changes

- Drop support for Python `< 3.7`.

### Added

- Add `KubernetesLock` backend.
- Add `FileLock` backend.
- Install backend-specific dependencies with extras ([#59](https://github.com/py-sherlock/sherlock/pull/59)).
- Add `.renew()` method to all backends ([#61](https://github.com/py-sherlock/sherlock/pull/61)).

### Fixed

- Use `ARGV` in Redis Lua scripts for RedisCluster compatibility ([#31](https://github.com/vaidik/sherlock/issues/31)).
- Fix compatibility with `redis>=2.10.6` ([#32](https://github.com/vaidik/sherlock/issues/32)).
- Fix `timeout=0` behavior in `RedisLock` ([#60](https://github.com/py-sherlock/sherlock/pull/60)).

## [0.3.2] - 2016-05-01

### Fixed

- Fix compatibility with `redis>=2.10.6` ([#32](https://github.com/vaidik/sherlock/issues/32)).

## [0.3.1] - 2015-08-01

### Fixed

- Python 3 support for `sherlock`.

## [0.3.0] - 2014-06-01

### Fixed

- `sherlock.Lock` now uses the globally configured client object.
