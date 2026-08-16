"""FastAPI application factory."""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.db import SessionLocal, init_db
from app.routers import appeals, auth, billing, knowledge, system
from app.security import SESSION_COOKIE

# Registers the @handler job kinds so the web process can enqueue them.
from app.services import maintenance, pipeline  # noqa: F401  (import for side effects)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    init_db()

    # Load the shared federal corpus on first boot so retrieval is never empty.
    db = SessionLocal()
    try:
        from app.rag.seed_corpus import seed

        added = seed(db)
        if added:
            logger.info("Seeded %d shared policy documents", added)
    except Exception:  # noqa: BLE001 - seeding must never block startup
        logger.exception("Policy corpus seeding failed")
    finally:
        db.close()

    if not settings.phi_encryption_key:
        logger.warning(
            "PHI_ENCRYPTION_KEY is not set -- PHI columns are stored in plaintext. "
            "This is acceptable for local development only."
        )
    if settings.llm_provider == "deterministic":
        logger.warning(
            "LLM_PROVIDER=deterministic -- using the offline rule-based engine. "
            "Set LLM_PROVIDER=anthropic with an API key for real drafting."
        )

    logger.info("Medical Insurance Appeals Bot ready (env=%s)", settings.environment)
    yield


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="Medical Insurance Appeals Bot",
        version="1.0.0",
        description=(
            "Reads insurance denial letters and drafts legally grounded appeals for "
            "clinician review. Every appeal requires explicit human authorization "
            "before it can be submitted."
        ),
        lifespan=lifespan,
        # Interactive docs expose request/response shapes only, never data --
        # but they are still disabled in production by default.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
    )

    app.include_router(auth.router)
    app.include_router(appeals.router)
    app.include_router(knowledge.router)
    app.include_router(billing.router)
    app.include_router(system.router)

    # ---------------------------------------------------------------- middleware
    @app.middleware("http")
    async def security_and_session(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
        request.state.request_id = request_id

        try:
            response = await call_next(request)
        except Exception:  # noqa: BLE001
            # Never leak an exception message to the client: tracebacks on this
            # service can contain PHI from the document being processed.
            logger.exception("Unhandled error on %s %s [%s]", request.method, request.url.path, request_id)
            return JSONResponse(
                status_code=500,
                content={
                    "detail": "An internal error occurred.",
                    "request_id": request_id,
                },
            )

        # Slide the idle-timeout window when a request authenticated by cookie.
        refreshed = getattr(request.state, "refreshed_session", None)
        if refreshed:
            response.set_cookie(
                SESSION_COOKIE,
                refreshed,
                httponly=True,
                samesite="lax",
                secure=settings.is_production,
                max_age=settings.session_absolute_timeout_hours * 3600,
                path="/",
            )

        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        # Everything is same-origin and self-contained -- no external scripts,
        # styles, fonts, or XHR targets are permitted.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'"
        )
        if settings.is_production:
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains"
            )
        if request.url.path.startswith("/api/"):
            # PHI must not be cached by browsers or intermediaries.
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
            response.headers["Pragma"] = "no-cache"
        return response

    # ---------------------------------------------------------------- frontend
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html")

    return app


app = create_app()
