"""ULID helpers for primary keys."""

from __future__ import annotations

import ulid


def new_id() -> str:
    """Return a new ULID string."""
    return str(ulid.new())
