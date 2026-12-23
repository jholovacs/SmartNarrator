"""Re-run the AI director on a single beat and return a proposal (nothing is saved)."""

from __future__ import annotations

import json
from typing import Any

from smartnarrator.analysis import attribution as attr
from smartnarrator.analysis.preparse import QUOTE
from smartnarrator.analysis.sanitize import reject_unknown_refs
from smartnarrator.llm.client import HttpLlmClient
from smartnarrator.llm.schema_call import SchemaCallError, schema_call
from smartnarrator.paths import load_prompt, load_schema
from smartnarrator.proof.service import ProofError, _open_job

NEIGHBORS_BEFORE = 6
NEIGHBORS_AFTER = 2
MAX_NOTE_CHARS = 400


def _as_list(value: Any) -> Any:
    """Models often return `{"span_id": {...}}` for a lone target instead of `[{...}]`."""
    if value is None:
        return []
    if isinstance(value, dict):
        if not value:
            return []
        if all(isinstance(v, dict) for v in value.values()) and "span_id" not in value:
            return [{"span_id": k, **v} if "span_id" not in v else v for k, v in value.items()]
        return [value]
    return value


def normalize_director_output(data: Any) -> Any:
    if isinstance(data, dict):
        data = {**data, "resolutions": _as_list(data.get("resolutions")), "moods": _as_list(data.get("moods"))}
    return data


def _latest_span_meta(conn: Any, chunk_id: str) -> dict[str, dict[str, Any]]:
    """Per-span speaker/confidence/evidence from the chunk's most recent director call."""
    row = conn.execute(
        """
        SELECT response_json FROM llm_calls
        WHERE chunk_id = ? AND stage = 'pass2' AND response_json IS NOT NULL
        ORDER BY created_at DESC LIMIT 1
        """,
        (chunk_id,),
    ).fetchone()
    if not row:
        return {}
    try:
        spans = (json.loads(row["response_json"]) or {}).get("spans") or {}
    except (ValueError, TypeError):
        return {}
    return spans if isinstance(spans, dict) else {}


def _db_speaker(conn: Any, chapter_id: str, start: int, end: int) -> str | None:
    """Speaker currently stored on the beat covering this span (reflects proofing fixes)."""
    row = conn.execute(
        """
        SELECT speaker_label FROM audio_beats
        WHERE chapter_id = ? AND start_offset <= ? AND end_offset >= ?
        ORDER BY is_user_locked DESC LIMIT 1
        """,
        (chapter_id, start, end),
    ).fetchone()
    return row["speaker_label"] if row and row["speaker_label"] else None


def redirect_beat(job_id: str, beat_id: str, note: str = "", **kwargs: Any) -> dict[str, Any]:
    """
    Ask the director again about one dialogue beat.

    Every quote span in the beat is treated as uncertain (even if the first pass
    was confident). Neighboring spans keep the speakers currently on their beats,
    so earlier proofing corrections count as context. `note` is an optional
    operator hint. Returns the current values, the director's proposal per span,
    and a merged proposal the UI can apply through the normal beat patch.
    """
    note = " ".join((note or "").split())[:MAX_NOTE_CHARS]
    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?", (beat_id, job_id)
        ).fetchone()
        if beat is None:
            raise ProofError(f"beat not found: {beat_id}")
        if beat["beat_type"] != "dialogue":
            raise ProofError(
                "The director only directs quoted speech; narration beats are always the "
                "narrator with neutral delivery. Edit the fields by hand or use Ask AI."
            )
        chunk = None
        if beat["chunk_id"]:
            chunk = conn.execute("SELECT * FROM chunks WHERE id = ?", (beat["chunk_id"],)).fetchone()
        if chunk is None:
            chunk = conn.execute(
                """
                SELECT * FROM chunks WHERE chapter_id = ?
                  AND start_offset <= ? AND end_offset >= ? LIMIT 1
                """,
                (beat["chapter_id"], beat["start_offset"], beat["start_offset"]),
            ).fetchone()
        if chunk is None:
            raise ProofError("could not find the chunk this beat belongs to")

        source = (root / job_id / "source.txt").read_text(encoding="utf-8")
        chunk_text = source[chunk["start_offset"] : chunk["end_offset"]]
        artifact = attr.build_pass1_artifact(
            conn, job_id=job_id, chunk=chunk, source_text=source, config=cfg
        )
        chunk_start = artifact["chunk_start"]

        def with_text(s: dict[str, Any]) -> dict[str, Any]:
            if "text" in s:
                return dict(s)
            return {**s, "text": chunk_text[s["start"] - chunk_start : s["end"] - chunk_start]}

        ordered = [
            *(artifact.get("context_before") or []),
            *(with_text(s) for s in artifact["spans"]),
            *(artifact.get("context_after") or []),
        ]
        hits = [
            i
            for i, s in enumerate(ordered)
            if s["kind"] == QUOTE and s["end"] > beat["start_offset"] and s["start"] < beat["end_offset"]
        ]
        # Only spans of this chunk can be targets (context spans carry no beat of their own here).
        in_chunk_ids = {s["span_id"] for s in artifact["spans"]}
        hits = [i for i in hits if ordered[i]["span_id"] in in_chunk_ids]
        if not hits:
            raise ProofError("this beat has no quoted speech for the director to attribute")
        first, last = hits[0], hits[-1]
        previous = _latest_span_meta(conn, chunk["id"])

        def overlay(s: dict[str, Any]) -> dict[str, Any]:
            spk = _db_speaker(conn, chunk["chapter_id"], s["start"], s["end"])
            if spk:
                return {**s, "speaker": spk, "confidence": attr.HIGH, "evidence": "db"}
            return s

        targets = []
        for i in hits:
            s = ordered[i]
            targets.append({**s, "confidence": attr.LOW})  # force: ask about it
        slim = {
            **artifact,
            "spans": targets,
            "context_before": [overlay(s) for s in ordered[max(0, first - NEIGHBORS_BEFORE) : first]],
            "context_after": [overlay(s) for s in ordered[last + 1 : last + 1 + NEIGHBORS_AFTER]],
        }
        # Spans between the first and last target that are not targets stay visible as context.
        between = [overlay(ordered[i]) for i in range(first, last + 1) if i not in hits]
        slim["context_before"] = slim["context_before"] + between

        cast = attr.build_cast(conn, job_id, slim)
        request = attr.plan_director(
            slim,
            chunk_text=chunk_text,
            context_before=slim["context_before"],
            context_after=slim["context_after"],
            cast=cast,
            mood_tagging=False,
        )
        if request is None:  # pragma: no cover - targets are non-empty by construction
            raise ProofError("nothing to direct")
        if note:
            request["note"] = note

        target_ids = {t["span_id"] for t in request["targets"]}
        cast_ids = {c["id"] for c in request["cast"]}
        client = HttpLlmClient(cfg.llm)
        from smartnarrator.analysis.pass2 import director_client

        try:
            out, raw = schema_call(
                director_client(client, cfg),
                system=load_prompt("director_system.md"),
                user=json.dumps(request, ensure_ascii=False, separators=(",", ":")),
                schema=attr.director_schema(load_schema("director.schema.json"), request),
                json_mode=cfg.llm.json_mode,
                max_retries=cfg.llm.max_retries,
                sanitize=normalize_director_output,
                guard=lambda d: reject_unknown_refs(
                    d, target_ids=target_ids, mood_ids=set(), cast_ids=cast_ids
                ),
            )
        except SchemaCallError as exc:
            detail = "; ".join(str(e)[:160] for e in list(exc.errors)[:3]) or str(exc)
            raise ProofError(f"director call failed: {detail}") from exc

        names = {c["id"]: c["name"] for c in request["cast"]}
        by_span = {r["span_id"]: r for r in out.get("resolutions") or []}
        spans_out = []
        for t in targets:
            res = by_span.get(t["span_id"])
            prev = previous.get(t["span_id"]) or {}
            item: dict[str, Any] = {
                "span_id": t["span_id"],
                "text": t["text"],
                "previous": {
                    "speaker": prev.get("speaker"),
                    "confidence": prev.get("confidence"),
                    "evidence": prev.get("evidence"),
                },
                "preparse": {"speaker": t.get("speaker"), "evidence": t.get("evidence")},
                "proposed": None,
            }
            if res:
                item["proposed"] = {
                    "speaker": res["speaker_id"],
                    "speaker_name": names.get(res["speaker_id"], res["speaker_id"]),
                    "confidence": res.get("confidence"),
                    "evidence": res.get("evidence"),
                    "mood": res.get("mood") or "neutral",
                    "delivery": {k: res.get(k, attr.DEFAULT_DELIVERY[k]) for k in attr.DEFAULT_DELIVERY},
                }
            spans_out.append(item)

        proposals = [s["proposed"] for s in spans_out if s["proposed"]]
        speakers = {p["speaker"] for p in proposals}
        merged = None
        if proposals:
            lead = proposals[0]
            merged = {
                "speaker_entity_key": lead["speaker"],
                "tenor_mood_tone": lead["mood"],
                "delivery_notes": lead["delivery"],
            }
        current_delivery: dict[str, Any]
        try:
            current_delivery = json.loads(beat["delivery_notes"] or "{}")
        except json.JSONDecodeError:
            current_delivery = {}
        return {
            "beat_id": beat_id,
            "note": note,
            "model": cfg.pipeline.director_model or cfg.llm.model_name,
            "current": {
                "speaker_entity_key": beat["speaker_label"],
                "tenor_mood_tone": beat["tenor_mood_tone"] or "",
                "delivery_notes": current_delivery,
            },
            "spans": spans_out,
            "proposal": merged,
            "speakers_disagree": len(speakers) > 1,
            "context_spans": len(request["spans"]),
        }
    finally:
        conn.close()
