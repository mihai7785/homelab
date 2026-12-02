"""Shared offline test environment: fixture repo, real Git plumbing, fakes."""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Callable, Optional

from marketing_poster.audit import AuditLog
from marketing_poster.config import APPROVED_R2_BUCKET, DRY_RUN, LIVE, Secret
from marketing_poster.fakes import FakeCloud, FakeTelegram
from marketing_poster.fixtures import FixtureRepo, make_jpeg, make_mp4, make_png
from marketing_poster.gitrepo import SubprocessGit
from marketing_poster.ledger import Ledger
from marketing_poster.meta import GraphClient, MetaPublisher
from marketing_poster.r2 import PublicFetcher, R2Client, TempMediaHost
from marketing_poster.results import ResultWriter
from marketing_poster.service import Poster
from marketing_poster.snapshots import SnapshotStore

OWNER = 111111111
INTRUDER = 222222222
PAGE = "100000000000001"
IG = "17841400000000001"
R2_HOST = "0" * 32 + ".r2.cloudflarestorage.com"
PUB_HOST = "pub-" + "0" * 32 + ".r2.dev"

FB_ID, IG_ID, REEL_ID = "2026-12-02-fb", "2026-12-02-ig", "2026-12-02-reel"
FB_TEXT = "Lansare FocaLabs 🚀\n#focalabs\n".encode("utf-8")
IG_TEXT = "Automatizare ✨ #focalabs\n".encode("utf-8")
REEL_TEXT = "Reel 🎬 #reels\n".encode("utf-8")
IG_JPEG = make_jpeg(1080, 1350, b"ig-image")
FB_PNG = make_png(12, 10)
REEL_MP4 = make_mp4(8.0)


class HookGit(SubprocessGit):
    """Real Git with a hook before each fetch (race injection) and push override."""

    before_fetch: Optional[Callable[[int], None]] = None
    push_override: Optional[Callable] = None
    fetches = 0

    def fetch(self):
        self.fetches += 1
        if self.before_fetch:
            self.before_fetch(self.fetches)
        super().fetch()

    def push(self, commit, branch):
        if self.push_override:
            result = self.push_override(commit, branch)
            if result is not None:
                return result
        return super().push(commit, branch)


class PosterTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = FixtureRepo(self.tmp / "fixture")
        self.clock_value = 1_800_000_000.0

    def clock(self) -> float:
        return self.clock_value

    def add_standard_drafts(self, commit: bool = True) -> Optional[str]:
        self.repo.write_draft(FB_ID, "facebook", "feed_post", FB_TEXT, "media.png", FB_PNG)
        self.repo.write_draft(IG_ID, "instagram", "feed_post", IG_TEXT, "media.jpg", IG_JPEG)
        self.repo.write_draft(REEL_ID, "instagram", "reel", REEL_TEXT, "media.mp4", REEL_MP4)
        return self.repo.commit_and_push("agent: drafts") if commit else None

    def start(self, mode: str = DRY_RUN, results_branch: bool = True, ledger: Optional[Ledger] = None,
              data_name: str = "data", cloud: Optional[FakeCloud] = None) -> Poster:
        if results_branch and self.repo.remote_head("poster-results") is None:
            self.repo.create_results_branch()
        data = self.tmp / data_name
        self.audit = AuditLog(data / "audit.jsonl", echo=False, clock=self.clock)
        ledger_path = data / "ledger.sqlite3"
        self.ledger = ledger or (Ledger(ledger_path, clock=self.clock) if ledger_path.exists()
                                 else Ledger.initialize(ledger_path, clock=self.clock))
        self.git = HookGit(data / "mirror.git", str(self.repo.remote))
        self.git.ensure_mirror()
        self.tg = FakeTelegram(OWNER)
        # Reusing the cloud models a restart: R2 objects and Meta state survive the pod.
        self.cloud = cloud or FakeCloud(PAGE, IG, R2_HOST, PUB_HOST, APPROVED_R2_BUCKET)
        self.cloud.clock = self.clock
        self.snapshots = SnapshotStore(data / "snapshots")
        publisher = host = None
        if mode == LIVE:
            r2 = R2Client(self.cloud, f"https://{R2_HOST}", APPROVED_R2_BUCKET, Secret("AKFIXTURE"),
                          Secret("SKFIXTURE"), clock=self.clock)
            host = TempMediaHost(r2, PublicFetcher(self.cloud, f"https://{PUB_HOST}"), self.ledger, self.audit,
                                 clock=self.clock)
            graph = GraphClient(self.cloud, Secret("EAAFIXTURETOKENFIXTURETOKEN"), "v24.0", mutations_enabled=True)
            publisher = MetaPublisher(graph, PAGE, IG, host, self.audit, image_polls=3, reel_polls=3,
                                      sleep=lambda s: None)
        self.host = host
        self.poster = Poster(mode=mode, allowed_user_id=OWNER, allowed_chat_id=OWNER, git=self.git,
                             ledger=self.ledger, snapshots=self.snapshots, telegram=self.tg, audit=self.audit,
                             results=ResultWriter(self.git, self.audit), publisher=publisher, temp_host=host,
                             card_ttl=3600, clock=self.clock)
        self.poster.startup()
        return self.poster

    def press(self, draft_id: str, action: str = "p", user: int = OWNER, card=None, **kw):
        card = card or self.tg.latest_card(draft_id)
        data = self.tg.button(card, action)
        self.assertIsNotNone(data, f"no {action} button on card for {draft_id}")
        self.tg.press(card, data, user_id=user, **kw)
        self.poster.process_updates()
        return card

    def backup_ledger(self, name: str = "backup.sqlite3") -> Path:
        """Consistent copy, as the nightly VM backup would capture it."""
        import sqlite3
        path = self.tmp / name
        dst = sqlite3.connect(str(path))
        self.ledger._conn.backup(dst)
        dst.close()
        return path

    def events(self, kind: str):
        return [e for e in self.audit.events if e["event"] == kind]
