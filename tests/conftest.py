"""Shared pytest fixtures for Sherlock tests."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

import sherlock


@pytest.fixture(autouse=True)
def _reset_sherlock_state() -> Iterator[None]:
    """Reset global configuration and backend registry around every test."""
    sherlock._configuration.reset()
    sherlock.backends._reset()
    yield
    sherlock._configuration.reset()
    sherlock.backends._reset()
