"""Shared pytest fixtures for autonomous-ap-reconciler."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.application import APService

FIXED_NOW = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)


class FixedClock:
    """Deterministic clock for tests."""

    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    connection = connect(":memory:")
    load_seed(connection)
    yield connection
    connection.close()


@pytest.fixture
def repo(conn: sqlite3.Connection) -> SqliteRepository:
    return SqliteRepository(conn)


@pytest.fixture
def service(repo: SqliteRepository, clock: FixedClock) -> APService:
    return APService(repo, clock)
