"""Stable hashing for LLM idempotency keys."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def input_hash(*parts: Any) -> str:
    blob = canonical_json(list(parts))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
