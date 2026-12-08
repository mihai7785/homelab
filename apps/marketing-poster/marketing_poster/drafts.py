"""Untrusted draft packages from one Git revision of focalabs-marketing.

Contract (drafts/README.md): drafts/<draft_id>/meta.json, the caption file
and the media file named by meta.json. `status`/`approved_by` are queue hints
only; approval comes exclusively from a verified Telegram callback.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Tuple

from .canonical import content_hash, content_hash_v2
from .gitrepo import BlobTooLarge, GitBackend, TreeEntry
from .media import MediaError, MediaInfo, inspect, video_profile
from .schedule import ScheduleError, parse_scheduled_at

TELEGRAM_DOCUMENT_LIMIT = 50_000_000  # sendDocument: "up to 50 MB"
MAX_META_BYTES = 64 * 1024
MAX_TEXT_BYTES = 256 * 1024
REGULAR_MODES = {"100644", "100755"}
APPROVED_STATUS = "aprobat"

_DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HASHTAG_RE = re.compile(r"(?<![\w#])#\w")
_MENTION_RE = re.compile(r"(?<![\w@])@[\w.]")
_EXTENSIONS = {"image/jpeg": (".jpg", ".jpeg"), "image/png": (".png",), "video/mp4": (".mp4",)}


@dataclass(frozen=True)
class FormatSpec:
    media_type: str
    mimes: Tuple[str, ...]
    max_media_bytes: int
    caption_max_chars: int
    label: str
    min_duration: float = 3.0
    max_duration: float = 900.0
    reel_profile: bool = False   # sample-table probe: 9:16 portrait, size, fps, codecs
    audience: Optional[str] = None


# Facebook Page Reel bounds (Meta Reels Publishing API guide, 30 July 2026).
FB_REEL_MIN_WIDTH, FB_REEL_MIN_HEIGHT = 540, 960
FB_REEL_MIN_FPS, FB_REEL_MAX_FPS = 23.97, 60.0   # 24-60 fps; 24000/1001 NTSC rounding admitted
FB_REEL_ASPECT, FB_REEL_ASPECT_TOLERANCE = 9 / 16, 0.01

# The only supported formats. Anything else is rejected explicitly.
FORMATS: Dict[Tuple[str, str], FormatSpec] = {
    ("facebook", "feed_post"): FormatSpec(
        "image", ("image/jpeg", "image/png"), 10_000_000, 63_206,
        "Facebook Page — postare feed (imagine + text)"),
    ("instagram", "feed_post"): FormatSpec(
        "image", ("image/jpeg",), 8_000_000, 2_200,
        "Instagram — feed (imagine JPEG + caption)"),
    ("instagram", "reel"): FormatSpec(
        "video", ("video/mp4",), TELEGRAM_DOCUMENT_LIMIT, 2_200,
        "Instagram — Reel (MP4 + caption)"),
    # Caption cap deliberately conservative (Meta documents none for Page Reels).
    ("facebook", "reel"): FormatSpec(
        "video", ("video/mp4",), TELEGRAM_DOCUMENT_LIMIT, 2_200,
        "Facebook Page FocaLabs — Reel (MP4 + descriere)",
        max_duration=90.0, reel_profile=True, audience="Public"),
}


class DraftRejected(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DraftPackage:
    draft_id: str
    platform: str
    fmt: str
    media_type: str
    text_file: str
    media_file: str
    text: bytes = field(repr=False)
    media: bytes = field(repr=False)
    media_info: MediaInfo
    source_commit: str
    meta_blob: str
    text_blob: str
    media_blob: str
    content_hash: str                       # v2 canonical hash: binds scheduled_at too
    approved_by_hint: Optional[str] = None
    scheduled_at: Optional[str] = None      # exact meta.json string; None = immediate (v1 behaviour)
    scheduled_utc: Optional[float] = None
    legacy_hash: Optional[str] = None       # v1 hash of the same bytes, only to honour v1 ledger decisions

    @property
    def spec(self) -> FormatSpec:
        return FORMATS[(self.platform, self.fmt)]

    def blob_ids(self) -> Dict[str, str]:
        return {"meta": self.meta_blob, "text": self.text_blob, "media": self.media_blob}


@dataclass
class ScanResult:
    commit: str
    eligible: List[DraftPackage] = field(default_factory=list)
    rejected: List[Tuple[str, str, str]] = field(default_factory=list)  # (name, code, oid)


def valid_draft_id(value: str) -> bool:
    return bool(_DRAFT_ID_RE.match(value)) and ".." not in value


def safe_label(name: str) -> str:
    return name if valid_draft_id(name) else repr(name[:40])


def _valid_file_name(value: str) -> bool:
    return bool(_FILE_RE.match(value)) and ".." not in value


def _regular(entries: Dict[str, TreeEntry], name: str) -> TreeEntry:
    entry = entries.get(name)
    if entry is None:
        raise DraftRejected("missing_file")
    if entry.mode == "120000":
        raise DraftRejected("symlink_rejected")
    if entry.type != "blob" or entry.mode not in REGULAR_MODES:
        raise DraftRejected("not_regular_file")
    return entry


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise DraftRejected("meta_duplicate_key")
    return dict(pairs)


def _reject_constant(_name):
    raise DraftRejected("meta_malformed_json")


def parse_meta(raw: bytes, draft_id: str) -> dict:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise DraftRejected("meta_not_utf8") from None
    try:
        obj = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except ValueError:
        raise DraftRejected("meta_malformed_json") from None
    if not isinstance(obj, dict):
        raise DraftRejected("meta_not_object")
    for key in ("draft_id", "platform", "format", "status", "text_file", "media_file", "media_type"):
        value = obj.get(key)
        if not isinstance(value, str) or not value or len(value) > 128:
            raise DraftRejected(f"meta_field_invalid:{key}")
    for key in ("approved_by", "approved_at"):
        if key in obj and obj[key] is not None and not isinstance(obj[key], str):
            raise DraftRejected(f"meta_field_invalid:{key}")
    if "metadata" in obj and obj["metadata"] is not None and not isinstance(obj["metadata"], dict):
        raise DraftRejected("meta_field_invalid:metadata")
    if obj["draft_id"] != draft_id:
        raise DraftRejected("draft_id_mismatch")
    return obj


def validate_text(text: bytes, platform: str, spec: FormatSpec) -> str:
    if b"\x00" in text:
        raise DraftRejected("text_contains_nul")
    try:
        decoded = text.decode("utf-8")
    except UnicodeDecodeError:
        raise DraftRejected("text_not_utf8") from None
    if not decoded.strip():
        raise DraftRejected("text_empty")
    if len(decoded) > spec.caption_max_chars:
        raise DraftRejected("caption_too_long")
    if platform == "instagram":
        if len(_HASHTAG_RE.findall(decoded)) > 30:
            raise DraftRejected("too_many_hashtags")
        if len(_MENTION_RE.findall(decoded)) > 20:
            raise DraftRejected("too_many_mentions")
    return decoded


def validate_media(media: bytes, media_file: str, platform: str, spec: FormatSpec) -> MediaInfo:
    try:
        info = inspect(media)
    except MediaError as exc:
        raise DraftRejected(exc.code) from None
    if platform == "instagram" and info.mime == "image/png":
        # Instagram feed accepts JPEG only. Approved bytes are never converted.
        raise DraftRejected("instagram_requires_jpeg")
    if info.mime not in spec.mimes:
        raise DraftRejected("media_type_not_allowed")
    if not media_file.lower().endswith(_EXTENSIONS[info.mime]):
        raise DraftRejected("media_extension_mismatch")
    if platform == "instagram" and info.mime == "image/jpeg":
        ratio = info.width / info.height
        if ratio < 0.8 - 1e-9 or ratio > 1.91 + 1e-9:
            raise DraftRejected("aspect_ratio_out_of_range")
        if info.components not in (1, 3):
            raise DraftRejected("jpeg_colorspace_not_supported")
    if info.mime == "video/mp4":
        if not spec.min_duration <= info.duration_seconds <= spec.max_duration:
            raise DraftRejected("reel_duration_out_of_range")
        if spec.reel_profile:
            info = replace(info, video=_reel_profile(media))
    return info


def _reel_profile(media: bytes):
    try:
        profile = video_profile(media)
    except MediaError as exc:
        raise DraftRejected(exc.code) from None
    if profile.width >= profile.height:
        raise DraftRejected("reel_not_portrait")
    if abs(profile.width / profile.height - FB_REEL_ASPECT) > FB_REEL_ASPECT_TOLERANCE:
        raise DraftRejected("reel_aspect_not_9_16")
    if profile.width < FB_REEL_MIN_WIDTH or profile.height < FB_REEL_MIN_HEIGHT:
        raise DraftRejected("reel_resolution_too_low")
    if not FB_REEL_MIN_FPS <= profile.fps <= FB_REEL_MAX_FPS:
        raise DraftRejected("reel_frame_rate_out_of_range")
    return profile


def load_draft(git: GitBackend, commit: str, draft_id: str) -> Optional[DraftPackage]:
    """Return the validated package, None if absent/not `aprobat`, or raise DraftRejected."""
    if not valid_draft_id(draft_id):
        raise DraftRejected("invalid_draft_id")
    directory = git.entry(commit, f"drafts/{draft_id}")
    if directory is None:
        return None
    if directory.mode == "120000":
        raise DraftRejected("symlink_rejected")
    if directory.type != "tree":
        raise DraftRejected("draft_not_directory")
    entries = {e.name: e for e in git.ls_tree(commit, f"drafts/{draft_id}")}
    meta_entry = _regular(entries, "meta.json")
    try:
        meta = parse_meta(git.read_blob(meta_entry.oid, MAX_META_BYTES), draft_id)
    except BlobTooLarge:
        raise DraftRejected("meta_too_large") from None
    if meta["status"] != APPROVED_STATUS:
        return None
    scheduled_at = scheduled_utc = None
    if meta.get("scheduled_at") is not None:  # absent or JSON null: immediate
        try:
            schedule = parse_scheduled_at(meta["scheduled_at"])
        except ScheduleError as exc:
            raise DraftRejected(exc.code) from None
        scheduled_at, scheduled_utc = schedule.original, schedule.utc
    platform, fmt = meta["platform"], meta["format"]
    spec = FORMATS.get((platform, fmt))
    if spec is None:
        raise DraftRejected("unsupported_format")
    if meta["media_type"] != spec.media_type:
        raise DraftRejected("media_type_mismatch")
    text_file, media_file = meta["text_file"], meta["media_file"]
    if not _valid_file_name(text_file) or not _valid_file_name(media_file):
        raise DraftRejected("unsafe_file_name")
    if len({text_file, media_file, "meta.json"}) != 3:
        raise DraftRejected("file_name_collision")
    text_entry = _regular(entries, text_file)
    media_entry = _regular(entries, media_file)
    if media_entry.size is not None and media_entry.size > spec.max_media_bytes:
        raise DraftRejected("media_too_large")
    if text_entry.size is not None and text_entry.size > MAX_TEXT_BYTES:
        raise DraftRejected("text_too_large")
    try:
        text = git.read_blob(text_entry.oid, MAX_TEXT_BYTES)
        media = git.read_blob(media_entry.oid, spec.max_media_bytes)
    except BlobTooLarge:
        raise DraftRejected("media_too_large") from None
    validate_text(text, platform, spec)
    info = validate_media(media, media_file, platform, spec)
    return DraftPackage(
        draft_id=draft_id, platform=platform, fmt=fmt, media_type=spec.media_type,
        text_file=text_file, media_file=media_file, text=text, media=media, media_info=info,
        source_commit=commit, meta_blob=meta_entry.oid, text_blob=text_entry.oid,
        media_blob=media_entry.oid,
        content_hash=content_hash_v2(draft_id, platform, fmt, media_file, scheduled_at, text, media),
        approved_by_hint=meta.get("approved_by"),
        scheduled_at=scheduled_at, scheduled_utc=scheduled_utc,
        legacy_hash=content_hash(draft_id, platform, fmt, media_file, text, media),
    )


def scan_drafts(git: GitBackend, commit: str) -> ScanResult:
    result = ScanResult(commit)
    root = git.entry(commit, "drafts")
    if root is None or root.type != "tree":
        return result
    for entry in git.ls_tree(commit, "drafts"):
        if entry.type == "blob" and entry.mode in REGULAR_MODES:
            continue  # README.md and other plain files
        if entry.mode == "120000":
            result.rejected.append((entry.name, "symlink_rejected", entry.oid))
            continue
        if entry.type != "tree":
            result.rejected.append((entry.name, "draft_not_directory", entry.oid))
            continue
        try:
            pkg = load_draft(git, commit, entry.name)
        except DraftRejected as exc:
            result.rejected.append((entry.name, exc.code, entry.oid))
            continue
        if pkg is not None:
            result.eligible.append(pkg)
    return result
