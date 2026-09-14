# HIPAA and compliance notes

This document describes what the codebase does about HIPAA and — more
importantly — what it cannot do for you. **Software does not make an
organisation HIPAA compliant.** Compliance is an organisational programme:
agreements, policies, training, risk analysis, and incident response. This
service is one technical control inside that programme.

Nothing here is legal advice. Have counsel and a security assessor review your
deployment before real Protected Health Information (PHI) is processed.

---

## Who is who

This is **self-hosted software**. That changes the legal picture more than any
technical control in this document, so it belongs first.

| Party | Role | Agreements they sign |
|---|---|---|
| The medical practice | **Covered entity** | — |
| The billing company running this install | **Business associate** of the practice | BAA with each practice; BAA with each of *its* downstream vendors |
| Anthropic, your host, your database, your fax and mail vendors | **Subcontractors** of the billing company | BAA with the billing company |
| Whoever wrote this software | **Not a business associate** — see below | A software licence, not a BAA |

A software vendor that licenses code and never accesses PHI is not a business
associate. That is the whole reason this ships as something you install rather
than something you log into: the operator holds the database, the encryption
key, the model credentials, and the fax account, and the vendor holds none of
them.

**The position is conditional, and the condition is access.** It survives only
while the vendor never receives PHI. It ends the first time someone emails a log
file, shares a screen showing a patient record, restores a production database
into a debugging session, or grants a support engineer a login. If any of that
is going to happen, the vendor *is* a business associate and needs a BAA — the
"conduit exception" does not cover software vendors with access to data.

`scripts/support_bundle.py` exists to keep the condition true: it produces
diagnostics with configuration, versions, queue health, and counts, and refuses
to write anything that reads as prose. `tests/test_support_bundle.py` seeds a
database with realistic patient data and fails the build if any of it appears in
a bundle. Send that; never send logs.

There is no telemetry, licence check, or phone-home in this codebase.
`docs/INSTALL.md` §10 lists the commands to verify that rather than take it on
trust.

---

## The short version: what you must do before real PHI touches this

| # | Action | Why |
|---|--------|-----|
| 1 | **Sign a Business Associate Agreement with every downstream vendor you pass PHI to** — hosting, database, LLM provider, OCR provider, fax vendor, mail relay, error tracking, log aggregation. | You are a Business Associate of the practice, so every subcontractor you hand PHI to needs a BAA with you (45 C.F.R. § 164.308(b)). Stripe is the exception — it never receives PHI (see *Where PHI flows*). The software vendor is not on this list, and keeping it that way is covered under *Who is who*. |
| 2 | **Enable zero data retention on your Anthropic organisation** before setting `LLM_PROVIDER=anthropic`. | Denial text is PHI. Under ZDR, inputs and outputs are not retained after the response. This is an account-level setting requested from Anthropic — it is *not* a request parameter, and no code change here can substitute for it. |
| 3 | **Set `PHI_ENCRYPTION_KEY`** and store it in a real secrets manager. | Without it, PHI columns are written in plaintext. The app refuses to boot in production without it. |
| 4 | **Use Postgres with encryption at rest, private networking, and automated backups.** | SQLite is a development convenience only; production config validation rejects it. |
| 5 | **Terminate TLS in front of the app and force HTTPS.** | Session cookies are `Secure` in production and will not be sent over plaintext HTTP. |
| 6 | **Set `MFA_REQUIRED=true`** and have every user enrol. | A stolen password should not be sufficient to reach PHI. The control is implemented; leaving it off is a choice. |
| 7 | **Set `REQUIRE_INVITE_CODE=true`** once you are past self-serve pilots. | Otherwise anyone on the internet can create a tenant inside your BAA'd infrastructure. |
| 8 | **Run the migrations, a worker, and the sweep cron** — `make migrate`, `python -m app.worker`, and `python -m app.worker --sweep`. | Without the worker nothing is processed; without the sweep, deadline alerts and the retention purge never fire. |
| 9 | **Decide your retention schedule** and only then set `RETENTION_PURGE_ENABLED=true`. | The purge is irreversible and off by default — see Retention below. |
| 10 | **Conduct a security risk analysis** (§ 164.308(a)(1)(ii)(A)) and document it. | Required, and the first thing an auditor asks for. |
| 11 | **Write the policies**: sanction policy, workforce clearance, incident response, breach notification, contingency plan, disposal. | Administrative safeguards are the bulk of the rule, and none of them are code. |

---

## What this codebase implements

### Access control — § 164.312(a)(1)
- Argon2id password hashing (`app/security.py`); no password is ever stored or logged.
- Role-based access: `admin`, `clinician`, `staff` (`app/models.py`).
- Unique user identification per person — shared logins defeat the audit trail.
- API keys are hashed with SHA-256 and shown exactly once; they can upload
  denials but can never authorize or browse PHI (`app/deps.py`).
- Account lockout after repeated failed sign-ins, plus per-IP rate limiting on
  login and per-clinic rate limiting on upload (`app/services/ratelimit.py`).
- Registration can be gated behind single-use invite codes
  (`REQUIRE_INVITE_CODE=true`), so the self-serve path closes once you have
  customers.

### Multi-factor authentication — § 164.312(d), § 164.308(a)(5)(ii)(D)
- TOTP (RFC 6238) enrolment with a QR-provisioning URI, plus ten single-use
  backup codes that are stored **hashed**, not in the clear (`app/services/mfa.py`).
- The TOTP secret itself is an encrypted column, so a database read does not
  hand over a second factor.
- `MFA_REQUIRED=true` blocks every PHI route until the user has enrolled —
  enable it before real PHI. Enrolment, confirmation, and disablement are all
  audited.

### Automatic logoff — § 164.312(a)(2)(iii)
- 15-minute idle timeout and a 12-hour absolute session ceiling, both enforced
  server-side inside the signed cookie (`app/security.py`). Configurable.

### Encryption — § 164.312(a)(2)(iv), § 164.312(e)
- **At rest, application level**: every PHI-bearing column uses `EncryptedText` /
  `EncryptedJSON` (Fernet: AES-128-CBC + HMAC-SHA256), so PHI is ciphertext
  before it reaches the driver. A leaked read-replica credential or an
  unencrypted backup yields ciphertext, not patient records.
  Covered columns: `documents.extracted_text`, `appeals.extraction`,
  `appeals.audit_findings`, `appeals.draft_letter`, `appeals.authorized_letter`,
  `appeals.outcome_notes`, `peer_to_peer_reviews.notes`, `users.totp_secret`,
  `users.backup_code_hashes`.
- **Key rotation is supported**: `PHI_ENCRYPTION_KEY` encrypts new writes while
  every key in `PHI_ENCRYPTION_KEYS_OLD` can still decrypt, so a rotation is a
  rolling deploy rather than an outage. `scripts/rotate_key.py` re-encrypts
  existing rows (`--dry-run` first); the four-step procedure is documented at
  the top of that script.
- **At rest, storage level**: your responsibility (encrypted volumes / RDS
  encryption). Use both layers.
- **In transit**: TLS, terminated by your platform. HSTS is set in production.

### Audit controls — § 164.312(b)
- Append-only `audit_logs` table. There is deliberately no update or delete path
  in application code.
- Logged: authentication (success, failure, lockout, logout), MFA enrolment and
  disablement, every PHI read (`appeal.view`), upload, remittance import,
  pipeline re-run, authorization, rejection, submission, download, recorded
  outcome, peer-to-peer activity, retention purge, user, invite, and API-key
  administration.
- Audit metadata is scrubbed of PHI before it is written (`app/audit.py`), and a
  test asserts that patient identifiers never appear in the trail.
- Exposed to clinic admins only, scoped to their own clinic, at `GET /api/audit`.

### Minimum necessary — § 164.502(b)
- List views return patient **initials**, never full names.
- The retrieval query built for policy search deliberately excludes patient
  identifiers (`app/rag/store.build_query`) — they would not improve retrieval
  and would spread PHI further.
- Error responses never echo internal exception text, which can contain document
  content (`app/main.py`).

### Integrity — § 164.312(c)
- Uploaded documents are hashed (SHA-256) at ingest.
- The authorized letter is stored separately from the draft and is immutable
  once authorized; the authorization audit entry records a SHA-256 of the exact
  approved text.

### Person or entity authentication — § 164.312(d)
- Session-cookie authentication for humans, API keys for machines, with
  different capabilities for each.

### Multi-tenancy
- Every PHI table carries `clinic_id`; every query is scoped through the
  authenticated principal. Cross-tenant access returns **404, not 403**, so the
  existence of another practice's records cannot be probed. Enforced by tests in
  `tests/test_security.py`.

---

## The human-in-the-loop rule

This is a clinical and legal control, not a UX preference, and it is enforced in
three independent places:

1. **`app/deps.require_authorizer`** — only a `clinician` or `admin` with a
   license number on file may reach the authorize endpoint.
2. **`app/routers/appeals.authorize`** — requires an explicit attestation and an
   appeal in `needs_review`, and freezes the reviewer's exact text.
3. **`app/services/delivery.assert_submittable`** — every submission, text
   download, and PDF render path calls this first, so no future caller (cron
   job, bulk action, webhook) can bypass the gate.

The AI drafts and stops. It never advances an appeal to submission on its own.
`tests/test_human_in_the_loop.py` fails the build if any of that regresses.

The bulk intake paths do not weaken this. A batch upload and an X12 835
remittance import both open ordinary appeals that stop in `needs_review`; a
remittance covering forty denied claims produces forty drafts and zero
submissions until a licensed human authorizes each one. The background worker
runs the pipeline, never the gate — no job kind exists that can authorize,
submit, or fax.

---

## Where PHI flows

```
practice browser ──TLS──▶ this service ──▶ Postgres (encrypted columns)
                              │              └── job queue lives here too
                              │
                              ├──▶ Anthropic API        [PHI leaves your infra]
                              │    Requires: BAA + zero data retention
                              │
                              ├──▶ local OCR (tesseract) [stays in your container]
                              │
                              ├──▶ fax vendor            [PHI: the appeal letter]
                              │    Requires: BAA. Optional -- unset by default
                              │
                              ├──▶ SMTP relay            [no PHI in alert bodies,
                              │                           but still needs a BAA]
                              │
                              ├──▶ Stripe                [no PHI: billing counts only]
                              │
                              └──▶ policy corpus         [no PHI: public regulatory text]
```

The fax vendor is squarely **on** the PHI path when you enable it: an appeal
letter names the patient, the claim, and the clinical argument. It is unset by
default, needs a BAA, and the credentials are the operator's. What it does not
receive is metadata it has no use for — the job subject is the internal appeal
reference, deliberately not the claim number, so the vendor's own logs are not a
second place PHI comes to rest.

The other two vendors are deliberately kept off the PHI path, but read the
caveats:

- **SMTP.** Deadline and follow-up alerts carry a payer name, an amount, a
  deadline, and an appeal link — no patient names, no clinical detail
  (`app/services/notifications.py`). That is designed to stay under the
  threshold, but the recipient list is practice staff and the mere association
  of a practice with a claim can be identifying in a small speciality clinic.
  Treat your mail relay as in-scope and get the BAA. With `SMTP_HOST` unset,
  alerts are logged instead of sent and no vendor is involved at all.
- **Stripe.** Sees a clinic name, an email, and appeal *counts* for metering —
  never a patient, a claim, or a letter. Card data never touches this service;
  Checkout and the billing portal are hosted by Stripe. Webhook signatures are
  verified, and the app refuses to boot with billing enabled and no webhook
  secret.

Two deliberate design choices reduce the blast radius:

- **Embeddings are computed locally** (`app/rag/embedding.py`) rather than via a
  hosted embedding API. That removes an entire vendor from the PHI path and one
  more BAA from your list.
- **`LLM_PROVIDER=deterministic`** runs the whole product with no external calls
  at all. Use it for demos, evaluation, and CI — no PHI leaves the process.

If you enable a hosted OCR provider (LlamaParse, Azure Document Intelligence)
for faxed scans, that vendor joins the PHI path and needs its own BAA.

---

## De-identification — § 164.514(b)

Improving the extractor means scoring it against real denials, and real denials
are PHI. `scripts/deidentify.py` does the mechanical part of Safe Harbor: it
finds the 18 identifier classes and replaces each with a realistic surrogate of
the same shape, consistently within a document.

Surrogates rather than blackout, deliberately. A letter with `[REDACTED]` where
the claim number was cannot score an extractor whose job is finding claim
numbers, so the eval would be worthless and nobody would run it. Clinical
content — CPT, ICD, denial codes, amounts, the payer's name — is preserved,
because Safe Harbor removes identifiers, not diagnoses.

**Two things this is not.** It is not a determination that a document is
de-identified: a regex does not understand a free-text note that names a
patient's employer, so every output must be read by a human before it leaves
your environment (`--report` prints exactly what was replaced). And `--shift-dates`,
which moves dates by a per-document offset so filing-window intervals survive,
is **not** Safe Harbor — date shifting needs an expert determination under
§ 164.514(b)(1) or a data use agreement. The default reduces dates to the year.

If you are negotiating for pilot data, negotiate for de-identified letters and
run this at the practice's side of the boundary, not yours.

---

## Retention and disposal — § 164.310(d)(2)

`DOCUMENT_RETENTION_DAYS` (default 2555 = 7 years) stamps a `purge_after` date
on each uploaded document. The purge itself runs as the `sweep.retention_purge`
job (`app/services/maintenance.py`): it clears `extracted_text` on expired
documents and the PHI columns on their appeals — extraction, findings, drafts,
authorized letters, outcome notes — while leaving the row, its identifiers, and
its money fields intact so the ROI history survives the record.

**It is off by default** (`RETENTION_PURGE_ENABLED=false`). Retention periods
vary by state and by the practice's own record policy, and irreversibly
destroying clinical records is a decision for the covered entity, not a default
this code should make. Turn it on deliberately, after you have set
`DOCUMENT_RETENTION_DAYS` to your actual policy and confirmed your backups
follow the same schedule — a purge that leaves PHI in seven years of nightly
snapshots has not purged anything.

Two things are deliberately never purged:

- **Audit rows**, which are retained for 6 years (§ 164.316(b)(2)) independently
  of the records they describe.
- **Appeals that are still open.** An unresolved appeal past its retention date
  is a data-governance problem, not a delete target; the sweep skips it and
  leaves it for a human.

Run the sweep from cron, hourly or nightly:

```bash
python -m app.worker --sweep     # deadlines + follow-ups + retention purge
```

---

## Known gaps to close before production

These are real and deliberate — better to name them than to imply coverage that
does not exist:

- **No breach-detection alerting.** The audit trail is written but nothing
  watches it. Ship it to a SIEM and alert on the patterns that matter: bulk
  `appeal.view` from one session, authorization outside business hours, a
  dormant API key waking up.
- **No SSO/OIDC.** TOTP MFA is implemented, but a practice that already runs
  Okta or Entra will want federated identity and central de-provisioning.
  Today, off-boarding is a manual `deactivate` call.
- **Rate limiting is in-process.** Counters live in the app's memory, so each
  instance limits independently and a restart clears them. That is enough to
  blunt credential stuffing against a single box; it is not a WAF. Put a real
  one in front of `/api/auth/login` before you are worth attacking.
- **Payer portal submission is not automated**, by design — each payer needs its
  own credentials and terms of use, and scripted portal access often violates
  them. The authorized PDF is produced for a human to file.
- **No customer-facing data export or deletion tooling.** A practice that leaves
  is entitled to its records; today that is a manual database job.
- **Backups are the platform's, not the app's.** Nothing here verifies that your
  Postgres snapshots are encrypted, restorable, or purged on the same schedule
  as the retention sweep. Test a restore before you need one.

- **The shipped fax providers are unverified against a live account.** Both
  were written from published vendor documentation. Run
  `python -m app.services.fax --check --to <number>` before an appeal depends
  on one; a wrong field name would otherwise surface as a failed filing.

**Closed since the first release**, and where to verify each: MFA
(`app/services/mfa.py`), automated retention purge
(`app/services/maintenance.py`), login and upload rate limiting
(`app/services/ratelimit.py`), invite-gated registration
(`app/routers/auth.py`), durable out-of-process job queue
(`app/services/jobs.py`, `app/worker.py`), multi-key rotation
(`app/db.py`, `scripts/rotate_key.py`), fax delivery
(`app/services/fax.py`), de-identification (`scripts/deidentify.py`), and
PHI-free support diagnostics (`scripts/support_bundle.py`).
`tests/test_infrastructure.py`, `tests/test_fax.py`,
`tests/test_deidentify.py`, and `tests/test_support_bundle.py` cover them.

---

## Professional liability

The appeal letters are drafts. They are not legal advice, and this software does
not practise medicine or law. The practice's licensed professionals are
responsible for the accuracy of every clinical statement and every submitted
appeal. Carry appropriate professional and cyber liability insurance, and make
the review obligation explicit in your customer contract.
