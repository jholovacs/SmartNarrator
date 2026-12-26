"""Breath-pause marks in TTS text.

The operator types ``‖`` where the narrator should take a breath. Engines never see it: the
mark is removed before synthesis, the line is rendered in one take, then the IndexTTS server
forced-aligns the result and widens the silence after the marked word to the pause length
(``tools/performance.insert_pauses``). Several marks in a row lengthen the pause.
"""

from __future__ import annotations

import re

from smartnarrator.acting import words

PAUSE_MARK = "\u2016"
PAUSE_MS = 350

_MARK_RUN = re.compile(rf"\s*((?:{PAUSE_MARK}\s*)+)")


def has_pause_marks(text: str | None) -> bool:
    return PAUSE_MARK in (text or "")


def split_pause_marks(text: str, pause_ms: int = PAUSE_MS) -> tuple[str, list[dict[str, int]]]:
    """
    Text without marks, plus ``[{"after_word": i, "ms": n}]`` where ``i`` indexes ``words(clean)``.

    Marks before the first word or after the last are dropped: the beat's own ``pause_after_ms``
    already covers the end, and a leading pause is just delay.
    """
    if not has_pause_marks(text):
        return text, []
    pauses: list[dict[str, int]] = []
    out: list[str] = []
    pos = 0
    for m in _MARK_RUN.finditer(text):
        before = text[pos : m.start()]
        out.append(before)
        pos = m.end()
        clean_so_far = "".join(out)
        n_words = len(words(clean_so_far))
        tail_words = words(text[pos:].replace(PAUSE_MARK, " "))
        if n_words and tail_words:
            pauses.append({"after_word": n_words - 1, "ms": pause_ms * m.group(1).count(PAUSE_MARK)})
        out.append(" " if clean_so_far and pos < len(text) else "")
    out.append(text[pos:])
    clean = re.sub(r"[ \t]{2,}", " ", "".join(out)).strip()
    return clean, pauses


def rebase_pauses(
    pauses: list[dict[str, int]], pieces: list[str]
) -> list[list[dict[str, int]]]:
    """Split whole-text pauses across chunked ``pieces``; a pause at a chunk edge is dropped."""
    out: list[list[dict[str, int]]] = []
    start = 0
    for piece in pieces:
        n = len(words(piece))
        out.append(
            [
                {"after_word": p["after_word"] - start, "ms": p["ms"]}
                for p in pauses
                if start <= p["after_word"] < start + n - 1
            ]
        )
        start += n
    return out
