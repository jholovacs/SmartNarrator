"""Extract canonical UTF-8 text from txt, md, and epub manuscripts."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from bs4 import BeautifulSoup
from ebooklib import ITEM_DOCUMENT, epub


SUPPORTED_SUFFIXES = {".txt", ".md", ".markdown", ".epub"}


@dataclass(frozen=True)
class ExtractedText:
    text: str
    source_sha256: str
    source_path: Path
    title: str
    # Absolute offsets into `text` mapped to EPUB spine hrefs (or filename).
    anchors: tuple[tuple[int, int, str], ...] = field(default_factory=tuple)


def normalize_newlines(text: str) -> str:
    """Normalize to LF and strip a leading UTF-8 BOM."""
    if text.startswith("\ufeff"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def _html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "lxml-xml")
    for tag in soup(["script", "style"]):
        tag.decompose()
    # Prefer block-ish separation so chapter headings stay on their own lines.
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for block in soup.find_all(["p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "section"]):
        block.append("\n")
    text = soup.get_text()
    # Collapse runs of blank lines but keep single newlines.
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return normalize_newlines(text).strip("\n") + ("\n" if text.strip() else "")


_FRONTMATTER_TITLE_SKIP = re.compile(
    r"(?i)^(copyright|dedication|epigraph|acknowledg(e)?ments|contents|"
    r"table of contents|title page)\b"
)


def _guess_title(path: Path, text: str, meta_title: str | None = None) -> str:
    if meta_title and meta_title.strip():
        return meta_title.strip()
    for line in text.splitlines():
        stripped = re.sub(r"^#+\s*", "", line.strip())
        if not stripped:
            continue
        if _FRONTMATTER_TITLE_SKIP.match(stripped):
            continue
        if re.match(r"(?i)^chapter\b", stripped):
            # Prefer the file stem over "Chapter 1" for the job title.
            return path.stem
        return stripped[:200]
    return path.stem


def extract_txt_or_md(path: Path) -> ExtractedText:
    raw = path.read_bytes()
    text = normalize_newlines(raw.decode("utf-8"))
    if not text.endswith("\n") and text:
        text += "\n"
    return ExtractedText(
        text=text,
        source_sha256=sha256_bytes(raw),
        source_path=path.resolve(),
        title=_guess_title(path, text),
        anchors=((0, len(text), path.name),),
    )


def extract_epub(path: Path) -> ExtractedText:
    book = epub.read_epub(str(path))
    meta_title = None
    titles = book.get_metadata("DC", "title")
    if titles:
        meta_title = titles[0][0]

    parts: list[str] = []
    anchors: list[tuple[int, int, str]] = []
    offset = 0
    for item in book.get_items_of_type(ITEM_DOCUMENT):
        href = item.get_name() or item.file_name or "unknown"
        html = item.get_content().decode("utf-8", errors="replace")
        piece = _html_to_text(html)
        if not piece.strip():
            continue
        if parts and not parts[-1].endswith("\n"):
            parts[-1] += "\n"
            offset += 1
        if parts:
            # Separate spine documents with a blank line so headings stay detectable.
            parts.append("\n")
            offset += 1
        start = offset
        parts.append(piece)
        offset += len(piece)
        anchors.append((start, offset, href))

    text = "".join(parts)
    text = normalize_newlines(text)
    if text and not text.endswith("\n"):
        text += "\n"
        if anchors:
            s, e, href = anchors[-1]
            anchors[-1] = (s, len(text), href)

    raw = path.read_bytes()
    return ExtractedText(
        text=text,
        source_sha256=sha256_bytes(raw),
        source_path=path.resolve(),
        title=_guess_title(path, text, meta_title),
        anchors=tuple(anchors),
    )


def extract_manuscript(path: Path | str) -> ExtractedText:
    """Load a manuscript and return canonical text plus anchors."""
    p = Path(path)
    if not p.is_file():
        hint = ""
        raw = str(path)
        # Git Bash treats \ as escapes, so D:\Users\... becomes D:Users...
        if len(raw) >= 2 and raw[1] == ":" and "\\" not in raw and "/" not in raw[2:]:
            hint = (
                " (Git Bash ate the backslashes — use forward slashes or quotes, "
                "e.g. 'D:/Users/jholo/Downloads/file.txt')"
            )
        raise FileNotFoundError(f"manuscript not found: {p}{hint}")
    suffix = p.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ValueError(
            f"unsupported manuscript type {suffix!r}; expected one of "
            f"{sorted(SUPPORTED_SUFFIXES)}"
        )
    if suffix == ".epub":
        return extract_epub(p)
    return extract_txt_or_md(p)
