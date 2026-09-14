"""Application configuration.

Every knob is environment driven so the same image can be promoted from local
development to a HIPAA-eligible production environment without a rebuild.
"""

from __future__ import annotations

import functools
import secrets

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- deployment ---
    environment: str = "development"
    debug: bool = False
    base_url: str = "http://localhost:8000"

    # --- database ---
    # SQLite is fine for local development. Production must point at Postgres
    # running under a signed BAA (RDS w/ encryption, Supabase HIPAA tier, ...).
    database_url: str = "sqlite:///./appeals.db"

    # --- secrets ---
    session_secret: str = Field(default_factory=lambda: secrets.token_urlsafe(48))
    # Fernet key used for envelope encryption of PHI columns. Generate with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    phi_encryption_key: str = ""
    # Comma-separated retired keys, newest first. Rows written under an old key
    # still decrypt while `scripts/rotate_key.py` re-encrypts them in the
    # background; new writes always use `phi_encryption_key`.
    phi_encryption_keys_old: str = ""

    # --- session policy (HIPAA 164.312(a)(2)(iii) automatic logoff) ---
    session_idle_timeout_minutes: int = 15
    session_absolute_timeout_hours: int = 12
    max_failed_logins: int = 5
    lockout_minutes: int = 15

    # --- MFA ---
    mfa_issuer: str = "Appeals Console"
    # When true, every user must complete TOTP enrolment before reaching PHI.
    mfa_required: bool = False

    # --- registration ---
    # Open registration lets anyone mint a tenant on your infrastructure.
    require_invite_code: bool = False

    # --- rate limiting ---
    rate_limit_enabled: bool = True
    login_rate_limit: int = 10           # attempts per window per IP
    login_rate_window_seconds: int = 300
    upload_rate_limit: int = 60          # uploads per window per clinic
    upload_rate_window_seconds: int = 3600

    # --- LLM ---
    # "anthropic" for production, "deterministic" for offline dev/tests/demos.
    llm_provider: str = "deterministic"
    anthropic_api_key: str = ""
    # Claude Opus 5 is the current flagship. Zero-data-retention must be enabled
    # on the Anthropic organisation itself -- see docs/HIPAA.md.
    anthropic_model: str = "claude-opus-5"
    # Per-agent routing. Extraction and review are structured-output tasks that a
    # cheaper model handles well; drafting is where quality is the product, so it
    # stays on the flagship. Both default to `anthropic_model` when blank.
    anthropic_model_extract: str = "claude-sonnet-5"
    anthropic_model_draft: str = ""
    anthropic_effort: str = "high"  # low | medium | high | xhigh | max
    anthropic_effort_extract: str = "medium"
    anthropic_max_tokens: int = 16000
    anthropic_timeout_seconds: float = 600.0
    # Caches the stable system-prompt prefix. Cache reads bill at ~0.1x input.
    anthropic_prompt_caching: bool = True

    # --- limits ---
    max_upload_bytes: int = 20 * 1024 * 1024  # 20 MB
    default_monthly_appeal_quota: int = 50  # base tier: 50 appeals / month

    # --- retention (HIPAA minimum-necessary / disposal) ---
    document_retention_days: int = 2555  # 7 years, the common state-law ceiling
    # The purge sweep only runs when explicitly enabled: deleting clinical
    # records is the covered entity's decision, not a default this code makes.
    retention_purge_enabled: bool = False

    # --- deadlines & notifications ---
    deadline_alert_days: str = "14,7,2"  # lead times, comma separated
    # Typical appeal windows by plan type, used when the letter states no date.
    default_appeal_window_days: int = 180
    # Days after submission before the practice should chase a response.
    payer_response_days: int = 45

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = "appeals@example.com"
    smtp_use_tls: bool = True

    # --- fax delivery ---
    # Blank = no fax provider; the 'fax' submission channel refuses to send.
    # Credentials belong to whoever runs this install, under their own BAA.
    fax_provider: str = ""            # "" | documo | srfax
    fax_from_number: str = ""
    fax_from_email: str = ""          # SRFax requires a sender address
    fax_cover_page: bool = False      # the letterhead PDF is already a cover
    fax_timeout_seconds: float = 60.0
    documo_api_key: str = ""
    documo_api_base: str = "https://api.documo.com"
    srfax_access_id: str = ""
    srfax_access_pwd: str = ""
    srfax_api_base: str = "https://www.srfax.com/SRF_SecWebSvc.php"

    # --- billing (Stripe) ---
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_id: str = ""
    billing_enabled: bool = False
    trial_days: int = 14

    # --- worker ---
    worker_poll_seconds: float = 2.0
    worker_batch_size: int = 5
    # A job locked longer than this is assumed dead and is reclaimed.
    job_lock_timeout_seconds: int = 900

    @field_validator("llm_provider")
    @classmethod
    def _known_provider(cls, v: str) -> str:
        allowed = {"anthropic", "deterministic"}
        if v not in allowed:
            raise ValueError(f"llm_provider must be one of {sorted(allowed)}")
        return v

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in {"production", "prod"}

    @property
    def old_encryption_keys(self) -> list[str]:
        return [k.strip() for k in self.phi_encryption_keys_old.split(",") if k.strip()]

    @property
    def alert_lead_days(self) -> list[int]:
        days: list[int] = []
        for part in self.deadline_alert_days.split(","):
            part = part.strip()
            if part.isdigit():
                days.append(int(part))
        return sorted(set(days), reverse=True)

    @property
    def draft_model(self) -> str:
        return self.anthropic_model_draft or self.anthropic_model

    @property
    def extract_model(self) -> str:
        return self.anthropic_model_extract or self.anthropic_model

    @property
    def email_configured(self) -> bool:
        return bool(self.smtp_host)

    @property
    def fax_configured(self) -> bool:
        return (self.fax_provider or "").strip().lower() not in ("", "none")


@functools.lru_cache
def get_settings() -> Settings:
    settings = Settings()
    if settings.is_production:
        problems = []
        if not settings.phi_encryption_key:
            problems.append("PHI_ENCRYPTION_KEY is required in production")
        if settings.database_url.startswith("sqlite"):
            problems.append("DATABASE_URL must point at Postgres in production")
        if settings.llm_provider == "anthropic" and not settings.anthropic_api_key:
            problems.append("ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic")
        if settings.debug:
            problems.append("DEBUG must be false in production")
        if settings.billing_enabled and not settings.stripe_secret_key:
            problems.append("STRIPE_SECRET_KEY is required when BILLING_ENABLED=true")
        if settings.billing_enabled and not settings.stripe_webhook_secret:
            problems.append(
                "STRIPE_WEBHOOK_SECRET is required when BILLING_ENABLED=true -- "
                "unverified webhooks let anyone grant themselves a subscription"
            )
        if settings.fax_configured and not settings.fax_from_number:
            problems.append(
                "FAX_FROM_NUMBER is required when FAX_PROVIDER is set -- payers "
                "reject faxes with no caller id"
            )
        if problems:
            raise RuntimeError("Invalid production configuration: " + "; ".join(problems))
    return settings
