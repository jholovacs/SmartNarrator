"""Heteronym + ambiguous-abbreviation LLM pass."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from smartnarrator.analysis.hashutil import input_hash
from smartnarrator.analysis.llm_calls import begin_llm_call, find_valid_call
from smartnarrator.config import AppConfig
from smartnarrator.llm.client import LlmClient
from smartnarrator.llm.schema_call import SchemaCallError, schema_call
from smartnarrator.normalize.rules import Transform, find_ambiguous_abbrev_spans
from smartnarrator.paths import load_prompt, load_schema


def find_heteronym_spans(
    text: str,
    words: tuple[str, ...],
    *,
    reserved: list[tuple[int, int]] | None = None,
) -> list[dict[str, Any]]:
    reserved = list(reserved or [])
    spans: list[dict[str, Any]] = []
    if not words:
        return spans
    pattern = re.compile(
        r"(?i)\b(" + "|".join(re.escape(w) for w in words) + r")\b"
    )
    for m in pattern.finditer(text):
        start, end = m.start(), m.end()
        if any(start < b and end > a for a, b in reserved):
            continue
        spans.append(
            {
                "kind": "heteronym",
                "start": start,
                "end": end,
                "original": m.group(0),
                "hint": "choose the spoken form for this context",
            }
        )
        reserved.append((start, end))
    return spans


def neighbor_context(source: str, beat_start: int, beat_end: int) -> str:
    """One rough sentence before and after the beat slice."""
    before = source[max(0, beat_start - 240) : beat_start]
    after = source[beat_end : min(len(source), beat_end + 240)]
    # Trim to last/first sentence-ish break.
    for sep in (". ", "? ", "! ", "\n"):
        idx = before.rfind(sep)
        if idx >= 0:
            before = before[idx + len(sep) :]
            break
    for sep in (". ", "? ", "! ", "\n"):
        idx = after.find(sep)
        if idx >= 0:
            after = after[: idx + 1]
            break
    return f"{before.strip()} ⟦BEAT⟧ {after.strip()}".strip()


def run_heteronym_llm(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    chunk_id: str,
    beat_id: str,
    raw_text: str,
    context: str,
    candidates: list[dict[str, Any]],
    client: LlmClient,
    config: AppConfig,
) -> list[Transform]:
    """Ask the LLM to resolve candidate spans; return Transform list."""
    if not candidates:
        return []

    schema = load_schema("normalization.schema.json")
    system = load_prompt("normalize_system.md")
    prompt_version = config.pipeline.prompt_version
    ihash = input_hash(
        "normalize",
        prompt_version,
        raw_text,
        candidates,
        context,
    )

    existing = find_valid_call(
        conn,
        chunk_id=chunk_id,
        beat_id=beat_id,
        stage="normalize",
        input_hash=ihash,
        prompt_version=prompt_version,
    )
    if existing and existing["response_json"]:
        data = json.loads(existing["response_json"])
        return _transforms_from_llm(data, raw_text, candidates)

    user = (
        "Resolve pronunciation for the candidate spans only.\n\n"
        f"BEAT_TEXT:\n{raw_text}\n\n"
        f"CONTEXT:\n{context}\n\n"
        f"CANDIDATES:\n{json.dumps(candidates, ensure_ascii=False, indent=2)}\n\n"
        "Return JSON with tts_ready_text (full beat after your replacements) "
        "and transforms covering every candidate you change. "
        "If a candidate should stay as written, omit it or set replacement "
        "equal to original."
    )

    conn.execute("BEGIN IMMEDIATE")
    try:
        call_id = begin_llm_call(
            conn,
            job_id=job_id,
            chunk_id=chunk_id,
            beat_id=beat_id,
            stage="normalize",
            prompt_version=prompt_version,
            input_hash=ihash,
            request={"system": system, "user_len": len(user), "n_candidates": len(candidates)},
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    def _guard(data: dict[str, Any]) -> list[str]:
        return guard_normalize_llm(raw_text, data, candidates)

    ncfg = config.llm_for("normalize")
    try:
        data, raw = schema_call(
            client,
            system=system,
            user=user,
            schema=schema,
            json_mode=ncfg.json_mode,
            max_retries=ncfg.max_retries,
            guard=_guard,
        )
    except SchemaCallError as exc:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                """
                UPDATE llm_calls
                SET status = 'error', error = ?, response_raw = ?
                WHERE id = ?
                """,
                (str(exc)[:2000], (exc.raw or "")[:8000], call_id),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        raise

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            UPDATE llm_calls
            SET status = 'valid', response_raw = ?, response_json = ?, error = NULL
            WHERE id = ?
            """,
            (raw[:8000], json.dumps(data, ensure_ascii=False), call_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return _transforms_from_llm(data, raw_text, candidates)


def guard_normalize_llm(
    raw_text: str,
    data: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> list[str]:
    errors: list[str] = []
    transforms = data.get("transforms") or []
    cand_keys = {(c["start"], c["end"], c["original"]) for c in candidates}
    seen: list[tuple[int, int]] = []
    for t in transforms:
        start, end = int(t["start"]), int(t["end"])
        if start >= end or end > len(raw_text):
            errors.append(f"bad span {start}:{end}")
            continue
        original = t.get("original") or ""
        if raw_text[start:end] != original:
            errors.append(
                f"original mismatch at {start}:{end}: "
                f"{original!r} != {raw_text[start:end]!r}"
            )
        if (start, end, original) not in cand_keys and not any(
            start == c["start"] and end == c["end"] for c in candidates
        ):
            errors.append(f"transform not in candidates: {start}:{end}")
        if any(start < b and end > a for a, b in seen):
            errors.append(f"overlapping transform {start}:{end}")
        seen.append((start, end))
    return errors


def _transforms_from_llm(
    data: dict[str, Any],
    raw_text: str,
    candidates: list[dict[str, Any]],
) -> list[Transform]:
    out: list[Transform] = []
    for t in data.get("transforms") or []:
        start, end = int(t["start"]), int(t["end"])
        original = t["original"]
        replacement = t["replacement"]
        if original == replacement:
            continue
        if raw_text[start:end] != original:
            continue
        kind = t.get("kind") or "heteronym"
        if kind not in {
            "heteronym",
            "number",
            "date",
            "currency",
            "unit",
            "abbreviation",
            "lexicon",
        }:
            kind = "heteronym"
        out.append(
            Transform(
                kind=kind,
                start=start,
                end=end,
                original=original,
                replacement=replacement,
                ipa=t.get("ipa"),
                confidence=float(t.get("confidence") or 0.8),
                source="llm",
            )
        )
    # Drop LLM transforms that aren't on a candidate span.
    cand_spans = {(c["start"], c["end"]) for c in candidates}
    return [t for t in out if (t.start, t.end) in cand_spans]


def collect_llm_candidates(
    text: str,
    *,
    heteronym_words: tuple[str, ...],
    heteronyms_enabled: bool,
    reserved: list[tuple[int, int]],
) -> list[dict[str, Any]]:
    reserved = list(reserved)
    candidates: list[dict[str, Any]] = []
    if heteronyms_enabled:
        for span in find_heteronym_spans(text, heteronym_words, reserved=reserved):
            candidates.append(span)
            reserved.append((span["start"], span["end"]))
    for span in find_ambiguous_abbrev_spans(text):
        if any(span["start"] < b and span["end"] > a for a, b in reserved):
            continue
        candidates.append(span)
        reserved.append((span["start"], span["end"]))
    candidates.sort(key=lambda s: s["start"])
    return candidates
