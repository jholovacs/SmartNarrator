"""JSON Schema validation around LLM calls with retry feedback."""

from __future__ import annotations

import json
import re
import sys
import time
from typing import Any, Callable

from jsonschema import Draft202012Validator

from smartnarrator.llm.client import LlmClient, LlmResponse


_DEFAULT_RETRY_HINT = (
    "speaker_tags.direction MUST be one of: before, after, interrupting, none — never 'dialogue'."
)


def _heartbeat(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


class SchemaCallError(Exception):
    """Raised after retries are exhausted or content cannot be parsed."""

    def __init__(self, message: str, *, raw: str | None = None, errors: list[str] | None = None):
        super().__init__(message)
        self.raw = raw
        self.errors = errors or []


def _extract_json_object(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
        text = text.strip()
    if text.startswith("{") and text.endswith("}"):
        return text
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return text[start : end + 1]
    raise SchemaCallError("no JSON object found in model output", raw=text)


def validate_against_schema(data: Any, schema: dict[str, Any]) -> list[str]:
    validator = Draft202012Validator(schema)
    return sorted(e.message for e in validator.iter_errors(data))


def schema_call(
    client: LlmClient,
    *,
    system: str,
    user: str,
    schema: dict[str, Any],
    json_mode: str,
    max_retries: int,
    guard: Callable[[Any], list[str]] | None = None,
    sanitize: Callable[[Any], Any] | None = None,
    retry_hint: str = _DEFAULT_RETRY_HINT,
) -> tuple[dict[str, Any], str]:
    """
    Call the LLM, parse JSON, validate schema + optional guards.

    Returns (parsed_object, raw_content). Raises SchemaCallError when exhausted.
    """
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    response_format: dict[str, Any] | None
    if json_mode == "schema":
        response_format = {
            "type": "json_schema",
            "json_schema": {"name": "smartnarrator", "schema": schema, "strict": True},
        }
    elif json_mode == "json_object":
        response_format = {"type": "json_object"}
    else:
        response_format = None

    last_raw: str | None = None
    last_errors: list[str] = []
    attempts = max(1, max_retries)

    for attempt in range(attempts):
        if attempt > 0 and last_errors:
            _heartbeat(
                f"[smartnarrator] LLM retry {attempt + 1}/{attempts}: "
                f"{last_errors[0][:160]}"
            )
            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
                {
                    "role": "user",
                    "content": (
                        "Your previous JSON failed validation. Fix every error and "
                        "return corrected JSON only.\n"
                        + (f"{retry_hint}\n" if retry_hint else "")
                        + "Errors:\n- "
                        + "\n- ".join(last_errors[:12])
                    ),
                },
            ]
        else:
            _heartbeat(f"[smartnarrator] LLM request {attempt + 1}/{attempts}…")

        t0 = time.monotonic()
        try:
            resp: LlmResponse = client.chat(messages=messages, response_format=response_format)
        except Exception as exc:  # noqa: BLE001 — surface as retryable schema call error
            elapsed = time.monotonic() - t0
            last_errors = [f"transport/error: {exc}"]
            last_raw = None
            _heartbeat(
                f"[smartnarrator] LLM transport error after {elapsed:.1f}s: {exc}"
            )
            continue

        elapsed = time.monotonic() - t0
        last_raw = resp.content
        _heartbeat(
            f"[smartnarrator] LLM responded in {elapsed:.1f}s "
            f"({len(resp.content)} chars) — validating…"
        )
        try:
            payload_text = _extract_json_object(resp.content)
            data = json.loads(payload_text)
        except (SchemaCallError, json.JSONDecodeError) as exc:
            last_errors = [str(exc)]
            _heartbeat(f"[smartnarrator] JSON parse failed: {exc}")
            continue

        if sanitize is not None:
            try:
                data = sanitize(data)
            except Exception as exc:  # noqa: BLE001
                last_errors = [f"sanitize crashed: {exc}"]
                _heartbeat(f"[smartnarrator] sanitize failed: {exc}")
                continue

        errors = validate_against_schema(data, schema)
        # Only run forensic guards on schema-valid payloads; incomplete objects
        # must not KeyError-crash the process.
        if not errors and guard is not None:
            try:
                errors.extend(guard(data))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"guard crashed: {exc}")
        if not errors:
            return data, resp.content
        last_errors = errors
        _heartbeat(
            f"[smartnarrator] validation failed ({len(errors)} error(s)): "
            f"{errors[0][:160]}"
        )

    raise SchemaCallError(
        f"schema call failed after {attempts} attempt(s)",
        raw=last_raw,
        errors=last_errors,
    )
