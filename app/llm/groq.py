"""Groq OpenAI-compatible REST provider used as fallback behind LLMProvider."""

import httpx

from app.llm.base import (
    LLMError,
    LLMRateLimitError,
    LLMResponse,
    LLMResponseError,
    parse_retry_after,
)

GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"


class GroqProvider:
    """Fallback LLM provider targeting Groq's OpenAI-compatible chat completions API."""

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
            raise LLMError("GROQ_API_KEY must be configured.")
        if not clean_model:
            raise LLMError("GROQ_MODEL must be configured.")

        self._api_key = clean_key
        self._model = clean_model
        self._client = http_client
        self._timeout = timeout_seconds

    @property
    def name(self) -> str:
        return "groq"

    @property
    def model(self) -> str:
        return self._model

    async def complete_json(self, *, system_prompt: str, user_prompt: str) -> LLMResponse:
        """Call chat/completions with response_format=json_object."""
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.0,
        }

        try:
            response = await self._client.post(
                GROQ_CHAT_COMPLETIONS_URL,
                headers=headers,
                json=payload,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise LLMResponseError(f"Groq request failed: {type(exc).__name__}") from exc

        if response.status_code == 429:
            delay = parse_retry_after(response.headers.get("retry-after"))
            raise LLMRateLimitError(
                "Groq rate limit exceeded (HTTP 429).",
                retry_after_seconds=delay,
            )

        if response.status_code >= 400:
            raise LLMResponseError(f"Groq returned HTTP {response.status_code}.")

        try:
            data = response.json()
            text = str(data["choices"][0]["message"]["content"])
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMResponseError("Groq returned an unexpected response envelope.") from exc

        return LLMResponse(text=text, model=self._model, provider=self.name)
