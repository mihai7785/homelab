"""Builds the service from configuration. The only place the live gate opens."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from .audit import AuditLog
from .config import LIVE, Config, ConfigError, read_secret
from .gitrepo import SubprocessGit
from .http import Transport, UrllibTransport
from .ledger import Ledger
from .meta import GraphClient, MetaPublisher
from .r2 import PublicFetcher, R2Client, TempMediaHost
from .results import ResultWriter
from .service import Poster
from .snapshots import SnapshotStore
from .telegram import HttpTelegramApi, TelegramApi


def data_paths(data_dir: Path) -> dict:
    return {
        "ledger": data_dir / "ledger" / "poster.sqlite3",
        "audit": data_dir / "audit" / "audit.jsonl",
        "snapshots": data_dir / "snapshots",
        "git": data_dir / "git" / "focalabs-marketing.git",
        "lock": data_dir / "poster.lock",
    }


def build_git(cfg: Config) -> SubprocessGit:
    git = SubprocessGit(data_paths(cfg.data_dir)["git"], cfg.git_remote, cfg.git_ssh_key_file,
                        cfg.git_known_hosts_file)
    git.ensure_mirror()
    return git


def build_live_parts(cfg: Config, ledger: Ledger, audit: AuditLog, transport: Transport):
    if cfg.mode != LIVE or cfg.r2 is None or not cfg.meta_token_file:
        raise ConfigError("live components requested outside the live gate")
    r2 = R2Client(transport, cfg.r2.endpoint, cfg.r2.bucket,
                  read_secret(cfg.r2.access_key_id_file, "R2 access key id"),
                  read_secret(cfg.r2.secret_access_key_file, "R2 secret access key"))
    host = TempMediaHost(r2, PublicFetcher(transport, cfg.r2.public_base_url), ledger, audit)
    graph = GraphClient(transport, read_secret(cfg.meta_token_file, "Meta token"), cfg.graph_api_version,
                        mutations_enabled=True)
    publisher = MetaPublisher(graph, cfg.fb_page_id, cfg.ig_user_id, host, audit,
                              poll_seconds=cfg.container_poll_seconds, image_polls=cfg.image_container_polls,
                              reel_polls=cfg.reel_container_polls)
    return publisher, host


def build_service(cfg: Config, *, telegram: Optional[TelegramApi] = None, transport: Optional[Transport] = None,
                  git=None, audit: Optional[AuditLog] = None, clock=time.time) -> Poster:
    paths = data_paths(cfg.data_dir)
    audit = audit or AuditLog(paths["audit"])
    ledger = Ledger(paths["ledger"], clock=clock)  # raises LedgerUnavailable: never auto-created
    transport = transport or UrllibTransport()
    if telegram is None:
        telegram = HttpTelegramApi(transport, read_secret(cfg.telegram_token_file, "Telegram token"))
    git = git or build_git(cfg)
    publisher = host = None
    if cfg.mode == LIVE:
        publisher, host = build_live_parts(cfg, ledger, audit, transport)
    return Poster(mode=cfg.mode, allowed_user_id=cfg.allowed_user_id, allowed_chat_id=cfg.allowed_chat_id,
                  git=git, ledger=ledger, snapshots=SnapshotStore(paths["snapshots"]), telegram=telegram,
                  audit=audit, results=ResultWriter(git, audit), publisher=publisher, temp_host=host,
                  card_ttl=cfg.card_ttl_seconds, r2_ambiguous_max_age=cfg.r2_ambiguous_max_age_seconds, clock=clock)
