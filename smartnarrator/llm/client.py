"""OpenAI-compatible / Ollama chat completions client."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from smartnarrator.config import LlmConfig


@dataclass(frozen=True)
class LlmResponse:
    content: str
    raw: dict[str, Any]


class LlmClient(Protocol):
    def chat(
        self,
        *,
        messages: list[dict[str, str]],
        response_format: dict[str, Any] | None = None,
    ) -> LlmResponse: ...


class HttpLlmClient:
    """POST /chat/completions against an OpenAI-compatible endpoint."""

    def __init__(
        self,
        config: LlmConfig,
        *,
        model_name: str | None = None,
        temperature: float | None = None,
    ) -> None:
        self.config = config
        base = config.base_url.rstrip("/")
        self._url = f"{base}/chat/completions"
        # Per-task overrides (e.g. voice casting at 0.2) bypass LlmConfig's
        # extraction-oriented 0.1 clamp.
        self.model_name = model_name or config.model_name
        self.temperature = (
            float(temperature) if temperature is not None else config.temperature
        )

    def with_overrides(
        self, *, model_name: str | None = None, temperature: float | None = None
    ) -> "HttpLlmClient":
        """Same endpoint, different model/temperature (thinking stays disabled)."""
        return HttpLlmClient(
            self.config,
            model_name=model_name or self.model_name,
            temperature=self.temperature if temperature is None else temperature,
        )

    def chat(
        self,
        *,
        messages: list[dict[str, str]],
        response_format: dict[str, Any] | None = None,
    ) -> LlmResponse:
        body: dict[str, Any] = {
            "model": self.model_name,
            "messages": messages,
            "temperature": self.temperature,
            "stream": False,
            # Qwen3 (and similar) otherwise spend the whole budget on hidden reasoning
            # and look "frozen" or return empty content under OpenAI-compat.
            "think": False,
        }
        # Ollama / OpenAI extras — harmless if ignored by the server.
        body["options"] = {"num_ctx": self.config.num_ctx, "temperature": self.temperature}
        if response_format is not None:
            body["response_format"] = response_format
            json_schema = response_format.get("json_schema")
            if response_format.get("type") == "json_schema" and isinstance(json_schema, dict):
                # Ollama-native structured output (grammar-constrained decoding).
                body["format"] = json_schema.get("schema")

        headers = (
            {"Authorization": f"Bearer {self.config.api_key}"} if self.config.api_key else None
        )
        with httpx.Client(timeout=self.config.timeout_s) as client:
            resp = client.post(self._url, json=body, headers=headers)
            if resp.status_code >= 400:
                detail = resp.text.strip()
                try:
                    err = resp.json()
                    if isinstance(err, dict):
                        detail = str(
                            err.get("error", {}).get("message")
                            if isinstance(err.get("error"), dict)
                            else err.get("error") or err.get("message") or detail
                        )
                except Exception:
                    pass
                raise RuntimeError(
                    f"LLM HTTP {resp.status_code} for model {self.model_name!r} "
                    f"at {self._url}: {detail}"
                )
            data = resp.json()

        try:
            message = data["choices"][0]["message"]
            content = message.get("content") or ""
            if not str(content).strip():
                # Fallback if a thinking model still parked JSON in reasoning.
                content = message.get("reasoning") or message.get("reasoning_content") or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(f"unexpected LLM response shape: {data!r}") from exc
        if not isinstance(content, str):
            raise RuntimeError(f"LLM content is not a string: {content!r}")
        if not content.strip():
            raise RuntimeError(
                f"LLM returned empty content for model {self.model_name!r} "
                "(try a non-thinking model, or ensure think=false is honored)"
            )
        return LlmResponse(content=content, raw=data)


class ScriptedLlmClient:
    """Deterministic client for tests: returns queued string responses."""

    def __init__(self, responses: list[str] | None = None) -> None:
        self._queue: list[str] = list(responses or [])
        self.calls: list[list[dict[str, str]]] = []
        self.overrides: list[dict[str, Any]] = []

    def with_overrides(
        self, *, model_name: str | None = None, temperature: float | None = None
    ) -> "ScriptedLlmClient":
        """Records the override and keeps sharing this client's response queue."""
        self.overrides.append({"model_name": model_name, "temperature": temperature})
        return self

    def push(self, content: str) -> None:
        self._queue.append(content)

    def chat(
        self,
        *,
        messages: list[dict[str, str]],
        response_format: dict[str, Any] | None = None,
    ) -> LlmResponse:
        self.calls.append(messages)
        if not self._queue:
            raise RuntimeError("ScriptedLlmClient: no responses left")
        content = self._queue.pop(0)
        return LlmResponse(content=content, raw={"scripted": True})
