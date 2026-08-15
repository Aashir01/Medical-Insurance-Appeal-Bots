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
    key = get_settings().phi_encryption_key
    if not key:
        return None
    return Fernet(key.encode() if isinstance(key, str) else key)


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
        f = _fernet()
        if f is None:
            return value
        try:
            return f.decrypt(value.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            # Written before a key was configured, or with a rotated-out key.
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
    """Create tables. Small schema, single service -- create_all is sufficient."""
    from app import models  # noqa: F401  (register mappers)

    Base.metadata.create_all(bind=engine)
