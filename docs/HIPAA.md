# HIPAA and compliance notes

This document describes what the codebase does about HIPAA and — more
importantly — what it cannot do for you. **Software does not make an
organisation HIPAA compliant.** Compliance is an organisational programme:
agreements, policies, training, risk analysis, and incident response. This
service is one technical control inside that programme.

Nothing here is legal advice. Have counsel and a security assessor review your
deployment before real Protected Health Information (PHI) is processed.

---

## The short version: what you must do before real PHI touches this

| # | Action | Why |
|---|--------|-----|
| 1 | **Sign a Business Associate Agreement with every downstream vendor** — hosting, database, LLM provider, OCR provider, fax vendor, error tracking, log aggregation. | You become a Business Associate of the practice. Every party you pass PHI to must be under a BAA with you (45 C.F.R. § 164.308(b)). |
| 2 | **Enable zero data retention on your Anthropic organisation** before setting `LLM_PROVIDER=anthropic`. | Denial text is PHI. Under ZDR, inputs and outputs are not retained after the response. This is an account-level setting requested from Anthropic — it is *not* a request parameter, and no code change here can substitute for it. |
| 3 | **Set `PHI_ENCRYPTION_KEY`** and store it in a real secrets manager. | Without it, PHI columns are written in plaintext. The app refuses to boot in production without it. |
| 4 | **Use Postgres with encryption at rest, private networking, and automated backups.** | SQLite is a development convenience only; production config validation rejects it. |
| 5 | **Terminate TLS in front of the app and force HTTPS.** | Session cookies are `Secure` in production and will not be sent over plaintext HTTP. |
| 6 | **Conduct a security risk analysis** (§ 164.308(a)(1)(ii)(A)) and document it. | Required, and the first thing an auditor asks for. |
| 7 | **Write the policies**: sanction policy, workforce clearance, incident response, breach notification, contingency plan, disposal. | Administrative safeguards are the bulk of the rule, and none of them are code. |

---

## What this codebase implements

### Access control — § 164.312(a)(1)
- Argon2id password hashing (`app/security.py`); no password is ever stored or logged.
- Role-based access: `admin`, `clinician`, `staff` (`app/models.py`).
- Unique user identification per person — shared logins defeat the audit trail.
- API keys are hashed with SHA-256 and shown exactly once; they can upload
  denials but can never authorize or browse PHI (`app/deps.py`).
- Account lockout after repeated failed sign-ins.

### Automatic logoff — § 164.312(a)(2)(iii)
- 15-minute idle timeout and a 12-hour absolute session ceiling, both enforced
  server-side inside the signed cookie (`app/security.py`). Configurable.

### Encryption — § 164.312(a)(2)(iv), § 164.312(e)
- **At rest, application level**: every PHI-bearing column uses `EncryptedText` /
  `EncryptedJSON` (Fernet: AES-128-CBC + HMAC-SHA256), so PHI is ciphertext
  before it reaches the driver. A leaked read-replica credential or an
  unencrypted backup yields ciphertext, not patient records.
  Covered columns: `documents.extracted_text`, `appeals.extraction`,
  `appeals.audit_findings`, `appeals.draft_letter`, `appeals.authorized_letter`.
- **At rest, storage level**: your responsibility (encrypted volumes / RDS
  encryption). Use both layers.
- **In transit**: TLS, terminated by your platform. HSTS is set in production.

### Audit controls — § 164.312(b)
- Append-only `audit_logs` table. There is deliberately no update or delete path
  in application code.
- Logged: authentication (success, failure, lockout, logout), every PHI read
  (`appeal.view`), upload, pipeline re-run, authorization, rejection,
  submission, download, user and API-key administration.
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
3. **`app/services/delivery.assert_submittable`** — every submission and
   download path calls this first, so no future caller (cron job, bulk action,
   webhook) can bypass the gate.

The AI drafts and stops. It never advances an appeal to submission on its own.
`tests/test_human_in_the_loop.py` fails the build if any of that regresses.

---

## Where PHI flows

```
practice browser ──TLS──▶ this service ──▶ Postgres (encrypted columns)
                              │
                              ├──▶ Anthropic API        [PHI leaves your infra]
                              │    Requires: BAA + zero data retention
                              │
                              ├──▶ local OCR (tesseract) [stays in your container]
                              │
                              └──▶ policy corpus         [no PHI: public regulatory text]
```

Two deliberate design choices reduce the blast radius:

- **Embeddings are computed locally** (`app/rag/embedding.py`) rather than via a
  hosted embedding API. That removes an entire vendor from the PHI path and one
  more BAA from your list.
- **`LLM_PROVIDER=deterministic`** runs the whole product with no external calls
  at all. Use it for demos, evaluation, and CI — no PHI leaves the process.

If you enable a hosted OCR provider (LlamaParse, Azure Document Intelligence)
for faxed scans, that vendor joins the PHI path and needs its own BAA.

---

## Retention and disposal — § 164.310(d)(2)

`DOCUMENT_RETENTION_DAYS` (default 2555 = 7 years) stamps a `purge_after` date
on each uploaded document. **The stamp is written; the purge job is not
implemented** — retention periods vary by state and by the practice's own record
policy, so the schedule is a decision for the covered entity, not a default this
code should pick. Implement a scheduled job that clears `extracted_text` and the
appeal PHI columns past `purge_after`, and keep the audit rows: audit trails are
retained for 6 years (§ 164.316(b)(2)) independently of the records themselves.

---

## Known gaps to close before production

These are real and deliberate — better to name them than to imply coverage that
does not exist:

- **No MFA.** Add SSO/OIDC or TOTP before handling real PHI at scale.
- **No automated retention purge** (see above).
- **No rate limiting.** Put a WAF or reverse-proxy rate limit in front of
  `/api/auth/login` and the upload endpoint.
- **Open registration.** `POST /api/auth/register` is self-serve; gate it behind
  an invite code or your billing system.
- **Background pipeline runs in-process.** A worker restart mid-run leaves an
  appeal in `processing`. Move to a durable queue (Celery/RQ/Arq) for scale.
- **No breach-detection alerting.** Ship the audit log to a SIEM.
- **Fax delivery is intentionally unimplemented**; wire a BAA-covered vendor.
- **Key rotation.** `EncryptedText` reads through a single key. Rotating means
  re-encrypting existing rows — write that migration before you need it.

---

## Professional liability

The appeal letters are drafts. They are not legal advice, and this software does
not practise medicine or law. The practice's licensed professionals are
responsible for the accuracy of every clinical statement and every submitted
appeal. Carry appropriate professional and cyber liability insurance, and make
the review obligation explicit in your customer contract.
