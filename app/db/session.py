"""Database session factory and FastAPI dependency injection."""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import Request
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.db.base import create_db_engine

_default_engine: Engine | None = None
_default_session_factory: sessionmaker[Session] | None = None


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a synchronous SQLAlchemy session factory bound to the given engine."""
    return sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )


def get_default_session_factory() -> sessionmaker[Session]:
    """Return lazily initialized default session factory from application settings."""
    global _default_engine, _default_session_factory
    if _default_session_factory is None:
        settings = get_settings()
        _default_engine = create_db_engine(settings.database_url)
        _default_session_factory = create_session_factory(_default_engine)
    return _default_session_factory


def reset_default_session_factory() -> None:
    """Dispose cached default engine/session factory (useful in tests)."""
    global _default_engine, _default_session_factory
    if _default_engine is not None:
        _default_engine.dispose()
    _default_engine = None
    _default_session_factory = None


@contextmanager
def session_scope(
    session_factory: sessionmaker[Session] | None = None,
) -> Iterator[Session]:
    """Transactional context manager for background jobs and service scripts."""
    factory = session_factory or get_default_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db(request: Request) -> Iterator[Session]:
    """FastAPI dependency yielding a DB session from app.state.session_factory or default."""
    factory: sessionmaker[Session] = getattr(
        request.app.state,
        "session_factory",
        None,
    ) or get_default_session_factory()
    session = factory()
    try:
        yield session
    finally:
        session.close()
