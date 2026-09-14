# Medical Insurance Appeals Bot

Reads insurance denial letters, drafts legally grounded appeals, hands them to a
licensed human for review, and tracks what the payer did about it. The AI never
sends anything on its own.

```
[Denial: PDF / fax / image / X12 835 remittance]
          │
          ▼
[Agent 1 — Extract]   OCR + structured extraction: claim, codes, payer, deadline
          │
          ▼
[Deadline resolver]   Text like "180 days from this notice" → a real date
          │
          ▼
[Agent 2 — Review]    Is this filable? Missing fields, deadline risk, best angle
          │           └── blocking gaps → stop, hand back a to-do list
          ▼
[Retrieval]           Cosine search over federal authority + your payer policies
          │
          ▼
[Agent 3 — Draft]     Formal appeal letter, citing only retrieved authority,
          │           informed by your own win/loss history with this payer
          ▼
[Human-in-the-loop]   Clinician reviews side-by-side, edits, attests, authorizes
          │
          ▼
[Submit]              PDF on practice letterhead for the payer portal / fax
          │
          ▼
[Outcome]             Won / partially paid / upheld → ROI report + payer playbook
```

Built as a single deployable FastAPI service: one image, no build step for the
frontend, Postgres for storage. It runs as **two processes from the same image**
— a web process and a worker (see below).

**It is self-hosted, and that is a product decision rather than a packaging
one.** You run it on your infrastructure, against your database, with your own
model and fax credentials. There is no telemetry, licence check, or phone-home.
PHI never reaches whoever wrote the software, which means they are not a
business associate and there is no BAA to negotiate with them — the agreements
you need are the ones you already have with your practices, plus the ones you
sign with your own infrastructure providers. [`docs/HIPAA.md`](docs/HIPAA.md)
opens with who is who, and [`docs/INSTALL.md`](docs/INSTALL.md) §10 lists the
commands to verify the claim rather than take it on trust.

---

## Quick start (60 seconds, no API key)

```bash
make install          # create .venv, install dependencies
make demo             # reset a demo DB, load 3 sample denials, run the pipeline
DATABASE_URL=sqlite:///./demo.db make run
```

Open http://localhost:8000 and sign in with `demo@clinic.example` /
`demo-password-12345`.

That runs on the **deterministic offline engine** — rule-based, no network, no
API key, no PHI leaving the process. It exists so you can evaluate the whole
product (upload → review → authorize → export → outcome) before signing a BAA.
The letters it writes are templated, not intelligent; switch to Claude for real
drafting.

### Enabling Claude

```bash
cp .env.example .env
make keys >> .env        # generates SESSION_SECRET and PHI_ENCRYPTION_KEY
# then edit .env:
#   LLM_PROVIDER=anthropic
#   ANTHROPIC_API_KEY=sk-ant-...
make run
```

Drafting uses **Claude Opus 5** (`claude-opus-5`) with adaptive thinking.
Extraction and review are routed to `claude-sonnet-5` through the
structured-outputs API (`messages.parse`), so those agents return
schema-validated objects rather than prose that needs regex-scraping — and the
cheap model does the cheap work. The stable system prefix is prompt-cached.
Both routes are configurable (`ANTHROPIC_MODEL_EXTRACT`, `ANTHROPIC_MODEL_DRAFT`).

> **Before you point this at real patients:** read [`docs/HIPAA.md`](docs/HIPAA.md).
> You need a BAA with Anthropic and zero data retention enabled on your
> organisation. Denial letters are PHI.

---

## Running it properly

Full instructions, written for whoever administers servers at a billing
company, are in [`docs/INSTALL.md`](docs/INSTALL.md). The short version:

**Two processes, one image.** The web process only *queues* pipeline work; a
worker executes it. Without a worker running, uploads sit in `uploaded` forever.

```bash
make migrate          # alembic upgrade head -- run before the app starts
make run              # web  : uvicorn app.main:app
make worker           # worker: python -m app.worker
```

Plus a scheduled sweep — deadline alerts, payer follow-ups, retention purge —
on a cron, hourly is plenty:

```bash
make sweep            # python -m app.worker --sweep
```

```bash
make test             # 153 tests, fully offline
make eval             # score extraction accuracy against labelled cases
make docker           # app + worker + Postgres via docker compose
make help             # everything else
```

Deployment blueprints are included for **Fly.io** (`fly.toml`) and **Render**
(`render.yaml`). Both declare the web process, the worker process, and run
migrations as a release step. Render's blueprint includes the sweep cron
outright; Fly has no cron stanza, so `fly.toml` documents the one
`fly machine run --schedule hourly` command that creates it. Both platforms
offer a BAA on paid plans — execute it first.

```bash
fly launch --no-deploy
fly secrets set SESSION_SECRET=... PHI_ENCRYPTION_KEY=... ANTHROPIC_API_KEY=...
fly postgres create && fly postgres attach <db>
fly deploy
```

The app refuses to start in production if `PHI_ENCRYPTION_KEY` is missing,
`DATABASE_URL` still points at SQLite, `DEBUG` is on, the Anthropic provider is
selected without a key, or billing is enabled without a webhook secret.
Misconfiguration fails at boot, not at the first patient record.

### Schema migrations

Alembic owns the schema (`migrations/`). `make migrate` before every deploy;
`/healthz` reports `schema_current` so a rolling deploy that skipped it is
visible. Liveness deliberately stays `ok` during a migration window — a probe
that fails mid-migration would kill the pod that is waiting for it.

---

## The part that matters: human-in-the-loop

The product's liability position depends on one rule — **a licensed human
authorizes every appeal before it leaves the building** — so it is enforced in
three independent layers rather than in the UI:

| Layer | File | Guarantee |
|---|---|---|
| Role gate | `app/deps.py` | Only `clinician`/`admin` **with a license number on file** can reach the authorize endpoint. API keys never can. |
| Authorization | `app/routers/appeals.py` | Requires an explicit attestation, an appeal in `needs_review`, and freezes the reviewer's exact final text — edits included. |
| Delivery gate | `app/services/delivery.py` | Every submit, download, and **PDF render** path calls `assert_submittable()` first, so no future caller can route around it. |

`tests/test_human_in_the_loop.py` fails the build if any of that regresses:
unauthorized appeals can't be submitted or downloaded, unlicensed staff can't
authorize, rejection revokes a prior authorization, an authorized letter can't be
silently redrafted, and an unconfigured fax channel fails loudly instead of
silently succeeding. The rule holds for the bulk paths too — an 835 remittance
import opens one appeal per denied claim and every one of them stops at the same
gate.

---

## Architecture

| Piece | Choice | Why |
|---|---|---|
| Orchestration | **LangGraph** state machine (`app/agents/graph.py`) | Explicit nodes and conditional edges. The review node can halt the run before drafting, which a linear chain makes awkward. |
| Extraction | `messages.parse` + Pydantic schemas | The API enforces the schema server-side; no parsing prose. |
| Background work | **DB-backed job queue** (`app/services/jobs.py`) | Compare-and-swap claiming, exponential backoff, stalled-job reclamation. No Redis, no broker — one fewer service under BAA, and Postgres is already durable. |
| Retrieval | **Local** hashed-n-gram embeddings + cosine over Postgres | Removes an entire vendor from the PHI path and one more BAA from the list. Swap in pgvector when recall becomes the bottleneck — `app/rag/store.py` is the only caller. |
| Frontend | Vanilla JS + CSS served by FastAPI | No build step, no `node_modules`, no CDN. One artifact to deploy, and a strict CSP that blocks external anything. |
| PHI at rest | Fernet-encrypted columns, multi-key | Disk encryption doesn't protect against an application-level read. A test asserts patient names are absent from raw table bytes. |

**Deviations from the brief**, and the reasoning:

- **Next.js → server-rendered vanilla frontend.** A second Node service doubles
  the deploy surface and the attack surface for a five-screen internal tool. The
  side-by-side review UI is the whole frontend; it does not need a framework.
- **Pinecone → local embeddings in Postgres.** A hosted vector DB on the PHI
  path means another BAA, another vendor, another network hop. Retrieval quality
  at this corpus size does not justify it. The interface is one module, so
  changing your mind later is cheap.
- **`gpt-4o` → `claude-opus-5`.** Anthropic offers a BAA and zero data
  retention, which is what makes this legal to build.
- **Celery/Redis → a Postgres job table.** At 10 practices the queue depth is
  trivial; the operational cost of a broker is not.
- **SaaS → self-hosted.** A hosted product would make the vendor a business
  associate of every practice downstream, which is a BAA negotiation with each
  one and an indefinite custody obligation over other people's patient records.
  Shipping the software instead moves the data, the keys, and the liability to
  the operator who already holds them. Everything above — local embeddings, a
  Postgres queue, no build step — is what makes a one-command install credible.

---

## Closing the loop: outcomes, ROI, and the playbook

A drafted letter is not revenue. `POST /api/appeals/{id}/outcome` records what
the payer actually did — won, partially paid, upheld, no response, withdrawn —
with the recovered amount. That single write drives three things:

- **`GET /api/appeals/outcomes/stats`** — recovered dollars, win rate, average
  days to decision, broken out by payer and denial category. This is the number
  a practice renews on, and the basis for the 10%-of-recovered pricing tier.
- **`GET /api/appeals/playbook`** — per payer × denial category win rates from
  the clinic's own history, with a minimum sample of 3 before anything is
  reported. Below 25% it suggests escalating to peer-to-peer or external review
  rather than filing another letter into the same wall.
- **The drafter's prompt** — the playbook is fed in as observed history, framed
  as evidence rather than instruction, so the model can weigh it.

Refusing a win without an amount is deliberate: an unquantified "won" corrupts
the only metric the customer cares about.

---

## Intake beyond the fax machine

| Route | Input | Notes |
|---|---|---|
| `POST /api/appeals` | One denial (PDF / image / text) | Session **or** API key |
| `POST /api/appeals/batch` | Many at once | Per-file results; one bad file doesn't sink the batch |
| `POST /api/appeals/remittance` | X12 835 EDI | Parses ISA-declared delimiters, opens an appeal per appealable denied claim |

The 835 parser reads CLP/CAS/SVC/NM1 segments and classifies each CARC. Codes
that are not appealable (contractual adjustments, patient responsibility) are
skipped rather than turned into letters no one should send.

Uploads are de-duplicated by SHA-256 within a clinic — re-importing the same
remittance or re-faxing the same denial links to the original instead of
opening a second appeal.

---

## Filing

An authorized appeal leaves as a PDF on practice letterhead. Two routes:

| Channel | What happens |
|---|---|
| `download` (default) | A human uploads it to the payer's portal or sends it from your fax line. Needs no integration and no vendor. |
| `fax` | The app sends it through **your** fax account. Unset by default. |

```bash
FAX_PROVIDER=documo
FAX_FROM_NUMBER=5035550143
DOCUMO_API_KEY=...
make faxcheck          # then --to <number> for a real test page
```

Documo and SRFax ship; adding a third is one class and one `fax.register()`
call. Both were written from published vendor documentation and have not been
run against a live account here — `--check` exists so you close that gap on
your own credentials rather than discovering it on a deadline.

Three things the fax path deliberately does:

- **Sends before recording.** The appeal is marked submitted only after the
  vendor accepts it. A rejected fax returns 502 and leaves the appeal
  authorized and still filable, never silently marked as filed.
- **Stores the vendor's id**, not ours, as the submission reference — it is what
  the billing office quotes when chasing a delivery failure.
- **Keeps the claim number out of the job metadata.** The subject line is the
  internal appeal reference; the letter carries the claim number where the payer
  actually needs it, and the vendor's logs do not become a second place PHI
  comes to rest.

Payer **portal** submission is not automated, and that is a decision rather than
a backlog item — see Known gaps.

---

## The knowledge base

Ships with 12 summaries of federal appeal authority — ERISA claims procedure,
ACA internal/external review, Medicare Advantage reconsideration, Medicare FFS
redetermination, Medicaid managed-care appeals, the No Surprises Act, MHPAEA
parity, NCCI bundling, timely filing.

**These are working summaries, not verbatim regulation, and they are a starting
point rather than a corpus.** Before you go live: verify each against current
eCFR/CMS text, and load the payer medical-policy bulletins and provider manuals
that actually govern the practice's contracts — most commercial denials turn on
the payer's own published criteria, not on federal law.

```bash
curl -X POST localhost:8000/api/knowledge/documents \
  -H 'content-type: application/json' -b cookies.txt \
  -d '{"title":"UHC spinal injection policy","citation":"UHC-CS-2026-014",
       "payer":"UnitedHealthcare","body":"Transforaminal epidural steroid injection is..."}'
```

Clinic-uploaded policies are private to that clinic; the federal set is shared.

---

## Measuring the extraction agent

Extraction reads money-bearing fields — claim number, payer, deadline. Changing
a prompt or a model without measuring those is flying blind.

```bash
make eval                                        # offline engine
LLM_PROVIDER=anthropic python evals/run_eval.py  # the real model
python evals/run_eval.py --threshold 0.9         # CI gate
```

Fields are weighted by consequence: a wrong `claim_number` means the appeal
never reaches the claim, so it outweighs `plan_name` sixfold.

The bundled cases are **synthetic and were written around the offline engine**,
so the score they produce measures nothing. There is no way to fix that except
real denials, which is what `scripts/deidentify.py` is for:

```bash
make deid IN=inbox OUT=evals/cases        # or:
python scripts/deidentify.py inbox/*.pdf --out evals/cases/ --report
```

It replaces each of the 18 HIPAA identifier classes with a realistic surrogate
of the same shape — consistently within a document, so re-running it does not
churn a committed eval set — and leaves clinical content alone. Surrogates
rather than blackout, because a letter with `[REDACTED]` where the claim number
was cannot score an extractor whose job is finding claim numbers. `--report`
prints every replacement so a human can check it, which is not optional: the
tool matches patterns, not meaning.

Roughly 100 real letters is the point where the number is worth quoting to a
buyer. Make that the explicit deliverable of the first pilot — near-free access
in exchange for de-identified letters and a testimonial — and run the tool at
the practice's side of the boundary, not yours. `docs/HIPAA.md` covers what
this does and does not let you claim.

---

## API

| Endpoint | Purpose |
|---|---|
| `POST /api/auth/register` | Bootstrap a clinic + admin (invite-gated if configured) |
| `POST /api/auth/login` · `/logout` · `GET /api/auth/me` | Session |
| `PATCH /api/auth/me` | Record your license number (required to authorize) |
| `POST /api/auth/mfa/enroll` · `/confirm` · `/disable` | TOTP MFA + backup codes |
| `GET`/`POST /api/auth/invites` · `POST /api/auth/invites/{id}/revoke` | Registration gating |
| `POST /api/auth/users` · `POST /api/auth/api-keys` | Admin: staff and machine credentials |
| `POST /api/appeals` · `/batch` · `/remittance` | Intake |
| `GET /api/appeals` · `/{id}` · `/stats` | Read |
| `GET /api/appeals/outcomes/stats` · `/playbook` | ROI and win-rate history |
| `POST /api/appeals/{id}/regenerate` | Re-run with added clinical context |
| **`POST /api/appeals/{id}/authorize`** | **The human-in-the-loop gate** |
| `POST /api/appeals/{id}/reject` · `/submit` | Disposition |
| `GET /api/appeals/{id}/letter.txt` · `/letter.pdf` | Export (post-authorization) |
| `POST /api/appeals/{id}/peer-to-peer` · `PATCH .../{review_id}` | Peer-to-peer tracking |
| `POST /api/appeals/{id}/outcome` | Record the payer's decision |
| `GET /api/knowledge/search` · `POST /api/knowledge/documents` | Policy corpus |
| `GET /api/billing/subscription` · `POST /checkout` · `/portal` · `/webhook` | Stripe |
| `GET /api/audit` | Append-only audit trail (admin) |
| `GET /healthz` · `GET /readyz` | Probes |

Interactive docs at `/docs` (disabled in production).

The upload endpoints accept an API key so an EHR or fax bridge can post denials
automatically — but a machine identity can *only* upload. It cannot browse PHI
and cannot authorize.

---

## Operations

**Key rotation.** `PHI_ENCRYPTION_KEY` writes; `PHI_ENCRYPTION_KEYS_OLD` still
decrypts. That overlap is what makes rotation zero-downtime:

```bash
make rotate                        # dry run: how many rows, no writes
python scripts/rotate_key.py       # re-encrypt under the current key
```

The four-step procedure (add new key → deploy → re-encrypt → drop the old key)
is documented at the top of the script.

**Retention.** `DOCUMENT_RETENTION_DAYS` stamps a `purge_after` date; the sweep
clears PHI columns past it and keeps the audit rows. It is **off by default**
(`RETENTION_PURGE_ENABLED=false`) — destroying clinical records is the covered
entity's decision, not a default this code should make.

**Rate limiting.** Login is limited per IP, uploads per clinic
(`RATE_LIMIT_ENABLED`, on by default). In-process counters: they blunt
credential stuffing against one instance, they are not a substitute for a WAF
across a fleet.

**Notifications.** Deadline alerts (14/7/2 days out) and payer follow-ups go out
via SMTP when `SMTP_HOST` is set, and are logged otherwise. Alert emails carry
no PHI beyond what the practice already holds — no patient names, no clinical
detail.

**Billing.** Stripe subscriptions behind `BILLING_ENABLED`; webhook signatures
are verified and the app refuses to boot with billing on and no webhook secret.
Card data never touches this service — Checkout and the billing portal are
hosted.

---

## Known gaps

Named rather than papered over — see `docs/HIPAA.md` for the full list:

- **Payer portal submission is not automated.** Each payer needs its own
  credentials, contract, and often a captcha-bearing portal, and scripted
  access frequently breaches the portal's terms of use. The authorized PDF is
  produced for a human to upload. This is a business-development problem before
  it is an engineering one, and treating it as engineering is how you get a
  brittle scraper and a terminated payer account.
- **The two shipped fax providers are unverified against live accounts.** Both
  were written from published vendor API documentation. `make faxcheck` and
  `python -m app.services.fax --check --to <number>` exist to close that gap on
  your own account before an appeal depends on it.
- **No breach-detection alerting.** Ship the audit log to a SIEM.
- Scanned-fax OCR uses tesseract (bundled in the image); a BAA-covered
  document-intelligence provider will do better on poor-quality faxes.
- The bundled eval cases are synthetic; replace them with real de-identified
  denials before trusting the score.

## Repository layout

```
app/
  agents/     graph.py (LangGraph), llm.py (providers), schemas.py, prompts.py,
              ocr.py, heuristics.py (offline engine)
  rag/        embedding.py, store.py, seed_corpus.py
  routers/    auth.py, appeals.py, knowledge.py, billing.py, system.py
  services/   pipeline.py, jobs.py (queue), delivery.py (the submission gate),
              fax.py (providers), deadlines.py, playbook.py, edi835.py,
              letters.py (PDF), maintenance.py (sweeps), notifications.py,
              mfa.py, ratelimit.py, billing.py
  static/     index.html, app.js, styles.css
  worker.py   background worker entrypoint
  models.py   config.py  db.py  security.py  audit.py  deps.py  main.py
migrations/   alembic environment + versions
tests/        153 tests: HITL, pipeline, security/tenancy, retrieval,
              outcomes, infrastructure (queue/deadlines/835/MFA), fax,
              de-identification, support bundle, migrations
evals/        run_eval.py + labelled extraction cases
docs/         HIPAA.md (roles, controls, gaps), INSTALL.md (self-hosting)
scripts/      seed_demo.py, rotate_key.py, deidentify.py, support_bundle.py
```

## License

`LICENSE` is a proprietary all-rights-reserved placeholder. It is deliberately
not an open-source licence, because this is sold as installed software — but it
is also not a commercial agreement. **Before you sell a copy, have counsel draw
up the actual terms**: scope of the licence (per install? per practice served?),
support obligations, warranty disclaimers, and the limitation of liability. That
last one matters more here than in ordinary software: the product touches claims
that carry money and records that carry regulatory exposure.
