"""OpenAI-compatible / Ollama chat completions client."""

from __future__ import annotations

import threading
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


class _EndpointPool:
    """Thread-safe least-in-flight + round-robin selector over `/chat/completions` URLs."""

    def __init__(self, urls: tuple[str, ...]) -> None:
        self.urls = urls
        self._in_flight = [0] * len(urls)
        self._cursor = 0
        self._lock = threading.Lock()

    def acquire(self, exclude: set[int] | None = None) -> tuple[int, str]:
        with self._lock:
            n = len(self.urls)
            candidates = [i for i in range(n) if not exclude or i not in exclude]
            if not candidates:
                candidates = list(range(n))
            best = min(
                candidates,
                key=lambda i: (self._in_flight[i], (i - self._cursor) % n),
            )
            self._cursor = (best + 1) % n
            self._in_flight[best] += 1
            return best, self.urls[best]

    def release(self, index: int) -> None:
        with self._lock:
            self._in_flight[index] = max(0, self._in_flight[index] - 1)


_OLLAMA_CACHE: dict[str, bool] = {}
_OLLAMA_LOCK = threading.Lock()


def _ollama_origin(chat_url: str) -> str:
    base = chat_url[: -len("/chat/completions")] if chat_url.endswith("/chat/completions") else chat_url
    return base[: -len("/v1")] if base.endswith("/v1") else base


def _is_ollama(chat_url: str) -> bool:
    """True when this `/v1` endpoint is Ollama. Other servers are left untouched."""
    origin = _ollama_origin(chat_url)
    with _OLLAMA_LOCK:
        cached = _OLLAMA_CACHE.get(origin)
    if cached is not None:
        return cached
    found = False
    try:
        with httpx.Client(timeout=0.6) as client:
            resp = client.get(f"{origin}/api/version")
        if resp.status_code == 200:
            data = resp.json()
            found = isinstance(data, dict) and isinstance(data.get("version"), str)
    except (httpx.HTTPError, ValueError):
        found = False
    with _OLLAMA_LOCK:
        _OLLAMA_CACHE[origin] = found
    return found


class HttpLlmClient:
    """POST /chat/completions against one or more OpenAI-compatible endpoints."""

    def __init__(
        self,
        config: LlmConfig,
        *,
        model_name: str | None = None,
        temperature: float | None = None,
        _pool: _EndpointPool | None = None,
    ) -> None:
        self.config = config
        self._urls = tuple(f"{u.rstrip('/')}/chat/completions" for u in config.endpoints)
        self._url = self._urls[0]
        self._pool = _pool if (_pool is not None and _pool.urls == self._urls) else _EndpointPool(self._urls)
        # Per-task overrides (e.g. voice casting at 0.2) bypass LlmConfig's
        # extraction-oriented 0.1 clamp.
        self.model_name = model_name or config.model_name
        self.temperature = (
            float(temperature) if temperature is not None else config.temperature
        )

    def with_overrides(
        self, *, model_name: str | None = None, temperature: float | None = None
    ) -> "HttpLlmClient":
        """Same endpoint pool, different model/temperature (thinking stays disabled)."""
        return HttpLlmClient(
            self.config,
            model_name=model_name or self.model_name,
            temperature=self.temperature if temperature is None else temperature,
            _pool=self._pool,
        )

    def _post_once(
        self,
        url: str,
        body: dict[str, Any],
        headers: dict[str, str] | None,
    ) -> dict[str, Any]:
        with httpx.Client(timeout=self.config.timeout_s) as client:
            resp = client.post(url, json=body, headers=headers)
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
                exc = RuntimeError(
                    f"LLM HTTP {resp.status_code} for model {self.model_name!r} "
                    f"at {url}: {detail}"
                )
                exc._status_code = resp.status_code  # type: ignore[attr-defined]
                raise exc
            return resp.json()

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
            # Harmless on servers that ignore unknown fields. Ollama's OpenAI
            # endpoint ignores `think` and keeps reasoning on; see below.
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
        tried: set[int] = set()
        data: dict[str, Any] | None = None
        while True:
            idx, url = self._pool.acquire(exclude=tried)
            tried.add(idx)
            payload = body
            # Ollama's /v1 endpoint ignores `think` and keeps reasoning on.
            # `reasoning_effort: none` turns it off there. Other servers may
            # reject the field, so it is added only when this endpoint is Ollama.
            if _is_ollama(url):
                payload = {**body, "reasoning_effort": "none"}
            try:
                data = self._post_once(url, payload, headers)
                break
            except httpx.TransportError:
                if len(tried) >= len(self._urls):
                    raise
            except RuntimeError as exc:
                status = getattr(exc, "_status_code", 0)
                if status not in (502, 503, 504) or len(tried) >= len(self._urls):
                    raise
            finally:
                self._pool.release(idx)
        assert data is not None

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
