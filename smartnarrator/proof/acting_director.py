"""The acting coach: an LLM pass that writes a performance note and stress marks for dialogue beats."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from smartnarrator import acting as acting_mod
from smartnarrator.llm.client import HttpLlmClient
from smartnarrator.llm.schema_call import SchemaCallError, schema_call
from smartnarrator.log import utc_now
from smartnarrator.paths import load_prompt, load_schema
from smartnarrator.proof.service import ProofError, _open_job, patch_beat

SCENE_BEFORE = 10
SCENE_AFTER = 3
SCENE_TEXT_CHARS = 400
HINT_CHARS = 400
BRIEF_FILENAME = "acting_brief.json"
BRIEF_PART_CHARS = 12000  # per request, with the running brief, inside an 8k-token context
DIRECTED_TYPES = ("dialogue", "narration")
NARRATION_MIN_DRAMA = 2  # 0 ordinary .. 3 story peak; below this narration is read plainly


def _display_name(name: str) -> str:
    """Cast slots like "Jenny (dialogue)" are one person to the coach."""
    return re.sub(r"\s*\((dialogue|narration)\)\s*$", "", name or "").strip() or name


def _speak_text(beat: Any) -> str:
    text = beat["tts_ready_text"] if beat["tts_ready_text"] is not None else beat["raw_text"]
    return " ".join((text or "").split())


def _scene_item(beat: Any, names: dict[str, str]) -> dict[str, str]:
    kind = beat["beat_type"]
    who = "narrator" if kind == "narration" else _display_name(names.get(beat["speaker_id"] or "", beat["speaker_label"]))
    text = _speak_text(beat)
    if len(text) > SCENE_TEXT_CHARS:
        text = text[: SCENE_TEXT_CHARS - 1].rstrip() + "…"
    return {"type": kind, "speaker": who, "text": text}


def _fill_acting(data: Any) -> Any:
    """Models often omit the fields they consider default; fill them instead of failing."""
    if not isinstance(data, dict):
        return data
    raw_marks = data.get("stress") or []
    if isinstance(raw_marks, str):
        try:
            raw_marks = json.loads(raw_marks)
        except json.JSONDecodeError:
            raw_marks = []
    if isinstance(raw_marks, dict):
        raw_marks = [raw_marks] if "span" in raw_marks else []
    if not isinstance(raw_marks, list):
        raw_marks = []
    marks = []
    for m in raw_marks:
        if isinstance(m, str):
            m = {"span": m}
        if not isinstance(m, dict) or not str(m.get("span") or "").strip():
            continue
        marks.append(
            {
                "span": str(m["span"]),
                "kind": str(m.get("kind") or "stress").strip().lower(),
                "part": str(m.get("part") or ""),
                "occurrence": int(m.get("occurrence") or 0) if str(m.get("occurrence") or "0").isdigit() else 0,
            }
        )
    out: dict[str, Any] = {"reading": str(data.get("reading") or "")[:600]}
    if "drama" in data:
        try:
            out["drama"] = max(0, min(3, int(data.get("drama") or 0)))
        except (TypeError, ValueError):
            out["drama"] = 0
    return {**out, "note": str(data.get("note") or ""), "stress": marks[:4]}


def _speaker_info(char: Any, label: str) -> dict[str, Any]:
    if char is None:
        return {"name": _display_name(label)}
    info: dict[str, Any] = {
        "name": _display_name(char["canonical_name"]),
        "gender": char["gender"],
        "age": char["age_bracket"],
    }
    try:
        traits = [str(t) for t in json.loads(char["vocal_traits"] or "[]") if str(t).strip()]
    except (json.JSONDecodeError, TypeError):
        traits = []
    if char["accent"]:
        traits.append(str(char["accent"]))
    if traits:
        info["vocal_traits"] = traits
    return info


def _syllable_span_to_word(text: str, mark: dict[str, Any]) -> dict[str, Any]:
    """Models sometimes put the stressed syllable ("Def") in `span`; make it the word + `part`."""
    span = str(mark.get("span") or "")
    want = acting_mod.words(span)
    if len(want) != 1 or acting_mod.find_span(text, span) is not None:
        return mark
    for w in re.findall(r"[A-Za-z\u2018\u2019']+", text):
        if acting_mod.words(w) and acting_mod.words(w)[0].startswith(want[0]):
            return {**mark, "span": w, "part": mark.get("part") or want[0]}
    return mark


def _clean_marks(text: str, out: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Normalize the model's answer and drop marks that do not match the line."""
    marks = []
    for m in out.get("stress") or []:
        if not isinstance(m, dict):
            continue
        mark = {"span": m.get("span"), "kind": m.get("kind")}
        if m.get("part"):
            mark["part"] = m["part"]
        if m.get("occurrence"):
            mark["occurrence"] = m["occurrence"]
        marks.append(_syllable_span_to_word(text, mark))
    acting = acting_mod.normalize_acting({"note": out.get("note"), "stress": marks})
    dropped: list[str] = []
    kept = []
    for m in acting.get("stress") or []:
        if acting_mod.unmatched_marks(text, {"stress": [m]}):
            dropped.append(m["span"])
        else:
            kept.append(m)
    if acting:
        acting = {**acting, "stress": kept}
        if not kept and not acting.get("note"):
            acting = {}
    return acting, dropped


_BRIEF_LOCK = threading.Lock()


def _acting_client(cfg: Any) -> tuple[Any, Any]:
    dcfg = cfg.llm_for("acting")
    temp = 0.2 if cfg.acting.temperature is None else float(cfg.acting.temperature)
    return dcfg, HttpLlmClient(dcfg, temperature=temp)


def _book_parts(text: str, size: int = BRIEF_PART_CHARS) -> list[str]:
    """Split at paragraph breaks into parts of at most ~`size` characters."""
    parts: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        if cur and len(cur) + len(para) + 2 > size:
            parts.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
        while len(cur) > size:
            parts.append(cur[:size])
            cur = cur[size:]
    if cur.strip():
        parts.append(cur)
    return parts


def story_brief(job_id: str, *, redo: bool = False, **kwargs: Any) -> str:
    """A short cast briefing for the whole book (premise, characters, dynamic), cached per project."""
    cfg, root, conn, _logger = _open_job(job_id, **kwargs)
    conn.close()
    path = root / job_id / BRIEF_FILENAME
    source = (root / job_id / "source.txt").read_text(encoding="utf-8")
    key = hashlib.sha256(source.encode("utf-8")).hexdigest()
    with _BRIEF_LOCK:
        if not redo and path.is_file():
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                if doc.get("source_sha256") == key and doc.get("brief"):
                    return str(doc["brief"])
            except (OSError, json.JSONDecodeError):
                pass
        dcfg, client = _acting_client(cfg)
        system = load_prompt("acting_brief_system.md")
        brief = ""
        parts = _book_parts(source)
        for i, part in enumerate(parts, 1):
            print(
                f"[smartnarrator] direct-acting — story brief, part {i}/{len(parts)}",
                file=sys.stderr,
                flush=True,
            )
            user = f"BRIEF SO FAR:\n{brief or '(empty)'}\n\nPART {i} OF {len(parts)}:\n{part}"
            resp = client.chat(messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
            brief = (resp.content or "").strip() or brief
        if not brief:
            raise ProofError("the acting coach could not write a story brief")
        path.write_text(
            json.dumps(
                {"source_sha256": key, "model": dcfg.model_name, "created_at": utc_now(), "brief": brief},
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
        return brief


def direct_beat(
    job_id: str,
    beat_id: str,
    hint: str = "",
    *,
    revise: bool = False,
    imitation: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Ask the acting coach about one dialogue or narration beat. Nothing is saved; returns the proposal.

    `revise`: the hint is an instruction about the beat's current direction, which the coach
    edits rather than starting over. `imitation`: cues measured from the operator reading
    the line (see voice_coach.reading_cues); the coach writes direction that reproduces it.
    """
    hint = " ".join((hint or "").split())[:HINT_CHARS]
    cfg, _root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        beat = conn.execute(
            "SELECT * FROM audio_beats WHERE id = ? AND job_id = ?", (beat_id, job_id)
        ).fetchone()
        if beat is None:
            raise ProofError(f"beat not found: {beat_id}")
        if beat["beat_type"] not in DIRECTED_TYPES:
            raise ProofError(f"acting direction is for dialogue and narration, not {beat['beat_type']} beats")
        text = _speak_text(beat)
        if not text:
            raise ProofError("this beat has no speakable text")

        names = {
            r["id"]: r["canonical_name"]
            for r in conn.execute("SELECT id, canonical_name FROM characters WHERE job_id = ?", (job_id,))
        }
        char = (
            conn.execute("SELECT * FROM characters WHERE id = ?", (beat["speaker_id"],)).fetchone()
            if beat["speaker_id"]
            else None
        )
        narrator = conn.execute(
            """
            SELECT canonical_name FROM characters
            WHERE job_id = ? AND merged_into_id IS NULL AND voices_chapter_narration = 1 AND lower(canonical_name) != 'narrator'
            LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        rows = conn.execute(
            "SELECT * FROM audio_beats WHERE chapter_id = ? ORDER BY start_offset, beat_order, id",
            (beat["chapter_id"],),
        ).fetchall()
        idx = next(i for i, r in enumerate(rows) if r["id"] == beat_id)
        before = [_scene_item(r, names) for r in rows[max(0, idx - SCENE_BEFORE) : idx] if _speak_text(r)]
        after = [_scene_item(r, names) for r in rows[idx + 1 : idx + 1 + SCENE_AFTER] if _speak_text(r)]
        try:
            delivery = json.loads(beat["delivery_notes"] or "{}")
        except json.JSONDecodeError:
            delivery = {}

        try:
            current = acting_mod.normalize_acting(beat["acting_json"])
        except (KeyError, IndexError):
            current = {}
        narration = beat["beat_type"] == "narration"
        request: dict[str, Any] = {
            "story": story_brief(job_id, **kwargs),
            "line": text,
            "scene_before": before,
            "scene_after": after,
        }
        if not narration:
            request["speaker"] = _speaker_info(char, beat["speaker_label"])
            request["director"] = {"mood": beat["tenor_mood_tone"] or "neutral", **delivery}
        if narrator:
            request["narrator"] = _display_name(narrator["canonical_name"])
        if hint:
            request["operator_hint"] = hint
        if revise and (current.get("note") or current.get("stress")):
            request["current_direction"] = {"note": current.get("note", ""), "stress": current.get("stress", [])}
        if imitation:
            request["recorded_reading"] = imitation
        if imitation:
            prompt, schema = "acting_imitate_system.md", "acting.schema.json"
        elif narration:
            prompt, schema = "acting_narration_system.md", "acting_narration.schema.json"
        else:
            prompt, schema = "acting_system.md", "acting.schema.json"

        dcfg, client = _acting_client(cfg)
        try:
            out, _raw = schema_call(
                client,
                system=load_prompt(prompt),
                user=json.dumps(request, ensure_ascii=False, separators=(",", ":")),
                schema=load_schema(schema),
                json_mode=dcfg.json_mode,
                max_retries=dcfg.max_retries,
                sanitize=_fill_acting,
                retry_hint="`kind` must be one of: stress, rise, drop, punch, drain, collapse.",
            )
        except SchemaCallError as exc:
            detail = "; ".join(str(e)[:160] for e in list(exc.errors)[:3]) or str(exc)
            raise ProofError(f"acting coach call failed: {detail}") from exc

        acting, dropped = _clean_marks(text, out)
        drama = out.get("drama")
        if narration and not hint and not imitation and int(drama or 0) < NARRATION_MIN_DRAMA:
            acting = {}  # the narrator stays calm unless the moment is really dramatic
        if narration and not imitation and acting.get("stress"):
            kept = [m for m in acting["stress"] if m["kind"] in acting_mod.NARRATION_KINDS][:2]
            dropped += [m["span"] for m in acting["stress"] if m not in kept]
            acting = {**acting, "stress": kept}
            if not kept and not acting.get("note"):
                acting = {}
        return {
            "beat_id": beat_id,
            "text": text,
            "model": dcfg.model_name,
            "hint": hint,
            "current": current,
            "proposal": acting,
            "dropped_marks": dropped,
            "reading": str(out.get("reading") or ""),
            "drama": drama,
        }
    finally:
        conn.close()


def direct_job(
    job_id: str,
    *,
    workers: int = 2,
    redo: bool = False,
    limit: int = 0,
    narration: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """
    Coach every dialogue beat (and narration beat with `narration`) not coached yet; all with `redo`.

    Lines the coach leaves plain are marked as coached, so a later run does not ask again.
    Mark OK is only cleared on lines whose direction actually changed.
    """
    types = ("dialogue", "narration") if narration else ("dialogue",)
    _cfg, _root, conn, _logger = _open_job(job_id, **kwargs)
    try:
        beats = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT b.id, b.beat_type, b.acting_json FROM audio_beats b
                JOIN chapters ch ON ch.id = b.chapter_id
                WHERE b.job_id = ? AND b.beat_type IN ({",".join("?" * len(types))})
                ORDER BY ch.chapter_index, b.start_offset, b.beat_order
                """,
                (job_id, *types),
            )
        ]
    finally:
        conn.close()

    def coached(b: dict[str, Any]) -> bool:
        a = acting_mod.normalize_acting(b["acting_json"])
        return bool(a.get("coached")) or acting_mod.has_direction(a)

    todo = [b for b in beats if redo or not coached(b)]
    if limit and limit > 0:
        todo = todo[:limit]
    total = len(todo)
    print(
        f"[smartnarrator] direct-acting — {total} {' + '.join(types)} beats to direct "
        f"({len(beats) - total} already coached or past --limit)",
        file=sys.stderr,
        flush=True,
    )

    if todo:
        story_brief(job_id, **kwargs)  # once, before the workers need it
    lock = threading.Lock()
    t0 = time.time()
    counts = {"directed": 0, "plain": 0, "errors": 0}
    errors: list[dict[str, str]] = []

    def run_one(b: dict[str, Any]) -> None:
        try:
            res = direct_beat(job_id, b["id"], **kwargs)
            new = {**res["proposal"], "coached": True}
            old = acting_mod.hash_payload(acting_mod.normalize_acting(b["acting_json"]))
            changed = acting_mod.hash_payload(new) != old
            with lock:  # one writer at a time
                patch_beat(job_id, b["id"], acting=new, clear_proof_ok=changed, **kwargs)
                counts["directed" if acting_mod.has_direction(res["proposal"]) else "plain"] += 1
        except Exception as exc:  # noqa: BLE001 - network / model hiccup: record & continue
            with lock:
                counts["errors"] += 1
                errors.append({"beat_id": b["id"], "error": f"{type(exc).__name__}: {exc}"[:300]})

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        futs = [pool.submit(run_one, b) for b in todo]
        for _ in as_completed(futs):
            done += 1
            print(
                f"[smartnarrator] direct-acting — beat {done}/{total} ({(time.time() - t0) / done:.1f}s/beat)",
                file=sys.stderr,
                flush=True,
            )
    return {"job_id": job_id, "total": total, **counts, "error_details": errors[:20]}
