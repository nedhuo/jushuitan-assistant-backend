"""SQLAlchemy declarative base and synchronous engine factory."""

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    """Base class for all ORM models."""


def _is_sqlite_url(database_url: str) -> bool:
    return make_url(database_url).drivername.startswith("sqlite")


def _is_sqlite_memory(database_url: str) -> bool:
    database = make_url(database_url).database
    return not database or database == ":memory:" or database.startswith("file::memory:")


def ensure_sqlite_parent_dir(database_url: str) -> None:
    """Create parent directory for file-backed SQLite URLs if missing."""
    url = make_url(database_url)
    if not url.drivername.startswith("sqlite"):
        return
    database = url.database
    if not database or database == ":memory:" or database.startswith("file:"):
        return
    Path(database).parent.mkdir(parents=True, exist_ok=True)


def _configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.execute("PRAGMA foreign_keys=ON;")
    finally:
        cursor.close()


def create_db_engine(database_url: str, **engine_kwargs: Any) -> Engine:
    """Create a synchronous SQLAlchemy 2.0 Engine with SQLite WAL/PRAGMA support."""
    kwargs: dict[str, Any] = {"pool_pre_ping": True, **engine_kwargs}

    if _is_sqlite_url(database_url):
        ensure_sqlite_parent_dir(database_url)
        connect_args = dict(kwargs.pop("connect_args", {}))
        connect_args.setdefault("check_same_thread", False)
        kwargs["connect_args"] = connect_args
        if _is_sqlite_memory(database_url) and "poolclass" not in kwargs:
            kwargs["poolclass"] = StaticPool

    engine = create_engine(database_url, **kwargs)

    if _is_sqlite_url(database_url):
        event.listen(engine, "connect", _configure_sqlite_connection)

    return engine
