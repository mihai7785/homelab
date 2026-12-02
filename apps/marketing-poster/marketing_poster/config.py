"""Environment configuration. Secrets are file paths (mounted Secret keys)."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

DRY_RUN = "dry-run"
LIVE = "live"
# The only identifier approved for hardcoding (owner decision 2026-12-02).
APPROVED_R2_BUCKET = "focalabs-poster-ig-temp"

_ID_RE = re.compile(r"^[1-9][0-9]{0,24}$")
_CHAT_RE = re.compile(r"^-?[1-9][0-9]{0,24}$")
_R2_ENDPOINT_RE = re.compile(r"^https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com$")
# The bucket's public r2.dev URL (no custom domain/DNS in v1).
_R2_PUBLIC_RE = re.compile(r"^https://pub-[0-9a-f]{32}\.r2\.dev$")
_GRAPH_VERSION_RE = re.compile(r"^v[0-9]{1,3}\.[0-9]$")


class ConfigError(Exception):
    pass


class Secret:
    """Opaque secret value; never rendered by repr/str."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__


def read_secret(path: Optional[str], name: str) -> Secret:
    if not path:
        raise ConfigError(f"{name} file not configured")
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        raise ConfigError(f"{name} file unreadable") from None
    if not value or "\n" in value:
        raise ConfigError(f"{name} file empty or multi-line")
    return Secret(value)


@dataclass(frozen=True)
class R2Settings:
    endpoint: str
    bucket: str
    access_key_id_file: str
    secret_access_key_file: str
    public_base_url: str


@dataclass(frozen=True)
class Config:
    mode: str
    data_dir: Path
    git_remote: Optional[str]
    git_ssh_key_file: Optional[str]
    git_known_hosts_file: Optional[str]
    telegram_token_file: Optional[str]
    allowed_user_id: Optional[int]
    allowed_chat_id: Optional[int]
    meta_token_file: Optional[str]
    fb_page_id: Optional[str]
    ig_user_id: Optional[str]
    graph_api_version: str
    r2: Optional[R2Settings]
    poll_seconds: int
    card_ttl_seconds: int
    r2_ambiguous_max_age_seconds: int
    container_poll_seconds: float
    image_container_polls: int
    reel_container_polls: int

    @property
    def live(self) -> bool:
        return self.mode == LIVE

    @staticmethod
    def live_ack_for(page_id: str, ig_user_id: str) -> str:
        return f"publish-live:{page_id}:{ig_user_id}"

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        env = os.environ if env is None else env
        mode = env.get("POSTER_MODE", DRY_RUN)
        if mode not in (DRY_RUN, LIVE):
            raise ConfigError("POSTER_MODE must be 'dry-run' or 'live'")

        def opt(name: str) -> Optional[str]:
            value = env.get(name, "").strip()
            return value or None

        def num(name: str, default: int, low: int, high: int) -> int:
            raw = opt(name)
            try:
                value = int(raw) if raw is not None else default
            except ValueError:
                raise ConfigError(f"{name} must be an integer") from None
            if not low <= value <= high:
                raise ConfigError(f"{name} out of range")
            return value

        user, chat = opt("POSTER_TELEGRAM_ALLOWED_USER_ID"), opt("POSTER_TELEGRAM_ALLOWED_CHAT_ID")
        if user is not None and not _ID_RE.match(user):
            raise ConfigError("POSTER_TELEGRAM_ALLOWED_USER_ID must be one numeric ID")
        if chat is not None and not _CHAT_RE.match(chat):
            raise ConfigError("POSTER_TELEGRAM_ALLOWED_CHAT_ID must be one numeric ID")

        graph_version = opt("POSTER_GRAPH_API_VERSION") or "v24.0"
        if not _GRAPH_VERSION_RE.match(graph_version):
            raise ConfigError("POSTER_GRAPH_API_VERSION malformed")

        meta_token_file = page_id = ig_id = None
        r2 = None
        if mode == LIVE:
            # Hard gate: fixed numeric IDs and an acknowledgement bound to them.
            page_id, ig_id = opt("POSTER_FB_PAGE_ID"), opt("POSTER_IG_USER_ID")
            if not page_id or not _ID_RE.match(page_id) or not ig_id or not _ID_RE.match(ig_id):
                raise ConfigError("live mode requires fixed numeric POSTER_FB_PAGE_ID and POSTER_IG_USER_ID")
            if env.get("POSTER_LIVE_ACK") != cls.live_ack_for(page_id, ig_id):
                raise ConfigError("live mode requires POSTER_LIVE_ACK bound to the fixed Page/IG IDs")
            meta_token_file = opt("POSTER_META_TOKEN_FILE")
            if not meta_token_file:
                raise ConfigError("live mode requires POSTER_META_TOKEN_FILE")
            r2 = cls._r2_from_env(opt)
        # In dry-run, Meta/R2 settings are deliberately never read.

        return cls(
            mode=mode,
            data_dir=Path(opt("POSTER_DATA_DIR") or "/data"),
            git_remote=opt("POSTER_GIT_REMOTE"),
            git_ssh_key_file=opt("POSTER_GIT_SSH_KEY_FILE"),
            git_known_hosts_file=opt("POSTER_GIT_KNOWN_HOSTS_FILE"),
            telegram_token_file=opt("POSTER_TELEGRAM_TOKEN_FILE"),
            allowed_user_id=int(user) if user else None,
            allowed_chat_id=int(chat) if chat else None,
            meta_token_file=meta_token_file,
            fb_page_id=page_id,
            ig_user_id=ig_id,
            graph_api_version=graph_version,
            r2=r2,
            poll_seconds=num("POSTER_POLL_SECONDS", 60, 15, 3600),
            card_ttl_seconds=num("POSTER_CARD_TTL_SECONDS", 86400, 300, 7 * 86400),
            # Must exceed Instagram's 24 h container lifetime: before that, an ambiguous
            # container may still fetch the URL. Bounded so nothing stays public forever.
            r2_ambiguous_max_age_seconds=num("POSTER_R2_AMBIGUOUS_MAX_AGE_SECONDS", 25 * 3600, 24 * 3600 + 600,
                                             48 * 3600),
            container_poll_seconds=float(num("POSTER_CONTAINER_POLL_SECONDS", 5, 1, 60)),
            image_container_polls=num("POSTER_IMAGE_CONTAINER_POLLS", 24, 1, 200),
            reel_container_polls=num("POSTER_REEL_CONTAINER_POLLS", 120, 1, 720),
        )

    @staticmethod
    def _r2_from_env(opt) -> R2Settings:
        bucket = opt("POSTER_R2_BUCKET") or APPROVED_R2_BUCKET
        if bucket != APPROVED_R2_BUCKET:
            raise ConfigError("POSTER_R2_BUCKET must be the approved temporary bucket")
        endpoint, public = opt("POSTER_R2_ENDPOINT"), opt("POSTER_R2_PUBLIC_BASE_URL")
        if not endpoint or not _R2_ENDPOINT_RE.match(endpoint):
            raise ConfigError("POSTER_R2_ENDPOINT must be https://<account>.r2.cloudflarestorage.com")
        if not public or not _R2_PUBLIC_RE.match(public):
            raise ConfigError("POSTER_R2_PUBLIC_BASE_URL must be the bucket's https://pub-<id>.r2.dev URL")
        key_file, secret_file = opt("POSTER_R2_ACCESS_KEY_ID_FILE"), opt("POSTER_R2_SECRET_ACCESS_KEY_FILE")
        if not key_file or not secret_file:
            raise ConfigError("live mode requires the bucket-scoped R2 key files")
        return R2Settings(endpoint, bucket, key_file, secret_file, public)

    def require_service(self) -> None:
        missing = [name for name, value in (
            ("POSTER_GIT_REMOTE", self.git_remote),
            ("POSTER_TELEGRAM_TOKEN_FILE", self.telegram_token_file),
            ("POSTER_TELEGRAM_ALLOWED_USER_ID", self.allowed_user_id),
            ("POSTER_TELEGRAM_ALLOWED_CHAT_ID", self.allowed_chat_id),
        ) if value is None]
        if missing:
            raise ConfigError("missing configuration: " + ", ".join(missing))
        if self.git_ssh_key_file and not self.git_known_hosts_file:
            raise ConfigError("POSTER_GIT_KNOWN_HOSTS_FILE is required with a deploy key")
