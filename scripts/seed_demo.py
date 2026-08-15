#!/usr/bin/env python
"""Load a demo clinic with sample denials so you can click through the product.

    make demo && make run    # then sign in with the printed credentials

All sample data is synthetic. Do not point this at a database holding real PHI.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

os.environ.setdefault("DATABASE_URL", "sqlite:///./demo.db")
os.environ.setdefault("LLM_PROVIDER", "deterministic")
os.environ.setdefault("SESSION_SECRET", "demo-secret-not-for-production")
os.environ.setdefault("PHI_ENCRYPTION_KEY", "")

from sqlalchemy import select  # noqa: E402

from app.db import Base, SessionLocal, engine, init_db  # noqa: E402
from app.models import Appeal, AppealStatus, Clinic, Document, Role, User  # noqa: E402
from app.rag.seed_corpus import seed as seed_corpus  # noqa: E402
from app.security import hash_password  # noqa: E402
from app.services.pipeline import process_appeal  # noqa: E402

DEMO_EMAIL = "demo@clinic.example"
DEMO_PASSWORD = "demo-password-12345"

SAMPLES: list[tuple[str, str]] = [
    (
        "uhc-medical-necessity.txt",
        """\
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

REASON FOR DENIAL: The requested service is not medically necessary based on the
clinical information submitted. Our review found no documentation of failed
conservative therapy of at least six weeks' duration as required by the plan's
coverage criteria. Denial Code: 50

You have the right to appeal this determination. An appeal must be submitted in
writing within 180 days of the date of this notice.

Appeals Fax: 801-555-0199
""",
    ),
    (
        "aetna-prior-auth.txt",
        """\
Aetna
Provider Appeals Unit
PO Box 14020, Lexington, KY 40512

DENIAL OF PAYMENT
Date: 2026-02-24

Patient: Renata Voss
Member ID: W2298471003
Claim Number: AET20260224X9
Provider NPI: 1234567890

Date of Service: 2026-01-30
CPT: 29827
Diagnosis: M75.101
Billed Amount: $8,150.00

Reason for denial: No prior authorization on file for this procedure. Denial
Code: 197. Services requiring precertification that are rendered without an
approved authorization are not eligible for payment.

Appeals must be received within 60 days of this notice.
""",
    ),
    (
        "cigna-timely-filing.txt",
        """\
Cigna Healthcare
National Appeals Organization
PO Box 188011, Chattanooga, TN 37422

CLAIM DENIAL NOTICE
Date: 2026-03-11

Patient: Theo Nakamura
Member ID: U8837120994
Claim Number: CIG2026031177
Provider NPI: 1234567890

Date of Service: 2025-01-15
CPT: 99215
Billed Amount: $410.00

The claim is denied. Reason: submitted after the timely filing limit for this
plan. Denial Code: 29. Claims must be received within 90 days of the date of
service under the participating provider agreement.

You may appeal within 180 days of this notice.
""",
    ),
]


def main() -> None:
    print("Resetting the demo database…")
    Base.metadata.drop_all(bind=engine)
    init_db()

    db = SessionLocal()
    try:
        count = seed_corpus(db, force=True)
        print(f"  loaded {count} shared policy documents")

        clinic = Clinic(
            name="Cascade Family Medicine",
            npi="1234567890",
            address="100 SW Main Street, Suite 400, Portland, OR 97204",
            phone="(503) 555-0142",
            fax="(503) 555-0143",
            monthly_appeal_quota=50,
        )
        db.add(clinic)
        db.flush()

        user = User(
            clinic_id=clinic.id,
            email=DEMO_EMAIL,
            full_name="Dr. Dana Reeves",
            password_hash=hash_password(DEMO_PASSWORD),
            role=Role.admin,
            license_number="MD-99887",
            license_state="OR",
        )
        db.add(user)
        db.flush()

        appeal_ids: list[str] = []
        for filename, body in SAMPLES:
            document = Document(
                clinic_id=clinic.id,
                uploaded_by=user.id,
                filename=filename,
                content_type="text/plain",
                size_bytes=len(body.encode()),
                sha256="demo",
                extracted_text=body,
                extraction_method="plaintext",
            )
            db.add(document)
            db.flush()

            appeal = Appeal(
                clinic_id=clinic.id,
                document_id=document.id,
                created_by=user.id,
                status=AppealStatus.uploaded,
            )
            db.add(appeal)
            db.flush()
            appeal_ids.append(appeal.id)

        db.commit()
    finally:
        db.close()

    print("Running the agent pipeline on each sample denial…")
    for appeal_id in appeal_ids:
        process_appeal(appeal_id)

    db = SessionLocal()
    try:
        for appeal in db.execute(select(Appeal)).scalars():
            print(f"  {appeal.payer_name or 'unknown payer':<24} -> {appeal.status.value}")
    finally:
        db.close()

    print(
        "\nDemo ready.\n"
        f"  DATABASE_URL={os.environ['DATABASE_URL']}\n"
        f"  email:    {DEMO_EMAIL}\n"
        f"  password: {DEMO_PASSWORD}\n\n"
        "Start the server with:\n"
        f"  DATABASE_URL={os.environ['DATABASE_URL']} make run\n"
    )


if __name__ == "__main__":
    main()
