"""Shared LLM provider protocol, error types, and Pydantic judgment schemas."""

from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, Field

FitLabel = Literal["fit", "not_fit", "unclear"]
EvidencePolarity = Literal["positive", "negative", "neutral"]


class LLMError(RuntimeError):
    """Base error raised by LLM provider adapters."""


class LLMRateLimitError(LLMError):
    """Raised on HTTP 429, carrying an optional Retry-After delay in seconds."""

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class LLMResponseError(LLMError):
    """Raised when a provider returns a non-2xx error or malformed envelope."""


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """Raw text response returned by an LLM provider."""

    text: str
    model: str
    provider: str


@dataclass(frozen=True, slots=True)
class SignalInput:
    """Signal record passed into the judge (mirrors persisted Signal rows)."""

    id: int
    source: str
    url: str | None
    content: str
    ok: bool


class LLMProvider(Protocol):
    """Common async interface implemented by Gemini, Groq, and test fakes."""

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    async def complete_json(self, *, system_prompt: str, user_prompt: str) -> LLMResponse: ...


class CriterionScore(BaseModel):
    """Score assigned to a single fit criterion."""

    name: str
    points: int = Field(ge=0)
    reason: str = ""


class EvidenceItem(BaseModel):
    """Single quote-backed evidence claim citing a collected signal ID."""

    claim: str
    signal_id: int
    quote: str
    polarity: EvidencePolarity = "neutral"
    supports_criteria: list[str] = Field(default_factory=list)


class RawJudgment(BaseModel):
    """Untrusted JSON output parsed from the LLM before code-level enforcement."""

    fit: FitLabel
    score: int = Field(ge=0, le=100)
    confidence: float = Field(ge=0.0, le=1.0)
    criteria: list[CriterionScore] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    reasoning: str = Field(min_length=1, max_length=2000)
    follow_up_question: str = Field(default="", max_length=500)


class FinalVerdict(BaseModel):
    """Code-verified verdict safe to persist in Postgres and write to the Sheet."""

    fit: FitLabel
    score: int = Field(ge=0, le=100)
    confidence: float = Field(ge=0.0, le=1.0)
    criteria: list[CriterionScore]
    evidence: list[EvidenceItem]
    dropped_evidence_count: int = Field(ge=0)
    supporting_source_count: int = Field(ge=0)
    reasoning: str
    follow_up_question: str
    model: str
    provider: str
    prompt_version: str


def parse_retry_after(header_value: str | None) -> float | None:
    """Parse a numeric Retry-After header (seconds), returning None if absent/non-numeric."""
    if not header_value:
        return None
    cleaned = header_value.strip()
    try:
        delay = float(cleaned)
    except ValueError:
        return None
    return max(0.0, delay)
