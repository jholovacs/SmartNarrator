"""Small text helpers shared across pipeline stages."""

from __future__ import annotations


def is_speakable_text(text: str | None) -> bool:
    """
    True when text has at least one letter or digit.

    Whitespace-only and punctuation-only strings (quote glue, ellipses, etc.)
    are not speakable and should not be synthesized.
    """
    if not text:
        return False
    return any(ch.isalnum() for ch in text)
