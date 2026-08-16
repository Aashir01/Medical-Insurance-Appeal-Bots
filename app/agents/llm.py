"""LLM provider abstraction.

Two implementations share one interface:

  * ``AnthropicProvider``  -- production. Claude Opus 5 via the official SDK,
    using structured outputs (``messages.parse``) so extraction results are
    schema-validated rather than regex-scraped out of prose.
  * ``DeterministicProvider`` -- offline. Rule-based, no network. Powers the
    test-suite and the ``make demo`` walkthrough so the product can be run and
    evaluated before an API key (or a BAA) is in place.

PHI note: with ``AnthropicProvider`` the denial text leaves the process. That is
only permissible under a signed BAA with zero-data-retention enabled on the
Anthropic organisation -- see docs/HIPAA.md.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


@dataclass
class LLMResult:
    """A provider response plus the metadata we persist for cost tracking."""

    value: Any
    model: str
    usage: dict[str, int] = field(default_factory=dict)


class LLMProvider(Protocol):
    name: str

    def structured(
        self,
        *,
        system: str,
        prompt: str,
        schema: type[T],
        effort: str | None = None,
        model: str | None = None,
    ) -> LLMResult:
        """Return an instance of ``schema`` populated by the model."""

    def text(
        self,
        *,
        system: str,
        prompt: str,
        effort: str | None = None,
        model: str | None = None,
    ) -> LLMResult:
        """Return free-form text."""


# --------------------------------------------------------------------------
# Anthropic
# --------------------------------------------------------------------------
class AnthropicProvider:
    name = "anthropic"

    def __init__(self, settings: Settings) -> None:
        import anthropic  # imported lazily so offline installs stay light

        if not settings.anthropic_api_key:
            raise RuntimeError("ANTHROPIC_API_KEY must be set for the anthropic provider")

        self._settings = settings
        self._model = settings.anthropic_model
        self._client = anthropic.Anthropic(
            api_key=settings.anthropic_api_key,
            timeout=settings.anthropic_timeout_seconds,
            max_retries=3,
        )

    def _effort(self, override: str | None) -> str:
        return override or self._settings.anthropic_effort

    @staticmethod
    def _usage(response: Any) -> dict[str, int]:
        usage = getattr(response, "usage", None)
        if usage is None:
            return {}
        return {
            "input_tokens": getattr(usage, "input_tokens", 0) or 0,
            "output_tokens": getattr(usage, "output_tokens", 0) or 0,
            "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", 0) or 0,
            "cache_creation_input_tokens": getattr(
                usage, "cache_creation_input_tokens", 0
            )
            or 0,
        }

    def _system_blocks(self, system: str) -> list[dict] | str:
        """Render the system prompt, caching it when it is worth caching.

        The system prompts here are stable across every call, so marking the
        block cacheable turns repeat runs into cache reads at ~0.1x input price.
        Opus 5's minimum cacheable prefix is 512 tokens; shorter prompts simply
        do not cache, with no error and no penalty, so the marker is safe to set
        unconditionally.
        """
        if not self._settings.anthropic_prompt_caching:
            return system
        return [
            {
                "type": "text",
                "text": system,
                "cache_control": {"type": "ephemeral"},
            }
        ]

    def structured(
        self,
        *,
        system: str,
        prompt: str,
        schema: type[T],
        effort: str | None = None,
        model: str | None = None,
    ) -> LLMResult:
        response = self._client.messages.parse(
            model=model or self._model,
            max_tokens=self._settings.anthropic_max_tokens,
            # Adaptive thinking is the only supported mode on Opus 5; the model
            # decides how much to think per request. Depth is tuned via effort.
            thinking={"type": "adaptive"},
            output_config={"effort": self._effort(effort)},
            output_format=schema,
            system=self._system_blocks(system),
            messages=[{"role": "user", "content": prompt}],
        )
        if response.stop_reason == "refusal":
            raise LLMRefusal(_refusal_detail(response))
        parsed = response.parsed_output
        if parsed is None:
            raise LLMError(
                "Model returned no parseable structured output "
                f"(stop_reason={response.stop_reason})."
            )
        return LLMResult(value=parsed, model=response.model, usage=self._usage(response))

    def text(
        self,
        *,
        system: str,
        prompt: str,
        effort: str | None = None,
        model: str | None = None,
    ) -> LLMResult:
        # Streamed so a long letter cannot trip an HTTP idle timeout; the helper
        # reassembles the full message for us.
        with self._client.messages.stream(
            model=model or self._model,
            max_tokens=self._settings.anthropic_max_tokens,
            thinking={"type": "adaptive"},
            output_config={"effort": self._effort(effort)},
            system=self._system_blocks(system),
            messages=[{"role": "user", "content": prompt}],
        ) as stream:
            response = stream.get_final_message()

        if response.stop_reason == "refusal":
            raise LLMRefusal(_refusal_detail(response))
        body = "\n".join(
            block.text for block in response.content if block.type == "text"
        ).strip()
        if not body:
            raise LLMError(f"Model returned empty text (stop_reason={response.stop_reason}).")
        if response.stop_reason == "max_tokens":
            logger.warning("Draft hit max_tokens; letter may be truncated.")
        return LLMResult(value=body, model=response.model, usage=self._usage(response))


def _refusal_detail(response: Any) -> str:
    details = getattr(response, "stop_details", None)
    category = getattr(details, "category", None) if details else None
    return f"The model declined this request (category={category or 'unspecified'})."


class LLMError(RuntimeError):
    """Provider failed to produce a usable result."""


class LLMRefusal(LLMError):
    """Safety classifiers declined the request."""


# --------------------------------------------------------------------------
# Deterministic (offline)
# --------------------------------------------------------------------------
class DeterministicProvider:
    """Rule-based stand-in. No network, stable output, good enough to demo.

    It is not a simulation of model quality -- it exists so the pipeline,
    the review UI, and the authorization gate can be exercised end-to-end
    without sending any PHI anywhere.
    """

    name = "deterministic"

    def structured(
        self,
        *,
        system: str,
        prompt: str,
        schema: type[T],
        effort: str | None = None,
        model: str | None = None,
    ) -> LLMResult:
        from app.agents import heuristics

        payload = heuristics.build(schema, prompt)
        return LLMResult(value=schema.model_validate(payload), model="deterministic-v1")

    def text(
        self,
        *,
        system: str,
        prompt: str,
        effort: str | None = None,
        model: str | None = None,
    ) -> LLMResult:
        from app.agents import heuristics

        return LLMResult(value=heuristics.compose_letter(prompt), model="deterministic-v1")


_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def sanitize(text: str, *, limit: int = 60_000) -> str:
    """Strip control characters and cap length before text reaches a prompt."""
    cleaned = _CONTROL_CHARS.sub(" ", text)
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "\n\n[document truncated for length]"
    return cleaned.strip()


def get_provider(settings: Settings | None = None) -> LLMProvider:
    settings = settings or get_settings()
    if settings.llm_provider == "anthropic":
        return AnthropicProvider(settings)
    return DeterministicProvider()
