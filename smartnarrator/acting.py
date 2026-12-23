"""
Acting direction for a beat: a performance note plus word/syllable stress marks.

A beat's `acting` is `{"note": str, "stress": [mark, ...], "take": int}`.

* `note` describes the performance in plain words (subtext, energy, where pitch falls or
  rises). It is given to the acting model (Qwen3-TTS) together with the character's voice
  description.
* `stress` marks name the exact word, phrase or syllable that needs weight, and what kind:
  `{"span": "definitely", "part": "def", "kind": "punch"}`. Marks do two things: the stressed
  text is capitalized for the acting model, and the mark is applied as a loudness / pitch /
  length edit on the rendered audio (see tools/performance.py), because acting models do not
  reliably put stress where it is asked for.
* `take` selects an alternate random read of the same direction.
* `source` (optional) is the sha256 of a recording of the operator reading the line
  (`work/<job>/performances/<sha>.wav`). That recording is the performance: it is converted into
  the character's voice instead of being acted by Qwen3-TTS, and no stress edits are applied.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

# Stress kinds. The acting model (Qwen3-TTS) follows a spoken note plus capitals on the stressed
# word well for ordinary emphasis, so `stress`, `rise` and `drop` only capitalize the text for it
# and leave the audio alone. It cannot be trusted to put a hard stress on a syllable or to let
# energy drain away, so `punch`, `drain` and `collapse` also reshape the rendered audio:
# gain_db / semitones are (start, end) across the span; `hold` keeps the end value to the end of
# the line; `after` applies a smaller edit to the word that follows. `punch` and `drain` values
# were tuned by ear on the project's lead character; `collapse` is a stronger drain, untuned.
STRESS_KINDS: dict[str, dict[str, Any]] = {
    "stress": {"help": "firm emphasis on a word (capitalized for the acting model)"},
    "rise": {"help": "pitch lifts on this word, e.g. an incredulous 'me?' (capitalized)"},
    "drop": {
        "help": "pitch drops on this word but with more energy, e.g. an accusing 'you' (capitalized)",
    },
    "punch": {
        "gain_db": (10, 10), "semitones": (5, 5), "stretch": 1.35,
        "after": {"gain_db": (-3, -3), "semitones": (-2, -2)},
        "help": "hard, forceful emphasis; the next word is pulled down (shutting something down)",
    },
    "drain": {
        "gain_db": (0, -10), "semitones": (0, -3), "stretch": 1.15, "hold": True,
        "help": "energy and pitch run out across the span and stay low (defeat)",
    },
    "collapse": {
        "gain_db": (-2, -16), "semitones": (-1, -5), "stretch": 1.3, "hold": True,
        "help": "a stronger drain; nearly fades out",
    },
}
# Kinds whose words are capitalized for the acting model (the others only get the audio edit).
CAPS_KINDS = frozenset({"stress", "punch", "rise", "drop"})

# Bump when the performance pipeline or the stress presets change: cached renders are redone.
PERFORM_VERSION = "perform-v1"
MAX_NOTE_CHARS = 600
MAX_MARKS = 8
# Longer text is read by plain IndexTTS even when it has direction (the voice conversion step
# works on at most ~25 s of audio).
MAX_ACTED_CHARS = 400
PERFORMANCES_DIR = "performances"


def recording_path(job_dir: Any, sha: str) -> Any:
    """Where an operator recording used as a `source` performance is kept."""
    from pathlib import Path

    return Path(job_dir) / PERFORMANCES_DIR / f"{sha}.wav"
# Narration is coloured, never performed: no punch / collapse / rise.
NARRATION_KINDS = frozenset({"stress", "drop", "drain"})


@dataclass(frozen=True)
class Mark:
    span: str
    kind: str
    part: str = ""  # leading letters of the span's first word (a syllable), e.g. "def"
    occurrence: int = 0  # which occurrence of the span in the text (0 = first)

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"span": self.span, "kind": self.kind}
        if self.part:
            d["part"] = self.part
        if self.occurrence:
            d["occurrence"] = self.occurrence
        return d


def _norm(text: str) -> str:
    return (text or "").replace("\u2019", "'").replace("\u2018", "'").lower()


def words(text: str) -> list[str]:
    """Lowercase letter-words, apostrophes dropped. Must match tools/performance.norm_words."""
    return [w.replace("'", "") for w in re.findall(r"[a-z']+", _norm(text)) if w.replace("'", "")]


def _word_matches(text: str) -> list[re.Match[str]]:
    return [m for m in re.finditer(r"[A-Za-z\u2018\u2019']+", text) if words(m.group())]


def find_span(text: str, span: str, occurrence: int = 0) -> tuple[int, int] | None:
    """Character range in `text` of `span` (a phrase of whole words), or None."""
    want = words(span)
    ms = _word_matches(text)
    toks = [words(m.group())[0] for m in ms]
    hits = [i for i in range(len(toks)) if toks[i : i + len(want)] == want] if want else []
    if not hits:
        return None
    i = hits[min(occurrence, len(hits) - 1)]
    return ms[i].start(), ms[i + len(want) - 1].end()


def normalize_acting(raw: Any) -> dict[str, Any]:
    """Coerce stored/LLM/user input into a clean acting dict ({} when there is nothing)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return {}
    if not isinstance(raw, dict):
        return {}
    note = " ".join(str(raw.get("note") or "").split())[:MAX_NOTE_CHARS]
    marks: list[dict[str, Any]] = []
    for m in raw.get("stress") or []:
        if not isinstance(m, dict):
            continue
        kind = str(m.get("kind") or "").strip().lower()
        span = " ".join(str(m.get("span") or "").split())
        if kind not in STRESS_KINDS or not words(span):
            continue
        part = "".join(words(str(m.get("part") or ""))[:1])
        mark = Mark(span=span, kind=kind, part=part, occurrence=max(0, int(m.get("occurrence") or 0)))
        marks.append(mark.as_dict())
        if len(marks) >= MAX_MARKS:
            break
    take = max(0, int(raw.get("take") or 0))
    source = str(raw.get("source") or "").strip().lower()
    source = source if re.fullmatch(r"[0-9a-f]{64}", source) else ""
    out: dict[str, Any] = {"note": note, "stress": marks} if note or marks or source else {}
    if source:
        out["source"] = source  # sha256 of the operator's recording, performed in the character's voice
    if take:
        out["take"] = take
    if raw.get("coached"):
        out["coached"] = True  # the coach has looked at this line (it may have chosen no direction)
    return out


def has_direction(acting: dict[str, Any] | None) -> bool:
    return bool(acting) and bool(acting.get("note") or acting.get("stress") or acting.get("source"))


def unmatched_marks(text: str, acting: dict[str, Any]) -> list[str]:
    """Marks whose span (or syllable) is not in `text`, e.g. after the beat text was edited."""
    bad = []
    for m in acting.get("stress") or []:
        if find_span(text, m["span"], m.get("occurrence", 0)) is None:
            bad.append(m["span"])
            continue
        part = m.get("part")
        if part and not words(m["span"])[0].startswith(part):
            bad.append(f"{m['span']} ({part})")
    return bad


def qwen_text(text: str, acting: dict[str, Any]) -> str:
    """The text the acting model reads: stressed words (or syllables) in capitals."""
    spans: list[tuple[int, int]] = []
    for m in acting.get("stress") or []:
        if m["kind"] not in CAPS_KINDS:
            continue
        found = find_span(text, m["span"], m.get("occurrence", 0))
        if found is None:
            continue
        start, end = found
        part = m.get("part")
        if part:
            first = _word_matches(text[start:end])[0]
            letters = len(part)
            seen = 0
            cut = start + first.start()
            for i, ch in enumerate(text[start + first.start() :], start + first.start()):
                if ch.isalpha():
                    seen += 1
                if seen == letters:
                    cut = i + 1
                    break
            spans.append((start + first.start(), cut))
        else:
            spans.append((start, end))
    out = text
    for start, end in sorted(spans, reverse=True):
        out = out[:start] + out[start:end].upper() + out[end:]
    return out.replace("\u2019", "'").replace("\u2018", "'")


def server_edits(text: str, acting: dict[str, Any]) -> list[dict[str, Any]]:
    """Audio edits for tools/performance.apply_edits, one per mark (plus follow-on edits)."""
    edits: list[dict[str, Any]] = []
    for m in acting.get("stress") or []:
        preset = STRESS_KINDS[m["kind"]]
        found = find_span(text, m["span"], m.get("occurrence", 0))
        if found is None:
            continue
        if "gain_db" not in preset:
            continue  # capitalization only
        edit: dict[str, Any] = {
            "span": m["span"],
            "occurrence": _occurrence_among_words(text, found[0], m["span"]),
            "gain_db": list(preset["gain_db"]),
            "semitones": list(preset["semitones"]),
            "stretch": preset["stretch"],
            "hold": bool(preset.get("hold")),
        }
        if m.get("part"):
            edit["part"] = m["part"]
        edits.append(edit)
        after = preset.get("after")
        if after:
            nxt = _word_after(text, found[1])
            if nxt:
                edits.append(
                    {
                        "span": nxt[0],
                        "occurrence": _occurrence_among_words(text, nxt[1], nxt[0]),
                        "gain_db": list(after["gain_db"]),
                        "semitones": list(after["semitones"]),
                    }
                )
    return edits


def _word_after(text: str, pos: int) -> tuple[str, int] | None:
    for m in _word_matches(text[pos:]):
        return m.group(), pos + m.start()
    return None


def _occurrence_among_words(text: str, start: int, span: str) -> int:
    """How many earlier occurrences of the same word sequence precede `start` (for the aligner)."""
    want = words(span)
    ms = _word_matches(text)
    toks = [words(m.group())[0] for m in ms]
    count = 0
    for i in range(len(toks) - len(want) + 1):
        if toks[i : i + len(want)] != want:
            continue
        if ms[i].start() >= start:
            break
        count += 1
    return count


def instruct(voice_design_prompt: str, note: str) -> str:
    """Instruction for the acting model: who the voice is, then how this line is performed."""
    voice = (voice_design_prompt or "").strip().rstrip(".,; ")
    note = (note or "").strip()
    return f"{voice}. Delivery: {note}" if note else voice


TAKE_SEEDS = (7, 31, 101, 257, 509, 1021, 2053, 4099)


def seed_for(text: str, acting: dict[str, Any]) -> int:
    """Seed for the acting model; `take` walks a fixed sequence so a liked take re-renders identically."""
    take = int(acting.get("take", 0) or 0)
    if take < len(TAKE_SEEDS):
        return TAKE_SEEDS[take]
    return int(hashlib.sha256(f"{text}|{take}".encode("utf-8")).hexdigest()[:8], 16)


def hash_payload(acting: dict[str, Any] | None) -> dict[str, Any] | None:
    """What goes into a beat's content hash (None keeps older beats' hashes unchanged)."""
    if not has_direction(acting):
        return None
    clean = {k: v for k, v in normalize_acting(acting).items() if k != "coached"}
    return {**clean, "pipeline": PERFORM_VERSION}
