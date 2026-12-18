"""Engine / session factory creation and schema migration helper."""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

logger = logging.getLogger(__name__)

_MEMORY_URLS = {"sqlite://", "sqlite:///:memory:", "sqlite+pysqlite:///:memory:"}


def make_engine(database_url: str) -> Engine:
    """Create an engine suitable for SQLite (file or memory) or PostgreSQL."""
    kwargs: dict[str, object] = {"future": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if database_url in _MEMORY_URLS:
            kwargs["poolclass"] = StaticPool
        else:
            _ensure_sqlite_dir(database_url)
        engine = create_engine(database_url, **kwargs)

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _record):  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                if database_url not in _MEMORY_URLS:
                    # WAL lets readers (bot / panel) run while the scheduler writes.
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=NORMAL")
            finally:
                cursor.close()

        return engine
    return create_engine(database_url, pool_pre_ping=True, **kwargs)


def _ensure_sqlite_dir(database_url: str) -> None:
    path_part = database_url.split("///", 1)[-1]
    if not path_part or path_part.startswith(":"):
        return
    db_path = Path(path_part)
    if db_path.parent and str(db_path.parent) not in ("", "."):
        db_path.parent.mkdir(parents=True, exist_ok=True)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False, future=True)


def _is_memory_sqlite(engine: Engine) -> bool:
    return engine.dialect.name == "sqlite" and (engine.url.database in (None, "", ":memory:"))


def run_migrations(engine: Engine, alembic_ini: str | Path | None = None) -> None:
    """Apply Alembic migrations (`alembic upgrade head`).

    ``metadata.create_all`` is used ONLY for in-memory SQLite databases (tests).
    For real databases a migration failure is raised: silently falling back to
    ``create_all`` would hide schema drift and broken migrations.
    """
    from app.infrastructure.db.base import Base
    from app.infrastructure.db import models  # noqa: F401  (register models)

    memory = _is_memory_sqlite(engine)
    ini_path = Path(alembic_ini) if alembic_ini else Path(__file__).resolve().parents[3] / "alembic.ini"
    if not ini_path.exists():
        if memory:
            Base.metadata.create_all(engine)
            return
        raise RuntimeError(f"alembic.ini not found at {ini_path}; cannot migrate the database")

    from alembic import command
    from alembic.config import Config

    config = Config(str(ini_path))
    # ConfigParser interpolation requires literal '%' to be escaped (Windows paths, passwords)
    url = engine.url.render_as_string(hide_password=False).replace("%", "%%")
    config.set_main_option("sqlalchemy.url", url)
    try:
        command.upgrade(config, "head")
    except Exception:
        if not memory:
            logger.exception("Alembic upgrade failed; refusing to start on an unmigrated database")
            raise
        logger.warning("Alembic upgrade failed on in-memory SQLite; falling back to create_all")
        Base.metadata.create_all(engine)
