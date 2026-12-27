from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


SessionLocal = sessionmaker(expire_on_commit=False)
_engine: Engine | None = None


def init_engine(url: str | None = None) -> Engine:
    global _engine
    url = url or get_settings().database_url
    kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    _engine = create_engine(url, **kwargs)
    SessionLocal.configure(bind=_engine)
    return _engine


def get_engine() -> Engine:
    return _engine or init_engine()


def create_tables() -> None:
    # Fine for a demo. A real service would run Alembic migrations instead.
    from app import models  # noqa: F401  (registers the models on Base.metadata)

    engine = get_engine()
    Base.metadata.create_all(engine)
    _upgrade_payments_table(engine)


# Columns added after the first release. create_all() creates missing tables but never alters
# existing ones, so a database from an older version gets them here. (Alembic in production.)
_NEW_PAYMENT_COLUMNS = {
    "channel": "VARCHAR(16)",
    "payee_name": "VARCHAR(100)",
    "bank_name": "VARCHAR(100)",
    "bank_account": "VARCHAR(20)",
    "routing_number": "VARCHAR(9)",
    "batch_id": "VARCHAR(36)",
    "employee_id": "VARCHAR(36)",
}


def _upgrade_payments_table(engine: Engine) -> None:
    columns = {c["name"]: c for c in inspect(engine).get_columns("payments")}
    with engine.begin() as conn:
        for name, ddl in _NEW_PAYMENT_COLUMNS.items():
            if name not in columns:
                conn.execute(text(f"ALTER TABLE payments ADD COLUMN {name} {ddl}"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_payments_batch_id ON payments (batch_id)"))
        # Bank payments have no wallet number. (SQLite tables are always created fresh.)
        if engine.dialect.name == "postgresql" and not columns["msisdn"]["nullable"]:
            conn.execute(text("ALTER TABLE payments ALTER COLUMN msisdn DROP NOT NULL"))


@contextmanager
def session_scope() -> Iterator[Session]:
    """One transaction per unit of work: commit on success, roll back on any error."""
    get_engine()
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    with session_scope() as session:
        yield session
