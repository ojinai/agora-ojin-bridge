"""Redaction helpers: secrets are shown as their first 4 characters only."""

from __future__ import annotations

import re
from typing import Any

_SENSITIVE_PARTS = ("authorization", "key", "token", "secret", "password", "cookie")


def is_sensitive(name: str) -> bool:
    lowered = name.lower()
    return any(part in lowered for part in _SENSITIVE_PARTS)


def mask(value: str) -> str:
    """First 4 characters plus a marker; values of 4 or fewer characters are fully hidden."""
    if len(value) <= 4:
        return "***"
    return value[:4] + "***"


def redact_headers(headers: list[tuple[str, str]]) -> dict[str, str]:
    return {k: (mask(v) if is_sensitive(k) else v) for k, v in headers}


def redact_json(value: Any) -> Any:
    """Mask values of sensitive-looking keys in parsed JSON, recursively."""
    if isinstance(value, dict):
        return {k: (mask(v) if is_sensitive(k) and isinstance(v, str) else redact_json(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_json(v) for v in value]
    return value


def redact_query(items: list[tuple[str, str]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, v in items:
        out.setdefault(k, []).append(mask(v) if is_sensitive(k) else v)
    return out


_TEXT_SECRET = re.compile(
    r"""(?i)(["']?[\w-]*(?:authorization|key|token|secret|password)[\w-]*["']?\s*[:=]\s*["']?)"""
    r"""(?:bearer\s+)?([^"'&,\s}]+)"""
)


def redact_text(text: str) -> str:
    """Best-effort masking for bodies that are not valid JSON (form data, truncated JSON)."""
    return _TEXT_SECRET.sub(lambda m: m.group(1) + mask(m.group(2)), text)
