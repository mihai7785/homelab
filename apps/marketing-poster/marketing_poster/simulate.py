"""Offline DRY-RUN simulation against a local fixture repository.

Real engine, real Git plumbing (local bare 'origin'), fake Telegram and a
recording fake cloud. Proves: cards carry the original bytes, forged/replayed
callbacks are refused, a new commit invalidates cards, and a pressed
"Publică" makes zero Meta/R2 requests and no poster-results write.
v2: deterministic clock; scheduled slots, change after approval, „Retrage”,
past slots, a stale callback after the slot, and a due run — still zero
Meta/R2 requests and no poster-results write.
"""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple

from .audit import AuditLog
from .config import APPROVED_R2_BUCKET, DRY_RUN, Config
from .fakes import FakeCloud, FakeTelegram
from .fixtures import FixtureRepo, make_jpeg, make_mp4, make_png
from .gitrepo import SubprocessGit
from .ledger import Ledger
from .wiring import build_service, data_paths

OWNER_ID = 111111111   # fixture IDs only, not real accounts
INTRUDER_ID = 222222222
FB_TEXT = "Lansăm FocaLabs! 🚀\nProgramează o discuție: focalabs.ro\n#focalabs #ai\n".encode("utf-8")
IG_TEXT = "Automatizare cu cap. ✨\n\n#automatizare #focalabs\n".encode("utf-8")
IG_TEXT_V2 = "Automatizare cu cap — v2. ✨\n\n#automatizare #focalabs\n".encode("utf-8")
REEL_TEXT = "60 de secunde despre agenți AI 🎬 #reels\n".encode("utf-8")


SIM_START = 1796370900.0  # 2026-12-04T08:35:00Z, fixed: the simulation never reads the wall clock
SLOT_IG = "2026-12-05T10:00:00+02:00"   # sâmbătă
SLOT_FB = "2026-12-05T09:00:00+02:00"
SLOT_PAST = "2026-12-03T10:00:00+02:00"
SLOT_GAP = "2027-03-28T03:30:00+03:00"  # does not exist in Europe/Bucharest


def build(root: Path, echo: bool = False, clock=None):
    repo = FixtureRepo(root / "fixture")
    repo.write_draft("2026-12-02-fb-lansare", "facebook", "feed_post", FB_TEXT, "media.png", make_png(12, 10))
    repo.write_draft("2026-12-02-ig-feed", "instagram", "feed_post", IG_TEXT, "media.jpg", make_jpeg(1080, 1350))
    repo.write_draft("2026-12-02-ig-png", "instagram", "feed_post", IG_TEXT, "media.png", make_png(8, 10))
    repo.write_draft("2026-12-02-ig-reel", "instagram", "reel", REEL_TEXT, "media.mp4", make_mp4(12.0))
    repo.write_draft("2026-12-02-in-lucru", "facebook", "feed_post", FB_TEXT, "media.png", make_png(), status="draft")
    repo.write_draft("2026-12-02-symlink", "instagram", "feed_post", IG_TEXT, "media.jpg", make_jpeg())
    repo.symlink("2026-12-02-symlink", "media.jpg", "../../posts-log.md")
    repo.commit_and_push("agent: drafts for 2026-12-02")
    repo.create_results_branch()

    data = root / "poster-data"
    # Production wiring with Meta/R2 variables present: dry-run must ignore them.
    cfg = Config.from_env({
        "POSTER_DATA_DIR": str(data),
        "POSTER_TELEGRAM_ALLOWED_USER_ID": str(OWNER_ID), "POSTER_TELEGRAM_ALLOWED_CHAT_ID": str(OWNER_ID),
        "POSTER_META_TOKEN_FILE": str(root / "absent-meta-token"), "POSTER_FB_PAGE_ID": "100000000000001",
        "POSTER_IG_USER_ID": "17841400000000001",
    })
    paths = data_paths(data)
    Ledger.initialize(paths["ledger"])
    audit = AuditLog(paths["audit"], echo=echo)
    git = SubprocessGit(paths["git"], str(repo.remote))
    git.ensure_mirror()
    telegram = FakeTelegram(OWNER_ID)
    # Every HTTP request of the service goes through this recorder.
    cloud = FakeCloud("100000000000001", "17841400000000001", "0" * 32 + ".r2.cloudflarestorage.com",
                      "pub-" + "0" * 32 + ".r2.dev", APPROVED_R2_BUCKET)
    poster = build_service(cfg, telegram=telegram, transport=cloud, git=git, audit=audit, clock=clock)
    return repo, poster, telegram, cloud, audit, poster.ledger


def _sched(draft_id: str, platform: str, slot: str, text: bytes, media_name: str, media: bytes):
    return dict(draft_id=draft_id, platform=platform, fmt="feed_post", text=text, media_name=media_name,
                media=media, meta={"scheduled_at": slot})


def run_v2(repo, poster, tg, audit, ledger, now, check) -> None:
    ig, fb, past, gap = "2026-12-05-ig-programat", "2026-12-05-fb-programat", "2026-12-03-ig-trecut", "2027-ig-gap"
    jpeg = make_jpeg(1080, 1350, b"v2")
    for d in (_sched(ig, "instagram", SLOT_IG, IG_TEXT, "media.jpg", jpeg),
              _sched(fb, "facebook", SLOT_FB, FB_TEXT, "media.png", make_png(12, 10)),
              _sched(past, "instagram", SLOT_PAST, IG_TEXT, "media.jpg", jpeg),
              _sched(gap, "instagram", SLOT_GAP, IG_TEXT, "media.jpg", jpeg)):
        repo.write_draft(d["draft_id"], d["platform"], d["fmt"], d["text"], d["media_name"], d["media"], meta=d["meta"])
    repo.commit_and_push("agent: v2 scheduled drafts")
    poster.poll_git()
    kinds = audit.kinds()
    card = tg.latest_card(ig)
    check("v2 card shows computed Romanian weekday and zone",
          "Programat: sâmbătă 5 dec 2026, 10:00 (Europe/Bucharest, UTC+02:00)" in card["text"])
    rejected = {e["draft"]: e["code"] for e in audit.events if e["event"] == "draft_rejected"}
    check("nonexistent spring-forward local time rejected without card",
          rejected.get(gap) == "scheduled_at_nonexistent_local_time" and not tg.decision_cards(gap))
    pcard = tg.latest_card(past)
    check("past slot card offers only Publică acum / Retrage",
          tg.button(pcard, "n") and tg.button(pcard, "w") and not tg.button(pcard, "p"))

    tg.press(card, tg.button(card, "p"), user_id=OWNER_ID)
    poster.process_updates()
    sched = [a for a in ledger.attempts() if a.draft_id == ig]
    check("future Publică only reserves the slot", [a.state for a in sched] == ["scheduled"]
          and audit.kinds().count("dry_run_publish_suppressed") == kinds.count("dry_run_publish_suppressed")
          and ledger.summary()["slots"].get(ig) == "scheduled")
    repo.write_draft(ig, "instagram", "feed_post", IG_TEXT_V2, "media.jpg", jpeg, meta={"scheduled_at": SLOT_IG})
    repo.commit_and_push("agent: edit after approval")
    poster.poll_git()
    check("edit after approval cancels the slot and issues exactly one new card",
          [a.state for a in ledger.attempts() if a.draft_id == ig] == ["cancelled"] and len(tg.decision_cards(ig)) == 2)
    new_card = tg.latest_card(ig)
    tg.press(new_card, tg.button(new_card, "p"), user_id=OWNER_ID)
    poster.process_updates()
    confirm = [m for m in tg.messages.values() if m.get("kind") == "text" and tg.button(m, "w")
               and m["text"].startswith(f"⏰ {ig}")][-1]
    tg.press(confirm, tg.button(confirm, "w"), user_id=OWNER_ID)
    poster.process_updates()
    repo.commit_and_push("agent: unrelated after withdraw")
    poster.poll_git()
    check("Retrage is terminal: no card even after a new commit",
          ledger.block_reason(ig) == "withdrawn_by_owner" and len(tg.decision_cards(ig)) == 2)

    fb_card = tg.latest_card(fb)
    fb_publish = tg.button(fb_card, "p")
    tg.press(fb_card, fb_publish, user_id=OWNER_ID)
    poster.process_updates()
    before = audit.kinds().count("dry_run_publish_suppressed")
    fb_attempt = [a for a in ledger.attempts() if a.draft_id == fb][-1]
    now[0] = fb_attempt.scheduled_utc - 1
    poster.timer_tick()
    early = audit.kinds().count("dry_run_publish_suppressed") == before
    now[0] = fb_attempt.scheduled_utc
    poster.timer_tick()
    check("due slot runs exactly once at its UTC instant (DRY-RUN)",
          early and audit.kinds().count("dry_run_publish_suppressed") == before + 1
          and ledger.attempt(fb_attempt.attempt_id).state == "dry_run")
    poster.timer_tick()
    tg.press(fb_card, fb_publish, user_id=OWNER_ID)
    poster.process_updates()
    check("no second run and stale callback refused",
          audit.kinds().count("dry_run_publish_suppressed") == before + 1
          and len([a for a in ledger.attempts() if a.draft_id == fb]) == 1)


def run_simulation(workdir: Optional[Path] = None, echo: bool = False) -> Tuple[bool, dict]:
    root = Path(workdir) if workdir else Path(tempfile.mkdtemp(prefix="poster-sim-"))
    checks: List[Tuple[str, bool]] = []

    def check(name: str, ok: bool) -> None:
        checks.append((name, bool(ok)))

    now = [SIM_START]
    try:
        repo, poster, tg, cloud, audit, ledger = build(root, echo, clock=lambda: now[0])
        results_before = repo.remote_head("poster-results")
        check("DRY-RUN wiring holds no Meta publisher or R2 host",
              poster.mode == DRY_RUN and poster.publisher is None and poster.temp_host is None)
        poster.startup()
        poster.poll_git()
        cards = {c["text"].splitlines()[0][len("Decizie pentru "):]: c for c in tg.decision_cards()}
        check("cards issued for the 3 valid v1 formats",
              sorted(cards) == ["2026-12-02-fb-lansare", "2026-12-02-ig-feed", "2026-12-02-ig-reel"])
        docs = [m for m in tg.messages.values() if m.get("kind") == "document"]
        check("cards carry the original media bytes as documents",
              any(d["data"] == make_jpeg(1080, 1350) for d in docs) and any(d["data"] == make_mp4(12.0) for d in docs))
        check("complete caption shown", any(IG_TEXT.decode() in t for t in tg.texts()))
        rejected = {e["draft"]: e["code"] for e in audit.events if e["event"] == "draft_rejected"}
        check("Instagram PNG rejected, not converted", rejected.get("2026-12-02-ig-png") == "instagram_requires_jpeg")
        check("symlinked media rejected", rejected.get("2026-12-02-symlink") == "symlink_rejected")
        check("non-approved draft ignored", "2026-12-02-in-lucru" not in cards)

        fb = cards["2026-12-02-fb-lansare"]
        tg.press(fb, tg.button(fb, "p"), user_id=INTRUDER_ID)
        poster.process_updates()
        check("forged sender refused", audit.kinds().count("callback_denied") == 1)
        tg.press(fb, tg.button(fb, "p"), user_id=OWNER_ID)
        poster.process_updates()
        check("owner Publish in dry-run suppressed", "dry_run_publish_suppressed" in audit.kinds())
        tg.press(fb, tg.button(fb, "p"), user_id=OWNER_ID)
        poster.process_updates()
        check("replayed callback refused", audit.kinds().count("callback_denied") == 2)

        old_ig = cards["2026-12-02-ig-feed"]
        repo.write_draft("2026-12-02-ig-feed", "instagram", "feed_post", IG_TEXT_V2, "media.jpg", make_jpeg(1080, 1350))
        repo.commit_and_push("agent: revise ig caption")
        poster.poll_git()
        check("new commit invalidated open cards", audit.kinds().count("card_invalidated") >= 2)
        tg.press(old_ig, tg.button(old_ig, "p"), user_id=OWNER_ID)
        poster.process_updates()
        check("stale card refused after revision", audit.kinds().count("callback_denied") == 3)
        new_ig = tg.latest_card("2026-12-02-ig-feed")
        check("new card bound to new hash", new_ig["message_id"] != old_ig["message_id"])
        reel = tg.latest_card("2026-12-02-ig-reel")
        tg.press(reel, tg.button(reel, "r"), user_id=OWNER_ID)
        poster.process_updates()
        check("reject is terminal for the version", "version_rejected" in audit.kinds())
        tg.press(new_ig, tg.button(new_ig, "p"), user_id=OWNER_ID)
        poster.process_updates()
        check("second dry-run publish suppressed", audit.kinds().count("dry_run_publish_suppressed") == 2)
        poster.poll_git()
        check("no card re-issued after reject/dry-run", len(tg.decision_cards()) == 5)

        run_v2(repo, poster, tg, audit, ledger, now, check)

        check("ZERO Meta mutating requests", len(cloud.mutating_meta_calls()) == 0)
        check("zero cloud requests of any kind", len(cloud.calls) == 0)
        check("poster-results untouched in dry-run", repo.remote_head("poster-results") == results_before)
        check("no ledger fail-closed", ledger.fail_closed_reason() is None)
        report = {
            "workdir": str(root),
            "checks": [{"check": n, "ok": ok} for n, ok in checks],
            "telegram_cards": len(tg.decision_cards()),
            "meta_mutating_calls": len(cloud.mutating_meta_calls()),
            "ledger": ledger.summary(),
            "audit_event_counts": {k: audit.kinds().count(k) for k in sorted(set(audit.kinds()))},
        }
        return all(ok for _, ok in checks), report
    finally:
        if workdir is None:
            shutil.rmtree(root, ignore_errors=True)


def main(keep: Optional[str] = None, echo: bool = False) -> int:
    ok, report = run_simulation(Path(keep) if keep else None, echo)
    print(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True))
    print("SIMULATION " + ("PASSED" if ok else "FAILED"))
    return 0 if ok else 1
