"""Small text helpers shared across pipeline stages."""

from __future__ import annotations

import math
import re

# Long beats exhaust the speech model's memory; beats are kept near this many words.
MAX_BEAT_WORDS = 20

_SENTENCE_END = re.compile(r"[.!?\u2026]+[\"'\u201d\u2019)\]]*(?=\s)")
_CLAUSE_END = re.compile(r"(?:[,;:]|\u2014|--)[\"'\u201d\u2019)\]]*(?=\s)|\u2014(?=\w)")
_WORD = re.compile(r"\S+")

# Straight, directional, low-9 / reversed, guillemet and single-angle quotation marks,
# plus backtick. Apostrophe-like marks are included on purpose: beats shouldn't start or
# end on any quote character.
EDGE_QUOTES = frozenset("\"'`\u201c\u201d\u201e\u201f\u2018\u2019\u201a\u201b\u00ab\u00bb\u2039\u203a")
# Punctuation left stranded at the *start* of a dialogue-tag beat (e.g. `,” I say`) should
# be trimmed with leading quotes, while trailing sentence/clause punctuation stays intact.
_LEADING_GLUE = frozenset(",;:")


def _is_leading_edge(ch: str) -> bool:
    return ch.isspace() or ch in EDGE_QUOTES or ch in _LEADING_GLUE


def _is_trailing_edge(ch: str) -> bool:
    return ch.isspace() or ch in EDGE_QUOTES


def trim_edges(text: str | None) -> str:
    """Remove leading/trailing whitespace and quotation marks (plus leading comma/colon glue)."""
    if not text:
        return ""
    start, end = 0, len(text)
    while start < end and _is_leading_edge(text[start]):
        start += 1
    while end > start and _is_trailing_edge(text[end - 1]):
        end -= 1
    return text[start:end]


def trim_span(source: str, start: int, end: int) -> tuple[int, int]:
    """
    Narrow [start, end) within ``source`` so it neither begins nor ends on whitespace or a
    quotation mark (or leading comma/semicolon/colon glue). A span that is nothing but such
    characters is returned unchanged.
    """
    s, e = start, end
    while s < e and _is_leading_edge(source[s]):
        s += 1
    while e > s and _is_trailing_edge(source[e - 1]):
        e -= 1
    if s >= e:
        return start, end
    return s, e


def is_speakable_text(text: str | None) -> bool:
    """
    True when text has at least one letter or digit.

    Whitespace-only and punctuation-only strings (quote glue, ellipses, etc.)
    are not speakable and should not be synthesized.
    """
    if not text:
        return False
    return any(ch.isalnum() for ch in text)


def word_count(text: str | None) -> int:
    return len(_WORD.findall(text or ""))


def _cut(text: str, start: int, end: int, pattern: re.Pattern[str]) -> list[tuple[int, int]]:
    """Cut [start, end) after every match of ``pattern``; pieces are stripped of whitespace."""
    spans: list[tuple[int, int]] = []
    s = start
    for m in pattern.finditer(text, start, end):
        if s < m.end() < end:
            spans.append((s, m.end()))
            s = m.end()
    spans.append((s, end))
    out: list[tuple[int, int]] = []
    for a, b in spans:
        while a < b and text[a].isspace():
            a += 1
        while b > a and text[b - 1].isspace():
            b -= 1
        if a < b:
            out.append((a, b))
    return out


def _units(text: str, max_words: int) -> list[tuple[int, int]]:
    """Sentences; only truly huge sentences (~2.25x target) break into clauses, then words."""
    limit = max_words * 9 // 4
    units: list[tuple[int, int]] = []
    for sent in _cut(text, 0, len(text), _SENTENCE_END):
        if word_count(text[sent[0] : sent[1]]) <= limit:
            units.append(sent)
            continue
        for clause in _cut(text, sent[0], sent[1], _CLAUSE_END):
            if word_count(text[clause[0] : clause[1]]) <= limit:
                units.append(clause)
                continue
            words = [m.span() for m in _WORD.finditer(text, clause[0], clause[1])]
            size = math.ceil(len(words) / math.ceil(len(words) / max_words))
            for i in range(0, len(words), size):
                units.append((words[i][0], words[min(i + size, len(words)) - 1][1]))
    return units


def split_spans(text: str, max_words: int = MAX_BEAT_WORDS) -> list[tuple[int, int]]:
    """
    Split ``text`` into spans of roughly ``max_words`` words for speech synthesis.

    Whole sentences are grouped together; a sentence is only broken (at commas, semicolons,
    dashes, then between words) when it is much longer than the target on its own. Groups
    are chosen to stay close to ``max_words`` rather than fill up greedily, so a 24-word
    pair of sentences stays whole while a 40-word paragraph becomes two ~20-word pieces.
    Spans are trimmed of edge whitespace/quotes. Short text returns one span covering it.
    """
    if max_words <= 0 or word_count(text) <= max_words:
        return [(0, len(text))]
    units = _units(text, max_words)
    if len(units) <= 1:
        return [(0, len(text))]

    def cost(words: int) -> float:
        d = words - max_words
        return d * d * (1.5 if d > 0 else 1.0)

    pref = [0]
    for a, b in units:
        pref.append(pref[-1] + word_count(text[a:b]))
    n = len(units)
    best = [0.0] + [math.inf] * n
    back = [0] * (n + 1)
    for j in range(1, n + 1):
        for i in range(j - 1, -1, -1):
            words = pref[j] - pref[i]
            if words > 3 * max_words and j - i > 1:
                break
            c = best[i] + cost(words)
            if c < best[j]:
                best[j], back[j] = c, i
    spans: list[tuple[int, int]] = []
    j = n
    while j > 0:
        i = back[j]
        spans.append(trim_span(text, units[i][0], units[j - 1][1]))
        j = i
    return spans[::-1]
