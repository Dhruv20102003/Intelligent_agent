"""Gemini REST API provider using x-goog-api-key and JSON response mode."""

import re

import httpx

from app.llm.base import (
    LLMError,
    LLMRateLimitError,
    LLMResponse,
    LLMResponseError,
    parse_retry_after,
)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9._\-]+$")


class GeminiProvider:
    """Primary LLM provider targeting Google AI Studio's Gemini REST endpoint."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        http_client: httpx.AsyncClient,
        timeout_seconds: float = 30.0,
    ) -> None:
        clean_key = api_key.strip()
        clean_model = model.strip()
        if not clean_key:
            raise LLMError("GEMINI_API_KEY must be configured.")
        if not clean_model or not _SAFE_MODEL_RE.match(clean_model):
            raise LLMError("GEMINI_MODEL must be a valid model identifier.")

        self._api_key = clean_key
        self._model = clean_model
        self._client = http_client
        self._timeout = timeout_seconds

    @property
    def name(self) -> str:
        return "gemini"

    @property
    def model(self) -> str:
        return self._model

    async def complete_json(self, *, system_prompt: str, user_prompt: str) -> LLMResponse:
        """Call generateContent requesting a single JSON object."""
        url = f"{GEMINI_API_BASE}/{self._model}:generateContent"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "temperature": 0.0,
            },
        }

        try:
            response = await self._client.post(
                url,
                headers=headers,
                json=payload,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise LLMResponseError(f"Gemini request failed: {type(exc).__name__}") from exc

        if response.status_code == 429:
            delay = parse_retry_after(response.headers.get("retry-after"))
            raise LLMRateLimitError(
                "Gemini rate limit exceeded (HTTP 429).",
                retry_after_seconds=delay,
            )

        if response.status_code >= 400:
            raise LLMResponseError(f"Gemini returned HTTP {response.status_code}.")

        try:
            data = response.json()
            candidates = data["candidates"]
            parts = candidates[0]["content"]["parts"]
            text = str(parts[0]["text"])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMResponseError("Gemini returned an unexpected response envelope.") from exc

        return LLMResponse(text=text, model=self._model, provider=self.name)
