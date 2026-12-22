"""Deterministic pre-parse: split chapter text into immutable quote/narration spans.

Spans carry exact absolute offsets into ``source.txt``. Downstream stages
(fast-path tagger, LLM director, coalescer) only attach metadata keyed by
``span_id``; they never create, drop or move span boundaries.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from smartnarrator.analysis.registry import normalize_alias

PREPARSE_VERSION = "preparse-v1"

QUOTE = "QUOTE_SPAN"
NARRATION = "NARRATION_SPAN"

HIGH = "high"
MEDIUM = "medium"
LOW = "low"

NARRATOR_KEY = "narrator"

DEFAULT_SCENE_BREAK_PATTERNS: tuple[str, ...] = (
    r"^\s*\*{3,}\s*$",
    r"^\s*-{3,}\s*$",
    r"^\s*(?:\*\s*){3,}$",
    r"^\s*#\s*$",
)


@dataclass(frozen=True)
class Paragraph:
    index: int
    start: int
    end: int
    scene_index: int
    scene_break_before: bool


@dataclass(frozen=True)
class Span:
    span_id: str
    kind: str
    start_offset: int
    end_offset: int
    chapter_index: int
    para_index: int
    scene_index: int
    continues_from_prev: bool = False


@dataclass(frozen=True)
class Attribution:
    span_id: str
    speaker_key: str | None
    confidence: str
    evidence: str
    candidate_speaker: str | None = None
    tag_surface: str | None = None


@dataclass
class TagResult:
    attributions: dict[str, Attribution]
    new_characters: dict[str, str] = field(default_factory=dict)  # entity_key -> name


# --------------------------------------------------------------------------
# Parse view (same length as the source, so offsets are shared)
# --------------------------------------------------------------------------

_VIEW_MAP = str.maketrans(
    {
        "“": '"', "”": '"', "„": '"', "‟": '"', "«": '"', "»": '"',
        "‘": "'", "’": "'", "‹": "'", "›": "'",
        "—": "-", "–": "-", "―": "-",
        "\u00a0": " ", "\t": " ", "\r": " ", "\n": " ",
    }
)


def parse_view(text: str) -> str:
    """Quotes/dashes/line wraps normalized 1:1 so indexes match ``text``."""
    view = text.translate(_VIEW_MAP)
    assert len(view) == len(text)
    return view


# --------------------------------------------------------------------------
# Paragraphs and scenes
# --------------------------------------------------------------------------


def _line_spans(text: str, start: int, end: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    pos = start
    while pos < end:
        nl = text.find("\n", pos, end)
        if nl < 0:
            spans.append((pos, end))
            break
        spans.append((pos, nl))
        pos = nl + 1
    return spans


def _compile(patterns: Iterable[str]) -> list[re.Pattern[str]]:
    out = []
    for p in patterns:
        try:
            out.append(re.compile(p))
        except re.error:
            continue
    return out


def _is_scene_break(line: str, scene_res: Sequence[re.Pattern[str]]) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    return any(p.match(stripped) or p.match(line) for p in scene_res)


def split_paragraphs(
    text: str,
    start: int = 0,
    end: int | None = None,
    *,
    scene_break_patterns: Iterable[str] = DEFAULT_SCENE_BREAK_PATTERNS,
    scene_break_offsets: Iterable[int] = (),
) -> list[Paragraph]:
    """
    Paragraphs are separated by blank lines, scene-break marker lines, or an
    indented first line. Single newlines inside a paragraph are line wraps.
    Regions with no blank lines at all treat every line as a paragraph.
    """
    end = len(text) if end is None else end
    scene_res = _compile(scene_break_patterns)
    lines = _line_spans(text, start, end)
    has_blank = any(not text[a:b].strip() for a, b in lines)

    raw: list[tuple[int, int, bool]] = []
    cur_s: int | None = None
    cur_e: int | None = None
    pending_break = False

    def flush() -> None:
        nonlocal cur_s, cur_e, pending_break
        if cur_s is not None and cur_e is not None and cur_e > cur_s:
            raw.append((cur_s, cur_e, pending_break))
            pending_break = False
        cur_s = cur_e = None

    for ls, le in lines:
        line = text[ls:le]
        if _is_scene_break(line, scene_res):
            flush()
            pending_break = True
            continue
        if not line.strip():
            flush()
            continue
        indented = line[:1] in ("\t", "\u3000") or line.startswith("  ")
        if cur_s is not None and (not has_blank or indented):
            flush()
        lead = len(line) - len(line.lstrip())
        trail = len(line) - len(line.rstrip())
        if cur_s is None:
            cur_s = ls + lead
        cur_e = le - trail
    flush()

    flagged = {i for i, _ in enumerate(raw) if raw[i][2]}
    for off in scene_break_offsets:
        if not (start <= off <= end):
            continue
        for i, (ps, _pe, _b) in enumerate(raw):
            if ps >= off:
                if i > 0:
                    flagged.add(i)
                break

    paras: list[Paragraph] = []
    scene = 0
    for i, (ps, pe, _b) in enumerate(raw):
        brk = i in flagged and i > 0
        if brk:
            scene += 1
        paras.append(Paragraph(i, ps, pe, scene, brk))
    return paras


# --------------------------------------------------------------------------
# Quote state machine
# --------------------------------------------------------------------------

_OPEN, _CLOSE, _EITHER = "open", "close", "either"
_OPENER_PREV = "([{-—–/"
_CLOSER_NEXT = ".,;:!?)]}-—–…"
_LEAD_PUNCT = ".,;:!?…)]}"


def _double_role(text: str, i: int, lo: int, hi: int) -> str | None:
    ch = text[i]
    if ch in "“„‟«":
        return _OPEN
    if ch in "”»":
        return _CLOSE
    if ch != '"':
        return None
    prev = text[i - 1] if i > lo else " "
    nxt = text[i + 1] if i + 1 < hi else " "
    prev_open = prev.isspace() or prev in _OPENER_PREV
    next_close = nxt.isspace() or nxt in _CLOSER_NEXT
    if prev_open and not next_close:
        return _OPEN
    if next_close and not prev_open:
        return _CLOSE
    return _EITHER


def _single_role(text: str, i: int, lo: int, hi: int) -> str | None:
    ch = text[i]
    if ch not in "‘’'‹›":
        return None
    prev = text[i - 1] if i > lo else " "
    nxt = text[i + 1] if i + 1 < hi else " "
    if prev.isalnum() and nxt.isalnum():
        return None  # apostrophe (don't, O'Brien)
    if ch in "‘‹":
        return _OPEN
    prev_open = prev.isspace() or prev in _OPENER_PREV
    next_close = nxt.isspace() or nxt in _CLOSER_NEXT
    if ch in "’›":
        if prev.isspace():
            return None
        return _CLOSE if next_close or not nxt.isalnum() else None
    if prev_open and not next_close:
        return _OPEN
    if next_close and not prev_open:
        return _CLOSE
    return None


def _quote_mode(text: str, start: int, end: int) -> str:
    region = text[start:end]
    if any(c in region for c in '"“”„‟«»'):
        return "double"
    if re.search(r"(?:^|[\s(\[—–-])[‘'‹]\w", region):
        return "single"
    return "double"


def _scan_paragraph(
    text: str, lo: int, hi: int, mode: str
) -> tuple[list[list], bool]:
    """Return raw segments [kind, start, end] and whether a quote is left open."""
    role_fn = _double_role if mode == "double" else _single_role
    segs: list[list] = []
    in_q = False
    seg_start = lo
    q_start = lo
    for i in range(lo, hi):
        role = role_fn(text, i, lo, hi)
        if role is None:
            continue
        if not in_q:
            opens = role in (_OPEN, _EITHER)
            if role == _CLOSE:
                # Stray closer typed where an opener belongs ("”Hello”").
                prev = text[i - 1] if i > lo else " "
                nxt = text[i + 1] if i + 1 < hi else " "
                opens = prev.isspace() and nxt.isalnum()
            if opens:
                if i > seg_start:
                    segs.append([NARRATION, seg_start, i])
                q_start = i
                in_q = True
        else:
            if role in (_CLOSE, _EITHER):
                segs.append([QUOTE, q_start, i + 1])
                in_q = False
                seg_start = i + 1
            elif role == _OPEN and i > q_start:
                # Missing closer: end the open quote before this opener.
                e = i
                while e > q_start + 1 and text[e - 1].isspace():
                    e -= 1
                segs.append([QUOTE, q_start, e])
                q_start = i
    if in_q:
        segs.append([QUOTE, q_start, hi])
    elif seg_start < hi:
        segs.append([NARRATION, seg_start, hi])
    return segs, in_q


def _has_alnum(text: str, s: int, e: int) -> bool:
    return any(ch.isalnum() for ch in text[s:e])


def _tidy_segments(text: str, segs: list[list]) -> list[list]:
    """Trim narration whitespace and fold punctuation-only fragments into neighbors."""
    out: list[list] = []
    for kind, s, e in segs:
        if kind == NARRATION:
            while s < e and text[s].isspace():
                s += 1
            while e > s and text[e - 1].isspace():
                e -= 1
            if s >= e:
                continue
            if out and out[-1][0] == QUOTE:
                j = s
                while j < e and text[j] in _LEAD_PUNCT:
                    j += 1
                if j > s:
                    out[-1][2] = j
                    s = j
                    while s < e and text[s].isspace():
                        s += 1
                    if s >= e:
                        continue
        out.append([kind, s, e])

    if len(out) <= 1:
        return out
    merged: list[list] = []
    pending_prefix: int | None = None
    for seg in out:
        kind, s, e = seg
        if not _has_alnum(text, s, e):
            if merged:
                merged[-1][2] = e
            elif pending_prefix is None:
                pending_prefix = s
            continue
        if pending_prefix is not None:
            s = pending_prefix
            pending_prefix = None
        merged.append([kind, s, e])
    if not merged:
        return out
    return merged


def preparse_chapter(
    text: str,
    *,
    chapter_index: int,
    start: int = 0,
    end: int | None = None,
    scene_break_patterns: Iterable[str] = DEFAULT_SCENE_BREAK_PATTERNS,
    scene_break_offsets: Iterable[int] = (),
) -> list[Span]:
    """Split ``text[start:end]`` into ordered, non-overlapping spans."""
    end = len(text) if end is None else end
    paras = split_paragraphs(
        text,
        start,
        end,
        scene_break_patterns=scene_break_patterns,
        scene_break_offsets=scene_break_offsets,
    )
    mode = _quote_mode(text, start, end)
    spans: list[Span] = []
    carry_open = False
    for para in paras:
        if para.scene_break_before:
            carry_open = False
        segs, ends_open = _scan_paragraph(text, para.start, para.end, mode)
        segs = _tidy_segments(text, segs)
        for idx, (kind, s, e) in enumerate(segs):
            cont = (
                carry_open
                and idx == 0
                and kind == QUOTE
                and s == para.start
            )
            spans.append(
                Span(
                    span_id=f"ch{chapter_index}_p{para.index}_s{idx}",
                    kind=kind,
                    start_offset=s,
                    end_offset=e,
                    chapter_index=chapter_index,
                    para_index=para.index,
                    scene_index=para.scene_index,
                    continues_from_prev=cont,
                )
            )
        carry_open = ends_open
    return spans


def spans_in_range(spans: Sequence[Span], start: int, end: int) -> list[Span]:
    return [s for s in spans if start <= s.start_offset < end]


# --------------------------------------------------------------------------
# Fast-path tagger
# --------------------------------------------------------------------------

_SPEECH_VERBS: dict[str, tuple[str, ...]] = {
    "say": ("say", "says", "said", "saying"),
    "ask": ("ask", "asks", "asked"),
    "reply": ("reply", "replies", "replied"),
    "tell": ("tell", "tells", "told"),
    "cry": ("cry", "cries", "cried"),
    "begin": ("begin", "begins", "began"),
    "snap": ("snap", "snaps", "snapped"),
    "admit": ("admit", "admits", "admitted"),
    "beg": ("beg", "begs", "begged"),
    "grin": ("grin", "grins", "grinned"),
    "stammer": ("stammer", "stammers", "stammered"),
    "spit": ("spit", "spits", "spat"),
    "chime": ("chime", "chimes", "chimed"),
    "breathe": ("breathe", "breathes", "breathed"),
}
for _v in (
    "whisper mutter murmur shout yell call answer add continue growl hiss sigh "
    "laugh exclaim demand insist offer suggest agree explain repeat interrupt "
    "groan protest retort respond smirk chuckle scoff sneer snarl gasp stutter "
    "mumble bark bellow scream plead warn note observe remark complain announce "
    "declare state confirm joke tease counter concede correct prompt urge order "
    "command wonder query inquire press purr drawl grumble huff quip giggle "
    "whimper sob moan rasp croak shriek holler roar reason pipe"
).split():
    if _v.endswith("y") and _v[-2] not in "aeiou":
        _SPEECH_VERBS[_v] = (_v, _v[:-1] + "ies", _v[:-1] + "ied")
    else:
        _s = _v + "es" if _v.endswith(("sh", "ch", "ss", "x")) else _v + "s"
        _ed = _v + "d" if _v.endswith("e") else _v + "ed"
        _SPEECH_VERBS[_v] = (_v, _s, _ed)

SPEECH_VERB_FORMS: frozenset[str] = frozenset(
    f for forms in _SPEECH_VERBS.values() for f in forms
)
SPEECH_VERB_LEMMAS: frozenset[str] = frozenset(_SPEECH_VERBS)

_VERBS = "(?i:" + "|".join(sorted(SPEECH_VERB_FORMS, key=len, reverse=True)) + ")"
_TITLE = r"(?:(?:Mr|Mrs|Ms|Mx|Dr|Prof|Sir|Lady|Lord|Captain|Capt|Aunt|Uncle|Miss|Madam)\.?\s+)"
_NAME = rf"{_TITLE}?[A-Z][\w'\-]*(?:\s+[A-Z][\w'\-]*){{0,2}}"
_PRON = r"(?i:i|he|she|they|we|you)"
_WHO = rf"(?:{_NAME}|{_PRON})"
_ADV = r"(?:(?i:[a-z]+ly)\s+)?"

_AFTER_WHO_VERB = re.compile(rf"^[\s,\-]*(?P<who>{_WHO})\s+{_ADV}(?P<verb>{_VERBS})\b")
_AFTER_VERB_WHO = re.compile(rf"^[\s,\-]*(?P<verb>{_VERBS})\s+(?P<who>{_WHO})\b")
_BEFORE_WHO_VERB = re.compile(
    rf"(?:^|[.!?]\s+|\s)(?P<who>{_WHO})\s+{_ADV}(?P<verb>{_VERBS})\b[^.!?\"]{{0,60}}?[,:\-]\s*$"
)
_BEFORE_VERB_WHO = re.compile(rf"(?P<verb>{_VERBS})\s+(?P<who>{_WHO})\s*[,:\-]\s*$")
_SENTENCE_SUBJECT = re.compile(
    rf"(?:^|[.!?]\s+)(?P<who>{_WHO})\s+{_ADV}(?P<verb>[a-z][\w']*)"
)

_FIRST_PERSON = {"i", "me"}
_PRONOUNS = {"i", "me", "he", "she", "they", "we", "you", "him", "her", "them"}
_NAME_STOP = {
    "the", "a", "an", "then", "but", "and", "so", "when", "what", "why", "how",
    "where", "who", "yes", "no", "oh", "well", "now", "still", "just", "even",
    "finally", "instead", "this", "that", "it", "there", "here", "after",
    "before", "as", "if", "not", "okay", "ok", "please", "thanks", "maybe",
    "sure", "again", "someone", "everyone", "nobody", "somebody", "his", "her",
    "my", "your", "their", "our", "its", "one", "nothing", "something",
    "everything", "anyone", "chapter", "part", "book", "day", "while", "though",
    "although", "because", "since", "until", "suddenly", "slowly", "quickly",
}


def _entity_key_from_name(name: str) -> str:
    key = "".join(ch.lower() if ch.isalnum() else "_" for ch in name).strip("_")
    key = "_".join(part for part in key.split("_") if part)
    return key or "unknown"


def _clean_name(who: str) -> str | None:
    words = who.split()
    while words and words[0].casefold().strip(".") in _NAME_STOP:
        words = words[1:]
    if not words:
        return None
    return " ".join(words)


@functools.lru_cache(maxsize=1)
@functools.lru_cache(maxsize=1)
def _load_spacy():  # pragma: no cover - optional dependency
    try:
        import spacy

        return spacy.load("en_core_web_sm")
    except Exception:
        return None


def _spacy_subject(view_text: str) -> str | None:  # pragma: no cover - optional
    nlp = _load_spacy()
    if nlp is None:
        return None
    try:
        doc = nlp(view_text)
    except Exception:
        return None
    for tok in doc:
        if tok.pos_ != "VERB" or tok.lemma_.casefold() not in SPEECH_VERB_LEMMAS:
            continue
        for child in tok.children:
            if child.dep_ in ("nsubj", "nsubjpass"):
                if child.pos_ == "PROPN" or child.ent_type_ == "PERSON":
                    parts = [t.text for t in child.subtree if t.pos_ == "PROPN"]
                    return " ".join(parts) or child.text
                if child.lower_ in _PRONOUNS:
                    return child.text
    return None


class _Resolver:
    def __init__(
        self,
        alias_index: Mapping[str, str],
        first_person_key: str | None,
    ) -> None:
        self.alias_index = dict(alias_index)
        self.known_keys = set(self.alias_index.values())
        self.first_person_key = first_person_key
        self.new_characters: dict[str, str] = {}

    def lookup(self, name: str) -> str | None:
        norm = normalize_alias(name)
        if norm in self.alias_index:
            return self.alias_index[norm]
        key = _entity_key_from_name(name)
        if key in self.known_keys or key in self.new_characters:
            return key
        parts = norm.split()
        if len(parts) > 1:
            for part in (parts[-1], parts[0]):
                if part in self.alias_index and part not in _PRONOUNS:
                    return self.alias_index[part]
        return None

    def resolve(self, who: str, *, register: bool) -> tuple[str | None, str, str]:
        """Return (speaker_key, confidence, evidence) for a tag subject."""
        norm = normalize_alias(who)
        if norm in _FIRST_PERSON:
            key = self.alias_index.get("i") or self.first_person_key
            if key:
                return key, HIGH, "tag:first_person"
            return None, LOW, "tag:first_person"
        if norm in _PRONOUNS:
            key = self.alias_index.get(norm)
            if key:
                return key, MEDIUM, f"tag:pronoun_alias:{norm}"
            return None, LOW, f"tag:pronoun:{norm}"
        name = _clean_name(who)
        if not name:
            return None, LOW, "tag:no_name"
        key = self.lookup(name)
        if key:
            return key, HIGH, "tag:alias"
        if not register:
            return None, LOW, f"name:{name}"
        key = _entity_key_from_name(name)
        if key in (NARRATOR_KEY, "unknown"):
            return None, LOW, f"name:{name}"
        self.new_characters.setdefault(key, name)
        self.alias_index.setdefault(normalize_alias(name), key)
        # Unregistered capitalized names need director confirmation before they
        # become characters (sentence-initial words, places, etc. look the same).
        return key, MEDIUM, "tag:new_name"


def _quote_inner_tail(text: str, span: Span) -> str:
    """Last character inside the closing quote mark ("Well," -> ",")."""
    raw = text[span.start_offset : span.end_offset].rstrip().rstrip("\"'“”‘’»«")
    return raw[-1:] if raw else ""


def _match_after(view: str, use_spacy: bool) -> tuple[str, str] | None:
    for rx in (_AFTER_WHO_VERB, _AFTER_VERB_WHO):
        m = rx.match(view)
        if m:
            return m.group("who"), m.group("verb")
    if use_spacy:
        first = re.split(r"(?<=[.!?])\s", view, maxsplit=1)[0]
        who = _spacy_subject(first)
        if who:
            return who, "spacy"
    return None


def _match_before(view: str, use_spacy: bool) -> tuple[str, str] | None:
    for rx in (_BEFORE_VERB_WHO, _BEFORE_WHO_VERB):
        m = rx.search(view)
        if m:
            return m.group("who"), m.group("verb")
    if use_spacy and re.search(r"[,:\-]\s*$", view):
        last = re.split(r"(?<=[.!?])\s", view)[-1]
        who = _spacy_subject(last)
        if who:
            return who, "spacy"
    return None


def _subjects(view: str) -> list[str]:
    return [m.group("who") for m in _SENTENCE_SUBJECT.finditer(view)]


def tag_spans(
    text: str,
    spans: Sequence[Span],
    *,
    alias_index: Mapping[str, str] | None = None,
    first_person_key: str | None = None,
    use_spacy: bool = False,
    register_new_names: bool = True,
) -> TagResult:
    """
    Attribute quote spans without an LLM.

    ``alias_index`` maps normalized alias -> entity_key (merges already
    followed). Narration spans are always spoken by the narrator; they get a
    ``candidate_speaker`` (the paragraph's quote speaker) as metadata only.
    """
    view = parse_view(text)
    res = _Resolver(alias_index or {}, first_person_key)
    attrs: dict[str, Attribution] = {}

    by_para: dict[int, list[Span]] = {}
    for sp in spans:
        by_para.setdefault(sp.para_index, []).append(sp)

    def seg_view(sp: Span) -> str:
        return view[sp.start_offset : sp.end_offset]

    # Per-quote explicit tags from adjacent narration in the same paragraph.
    explicit: dict[str, tuple[str | None, str, str, str]] = {}
    interrupt_ok: set[str] = set()
    for para_spans in by_para.values():
        for i, sp in enumerate(para_spans):
            if sp.kind != NARRATION:
                continue
            prev_q = para_spans[i - 1] if i > 0 and para_spans[i - 1].kind == QUOTE else None
            next_q = (
                para_spans[i + 1]
                if i + 1 < len(para_spans) and para_spans[i + 1].kind == QUOTE
                else None
            )
            v = seg_view(sp)
            leads_into_next = bool(next_q) and bool(re.search(r"[,:\-]\s*$", v))
            if next_q is not None:
                hit = _match_before(v, use_spacy)
                if hit and leads_into_next:
                    key, conf, ev = res.resolve(hit[0], register=True)
                    explicit[next_q.span_id] = (key, conf, f"{ev}:before", hit[0])
            if prev_q is not None and prev_q.span_id not in explicit:
                q_tail = _quote_inner_tail(text, prev_q)
                tags_prev = (
                    not leads_into_next
                    or q_tail in (",", "-", "—", "–")
                    or next_q is None
                )
                hit = _match_after(v, use_spacy)
                if hit and tags_prev:
                    key, conf, ev = res.resolve(hit[0], register=True)
                    explicit[prev_q.span_id] = (key, conf, f"{ev}:after", hit[0])
                    if next_q is not None and len(v.strip()) <= 60:
                        interrupt_ok.add(next_q.span_id)

    def subject_key(sp: Span, *, pronoun_aliases: bool = False) -> tuple[str | None, bool]:
        """(single known subject key, any first-person subject)."""
        keys: set[str] = set()
        first_person = False
        for who in _subjects(seg_view(sp)):
            norm = normalize_alias(who)
            if norm in _FIRST_PERSON:
                first_person = True
                continue
            if norm in _PRONOUNS:
                if pronoun_aliases and norm in res.alias_index:
                    keys.add(res.alias_index[norm])
                continue
            name = _clean_name(who)
            if not name:
                continue
            key = res.lookup(name)
            if key:
                keys.add(key)
        return (next(iter(keys)) if len(keys) == 1 else None), first_person

    # Ordered pass: continuation, interruption, paragraph inheritance,
    # action beats, ping-pong.
    turns: list[tuple[str | None, bool]] = []  # (speaker, anchor_ok)
    narration_gap = 0
    last_scene: int | None = None
    last_quote: Attribution | None = None

    for para_index in sorted(by_para):
        para_spans = by_para[para_index]
        scene = para_spans[0].scene_index
        if last_scene is not None and scene != last_scene:
            turns = []
            narration_gap = 0
            last_quote = None
        last_scene = scene

        quotes = [s for s in para_spans if s.kind == QUOTE]
        narrs = [s for s in para_spans if s.kind == NARRATION]
        if not quotes:
            narration_gap += 1
            if narration_gap >= 2:
                turns = []
            for sp in narrs:
                attrs[sp.span_id] = Attribution(sp.span_id, NARRATOR_KEY, HIGH, "narration")
            continue

        para_attrs: dict[str, Attribution] = {}
        prev_in_para: Attribution | None = None
        for sp in quotes:
            if sp.span_id in explicit and explicit[sp.span_id][0]:
                key, conf, ev, surface = explicit[sp.span_id]
                a = Attribution(sp.span_id, key, conf, ev, tag_surface=surface)
            elif sp.continues_from_prev and last_quote and last_quote.speaker_key:
                a = Attribution(
                    sp.span_id, last_quote.speaker_key, last_quote.confidence, "continuation"
                )
            elif (
                sp.span_id in interrupt_ok
                and prev_in_para is not None
                and prev_in_para.speaker_key
            ):
                a = Attribution(
                    sp.span_id, prev_in_para.speaker_key, prev_in_para.confidence, "interrupted_tag"
                )
            else:
                hint = explicit.get(sp.span_id)
                a = Attribution(sp.span_id, None, LOW, hint[2] if hint else "untagged",
                                tag_surface=hint[3] if hint else None)
            para_attrs[sp.span_id] = a
            prev_in_para = a

        resolved = {a.speaker_key for a in para_attrs.values() if a.speaker_key}
        if len(resolved) == 1:
            only = next(iter(resolved))
            for sid, a in list(para_attrs.items()):
                if a.speaker_key is None:
                    para_attrs[sid] = Attribution(
                        sid, only, MEDIUM, "same_paragraph", tag_surface=a.tag_surface
                    )

        if not resolved:
            subj_keys: set[str] = set()
            fp = False
            for sp in narrs:
                k, f = subject_key(sp)
                fp = fp or f
                if k:
                    subj_keys.add(k)
            pick: tuple[str, str] | None = None
            fp_key = res.alias_index.get("i") or first_person_key
            if len(subj_keys) == 1 and not fp:
                pick = (next(iter(subj_keys)), "action_beat")
            elif not subj_keys and fp:
                if fp_key:
                    pick = (fp_key, "action_beat:first_person")
            elif not subj_keys:
                pron_keys = {
                    k for k in (subject_key(sp, pronoun_aliases=True)[0] for sp in narrs) if k
                }
                if len(pron_keys) == 1:
                    pick = (next(iter(pron_keys)), "action_beat:pronoun_alias")
            if pick:
                for sid, a in list(para_attrs.items()):
                    para_attrs[sid] = Attribution(
                        sid, pick[0], MEDIUM, pick[1], tag_surface=a.tag_surface
                    )

        is_continuation = quotes[0].continues_from_prev
        unresolved = all(a.speaker_key is None for a in para_attrs.values())
        if (
            unresolved
            and not is_continuation
            and len(turns) >= 2
            and turns[-1][0]
            and turns[-2][0]
            and turns[-1][0] != turns[-2][0]
            and turns[-1][1]
            and turns[-2][1]
        ):
            pp = turns[-2][0]
            for sid, a in list(para_attrs.items()):
                para_attrs[sid] = Attribution(
                    sid, pp, MEDIUM, "ping_pong", tag_surface=a.tag_surface
                )
            turn_speaker: str | None = pp
            anchor_ok = True
        else:
            speakers = {a.speaker_key for a in para_attrs.values()}
            turn_speaker = next(iter(speakers)) if len(speakers) == 1 else None
            anchor_ok = bool(turn_speaker) and all(
                a.confidence == HIGH for a in para_attrs.values()
            )
        if not is_continuation:
            turns.append((turn_speaker, anchor_ok))
        narration_gap = 0

        attrs.update(para_attrs)
        last_quote = para_attrs[quotes[-1].span_id]

        para_speakers = {a.speaker_key for a in para_attrs.values()}
        candidate = next(iter(para_speakers)) if len(para_speakers) == 1 else None
        for sp in narrs:
            cand = candidate
            if cand:
                k, _f = subject_key(sp)
                if k and k != cand:
                    cand = None
            attrs[sp.span_id] = Attribution(
                sp.span_id, NARRATOR_KEY, HIGH, "narration", candidate_speaker=cand
            )

    return TagResult(attributions=attrs, new_characters=dict(res.new_characters))


_FIRST_RE = re.compile(r"\b(?:I|me|my|mine|myself)\b")
_THIRD_RE = re.compile(r"\b(?:he|she|him|her|his|hers|himself|herself)\b", re.IGNORECASE)


def guess_pov(text: str, spans: Sequence[Span]) -> str:
    first = third = 0
    for sp in spans:
        if sp.kind != NARRATION:
            continue
        chunk = text[sp.start_offset : sp.end_offset]
        first += len(_FIRST_RE.findall(chunk))
        third += len(_THIRD_RE.findall(chunk))
    if first == 0 and third == 0:
        return "unknown"
    if first >= max(3, third // 2):
        return "first"
    return "third_limited" if third else "unknown"
