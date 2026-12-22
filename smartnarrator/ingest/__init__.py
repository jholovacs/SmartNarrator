"""Manuscript ingest and structural chunking."""

from smartnarrator.ingest.chunker import ChapterSpec, ChunkSpec, structure_manuscript
from smartnarrator.ingest.extract import ExtractedText, extract_manuscript
from smartnarrator.ingest.pipeline import ingest_manuscript

__all__ = [
    "ChapterSpec",
    "ChunkSpec",
    "ExtractedText",
    "extract_manuscript",
    "structure_manuscript",
    "ingest_manuscript",
]
