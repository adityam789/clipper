"""One SQLite file shared by every stage."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import inspect
from sqlalchemy.engine import Engine
from sqlmodel import Session, SQLModel, create_engine

from clipper import models  # noqa: F401  (registers the tables on SQLModel.metadata)


def get_engine(db_path: Path) -> Engine:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return create_engine(f"sqlite:///{db_path}")


class SchemaOutOfDate(RuntimeError):
    pass


def init_db(engine: Engine) -> None:
    """Create missing tables, and fail clearly if an existing table lacks a column.

    There are no migrations yet: `create_all` never alters tables, so a DB made by an
    older version would otherwise die later with an opaque "no such column" error.
    """
    SQLModel.metadata.create_all(engine)
    inspector = inspect(engine)
    for table in SQLModel.metadata.sorted_tables:
        have = {c["name"] for c in inspector.get_columns(table.name)}
        missing = sorted(set(table.columns.keys()) - have)
        if missing:
            raise SchemaOutOfDate(
                f"database {engine.url.database} is out of date: table '{table.name}' lacks {missing}. "
                "There are no migrations yet; move that file aside (or delete it if it holds nothing "
                "you need) and rerun."
            )


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    """Commit on success, roll back on error. Objects stay readable after commit."""
    with Session(engine, expire_on_commit=False) as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
