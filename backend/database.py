"""SQLite engine, sessions, and database initialization."""

import logging
import os
import sqlite3
from collections.abc import Generator
from pathlib import Path

from sqlalchemy import MetaData, create_engine, event, inspect
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from backend.config import load_project_environment

logger = logging.getLogger(__name__)
load_project_environment()

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIRECTORY = PROJECT_ROOT / "data"
DATABASE_PATH = DATA_DIRECTORY / "orderpilot.db"
DEFAULT_DATABASE_URL = f"sqlite:///{DATABASE_PATH.as_posix()}"
DATABASE_URL = os.getenv("ORDERPILOT_DATABASE_URL") or DEFAULT_DATABASE_URL


class Base(DeclarativeBase):
    """Base class shared by all ORM models."""


class DatabaseInitializationError(RuntimeError):
    """Raised when the database cannot be initialized."""


def create_database_engine(database_url: str = DATABASE_URL) -> Engine:
    """Create an engine with SQLite foreign-key enforcement enabled."""
    is_sqlite = make_url(database_url).get_backend_name() == "sqlite"
    connect_args = {"check_same_thread": False} if is_sqlite else {}
    database_engine = create_engine(
        database_url,
        connect_args=connect_args,
        pool_pre_ping=True,
    )

    if is_sqlite:

        @event.listens_for(database_engine, "connect")
        def enable_sqlite_foreign_keys(connection, _connection_record) -> None:
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return database_engine


def create_session_factory(database_engine: Engine) -> sessionmaker[Session]:
    """Create a reusable session factory bound to an engine."""
    return sessionmaker(
        bind=database_engine,
        autoflush=False,
        expire_on_commit=False,
    )


engine = create_database_engine()
SessionLocal = create_session_factory(engine)


def get_db() -> Generator[Session, None, None]:
    """Yield a session and always close it when the caller is done."""
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _migrate_order_status_constraints(target_engine: Engine) -> None:
    """Rebuild a legacy SQLite orders table without discarding its records."""
    if target_engine.dialect.name != "sqlite":
        return

    inspector = inspect(target_engine)
    if "orders" not in inspector.get_table_names():
        return

    from backend.models import Customer, Order, Product

    check_sql = " ".join(
        str(constraint.get("sqltext", "")).lower()
        for constraint in inspector.get_check_constraints("orders")
    )
    existing_columns = {column["name"] for column in inspector.get_columns("orders")}
    if (
        "awaiting_details" in check_sql
        and "partially_paid" in check_sql
        and "cancellation_reason" in existing_columns
    ):
        return

    temporary_table = "orders__step5_migration"
    if temporary_table in inspector.get_table_names():
        raise sqlite3.DatabaseError(
            f"Cannot migrate orders because {temporary_table!r} already exists."
        )

    migration_metadata = MetaData()
    Customer.__table__.to_metadata(migration_metadata)
    Product.__table__.to_metadata(migration_metadata)
    migrated_table = Order.__table__.to_metadata(
        migration_metadata, name=temporary_table
    )
    preparer = target_engine.dialect.identifier_preparer
    quote = preparer.quote
    columns = [
        column.name
        for column in Order.__table__.columns
        if column.name in existing_columns
    ]
    column_sql = ", ".join(quote(column) for column in columns)
    select_sql = ", ".join(
        {
            "order_status": (
                "CASE order_status WHEN 'pending' THEN 'new' "
                "WHEN 'preparing' THEN 'in_preparation' ELSE order_status END"
            ),
            "payment_status": (
                "CASE payment_status WHEN 'unpaid' THEN 'pending' "
                "WHEN 'partial' THEN 'partially_paid' ELSE payment_status END"
            ),
        }.get(column, quote(column))
        for column in columns
    )

    connection = target_engine.raw_connection()
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=OFF")
        connection.commit()
        cursor.execute("BEGIN")
        cursor.execute(str(CreateTable(migrated_table).compile(dialect=target_engine.dialect)))
        cursor.execute(
            f"INSERT INTO {quote(temporary_table)} ({column_sql}) "
            f"SELECT {select_sql} FROM {quote('orders')}"
        )
        cursor.execute(f"DROP TABLE {quote('orders')}")
        cursor.execute(
            f"ALTER TABLE {quote(temporary_table)} RENAME TO {quote('orders')}"
        )
        for index in Order.__table__.indexes:
            cursor.execute(str(CreateIndex(index).compile(dialect=target_engine.dialect)))
        cursor.execute("PRAGMA foreign_key_check")
        violations = cursor.fetchall()
        if violations:
            raise sqlite3.IntegrityError(
                f"Foreign-key violations found after orders migration: {violations!r}"
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        cursor.execute("PRAGMA foreign_keys=ON")
        connection.commit()
        cursor.close()
        connection.close()


def _migrate_approval_schema(target_engine: Engine) -> None:
    """Rebuild legacy SQLite approvals safely, preserving every existing row."""
    if target_engine.dialect.name != "sqlite":
        return

    inspector = inspect(target_engine)
    if "approvals" not in inspector.get_table_names():
        return

    from backend.models import Approval, Order

    columns = {column["name"]: column for column in inspector.get_columns("approvals")}
    check_sql = " ".join(
        str(constraint.get("sqltext", "")).lower()
        for constraint in inspector.get_check_constraints("approvals")
    )
    required_columns = {column.name for column in Approval.__table__.columns}
    if (
        required_columns.issubset(columns)
        and columns["order_id"]["nullable"]
        and "processing" in check_sql
    ):
        return

    temporary_table = "approvals__step8_migration"
    if temporary_table in inspector.get_table_names():
        raise sqlite3.DatabaseError(
            f"Cannot migrate approvals because {temporary_table!r} already exists."
        )

    migration_metadata = MetaData()
    Order.__table__.to_metadata(migration_metadata)
    migrated_table = Approval.__table__.to_metadata(
        migration_metadata, name=temporary_table
    )
    quote = target_engine.dialect.identifier_preparer.quote
    existing_columns = set(columns)
    copied_columns = [
        column.name
        for column in Approval.__table__.columns
        if column.name in existing_columns
    ]
    column_sql = ", ".join(quote(column) for column in copied_columns)
    connection = target_engine.raw_connection()
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=OFF")
        connection.commit()
        cursor.execute("BEGIN")
        cursor.execute(
            str(CreateTable(migrated_table).compile(dialect=target_engine.dialect))
        )
        cursor.execute(
            f"INSERT INTO {quote(temporary_table)} ({column_sql}) "
            f"SELECT {column_sql} FROM {quote('approvals')}"
        )
        cursor.execute(f"DROP TABLE {quote('approvals')}")
        cursor.execute(
            f"ALTER TABLE {quote(temporary_table)} RENAME TO {quote('approvals')}"
        )
        for index in Approval.__table__.indexes:
            cursor.execute(str(CreateIndex(index).compile(dialect=target_engine.dialect)))
        cursor.execute("PRAGMA foreign_key_check")
        violations = cursor.fetchall()
        if violations:
            raise sqlite3.IntegrityError(
                f"Foreign-key violations found after approvals migration: {violations!r}"
            )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        cursor.execute("PRAGMA foreign_keys=ON")
        connection.commit()
        cursor.close()
        connection.close()


def _migrate_audit_log_columns(target_engine: Engine) -> None:
    """Add nullable audit metadata columns without replacing legacy audit rows."""
    if target_engine.dialect.name != "sqlite":
        return

    inspector = inspect(target_engine)
    if "audit_logs" not in inspector.get_table_names():
        return

    existing_columns = {
        column["name"] for column in inspector.get_columns("audit_logs")
    }
    additions = {
        "actor_id": "VARCHAR(128)",
        "actor_role": "VARCHAR(16)",
        "approval_status": "VARCHAR(16)",
        "approver_id": "VARCHAR(128)",
        "error_category": "VARCHAR(64)",
    }
    missing_columns = [
        (name, sql_type)
        for name, sql_type in additions.items()
        if name not in existing_columns
    ]
    if not missing_columns:
        return

    quote = target_engine.dialect.identifier_preparer.quote
    try:
        with target_engine.begin() as connection:
            for name, sql_type in missing_columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE {quote('audit_logs')} "
                    f"ADD COLUMN {quote(name)} {sql_type}"
                )
    except SQLAlchemyError as exc:
        raise sqlite3.DatabaseError("Unable to migrate audit log columns.") from exc


def _migrate_reminder_columns(target_engine: Engine) -> None:
    """Add delivery state without replacing or dropping existing reminders."""
    if target_engine.dialect.name != "sqlite":
        return

    inspector = inspect(target_engine)
    if "reminders" not in inspector.get_table_names():
        return

    existing_columns = {
        column["name"] for column in inspector.get_columns("reminders")
    }
    additions = {
        "reminder_key": "VARCHAR(160)",
        "delivery_channel": "VARCHAR(32) NOT NULL DEFAULT 'legacy'",
        "delivery_status": "VARCHAR(16) NOT NULL DEFAULT 'pending'",
        "failure_reason": "TEXT",
        "attempt_count": "INTEGER NOT NULL DEFAULT 0",
        "last_attempt_at": "DATETIME",
        "next_retry_at": "DATETIME",
    }
    quote = target_engine.dialect.identifier_preparer.quote
    try:
        with target_engine.begin() as connection:
            for name, sql_type in additions.items():
                if name not in existing_columns:
                    connection.exec_driver_sql(
                        f"ALTER TABLE {quote('reminders')} "
                        f"ADD COLUMN {quote(name)} {sql_type}"
                    )
            if "delivery_status" not in existing_columns:
                connection.exec_driver_sql(
                    "UPDATE reminders SET delivery_status = CASE status "
                    "WHEN 'sent' THEN 'sent' WHEN 'failed' THEN 'failed' "
                    "WHEN 'cancelled' THEN 'cancelled' ELSE 'pending' END"
                )
            connection.exec_driver_sql(
                f"CREATE UNIQUE INDEX IF NOT EXISTS "
                f"{quote('ix_reminders_reminder_key')} "
                f"ON {quote('reminders')} ({quote('reminder_key')})"
            )
            connection.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS {quote('ix_reminders_retry_due')} "
                f"ON {quote('reminders')} "
                f"({quote('delivery_status')}, {quote('next_retry_at')})"
            )
    except SQLAlchemyError as exc:
        raise sqlite3.DatabaseError("Unable to migrate reminder columns.") from exc


def initialize_database(database_engine: Engine | None = None) -> None:
    """Create the data directory and any missing tables without deleting data."""
    target_engine = database_engine or engine
    try:
        DATA_DIRECTORY.mkdir(parents=True, exist_ok=True)

        # Importing models registers their tables on Base.metadata.
        from backend import models as _models  # noqa: F401

        _migrate_reminder_columns(target_engine)
        Base.metadata.create_all(bind=target_engine)
        _migrate_order_status_constraints(target_engine)
        _migrate_approval_schema(target_engine)
        _migrate_audit_log_columns(target_engine)
    except (OSError, SQLAlchemyError, sqlite3.Error) as exc:
        logger.exception("OrderPilot database initialization failed")
        raise DatabaseInitializationError(
            "Unable to initialize the OrderPilot database. Check application logs for details."
        ) from exc
