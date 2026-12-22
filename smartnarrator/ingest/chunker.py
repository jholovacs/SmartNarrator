"""Deterministic chapter and paragraph chunking with exact source offsets."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Iterable

from smartnarrator.config import IngestConfig


@dataclass(frozen=True)
class ChapterSpec:
    chapter_index: int
    title: str
    kind: str
    start_offset: int
    end_offset: int
    source_anchor: str | None = None


@dataclass(frozen=True)
class ChunkSpec:
    chapter_index: int
    chunk_index: int
    start_offset: int
    end_offset: int
    text_sha256: str
    scene_break_before: bool


@dataclass(frozen=True)
class _HeadingHit:
    start: int
    end: int  # end of heading line including trailing newline if present
    title: str
    kind: str


def _compile_patterns(patterns: Iterable[str]) -> list[re.Pattern[str]]:
    return [re.compile(p) for p in patterns]


def _line_spans(text: str) -> list[tuple[int, int, str]]:
    """Return (start, end, line_without_newline) for each line. end includes the newline if any."""
    spans: list[tuple[int, int, str]] = []
    i = 0
    n = len(text)
    while i < n:
        j = text.find("\n", i)
        if j == -1:
            spans.append((i, n, text[i:n]))
            break
        spans.append((i, j + 1, text[i:j]))
        i = j + 1
    return spans


def _classify_heading_title(title: str, frontmatter_res: list[re.Pattern[str]]) -> str:
    clean = re.sub(r"^#+\s*", "", title).strip()
    lower = clean.casefold()
    if lower.startswith("copyright"):
        return "copyright"
    if lower.startswith("dedication"):
        return "dedication"
    if lower.startswith("epigraph"):
        return "epigraph"
    for pat in frontmatter_res:
        if pat.search(clean):
            if "about the author" in lower or lower.startswith("acknowledg"):
                return "backmatter"
            return "frontmatter"
    if re.match(r"(?i)^(chapter|part)\b", clean) or re.match(r"^#+\s+", title):
        return "chapter"
    return "chapter"


def _find_headings(text: str, config: IngestConfig) -> list[_HeadingHit]:
    chapter_res = _compile_patterns(config.chapter_heading_patterns)
    front_res = _compile_patterns(config.frontmatter_title_patterns)
    hits: list[_HeadingHit] = []
    for start, end, line in _line_spans(text):
        stripped = line.strip()
        if not stripped:
            continue
        matched = False
        for pat in chapter_res:
            if pat.match(stripped) or pat.match(line):
                matched = True
                break
        if not matched:
            # Explicit frontmatter titles on their own line.
            for pat in front_res:
                if pat.match(stripped):
                    matched = True
                    break
        if not matched and stripped.startswith("#"):
            # Markdown AT headings count as structural breaks.
            matched = True
        if not matched:
            continue
        kind = _classify_heading_title(stripped, front_res)
        title = re.sub(r"^#+\s*", "", stripped).strip() or stripped
        hits.append(_HeadingHit(start=start, end=end, title=title, kind=kind))
    return hits


def _anchor_for_offset(
    offset: int, anchors: tuple[tuple[int, int, str], ...] | None
) -> str | None:
    if not anchors:
        return None
    for start, end, href in anchors:
        if start <= offset < end or (offset == end == start):
            return href
        if start <= offset <= end:
            return href
    # Fall back to last anchor that starts at or before offset.
    chosen = None
    for start, _end, href in anchors:
        if start <= offset:
            chosen = href
        else:
            break
    return chosen


def split_chapters(
    text: str,
    config: IngestConfig,
    anchors: tuple[tuple[int, int, str], ...] | None = None,
) -> list[ChapterSpec]:
    """
    Split canonical text into chapters.

    Text before the first heading becomes frontmatter (or a single untitled chapter
    when no headings exist).
    """
    if not text:
        return []

    hits = _find_headings(text, config)
    chapters: list[ChapterSpec] = []

    if not hits:
        chapters.append(
            ChapterSpec(
                chapter_index=0,
                title="Untitled",
                kind="chapter",
                start_offset=0,
                end_offset=len(text),
                source_anchor=_anchor_for_offset(0, anchors),
            )
        )
        return chapters

    # Leading material before first heading (including whitespace-only preamble).
    if hits[0].start > 0:
        lead = text[: hits[0].start]
        title = "Front Matter" if lead.strip() else "Preamble"
        chapters.append(
            ChapterSpec(
                chapter_index=0,
                title=title,
                kind="frontmatter",
                start_offset=0,
                end_offset=hits[0].start,
                source_anchor=_anchor_for_offset(0, anchors),
            )
        )

    for i, hit in enumerate(hits):
        body_start = hit.start
        body_end = hits[i + 1].start if i + 1 < len(hits) else len(text)
        if body_end <= body_start:
            continue
        chapters.append(
            ChapterSpec(
                chapter_index=len(chapters),
                title=hit.title,
                kind=hit.kind,
                start_offset=body_start,
                end_offset=body_end,
                source_anchor=_anchor_for_offset(body_start, anchors),
            )
        )

    # Guarantee a contiguous partition of the full canonical text.
    if not chapters:
        chapters.append(
            ChapterSpec(
                chapter_index=0,
                title="Untitled",
                kind="chapter",
                start_offset=0,
                end_offset=len(text),
                source_anchor=_anchor_for_offset(0, anchors),
            )
        )
    else:
        # Fold any accidental gaps into the following chapter.
        fixed: list[ChapterSpec] = []
        cursor = 0
        for ch in chapters:
            start = min(ch.start_offset, ch.end_offset)
            end = ch.end_offset
            if start < cursor:
                start = cursor
            if start > cursor:
                start = cursor
            if end < start:
                end = start
            fixed.append(
                ChapterSpec(
                    chapter_index=len(fixed),
                    title=ch.title,
                    kind=ch.kind,
                    start_offset=start,
                    end_offset=end,
                    source_anchor=ch.source_anchor,
                )
            )
            cursor = end
        if cursor < len(text):
            last = fixed[-1]
            fixed[-1] = ChapterSpec(
                chapter_index=last.chapter_index,
                title=last.title,
                kind=last.kind,
                start_offset=last.start_offset,
                end_offset=len(text),
                source_anchor=last.source_anchor,
            )
        chapters = fixed

    return chapters


def _is_scene_break(line: str, scene_res: list[re.Pattern[str]]) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    return any(pat.match(stripped) or pat.match(line) for pat in scene_res)


def _trim_unit_end(text: str, start: int, end: int, chapter_end: int) -> int:
    """Drop trailing blank lines from a paragraph unit; keep one content newline."""
    while end > start and text[end - 1] == "\n":
        end -= 1
    if end < chapter_end and text[end : end + 1] == "\n":
        end += 1
    return end


def _paragraph_units(
    text: str,
    chapter_start: int,
    chapter_end: int,
    scene_res: list[re.Pattern[str]],
) -> list[tuple[int, int, bool]]:
    """
    Return paragraph units as (abs_start, abs_end, scene_break_before).

    Scene-break lines are markers only and are not included in paragraph text.
    Blank lines separate paragraphs. Offsets stay absolute into `text`.
    """
    region = text[chapter_start:chapter_end]
    lines = _line_spans(region)
    units: list[tuple[int, int, bool]] = []

    buf_start: int | None = None
    buf_end: int | None = None
    pending_break = False

    def flush(*, next_break: bool = False) -> None:
        nonlocal buf_start, buf_end, pending_break
        if buf_start is None or buf_end is None:
            pending_break = next_break or pending_break
            return
        abs_start = chapter_start + buf_start
        abs_end = _trim_unit_end(text, abs_start, chapter_start + buf_end, chapter_end)
        if abs_end > abs_start and text[abs_start:abs_end].strip():
            units.append((abs_start, abs_end, pending_break))
        buf_start = None
        buf_end = None
        pending_break = next_break

    for rel_start, rel_end, line in lines:
        if _is_scene_break(line, scene_res):
            flush(next_break=True)
            continue
        if not line.strip():
            # Blank line ends the current paragraph.
            flush(next_break=False)
            continue
        if buf_start is None:
            buf_start = rel_start
        buf_end = rel_end

    flush(next_break=False)
    return units


def pack_chunks_for_chapter(
    text: str,
    chapter: ChapterSpec,
    config: IngestConfig,
) -> list[ChunkSpec]:
    scene_res = _compile_patterns(config.scene_break_patterns)
    units = _paragraph_units(text, chapter.start_offset, chapter.end_offset, scene_res)
    if not units:
        # Heading-only or whitespace chapter: one chunk covering the chapter span
        # only if there is non-whitespace content.
        span = text[chapter.start_offset : chapter.end_offset]
        if not span.strip():
            return []
        digest = hashlib.sha256(span.encode("utf-8")).hexdigest()
        return [
            ChunkSpec(
                chapter_index=chapter.chapter_index,
                chunk_index=0,
                start_offset=chapter.start_offset,
                end_offset=chapter.end_offset,
                text_sha256=digest,
                scene_break_before=False,
            )
        ]

    chunks: list[ChunkSpec] = []
    max_chars = max(1, config.max_chunk_chars)
    pack_start: int | None = None
    pack_end: int | None = None
    pack_break = False
    pack_len = 0

    def emit() -> None:
        nonlocal pack_start, pack_end, pack_break, pack_len
        if pack_start is None or pack_end is None:
            return
        span = text[pack_start:pack_end]
        digest = hashlib.sha256(span.encode("utf-8")).hexdigest()
        chunks.append(
            ChunkSpec(
                chapter_index=chapter.chapter_index,
                chunk_index=len(chunks),
                start_offset=pack_start,
                end_offset=pack_end,
                text_sha256=digest,
                scene_break_before=pack_break,
            )
        )
        pack_start = None
        pack_end = None
        pack_break = False
        pack_len = 0

    for start, end, scene_before in units:
        unit_len = end - start
        if pack_start is None:
            pack_start = start
            pack_end = end
            pack_break = scene_before
            pack_len = unit_len
            continue
        # Prefer not to cross a scene break inside one chunk.
        if scene_before or pack_len + unit_len > max_chars:
            emit()
            pack_start = start
            pack_end = end
            pack_break = scene_before
            pack_len = unit_len
            continue
        pack_end = end
        pack_len += unit_len

    emit()
    return chunks


def structure_manuscript(
    text: str,
    config: IngestConfig,
    anchors: tuple[tuple[int, int, str], ...] | None = None,
) -> tuple[list[ChapterSpec], list[ChunkSpec]]:
    chapters = split_chapters(text, config, anchors=anchors)
    chunks: list[ChunkSpec] = []
    for chapter in chapters:
        chunks.extend(pack_chunks_for_chapter(text, chapter, config))
    return chapters, chunks
