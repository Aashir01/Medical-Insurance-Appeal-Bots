"""Test fixtures.

Every test runs against a throwaway SQLite file with PHI encryption switched on,
using the deterministic (offline) LLM provider -- no network, no API key, and no
PHI leaving the process.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

# Environment must be configured before app modules read settings at import time.
#
# This block is guarded because this file is imported twice: once by pytest as
# `conftest`, and again as `tests.conftest` when a test module does
# `from tests.conftest import ...`. Without the guard the second import minted a
# second temp directory and repointed DATABASE_URL, so Alembic migrated one
# database while the app used another -- and the schema looked mysteriously
# absent.
if not os.environ.get("MIA_TEST_ENV_READY"):
    _TMPDIR = tempfile.mkdtemp(prefix="mia-tests-")
    os.environ.update(
        {
            "ENVIRONMENT": "test",
            "DATABASE_URL": f"sqlite:///{_TMPDIR}/test.db",
            "PHI_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "SESSION_SECRET": "test-secret-not-for-production",
            "LLM_PROVIDER": "deterministic",
            "DEBUG": "false",
            "MIA_TEST_ENV_READY": "1",
        }
    )

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import Base, engine  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services import ratelimit  # noqa: E402

FIXTURE_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session", autouse=True)
def _settings_cache_cleared():
    get_settings.cache_clear()
    yield


@pytest.fixture
def database():
    """A clean schema. Use directly for tests that need no HTTP client.

    Built with create_all (fast) and then stamped at the Alembic head so
    `schema_is_current()` reports honestly. The migrations themselves are
    exercised end-to-end in tests/test_migrations.py against their own database
    -- running them per test costs seconds and buys nothing.
    """
    Base.metadata.drop_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
    Base.metadata.create_all(bind=engine)
    engine.dispose()
    _alembic("stamp", "head")
    engine.dispose()

    ratelimit.reset()
    yield
    Base.metadata.drop_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS alembic_version"))


@pytest.fixture
def client(database):
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client


def _alembic(*args: str) -> None:
    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parent.parent
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes["configure_logger"] = False
    getattr(command, args[0])(config, *args[1:])


def run_jobs(limit: int = 50) -> int:
    """Drain the background queue -- the test-side equivalent of the worker."""
    from app.db import SessionLocal
    from app.services.jobs import drain

    with SessionLocal() as db:
        return drain(db, limit=limit)


ADMIN = {
    "clinic_name": "Cascade Family Medicine",
    "admin_email": "admin@cascade.example",
    "admin_full_name": "Dana Reeves",
    "admin_password": "correct-horse-battery-1",
    "npi": "1234567890",
    "fax": "555-0100",
    "address": "100 Main St, Portland, OR 97205",
}


@pytest.fixture
def admin_client(client):
    """A logged-in admin. Admins hold a license number, so they may authorize."""
    response = client.post("/api/auth/register", json=ADMIN)
    assert response.status_code == 201, response.text
    # Give the bootstrap admin a license so authorization tests can use them.
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import User

    db = SessionLocal()
    try:
        user = db.execute(
            select(User).where(User.email == ADMIN["admin_email"])
        ).scalars().one()
        user.license_number = "MD-99887"
        user.license_state = "OR"
        db.commit()
    finally:
        db.close()
    return client


@pytest.fixture
def staff_client(client):
    """A second TestClient signed in as unlicensed staff at the same clinic."""
    client.post("/api/auth/register", json=ADMIN)
    created = client.post(
        "/api/auth/users",
        json={
            "email": "billing@cascade.example",
            "full_name": "Sam Ortiz",
            "password": "another-long-password-2",
            "role": "staff",
        },
    )
    assert created.status_code == 201, created.text

    from app.main import create_app as _create

    staff = TestClient(_create())
    login = staff.post(
        "/api/auth/login",
        json={"email": "billing@cascade.example", "password": "another-long-password-2"},
    )
    assert login.status_code == 200, login.text
    return staff


DENIAL_LETTER = """\
UnitedHealthcare
Appeals and Grievances Department
PO Box 30432, Salt Lake City, UT 84130

NOTICE OF ADVERSE BENEFIT DETERMINATION

Date: 2026-03-02

Patient: Marcus Ellery
Member ID: UHC884120397
Group Number: GRP44821
Claim Number: CLM2026030418
Provider NPI: 1234567890

Date of Service: 2026-02-11
CPT: 64483
Diagnosis: M54.16
Billed Amount: $2,480.00

REASON FOR DENIAL: The requested service is not medically necessary based on
the clinical information submitted. Our review found no documentation of failed
conservative therapy of at least six weeks' duration as required by the plan's
coverage criteria. Denial Code: 50

You have the right to appeal this determination. An appeal must be submitted in
writing within 180 days of the date of this notice.

Appeals Fax: 801-555-0199
"""


@pytest.fixture
def denial_bytes() -> bytes:
    return DENIAL_LETTER.encode("utf-8")


def upload_denial(test_client, content: bytes | None = None, filename: str = "denial.txt"):
    """Upload a denial and run the queued pipeline job to completion."""
    response = test_client.post(
        "/api/appeals",
        files={"file": (filename, content or DENIAL_LETTER.encode("utf-8"), "text/plain")},
    )
    assert response.status_code == 201, response.text
    appeal_id = response.json()["id"]
    # The pipeline is queued, not inline -- run it the way the worker would.
    run_jobs()
    return test_client.get(f"/api/appeals/{appeal_id}").json()
