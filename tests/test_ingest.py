"""Ingest and chunking tests."""

from __future__ import annotations

import hashlib
from pathlib import Path

from ebooklib import epub

from smartnarrator.config import IngestConfig, load_config
from smartnarrator.db.connection import connect
from smartnarrator.db import repos
from smartnarrator.ingest.chunker import split_chapters, structure_manuscript
from smartnarrator.ingest.extract import extract_manuscript, normalize_newlines
from smartnarrator.ingest.pipeline import ingest_manuscript

FIXTURES = Path(__file__).parent / "fixtures"


def test_normalize_newlines_strips_bom_and_crlf() -> None:
    assert normalize_newlines("\ufeffa\r\nb\rc") == "a\nb\nc"


def test_txt_offsets_round_trip() -> None:
    path = FIXTURES / "narration_only.txt"
    extracted = extract_manuscript(path)
    assert extracted.text == path.read_text(encoding="utf-8").replace("\r\n", "\n")
    chapters, chunks = structure_manuscript(extracted.text, IngestConfig())
    assert chapters
    assert chunks
    for ch in chapters:
        slice_ = extracted.text[ch.start_offset : ch.end_offset]
        assert ch.start_offset < ch.end_offset
        assert slice_
        # Title line should appear at the start of chapter bodies that begin with headings.
        if ch.kind == "chapter":
            assert ch.title.split()[0].casefold() in slice_[:80].casefold() or "Chapter" in slice_[:40]
    for chunk in chunks:
        span = extracted.text[chunk.start_offset : chunk.end_offset]
        digest = hashlib.sha256(span.encode("utf-8")).hexdigest()
        assert digest == chunk.text_sha256
        assert span.strip()


def test_narration_only_and_frontmatter_kinds() -> None:
    path = FIXTURES / "narration_only.txt"
    extracted = extract_manuscript(path)
    chapters, _chunks = structure_manuscript(extracted.text, IngestConfig())
    kinds = [c.kind for c in chapters]
    titles = [c.title for c in chapters]
    assert "copyright" in kinds or any(t.casefold().startswith("copyright") for t in titles)
    assert "dedication" in kinds or any("Dedication" in t for t in titles)
    assert kinds.count("chapter") >= 2
    # Copyright / dedication must not be classified as dialogue chapters of kind chapter only.
    assert any(k in {"copyright", "dedication", "frontmatter"} for k in kinds)


def test_scene_break_flags_next_chunk() -> None:
    path = FIXTURES / "narration_only.txt"
    extracted = extract_manuscript(path)
    _chapters, chunks = structure_manuscript(extracted.text, IngestConfig())
    flagged = [c for c in chunks if c.scene_break_before]
    assert flagged, "expected at least one chunk after ***"
    # Scene break line itself must not appear as chunk text.
    for c in chunks:
        span = extracted.text[c.start_offset : c.end_offset].strip()
        assert span not in {"***", "---", "* * *"}


def test_markdown_dialogue_fixture_ingests(tmp_path: Path) -> None:
    summary = ingest_manuscript(
        FIXTURES / "dialogue_story.md",
        config=load_config(Path("config.example.yaml")),
        work_dir=tmp_path,
    )
    assert summary["chapters"] >= 2
    assert summary["chunks"] >= 2
    conn = connect(summary["db_path"])
    try:
        job = repos.get_job(conn, summary["job_id"])
        assert job is not None
        assert job["status"] == "pending"
        chapters = repos.list_chapters(conn, summary["job_id"])
        chunks = repos.list_chunks(conn, summary["job_id"])
        source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
        for ch in chapters:
            assert source[ch["start_offset"] : ch["end_offset"]]
        for chunk in chunks:
            span = source[chunk["start_offset"] : chunk["end_offset"]]
            assert hashlib.sha256(span.encode("utf-8")).hexdigest() == chunk["text_sha256"]
        narrator = conn.execute(
            "SELECT * FROM characters WHERE job_id = ? AND entity_key = 'narrator'",
            (summary["job_id"],),
        ).fetchone()
        assert narrator is not None
        assert narrator["is_narrator"] == 1
    finally:
        conn.close()


def test_max_chunk_chars_packing() -> None:
    paragraphs = [f"Paragraph {i}. " + ("word " * 40) for i in range(12)]
    body = "Chapter 1\n\n" + "\n\n".join(paragraphs) + "\n"
    cfg = IngestConfig(max_chunk_chars=200)
    chapters, chunks = structure_manuscript(body, cfg)
    assert len(chapters) == 1
    assert len(chunks) > 1
    for c in chunks:
        assert (c.end_offset - c.start_offset) <= 200 or body[c.start_offset:c.end_offset].count("\n\n") == 0
        # A single oversized paragraph may exceed max; packed multi-paragraph chunks must not.
        span = body[c.start_offset : c.end_offset]
        if span.count("\n\n") >= 1:
            assert len(span) <= 200 + 50  # allow newline slack from unit joining


def test_no_heading_becomes_single_chapter() -> None:
    text = "Just a short story with no headings.\n\nSecond paragraph.\n"
    chapters, chunks = structure_manuscript(text, IngestConfig())
    assert len(chapters) == 1
    assert chapters[0].title == "Untitled"
    assert chapters[0].kind == "chapter"
    assert chunks


def _write_minimal_epub(path: Path) -> None:
    book = epub.EpubBook()
    book.set_identifier("smartnarrator-test")
    book.set_title("EPUB Fixture")
    book.set_language("en")
    c1 = epub.EpubHtml(title="Copyright", file_name="copy.xhtml", lang="en")
    c1.content = "<html><body><h1>Copyright</h1><p>All rights reserved.</p></body></html>"
    c2 = epub.EpubHtml(title="Chapter 1", file_name="ch1.xhtml", lang="en")
    c2.content = (
        "<html><body><h1>Chapter 1</h1>"
        "<p>The pines stood quiet.</p>"
        "<p>***</p>"
        "<p>Then the river spoke only to stones.</p>"
        "</body></html>"
    )
    book.add_item(c1)
    book.add_item(c2)
    book.toc = (c1, c2)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", c1, c2]
    epub.write_epub(str(path), book)


def test_epub_extract_and_ingest(tmp_path: Path) -> None:
    epub_path = tmp_path / "fixture.epub"
    _write_minimal_epub(epub_path)
    extracted = extract_manuscript(epub_path)
    assert "Chapter 1" in extracted.text
    assert extracted.anchors
    assert extracted.title == "EPUB Fixture"
    # Offsets cover the full text.
    assert extracted.anchors[0][0] == 0
    assert extracted.anchors[-1][1] == len(extracted.text)

    summary = ingest_manuscript(
        epub_path,
        config=load_config(Path("config.example.yaml")),
        work_dir=tmp_path / "work",
    )
    source = Path(summary["canonical_text_path"]).read_text(encoding="utf-8")
    conn = connect(summary["db_path"])
    try:
        chapters = repos.list_chapters(conn, summary["job_id"])
        assert any(ch["source_anchor"] for ch in chapters)
        for ch in chapters:
            assert source[ch["start_offset"] : ch["end_offset"]]
    finally:
        conn.close()


def test_split_chapters_preserves_exact_slices() -> None:
    text = (FIXTURES / "narration_only.txt").read_text(encoding="utf-8")
    chapters = split_chapters(text, IngestConfig())
    rebuilt = "".join(text[c.start_offset : c.end_offset] for c in chapters)
    # Chapters are contiguous partitions of the non-empty structured regions;
    # leading/trailing emptiness aside, union must equal the full text.
    assert chapters[0].start_offset == 0
    assert chapters[-1].end_offset == len(text)
    for i in range(len(chapters) - 1):
        assert chapters[i].end_offset == chapters[i + 1].start_offset
    assert rebuilt == text
