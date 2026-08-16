#!/usr/bin/env python
"""Re-encrypt PHI columns under a new Fernet key.

Zero-downtime rotation:

  1. Generate a new key.
  2. Deploy with PHI_ENCRYPTION_KEY=<new> and PHI_ENCRYPTION_KEYS_OLD=<old>.
     Reads work immediately (any listed key can decrypt); new writes use the new
     key.
  3. Run this script to re-encrypt existing rows.
  4. Deploy again with PHI_ENCRYPTION_KEYS_OLD removed.

Step 4 is what actually retires the old key -- until then it is still able to
decrypt your data. Do not skip it, and do not delete the old key before step 3
completes.

    python scripts/rotate_key.py --dry-run
    python scripts/rotate_key.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import Appeal, Document, User  # noqa: E402

#: model -> encrypted attributes. Keep in step with models.py.
ENCRYPTED_COLUMNS = {
    Document: ("extracted_text",),
    Appeal: ("extraction", "audit_findings", "draft_letter", "authorized_letter", "outcome_notes"),
    User: ("totp_secret", "backup_code_hashes"),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-encrypt PHI under the current key")
    parser.add_argument("--dry-run", action="store_true", help="Report only")
    parser.add_argument("--batch", type=int, default=500, help="Rows per commit")
    args = parser.parse_args(argv)

    settings = get_settings()
    if not settings.phi_encryption_key:
        print("PHI_ENCRYPTION_KEY is not set -- nothing to rotate to.")
        return 1
    if not settings.old_encryption_keys:
        print(
            "PHI_ENCRYPTION_KEYS_OLD is empty. If you have already rotated, there is\n"
            "nothing to do. If you have not, set it to the previous key first --\n"
            "otherwise rows written under the old key become unreadable."
        )
        return 1

    print(f"Current key: ...{settings.phi_encryption_key[-6:]}")
    print(f"Retired keys: {len(settings.old_encryption_keys)}")
    if args.dry_run:
        print("\nDRY RUN -- no writes will be made.\n")

    total = 0
    db = SessionLocal()
    try:
        for model, columns in ENCRYPTED_COLUMNS.items():
            rows = db.execute(select(model)).scalars().all()
            touched = 0
            for row in rows:
                # Reading decrypts under whichever key works; writing the same
                # value back re-encrypts it under the current key. The ORM does
                # the work -- this is deliberately not raw SQL.
                dirty = False
                for column in columns:
                    value = getattr(row, column)
                    if value is None:
                        continue
                    setattr(row, column, value)
                    dirty = True
                if dirty:
                    touched += 1
                if touched and touched % args.batch == 0 and not args.dry_run:
                    db.commit()

            if args.dry_run:
                db.rollback()
            else:
                db.commit()
            print(f"  {model.__tablename__:<20} {touched} row(s) re-encrypted")
            total += touched
    finally:
        db.close()

    print(f"\n{'Would re-encrypt' if args.dry_run else 'Re-encrypted'} {total} row(s).")
    if not args.dry_run:
        print("Now redeploy WITHOUT PHI_ENCRYPTION_KEYS_OLD to retire the old key.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
