# Installing the Appeals Console

This is self-hosted software. You run it on infrastructure you control, against
a database you control, with your own model and fax credentials. No patient
data is transmitted to the software vendor, and there is no phone-home, licence
check, or telemetry in this codebase — you can verify that with
`grep -rn "http" app/` and read the handful of results.

That is a deliberate design decision, not a limitation. It means the vendor
never becomes a business associate, so the only HIPAA agreements you need are
the ones you already have with your practices, plus the ones you sign with
*your* infrastructure providers. See [HIPAA.md](HIPAA.md) for who is who.

**Who this is written for:** whoever administers servers at a medical billing
company. It assumes Docker and a Postgres database, and about two hours.

---

## 1. Before you start

Have these in hand:

| Thing | Why | Notes |
|---|---|---|
| A Linux host or container platform | Runs the app | 2 vCPU / 4 GB is comfortable for a few thousand appeals a month |
| Postgres 14+ | System of record | Managed is fine. Encryption at rest, private networking, automated backups |
| A TLS certificate / reverse proxy | Session cookies are `Secure` in production | Caddy, nginx, or your platform's load balancer |
| An Anthropic API key **with zero data retention enabled** | Drafting and extraction | Requested from Anthropic at the organisation level — see §4 |
| A BAA with Anthropic | Denial letters are PHI | Signed by *you*, not by the software vendor |
| *(optional)* A fax account with a BAA | Filing appeals by fax | Documo or SRFax are supported out of the box |
| *(optional)* An SMTP relay | Deadline alerts | Alerts carry no patient data, but treat the relay as in-scope anyway |

You do **not** need: a vector database, a Node build toolchain, Redis, or a
document-intelligence vendor. Those were deliberately designed out.

---

## 2. Get the code and generate secrets

```bash
git clone <your-copy-of-this-repo> appeals && cd appeals
cp .env.example .env
make install          # creates .venv
make keys >> .env     # appends a fresh SESSION_SECRET and PHI_ENCRYPTION_KEY
```

`PHI_ENCRYPTION_KEY` encrypts every PHI-bearing column.

> **Losing this key means losing the data.** It is not recoverable from the
> database, from a backup, or from the vendor. Put it in a secrets manager
> before you go any further, and make sure someone other than you can reach it.

---

## 3. Configure

Edit `.env`. The values that matter on day one:

```bash
ENVIRONMENT=production
DEBUG=false
BASE_URL=https://appeals.yourcompany.example
DATABASE_URL=postgresql+psycopg://user:pass@host:5432/appeals

LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...

MFA_REQUIRED=true          # turn this on before real PHI
REQUIRE_INVITE_CODE=true   # closes self-serve registration
```

The app **refuses to boot** in production if `PHI_ENCRYPTION_KEY` is missing,
`DATABASE_URL` still points at SQLite, `DEBUG` is on, the Anthropic provider is
selected with no key, billing is on with no webhook secret, or a fax provider is
set with no caller id. Misconfiguration fails at startup rather than at the
first patient record.

---

## 4. Zero data retention — do this before the first upload

Denial letters are PHI, and they go to Anthropic's API for extraction and
drafting. Two things must be true before that is lawful:

1. **A signed BAA with Anthropic**, covering your organisation.
2. **Zero data retention enabled on that organisation.** Under ZDR, inputs and
   outputs are not retained after the response is returned.

ZDR is an **account-level setting you request from Anthropic**. It is not a
request parameter, and there is no configuration in this repository that can
substitute for it. Setting `LLM_PROVIDER=anthropic` without it puts PHI into a
retention window you did not agree to.

If you want to evaluate the product before any of that is in place, run
`LLM_PROVIDER=deterministic`. The offline engine is rule-based, makes no network
calls at all, and exercises the entire workflow — upload, review, authorize,
export, outcome. The letters it writes are templated rather than intelligent,
which is the point: it is for evaluating the product, not the model.

---

## 5. Start it

Migrations first, then two processes from the same image, then a cron.

```bash
make migrate           # alembic upgrade head -- before the app starts
docker compose up -d   # web + worker + scheduler + postgres
```

Or without Docker:

```bash
.venv/bin/alembic upgrade head
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000   # web
.venv/bin/python -m app.worker                              # worker
```

**The worker is not optional.** The web process only queues pipeline work. With
no worker running, uploaded denials sit in `uploaded` forever and nothing tells
you — this is the single most common broken install.

Add the sweep to cron, hourly:

```cron
0 * * * * cd /opt/appeals && .venv/bin/python -m app.worker --sweep
```

That is what sends deadline alerts and chases unanswered appeals. Without it a
filing window can close silently, which is the most expensive failure the
product has.

---

## 6. Create the first account

```bash
curl -X POST https://appeals.yourcompany.example/api/auth/register \
  -H 'content-type: application/json' \
  -d '{"clinic_name":"Cascade Orthopedics","admin_full_name":"Dana Reyes",
       "admin_email":"dana@example.com","admin_password":"<16+ chars>"}'
```

Then, in the UI: set a license number on the profile (**required** before anyone
can authorize an appeal), enrol in MFA, and set `REQUIRE_INVITE_CODE=true` so
the next account has to be invited.

Each practice you serve gets its own clinic. Records are scoped by `clinic_id`
throughout, and a cross-tenant read returns 404 rather than 403 so one
practice's data cannot be probed for existence from another's session.

---

## 7. Fax (optional)

Skip this and the product still works: authorized appeals download as a PDF on
practice letterhead for a human to upload to the payer's portal or send from
your existing fax line.

If you want the app to fax directly, bring your own account — the credentials
and the BAA behind them are yours:

```bash
FAX_PROVIDER=documo
FAX_FROM_NUMBER=5035550143
DOCUMO_API_KEY=...
```

Then verify **before** an appeal depends on it:

```bash
make faxcheck                                  # credentials load?
python -m app.services.fax --check --to 15555550123   # sends one real page
```

The two shipped providers were written from each vendor's published API
documentation and have not been exercised against a live account in this
repository — that is exactly what `--check` is for. Adding a third provider is
one class and one `fax.register()` call; see `app/services/fax.py`.

A fax that the vendor rejects returns **502 and leaves the appeal authorized but
unsent**, never silently marked as filed.

---

## 8. Operating it

| Task | Command |
|---|---|
| Apply migrations | `make migrate` |
| Rotate the PHI key | `make rotate` (dry run), then `python scripts/rotate_key.py` |
| Turn on the retention purge | Set `RETENTION_PURGE_ENABLED=true` — read [HIPAA.md](HIPAA.md#retention-and-disposal--164310d2) first |
| Score extraction accuracy | `make eval` |
| Build eval cases from real denials | `make deid IN=inbox OUT=evals/cases` |
| Ask the vendor for help | `make support` — see below |

### Getting support without handing over PHI

Do not send logs, screenshots of the console, or database dumps. Any of those
can carry patient data, and sending them changes your vendor's legal status and
yours.

```bash
make support        # writes support-bundle.json
```

The bundle contains versions, configuration (secrets reported as present/absent,
never as values), schema state, queue health, row counts, and audit *action*
counts. No letters, no names, no document text, no audit detail. It scans itself
before writing and refuses if anything looks like prose. Open it — it is meant
to be readable — then send it.

---

## 9. Upgrading

```bash
git pull
make install
make migrate        # always, before restarting the app
docker compose up -d --build
```

Migrations are forward-only. Take a database snapshot first; `/healthz` reports
`schema_current` so you can confirm the migration actually ran.

---

## 10. Verifying the privacy claims yourself

You should not take any of the above on trust. These are quick:

```bash
# Every URL in the application code. The hits are: two fax vendor base URLs
# (used only if you set FAX_PROVIDER), your own BASE_URL, regulatory citations
# in the seeded policy corpus (text, never fetched), and doc comments.
# Anthropic is reached through the official SDK and your SMTP relay through the
# host you configure -- both are egress you opted into. Nothing else.
grep -rn --include='*.py' "https\?://" app/

# PHI really is encrypted at rest, not just described as such.
.venv/bin/python -m pytest tests/test_security.py -k encrypt -v

# The support bundle really is free of patient data.
.venv/bin/python -m pytest tests/test_support_bundle.py -v

# A licensed human really is required before anything is sent.
.venv/bin/python -m pytest tests/test_human_in_the_loop.py -v
```

The last one is the important one. It fails the build if an appeal can be
submitted, downloaded, or faxed without a licensed clinician having explicitly
authorized that exact text.
