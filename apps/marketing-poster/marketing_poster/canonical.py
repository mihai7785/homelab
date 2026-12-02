"""Canonical, versioned, length-prefixed content hash for one approval.

Every field is framed as an 8-byte big-endian length followed by its exact
bytes, so no concatenation of two fields can collide with another split.
Nothing is normalised: no Unicode, newline or image processing.
"""
from __future__ import annotations

import hashlib

HASH_DOMAIN = b"focalabs-marketing-poster/content-sha256/v1"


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
    """Return the hex SHA-256 binding destination, format, names and bytes."""
    if not isinstance(text, bytes) or not isinstance(media, bytes):
        raise TypeError("text and media must be the exact bytes")
    h = hashlib.sha256()
    _frame(h, HASH_DOMAIN)
    for field in (draft_id, platform, fmt, media_name):
        _frame(h, field.encode("utf-8"))
    _frame(h, text)
    _frame(h, media)
    return h.hexdigest()


def git_blob_id(data: bytes) -> str:
    """Git SHA-1 object ID of a blob, for read-back comparison."""
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
