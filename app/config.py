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

    # --- session policy (HIPAA 164.312(a)(2)(iii) automatic logoff) ---
    session_idle_timeout_minutes: int = 15
    session_absolute_timeout_hours: int = 12
    max_failed_logins: int = 5
    lockout_minutes: int = 15

    # --- LLM ---
    # "anthropic" for production, "deterministic" for offline dev/tests/demos.
    llm_provider: str = "deterministic"
    anthropic_api_key: str = ""
    # Claude Opus 5 is the current flagship. Zero-data-retention must be enabled
    # on the Anthropic organisation itself -- see docs/HIPAA.md.
    anthropic_model: str = "claude-opus-5"
    anthropic_effort: str = "high"  # low | medium | high | xhigh | max
    anthropic_max_tokens: int = 16000
    anthropic_timeout_seconds: float = 600.0

    # --- limits ---
    max_upload_bytes: int = 20 * 1024 * 1024  # 20 MB
    default_monthly_appeal_quota: int = 50  # base tier: 50 appeals / month

    # --- retention (HIPAA minimum-necessary / disposal) ---
    document_retention_days: int = 2555  # 7 years, the common state-law ceiling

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
        if problems:
            raise RuntimeError("Invalid production configuration: " + "; ".join(problems))
    return settings
