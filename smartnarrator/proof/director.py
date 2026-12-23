"""Re-run the AI director on a single beat and return a proposal (nothing is saved)."""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from smartnarrator.analysis import attribution as attr
from smartnarrator.analysis.preparse import QUOTE
from smartnarrator.analysis.sanitize import reject_unknown_refs
from smartnarrator.llm.client import HttpLlmClient
from smartnarrator.llm.schema_call import SchemaCallError, schema_call
from smartnarrator.log import utc_now
from smartnarrator.paths import load_prompt, load_schema
from smartnarrator.proof.service import ProofError, _open_job, patch_beat

NEIGHBORS_BEFORE = 6
NEIGHBORS_AFTER = 2
MAX_NOTE_CHARS = 400
AUDIT_FILENAME = "director_audit.json"
DELIVERY_KEYS = ("intensity", "pace", "whisper", "shout", "hesitation")
APPLY_FIELDS = ("speaker", "mood", "delivery")
DIRECTOR_RETRY_HINT = (
    "Put mood, pace, intensity, whisper, shout and hesitation directly on each resolution / mood "
    "object (not inside a nested 'delivery' object), and add no other keys."
)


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


def _fill_delivery(item: Any) -> Any:
    """Models often drop delivery fields they consider default; fill them instead of failing."""
    if not isinstance(item, dict):
        return item
    filled = {k: v for k, v in item.items() if v is not None}
    # Models also nest the fields ({"delivery": {"mood": ...}}) or add tags from other passes.
    nested = filled.pop("delivery", None)
    if isinstance(nested, dict):
        for key, value in nested.items():
            if value is not None:
                filled.setdefault(key, value)
    filled.pop("speaker_tags", None)
    filled.setdefault("mood", "neutral")
    for key, default in attr.DEFAULT_DELIVERY.items():
        filled.setdefault(key, default)
    return filled


def normalize_director_output(data: Any) -> Any:
    if isinstance(data, dict):
        data = {
            **data,
            "resolutions": [_fill_delivery(r) for r in _as_list(data.get("resolutions"))],
            "moods": [_fill_delivery(m) for m in _as_list(data.get("moods"))],
        }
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
        WHERE chapter_id = ? AND start_offset < ? AND end_offset > ?
        ORDER BY is_user_locked DESC, start_offset LIMIT 1
        """,
        # Overlap, not containment: beats are trimmed of the span's quotation marks.
        (chapter_id, end, start),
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
        dcfg = cfg.llm_for("director")
        client = HttpLlmClient(dcfg, temperature=cfg.director_temperature())

        try:
            out, raw = schema_call(
                client,
                system=load_prompt("director_system.md"),
                user=json.dumps(request, ensure_ascii=False, separators=(",", ":")),
                schema=attr.director_schema(load_schema("director.schema.json"), request),
                json_mode=dcfg.json_mode,
                max_retries=dcfg.max_retries,
                sanitize=normalize_director_output,
                retry_hint=DIRECTOR_RETRY_HINT,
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
            "model": dcfg.model_name,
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


def _norm_token(value: object) -> str:
    return " ".join(str(value or "").lower().split())


def compare_director_proposal(
    current: dict[str, Any],
    proposal: dict[str, Any] | None,
    *,
    spans: list[dict[str, Any]] | None = None,
    cast_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Fields where `proposal` disagrees with `current` (`speaker`, `mood`, `delivery`)."""
    if not proposal:
        return {"no_proposal": True}
    names = cast_names or {}
    diffs: dict[str, Any] = {}

    cur_key = str(current.get("speaker_entity_key") or "").strip()
    cur_tokens = {_norm_token(cur_key)}
    if cur_key in names:
        cur_tokens.add(_norm_token(names[cur_key]))

    prop_key = str(proposal.get("speaker_entity_key") or "").strip()
    prop_tokens = {_norm_token(prop_key)}
    if prop_key in names:
        prop_tokens.add(_norm_token(names[prop_key]))
    if spans:
        for sp in spans:
            p = sp.get("proposed")
            if isinstance(p, dict):
                prop_tokens.add(_norm_token(p.get("speaker")))
                if p.get("speaker_name"):
                    prop_tokens.add(_norm_token(p.get("speaker_name")))
    prop_tokens.discard("")
    if prop_tokens and not (cur_tokens & prop_tokens):
        diffs["speaker"] = {
            "current": cur_key,
            "director": names.get(prop_key, prop_key),
            "director_key": prop_key,
        }

    cur_mood = str(current.get("tenor_mood_tone") or "").strip()
    prop_mood = str(proposal.get("tenor_mood_tone") or "").strip()
    if _norm_token(prop_mood) != _norm_token(cur_mood):
        diffs["mood"] = {"current": cur_mood, "director": prop_mood}

    cur_del = current.get("delivery_notes") or {}
    prop_del = proposal.get("delivery_notes") or {}
    del_diff = {
        k: {"current": cur_del.get(k), "director": prop_del.get(k)}
        for k in DELIVERY_KEYS
        if cur_del.get(k) != prop_del.get(k)
    }
    if del_diff:
        diffs["delivery"] = del_diff
    return diffs


def _audit_path(root: Path, job_id: str) -> Path:
    return root / job_id / AUDIT_FILENAME


def _write_audit_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def audit_job_director(
    job_id: str,
    *,
    workers: int = 2,
    redo: bool = False,
    limit: int = 0,
    **kwargs: Any,
) -> dict[str, Any]:
    """Re-run the AI Director across every dialogue beat (read-only on `pipeline.db`)."""
    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        beats = [
            dict(r)
            for r in conn.execute(
                """
                SELECT b.id, b.beat_order, b.chapter_id, b.speaker_label, b.raw_text
                FROM audio_beats b
                JOIN chapters ch ON ch.id = b.chapter_id
                WHERE b.job_id = ? AND b.beat_type = 'dialogue'
                ORDER BY ch.chapter_index, b.beat_order
                """,
                (job_id,),
            )
        ]
        cast_names = {
            r["entity_key"]: r["canonical_name"]
            for r in conn.execute(
                "SELECT entity_key, canonical_name FROM characters WHERE job_id = ? AND merged_into_id IS NULL",
                (job_id,),
            )
        }
    finally:
        conn.close()

    if limit and limit > 0:
        beats = beats[:limit]
    total = len(beats)
    out_path = _audit_path(root, job_id)

    saved_beats: dict[str, dict[str, Any]] = {}
    existing_doc = _load_audit_doc(out_path)
    reviewed_marks = existing_doc.get("reviewed") if isinstance(existing_doc.get("reviewed"), dict) else {}
    if not redo and isinstance(existing_doc.get("beats"), dict):
        saved_beats = dict(existing_doc["beats"])

    def _reusable(entry: dict[str, Any] | None) -> bool:
        if not entry:
            return False
        err = str(entry.get("error") or "")
        if not err:
            # Older audits stored only the proposal; re-run them to capture the director's reasons.
            return isinstance(entry.get("spans"), list)
        # Beats with no quoted speech are deterministic skips, not transient LLM failures.
        return "no quoted speech" in err

    todo = [b for b in beats if not _reusable(saved_beats.get(b["id"]))]
    cached = total - len(todo)
    print(
        f"[smartnarrator] director-audit — {cached}/{total} beats ({cached} cached, {len(todo)} to run)",
        file=sys.stderr,
        flush=True,
    )

    lock = threading.Lock()
    t0 = time.time()

    def save() -> None:
        # The studio can record decisions (reviewed / keep mine / applied) while the audit runs;
        # carry them over instead of overwriting them with the snapshot taken at start.
        disk = _load_audit_doc(out_path)
        reviewed = {**reviewed_marks, **(disk.get("reviewed") or {})}
        for bid, disk_entry in (disk.get("beats") or {}).items():
            mine = saved_beats.get(bid)
            if not isinstance(mine, dict) or not isinstance(disk_entry, dict):
                continue
            for key in ("applied", "dismissed"):
                if key in disk_entry and key not in mine:
                    mine[key] = disk_entry[key]
        _write_audit_atomic(
            out_path,
            {"job": job_id, "updated_at": utc_now(), "beats": saved_beats, "reviewed": reviewed},
        )

    def run_one(b: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        prev_entry = saved_beats.get(b["id"]) or {}
        prev_dismissed = bool(prev_entry.get("dismissed"))
        try:
            res = redirect_beat(job_id, b["id"], **kwargs)
            entry: dict[str, Any] = {
                "beat_id": b["id"],
                "text": (b["raw_text"] or "")[:200],
                "model": res["model"],
                "spans": res["spans"],
                "proposal": res["proposal"],
                "current": res["current"],
                "speakers_disagree": res["speakers_disagree"],
                "diffs": compare_director_proposal(
                    res["current"], res["proposal"], spans=res["spans"], cast_names=cast_names
                ),
                "audited_at": utc_now(),
            }
            if prev_dismissed:
                entry["dismissed"] = True
            if isinstance(prev_entry.get("applied"), dict):
                entry["applied"] = prev_entry["applied"]
            return b["id"], entry
        except ProofError as exc:
            return b["id"], {"beat_id": b["id"], "text": (b["raw_text"] or "")[:200], "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - network / model hiccup: record & continue
            return b["id"], {
                "beat_id": b["id"],
                "text": (b["raw_text"] or "")[:200],
                "error": f"{type(exc).__name__}: {exc}",
            }

    if todo:
        done_new = 0
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futs = [pool.submit(run_one, b) for b in todo]
            for fut in as_completed(futs):
                bid, entry = fut.result()
                with lock:
                    saved_beats[bid] = entry
                    done_new += 1
                    completed = cached + done_new
                    save()
                    elapsed = time.time() - t0
                    rate = elapsed / done_new
                    print(
                        f"[smartnarrator] director-audit — beat {completed}/{total} "
                        f"({bid[:8]}… · {rate:.1f}s/beat)",
                        file=sys.stderr,
                        flush=True,
                    )
    else:
        save()

    summary = get_director_audit(job_id, **kwargs)
    return {
        "job_id": job_id,
        "audit_path": str(out_path),
        "total_dialogue": summary["total_dialogue"],
        "audited": summary["audited"],
        "errors": summary["errors"],
        "skipped_no_quotes": summary["skipped_no_quotes"],
        "speaker_diffs": summary["speaker_diffs"],
        "any_diffs": summary["any_diffs"],
    }


def get_director_audit(job_id: str, **kwargs: Any) -> dict[str, Any]:
    """Load `director_audit.json` and recompute diffs against live `audio_beats` rows."""
    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        rows = conn.execute(
            """
            SELECT id, speaker_id, speaker_label, raw_text, tenor_mood_tone, delivery_notes
            FROM audio_beats
            WHERE job_id = ? AND beat_type = 'dialogue'
            """,
            (job_id,),
        ).fetchall()
        char_by_id: dict[str, str] = {}
        cast_names: dict[str, str] = {}
        for c in conn.execute(
            "SELECT id, entity_key, canonical_name FROM characters WHERE job_id = ? AND merged_into_id IS NULL",
            (job_id,),
        ):
            char_by_id[c["id"]] = c["entity_key"]
            cast_names[c["entity_key"]] = c["canonical_name"]
    finally:
        conn.close()

    total_dialogue = len(rows)
    live_ids = {r["id"] for r in rows}
    path = _audit_path(root, job_id)
    raw_doc = _load_audit_doc(path)
    reviewed_ids = sorted(bid for bid in (raw_doc.get("reviewed") or {}) if bid in live_ids)
    if not path.is_file() or not isinstance(raw_doc.get("beats"), dict) or not raw_doc["beats"]:
        return {
            "has_audit": False,
            "updated_at": None,
            "total_dialogue": total_dialogue,
            "audited": 0,
            "errors": 0,
            "skipped_no_quotes": 0,
            "dismissed": 0,
            "applied": 0,
            "reviewed": len(reviewed_ids),
            "reviewed_ids": reviewed_ids,
            "speaker_diffs": 0,
            "any_diffs": 0,
            "beats": {},
        }
    saved_beats = raw_doc["beats"]

    beats_out: dict[str, dict[str, Any]] = {}
    audited = 0
    errors = 0
    skipped_no_quotes = 0
    dismissed_count = 0
    speaker_diffs = 0
    any_diffs = 0

    for row in rows:
        bid = row["id"]
        entry = saved_beats.get(bid)
        if not isinstance(entry, dict):
            continue
        err = str(entry.get("error") or "")
        if err:
            if "no quoted speech" in err:
                skipped_no_quotes += 1
            else:
                errors += 1
            beats_out[bid] = {"beat_id": bid, "error": err, "no_quotes": "no quoted speech" in err}
            continue

        audited += 1
        try:
            cur_del = json.loads(row["delivery_notes"] or "{}")
        except json.JSONDecodeError:
            cur_del = {}
        cur_spk = char_by_id.get(row["speaker_id"] or "") or row["speaker_label"] or ""
        live_current = {
            "speaker_entity_key": cur_spk,
            "tenor_mood_tone": row["tenor_mood_tone"] or "",
            "delivery_notes": cur_del,
        }
        proposal = entry.get("proposal")
        spans = entry.get("spans")
        if not isinstance(spans, list) and isinstance(proposal, dict):
            prop_spk = str(proposal.get("speaker_entity_key") or "")
            spans = [
                {
                    "span_id": "audit",
                    "text": entry.get("text") or (row["raw_text"] or "")[:160],
                    "previous": {},
                    "preparse": {},
                    "proposed": {
                        "speaker": prop_spk,
                        "speaker_name": cast_names.get(prop_spk, prop_spk),
                        "confidence": None,
                        "evidence": "",
                        "mood": proposal.get("tenor_mood_tone") or "neutral",
                        "delivery": proposal.get("delivery_notes") or {},
                    },
                }
            ]
        diffs = compare_director_proposal(
            live_current,
            proposal if isinstance(proposal, dict) else None,
            spans=spans if isinstance(spans, list) else None,
            cast_names=cast_names,
        )
        is_dismissed = bool(entry.get("dismissed"))
        has_real_diff = bool(diffs) and "no_proposal" not in diffs
        if is_dismissed and has_real_diff:
            dismissed_count += 1
        elif has_real_diff:
            any_diffs += 1
            if "speaker" in diffs:
                speaker_diffs += 1

        beats_out[bid] = {
            "beat_id": bid,
            "from_audit": True,
            "dismissed": is_dismissed,
            "applied": entry.get("applied") if isinstance(entry.get("applied"), dict) else None,
            "model": entry.get("model") or "",
            "note": "",
            "current": live_current,
            "spans": spans or [],
            "proposal": proposal,
            "speakers_disagree": bool(entry.get("speakers_disagree")),
            "diffs": diffs,
            "audited_at": entry.get("audited_at"),
            "reasons_missing": not isinstance(entry.get("spans"), list),
        }

    return {
        "has_audit": True,
        "updated_at": raw_doc.get("updated_at") if isinstance(raw_doc, dict) else None,
        "total_dialogue": total_dialogue,
        "audited": audited,
        "errors": errors,
        "skipped_no_quotes": skipped_no_quotes,
        "dismissed": dismissed_count,
        "applied": sum(1 for b in beats_out.values() if b.get("applied")),
        "reviewed": len(reviewed_ids),
        "reviewed_ids": reviewed_ids,
        "speaker_diffs": speaker_diffs,
        "any_diffs": any_diffs,
        "beats": beats_out,
    }


def _load_audit_doc(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return doc if isinstance(doc, dict) else {}


def apply_director_audit(
    job_id: str,
    *,
    beat_ids: list[str] | None = None,
    fields: list[str] | tuple[str, ...] = APPLY_FIELDS,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Write the director's audited values onto beats in bulk.

    Only fields that actually differ are written. With no ``beat_ids``, every audited beat
    with a disagreement is updated except ones where the user chose "Keep mine". The values
    each beat had before are kept in the audit so the change can be undone per beat.
    """
    chosen = [f for f in fields if f in APPLY_FIELDS]
    if not chosen:
        raise ProofError("choose at least one of: speaker, mood, delivery")
    audit = get_director_audit(job_id, **kwargs)
    if not audit["has_audit"]:
        raise ProofError("run the director over the story first")
    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    path = _audit_path(root, job_id)
    doc = _load_audit_doc(path)
    saved = doc.setdefault("beats", {})

    explicit = beat_ids is not None
    targets = list(beat_ids) if explicit else list(audit["beats"])
    applied: list[str] = []
    skipped: list[dict[str, str]] = []
    for bid in targets:
        info = audit["beats"].get(bid)
        if not info or info.get("error") or not isinstance(info.get("proposal"), dict):
            if explicit:
                skipped.append({"beat_id": bid, "reason": "the director has no answer for this beat"})
            continue
        if info.get("dismissed") and not explicit:
            continue
        diffs = info.get("diffs") or {}
        prop = info["proposal"]
        patch: dict[str, Any] = {}
        if "speaker" in chosen and "speaker" in diffs:
            key = str(diffs["speaker"].get("director_key") or "")
            if key and key != "unknown":
                patch["speaker_entity_key"] = key
        if "mood" in chosen and "mood" in diffs and prop.get("tenor_mood_tone"):
            patch["tenor_mood_tone"] = prop["tenor_mood_tone"]
        if "delivery" in chosen and "delivery" in diffs:
            patch["delivery_notes"] = {
                **(info["current"].get("delivery_notes") or {}),
                **(prop.get("delivery_notes") or {}),
            }
        if not patch:
            continue
        try:
            patch_beat(job_id, bid, **patch, **kwargs)
        except ProofError as exc:
            skipped.append({"beat_id": bid, "reason": str(exc)})
            continue
        entry = dict(saved.get(bid) or {})
        prior = entry.get("applied") if isinstance(entry.get("applied"), dict) else {}
        done_fields = sorted(
            set(prior.get("fields") or [])
            | {f for f, k in (("speaker", "speaker_entity_key"), ("mood", "tenor_mood_tone"), ("delivery", "delivery_notes")) if k in patch}
        )
        entry["applied"] = {
            "at": utc_now(),
            "fields": done_fields,
            # Keep the oldest values so "undo" always returns to what the user had.
            "previous": prior.get("previous") or info["current"],
        }
        entry.pop("dismissed", None)
        saved[bid] = entry
        applied.append(bid)

    doc["updated_at"] = utc_now()
    _write_audit_atomic(path, doc)
    return {"applied_now": len(applied), "applied_ids": applied, "skipped": skipped, **get_director_audit(job_id, **kwargs)}


def revert_director_apply(job_id: str, beat_id: str, **kwargs: Any) -> dict[str, Any]:
    """Undo a bulk/individual director apply on one beat, restoring the values it had before."""
    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    path = _audit_path(root, job_id)
    doc = _load_audit_doc(path)
    entry = (doc.get("beats") or {}).get(beat_id)
    applied = entry.get("applied") if isinstance(entry, dict) else None
    if not isinstance(applied, dict):
        raise ProofError("the director's values were not applied to this beat")
    prev = applied.get("previous") or {}
    fields = set(applied.get("fields") or [])
    patch: dict[str, Any] = {}
    if "speaker" in fields and prev.get("speaker_entity_key"):
        patch["speaker_entity_key"] = prev["speaker_entity_key"]
    if "mood" in fields:
        patch["tenor_mood_tone"] = prev.get("tenor_mood_tone") or ""
    if "delivery" in fields:
        patch["delivery_notes"] = prev.get("delivery_notes") or {}
    if patch:
        patch_beat(job_id, beat_id, **patch, **kwargs)
    entry = dict(entry)
    entry.pop("applied", None)
    entry["dismissed"] = True  # the user has now rejected the director's values for this beat
    doc["beats"][beat_id] = entry
    doc["updated_at"] = utc_now()
    _write_audit_atomic(path, doc)
    return get_director_audit(job_id, **kwargs)


def set_director_reviewed(
    job_id: str, beat_ids: list[str], reviewed: bool = True, **kwargs: Any
) -> dict[str, Any]:
    """Record that the user has verified the attribution (speaker, mood, delivery) of beats."""
    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    path = _audit_path(root, job_id)
    doc = _load_audit_doc(path)
    marks = doc.setdefault("reviewed", {})
    for bid in beat_ids:
        if reviewed:
            marks[bid] = utc_now()
        else:
            marks.pop(bid, None)
    doc.setdefault("job", job_id)
    doc["updated_at"] = utc_now()
    _write_audit_atomic(path, doc)
    return get_director_audit(job_id, **kwargs)


def set_director_audit_dismissed(
    job_id: str, beat_id: str, dismissed: bool = True, **kwargs: Any
) -> dict[str, Any]:
    """Mark or unmark one beat's audit disagreement as dismissed."""
    _cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    path = _audit_path(root, job_id)
    if not path.is_file():
        raise ProofError("no director audit exists for this project yet")
    doc = json.loads(path.read_text(encoding="utf-8"))
    beats = doc.get("beats") if isinstance(doc, dict) else None
    if not isinstance(beats, dict) or beat_id not in beats:
        raise ProofError(f"beat {beat_id} is not in the director audit")
    entry = dict(beats[beat_id])
    if dismissed:
        entry["dismissed"] = True
    else:
        entry.pop("dismissed", None)
    beats[beat_id] = entry
    doc["updated_at"] = utc_now()
    _write_audit_atomic(path, doc)
    return get_director_audit(job_id, **kwargs)
