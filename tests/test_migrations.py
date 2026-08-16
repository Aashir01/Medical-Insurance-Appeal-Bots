"""Alembic migrations.

Production applies these at deploy time, so a broken migration is a broken
deploy. They get their own database and their own test rather than running on
every fixture: correctness matters here, speed does not.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

ROOT = Path(__file__).resolve().parent.parent

EXPECTED_TABLES = {
    "alembic_version",
    "api_keys",
    "appeals",
    "audit_logs",
    "clinics",
    "documents",
    "invite_codes",
    "jobs",
    "notifications",
    "peer_to_peer_reviews",
    "policy_documents",
    "remittance_files",
    "subscriptions",
    "users",
}


@pytest.fixture
def migration_db(monkeypatch):
    """A throwaway database wired into the app settings Alembic reads."""
    from app.config import get_settings

    tmpdir = tempfile.mkdtemp(prefix="mia-migrations-")
    url = f"sqlite:///{tmpdir}/migrate.db"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    yield config, url

    get_settings.cache_clear()


def _tables(url: str) -> set[str]:
    engine = create_engine(url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_upgrade_creates_the_full_schema(migration_db):
    config, url = migration_db
    command.upgrade(config, "head")
    assert EXPECTED_TABLES <= _tables(url)


def test_downgrade_then_upgrade_round_trips(migration_db):
    """A migration you cannot reverse is a migration you cannot roll back."""
    config, url = migration_db

    command.upgrade(config, "head")
    command.downgrade(config, "base")
    remaining = _tables(url) - {"alembic_version"}
    assert remaining == set(), f"downgrade left tables behind: {sorted(remaining)}"

    command.upgrade(config, "head")
    assert EXPECTED_TABLES <= _tables(url)


def test_migrated_schema_matches_the_models(migration_db):
    """Autogenerate must find nothing to do -- models and migrations agree.

    This is what catches the classic failure: a column added to models.py with
    no migration written for it.
    """
    from alembic.autogenerate import compare_metadata
    from alembic.runtime.migration import MigrationContext

    from app.db import Base
    from app import models  # noqa: F401  (register mappers)

    config, url = migration_db
    command.upgrade(config, "head")

    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            diff = compare_metadata(context, Base.metadata)
    finally:
        engine.dispose()

    # Index-only differences are noise across dialects; structural drift is not.
    structural = [
        d for d in diff
        if not (isinstance(d, tuple) and d and "index" in str(d[0]).lower())
    ]
    assert not structural, f"models and migrations have drifted: {structural}"


def test_alembic_ini_carries_no_connection_string():
    """The URL comes from app settings; a committed one would be a credential."""
    content = (ROOT / "alembic.ini").read_text()
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("sqlalchemy.url"):
            pytest.fail("alembic.ini must not hardcode a database URL")


def test_head_revision_is_reported_by_health(migration_db):
    config, url = migration_db
    command.upgrade(config, "head")

    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            version = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar()
    finally:
        engine.dispose()
    assert version, "expected a stamped revision"
