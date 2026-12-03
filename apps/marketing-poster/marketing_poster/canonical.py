"""Canonical, versioned, length-prefixed content hash for one approval.

Every field is framed as an 8-byte big-endian length followed by its exact
bytes, so no concatenation of two fields can collide with another split.
Nothing is normalised: no Unicode, newline or image processing.
"""
from __future__ import annotations

import hashlib
from typing import Optional

HASH_DOMAIN = b"focalabs-marketing-poster/content-sha256/v1"
# v2 adds the optional scheduled_at. v1 hashes never authorize a v2 approval.
HASH_DOMAIN_V2 = b"focalabs-marketing-poster/content-sha256/v2"
_SCHEDULE_ABSENT = b"\x00"
_SCHEDULE_PRESENT = b"\x01"


def _frame(h: "hashlib._Hash", value: bytes) -> None:
    h.update(len(value).to_bytes(8, "big"))
    h.update(value)


def content_hash(
    draft_id: str,
    platform: str,
    fmt: str,
    media_name: str,
    text: bytes,
    media: bytes,
) -> str:
    """v1 (legacy): hex SHA-256 binding destination, format, names and bytes."""
    if not isinstance(text, bytes) or not isinstance(media, bytes):
        raise TypeError("text and media must be the exact bytes")
    h = hashlib.sha256()
    _frame(h, HASH_DOMAIN)
    for field in (draft_id, platform, fmt, media_name):
        _frame(h, field.encode("utf-8"))
    _frame(h, text)
    _frame(h, media)
    return h.hexdigest()


def content_hash_v2(
    draft_id: str,
    platform: str,
    fmt: str,
    media_name: str,
    scheduled_at: Optional[str],
    text: bytes,
    media: bytes,
) -> str:
    """v2: as v1 under a new domain, plus a presence tag for scheduled_at and,
    if present, its exact UTF-8 bytes (no temporal normalisation)."""
    if not isinstance(text, bytes) or not isinstance(media, bytes):
        raise TypeError("text and media must be the exact bytes")
    if scheduled_at is not None and not isinstance(scheduled_at, str):
        raise TypeError("scheduled_at must be the exact string or None")
    h = hashlib.sha256()
    _frame(h, HASH_DOMAIN_V2)
    for field in (draft_id, platform, fmt, media_name):
        _frame(h, field.encode("utf-8"))
    if scheduled_at is None:
        _frame(h, _SCHEDULE_ABSENT)
    else:
        _frame(h, _SCHEDULE_PRESENT)
        _frame(h, scheduled_at.encode("utf-8"))
    _frame(h, text)
    _frame(h, media)
    return h.hexdigest()


def git_blob_id(data: bytes) -> str:
    """Git SHA-1 object ID of a blob, for read-back comparison."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
