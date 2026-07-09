from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy.orm import Session
from src.config.database import SessionLocal


def get_db() -> Generator[Session]:
    db = SessionLocal()

    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def get_db_session() -> Generator[Session]:
    """Context manager for DB sessions — short-lived, per-operation.

    Usage:
        with get_db_session() as db:
            # do work
        # auto-commits if no exception, rollbacks otherwise
        # Connection is returned to pool immediately after block exits
    """
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def get_scoped_session() -> Generator[Session]:
    """Ultra-short-lived session for single queries. Use for quick lookups
    where you don't need to hold the connection open."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
