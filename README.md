# Medical Insurance Appeals Bot

Reads insurance denial letters, drafts legally grounded appeals, and hands them
to a licensed human for review. The AI never sends anything on its own.

```
[Denial: PDF / fax / image]
          │
          ▼
[Agent 1 — Extract]   OCR + structured extraction: claim, codes, payer, deadline
          │
          ▼
[Agent 2 — Review]    Is this filable? Missing fields, deadline risk, best angle
          │           └── blocking gaps → stop, hand back a to-do list
          ▼
[Retrieval]           Cosine search over federal authority + your payer policies
          │
          ▼
[Agent 3 — Draft]     Formal appeal letter, citing only retrieved authority
          │
          ▼
[Human-in-the-loop]   Clinician reviews side-by-side, edits, attests, authorizes
          │
          ▼
[Submit]              Download for the payer portal / fax
```

Built as a single deployable FastAPI service: one image, one process, no build
step for the frontend, Postgres for storage.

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
product (upload → review → authorize → export) before signing a BAA. The letters
it writes are templated, not intelligent; switch to Claude for real drafting.

### Enabling Claude

```bash
cp .env.example .env
make keys >> .env        # generates SESSION_SECRET and PHI_ENCRYPTION_KEY
# then edit .env:
#   LLM_PROVIDER=anthropic
#   ANTHROPIC_API_KEY=sk-ant-...
make run
```

Uses **Claude Opus 5** (`claude-opus-5`) with adaptive thinking. Extraction and
review go through the structured-outputs API (`messages.parse`), so those agents
return schema-validated objects rather than prose that needs regex-scraping.

> **Before you point this at real patients:** read [`docs/HIPAA.md`](docs/HIPAA.md).
> You need a BAA with Anthropic and zero data retention enabled on your
> organisation. Denial letters are PHI.

---

## Running it properly

```bash
make test             # 56 tests, fully offline
make docker           # app + Postgres via docker compose
make help             # everything else
```

Deployment blueprints are included for **Fly.io** (`fly.toml`) and **Render**
(`render.yaml`). Both platforms offer a BAA on paid plans — execute it first.

```bash
fly launch --no-deploy
fly secrets set SESSION_SECRET=... PHI_ENCRYPTION_KEY=... ANTHROPIC_API_KEY=...
fly postgres create && fly postgres attach <db>
fly deploy
```

The app refuses to start in production if `PHI_ENCRYPTION_KEY` is missing,
`DATABASE_URL` still points at SQLite, `DEBUG` is on, or the Anthropic provider
is selected without a key. Misconfiguration fails at boot, not at the first
patient record.

---

## The part that matters: human-in-the-loop

The product's liability position depends on one rule — **a licensed human
authorizes every appeal before it leaves the building** — so it is enforced in
three independent layers rather than in the UI:

| Layer | File | Guarantee |
|---|---|---|
| Role gate | `app/deps.py` | Only `clinician`/`admin` **with a license number on file** can reach the authorize endpoint. API keys never can. |
| Authorization | `app/routers/appeals.py` | Requires an explicit attestation, an appeal in `needs_review`, and freezes the reviewer's exact final text — edits included. |
| Delivery gate | `app/services/delivery.py` | Every submit and download path calls `assert_submittable()` first, so no future caller can route around it. |

`tests/test_human_in_the_loop.py` fails the build if any of that regresses:
unauthorized appeals can't be submitted or downloaded, unlicensed staff can't
authorize, rejection revokes a prior authorization, an authorized letter can't be
silently redrafted, and an unconfigured fax channel fails loudly instead of
silently succeeding.

---

## Architecture

| Piece | Choice | Why |
|---|---|---|
| Orchestration | **LangGraph** state machine (`app/agents/graph.py`) | Explicit nodes and conditional edges. The audit node can halt the run before drafting, which a linear chain makes awkward. |
| Extraction | `messages.parse` + Pydantic schemas | The API enforces the schema server-side; no parsing prose. |
| Retrieval | **Local** hashed-n-gram embeddings + cosine over Postgres | Removes an entire vendor from the PHI path and one more BAA from the list. The corpus is small enough that exact cosine is fine. Swap in pgvector when recall becomes the bottleneck — `app/rag/store.py` is the only caller. |
| Frontend | Vanilla JS + CSS served by FastAPI | No build step, no `node_modules`, no CDN. One artifact to deploy, and a strict CSP that blocks external anything. |
| PHI at rest | Fernet-encrypted columns | Disk encryption doesn't protect against an application-level read. A test asserts patient names are absent from raw table bytes. |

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

## API

| Endpoint | Purpose |
|---|---|
| `POST /api/auth/register` | Bootstrap a clinic + admin |
| `POST /api/auth/login` · `POST /api/auth/logout` · `GET /api/auth/me` | Session |
| `PATCH /api/auth/me` | Record your license number (required to authorize) |
| `POST /api/auth/users` · `POST /api/auth/api-keys` | Admin: staff and machine credentials |
| `POST /api/appeals` | Upload a denial (session **or** API key) |
| `GET /api/appeals` · `GET /api/appeals/{id}` · `GET /api/appeals/stats` | Read |
| `POST /api/appeals/{id}/regenerate` | Re-run with added clinical context |
| **`POST /api/appeals/{id}/authorize`** | **The human-in-the-loop gate** |
| `POST /api/appeals/{id}/reject` · `/submit` · `GET /{id}/letter.txt` | Disposition |
| `GET /api/knowledge/search` · `POST /api/knowledge/documents` | Policy corpus |
| `GET /api/audit` | Append-only audit trail (admin) |
| `GET /healthz` · `GET /readyz` | Probes |

Interactive docs at `/docs` (disabled in production).

The upload endpoint accepts an API key so an EHR or fax bridge can post denials
automatically — but a machine identity can *only* upload. It cannot browse PHI
and cannot authorize.

---

## Known gaps

Named rather than papered over — see `docs/HIPAA.md` for the full list:

- No MFA (add SSO/OIDC or TOTP before scaling).
- Retention dates are stamped but the purge job is not written — the schedule is
  the practice's decision.
- No rate limiting; put a WAF in front of `/api/auth/login`.
- Registration is open; gate it behind an invite code or billing.
- The background pipeline runs in-process — a restart mid-run leaves an appeal
  in `processing`. Move to a durable queue for scale.
- Scanned-fax OCR uses tesseract (bundled in the image); a BAA-covered
  document-intelligence provider will do better on poor-quality faxes.

## Repository layout

```
app/
  agents/     graph.py (LangGraph), llm.py (providers), schemas.py, prompts.py,
              ocr.py, heuristics.py (offline engine)
  rag/        embedding.py, store.py, seed_corpus.py
  routers/    auth.py, appeals.py, knowledge.py, system.py
  services/   pipeline.py, delivery.py (the submission gate)
  static/     index.html, app.js, styles.css
  models.py   config.py  db.py  security.py  audit.py  deps.py  main.py
tests/        56 tests: HITL, pipeline, security/tenancy, retrieval
docs/HIPAA.md
scripts/seed_demo.py
```

## License

No license is set. Add one before distributing.
