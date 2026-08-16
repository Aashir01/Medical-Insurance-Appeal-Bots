"""Database engine, session factory, and the PHI-encrypting column type."""

from __future__ import annotations

import json
from typing import Any, Iterator

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import String, TypeDecorator, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

settings = get_settings()

_connect_args: dict[str, Any] = {}
if settings.database_url.startswith("sqlite"):
    _connect_args["check_same_thread"] = False

engine = create_engine(
    settings.database_url,
    connect_args=_connect_args,
    pool_pre_ping=True,
    future=True,
)

if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - driver glue
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


class Base(DeclarativeBase):
    pass


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# --------------------------------------------------------------------------
# PHI encryption
# --------------------------------------------------------------------------
# Disk-level encryption alone does not protect PHI from an application-level
# read (a leaked read-replica credential, a mis-scoped query). Every column that
# can hold Protected Health Information uses EncryptedText, which encrypts with
# Fernet (AES-128-CBC + HMAC-SHA256) before the value ever reaches the driver.


def _fernet() -> Fernet | None:
    """The current key -- always used for writes."""
    key = get_settings().phi_encryption_key
    if not key:
        return None
    return Fernet(key.encode() if isinstance(key, str) else key)


def _decryption_keys() -> list[Fernet]:
    """Current key first, then retired keys.

    MultiFernet decrypts with any key in the list while encrypting only with the
    first, which is what makes a zero-downtime rotation possible: deploy the new
    key with the old one retained, re-encrypt in the background
    (`scripts/rotate_key.py`), then drop the old key.
    """
    settings = get_settings()
    keys: list[Fernet] = []
    if settings.phi_encryption_key:
        keys.append(Fernet(settings.phi_encryption_key.encode()))
    for old in settings.old_encryption_keys:
        try:
            keys.append(Fernet(old.encode()))
        except (ValueError, TypeError):
            # A malformed retired key must not take down reads for every good one.
            continue
    return keys


class EncryptedText(TypeDecorator):
    """Transparently encrypts/decrypts a text column at the ORM boundary."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        f = _fernet()
        if f is None:
            # Development convenience only. get_settings() refuses to boot in
            # production without a key, so this branch cannot run there.
            return value
        return f.encrypt(value.encode("utf-8")).decode("ascii")

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        keys = _decryption_keys()
        if not keys:
            return value
        raw = value.encode("ascii", errors="ignore")
        for key in keys:
            try:
                return key.decrypt(raw).decode("utf-8")
            except (InvalidToken, ValueError):
                continue
        # Written before any key was configured (plaintext), or encrypted under a
        # key no longer present. Returning the stored value keeps reads working
        # for the former; the latter is a configuration error worth noticing.
        return value


class EncryptedJSON(EncryptedText):
    """Encrypted column holding a JSON-serialisable structure."""

    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return super().process_bind_param(json.dumps(value, sort_keys=True), dialect)

    def process_result_value(self, value, dialect):
        raw = super().process_result_value(value, dialect)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None


def init_db() -> None:
    """Bring the schema up to date.

    Production uses Alembic (`alembic upgrade head`, run at deploy time) -- this
    helper exists so tests and the demo seeder can build a schema in one call.
    It deliberately does NOT run migrations against a non-SQLite database: a web
    process racing its own migrations is how you corrupt a production schema.
    """
    from app import models  # noqa: F401  (register mappers)

    Base.metadata.create_all(bind=engine)


def schema_is_current(connection=None) -> tuple[bool, str]:
    """Whether the database is at the latest Alembic revision.

    Surfaced on /healthz so a half-migrated deploy is visible rather than
    showing up later as a confusing column error.
    """
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import text

    try:
        root = Path(__file__).resolve().parent.parent
        config = Config(str(root / "alembic.ini"))
        config.set_main_option("script_location", str(root / "migrations"))
        head = ScriptDirectory.from_config(config).get_current_head()
    except Exception as exc:  # noqa: BLE001 - reporting only, never fatal
        return False, f"unknown: {type(exc).__name__}"

    # Query the version table directly rather than going through the inspector,
    # whose cached reflection can lag a migration applied on another connection.
    # Callers pass their existing session/connection: opening a second one to the
    # same SQLite file while a request transaction is open can block.
    try:
        if connection is not None:
            current = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar()
        else:
            with engine.connect() as own:
                current = own.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar()
    except Exception:  # noqa: BLE001 - the table simply may not exist yet
        return False, "not managed by alembic"

    return (current == head), f"{current or 'none'} (head {head})"
