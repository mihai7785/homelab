"""v2 scheduled publishing end to end, offline: fake Telegram/Meta/R2, real Git, deterministic clock."""
import json
import threading
import time
from datetime import datetime, timedelta, timezone

from marketing_poster.config import DRY_RUN, LIVE
from marketing_poster.fixtures import make_jpeg
from marketing_poster.gitrepo import GitError
from marketing_poster.schedule import rule_offset_minutes

from tests.helpers import FB_ID, FB_PNG, FB_TEXT, IG_ID, IG_JPEG, IG_TEXT, INTRUDER, OWNER, PosterTestCase

HOUR = 3600.0


def bucharest_iso(ts: float, seconds: bool = True) -> str:
    """Local Europe/Bucharest wall time with its real offset, as a marketer would write it."""
    offset = rule_offset_minutes(ts)
    local = datetime.fromtimestamp(ts, timezone.utc) + timedelta(minutes=offset)
    fmt = "%Y-%m-%dT%H:%M:%S" if seconds else "%Y-%m-%dT%H:%M"
    return local.strftime(fmt) + f"+{offset // 60:02d}:{offset % 60:02d}"


class ScheduledCase(PosterTestCase):
    mode = DRY_RUN

    def setUp(self):
        super().setUp()
        self.due = self.clock_value + 2 * HOUR   # 2027-01-15 10:00 UTC = 12:00 Bucharest (winter)
        self.write_ig(self.due)
        self.repo.write_draft(FB_ID, "facebook", "feed_post", FB_TEXT, "media.png", FB_PNG)
        self.repo.commit_and_push("agent: drafts")
        self.start(self.mode)
        self.poster.poll_git()

    def write_ig(self, due=None, text=IG_TEXT, media=IG_JPEG, status="aprobat", raw_schedule=None):
        meta = {}
        if raw_schedule is not None:
            meta["scheduled_at"] = raw_schedule
        elif due is not None:
            meta["scheduled_at"] = bucharest_iso(due)
        self.repo.write_draft(IG_ID, "instagram", "feed_post", text, "media.jpg", media, status=status, meta=meta)

    def approve(self):
        card = self.press(IG_ID)
        attempts = [a for a in self.ledger.attempts() if a.draft_id == IG_ID]
        self.assertEqual(attempts[-1].state, "scheduled")
        return card, attempts[-1]

    def confirmation(self):
        msgs = [m for m in self.tg.messages.values() if m.get("kind") == "text"
                and self.tg.button(m, "w") and not m["text"].startswith("Decizie pentru ")]
        return msgs[-1]

    def withdraw(self, msg=None, user=OWNER):
        msg = msg or self.confirmation()
        self.tg.press(msg, self.tg.button(msg, "w"), user_id=user)
        self.poster.process_updates()

    def at(self, ts):
        self.clock_value = ts

    def ig_cards(self):
        return self.tg.decision_cards(IG_ID)

    def no_external_effects(self):
        self.assertEqual(self.cloud.calls, [])
        self.assertEqual(self.cloud.mutating_meta_calls(), [])

    def results_unchanged(self, before):
        self.assertEqual(self.repo.remote_head("poster-results"), before)


class CardAndApprovalTest(ScheduledCase):
    def test_card_shows_computed_romanian_schedule(self):
        card = self.tg.latest_card(IG_ID)
        self.assertIn("Programat: vineri 15 ian 2027, 12:00 (Europe/Bucharest, UTC+02:00)", card["text"])
        self.assertIsNotNone(self.tg.button(card, "p"))
        self.assertIsNotNone(self.tg.button(card, "r"))
        self.assertIsNone(self.tg.button(card, "n"))
        fb = self.tg.latest_card(FB_ID)
        self.assertNotIn("Programat", fb["text"])  # absent scheduled_at = v1 card

    def test_publish_on_future_slot_only_reserves(self):
        before = self.repo.remote_head("poster-results")
        _, attempt = self.approve()
        self.assertEqual(self.ledger.summary()["slots"], {IG_ID: "scheduled"})
        self.assertEqual(attempt.scheduled_at, bucharest_iso(self.due))
        self.assertEqual(attempt.scheduled_utc, self.due)
        msg = self.confirmation()
        self.assertIn("vineri 15 ian 2027, 12:00 (Europe/Bucharest, UTC+02:00)", msg["text"])
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.no_external_effects()
        self.results_unchanged(before)
        self.poster.poll_git()
        self.assertEqual(len(self.ig_cards()), 1)  # slot reserved: no new card

    def test_immediate_publish_unchanged_without_schedule(self):
        self.press(FB_ID)
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 1)
        self.assertEqual([a.kind for a in self.ledger.attempts()], ["immediate"])

    def test_disallowed_action_for_card_kind_is_refused_without_consuming(self):
        card = self.tg.latest_card(IG_ID)
        nonce = self.tg.button(card, "p")[2:]
        for forged in ("n:" + nonce, "w:" + nonce):
            self.tg.press(card, forged, user_id=OWNER)
        self.poster.process_updates()
        self.assertEqual([e["code"] for e in self.events("callback_denied")], ["action_not_allowed"] * 2)
        self.approve()  # still usable

    def test_replayed_publish_after_scheduling_refused(self):
        card, _ = self.approve()
        self.tg.press(card, self.tg.button(card, "p"), user_id=OWNER)
        self.poster.process_updates()
        self.assertEqual([e["code"] for e in self.events("callback_denied")], ["card_used"])
        self.assertEqual(len(self.ledger.attempts()), 1)

    def test_confirmation_send_failure_cancels_reservation(self):
        original = self.tg.send_message

        def flaky(chat_id, text, reply_markup=None, reply_to=None):
            if reply_markup and any(b["callback_data"].startswith("w:")
                                    for row in reply_markup["inline_keyboard"] for b in row):
                raise RuntimeError("telegram down")
            return original(chat_id, text, reply_markup=reply_markup, reply_to=reply_to)
        self.tg.send_message = flaky
        self.press(IG_ID)
        self.assertEqual(self.ledger.attempts()[0].state, "cancelled")
        self.assertEqual(self.ledger.summary()["slots"], {})
        self.tg.send_message = original
        self.poster.poll_git()
        self.assertEqual(len(self.ig_cards()), 2)  # a fresh card, never a silent schedule


class DueExecutionTest(ScheduledCase):
    def test_due_executes_exactly_once_after_fresh_checks(self):
        self.approve()
        fetches = self.git.fetches
        self.at(self.due - 1)
        self.assertEqual(self.poster.run_due(), 0)
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.at(self.due)
        self.assertEqual(self.poster.run_due(), 1)
        self.assertGreater(self.git.fetches, fetches)  # refetched at the slot, not the approval checkout
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 1)
        self.assertEqual(self.ledger.attempts()[0].state, "dry_run")
        self.assertEqual(self.poster.run_due(), 0)
        self.poster.poll_git()
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 1)
        self.assertEqual(len(self.ig_cards()), 1)
        self.no_external_effects()
        # The withdraw control closed when the slot was claimed.
        self.withdraw()
        self.assertEqual([e["code"] for e in self.events("callback_denied")][-1], "withdraw_refused_dry_run")
        self.assertEqual(self.ledger.attempts()[0].state, "dry_run")

    def test_timer_tick_wakes_at_due_without_telegram_poll(self):
        self.approve()
        self.assertEqual(self.poster.timer_tick(), 60.0)
        self.at(self.due - 30)
        self.assertEqual(self.poster.timer_tick(), 30.0)
        self.at(self.due)
        self.poster.timer_tick()
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 1)
        self.assertEqual(self.poster.timer_tick(), 60.0)

    def test_unrelated_commit_keeps_approval_and_publishes_against_new_head(self):
        self.approve()
        self.repo.commit_and_push("agent: unrelated")
        self.poster.poll_git()
        self.assertEqual(self.ledger.attempts()[0].state, "scheduled")
        self.assertEqual(len(self.ig_cards()), 1)
        self.at(self.due)
        self.poster.run_due()
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 1)

    def test_late_timer_beyond_grace_is_missed_not_published(self):
        self.approve()
        self.at(self.due + 16 * 60)
        self.poster.run_due()
        self.assertEqual(self.ledger.attempts()[0].state, "missed")
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.poster.poll_git()
        card = self.tg.latest_card(IG_ID)
        self.assertIsNotNone(self.tg.button(card, "n"))
        self.assertIsNone(self.tg.button(card, "p"))


class ChangedAfterApprovalTest(ScheduledCase):
    def assert_cancelled_and_one_new_card(self, expect_card=True):
        attempt = self.ledger.attempts()[0]
        self.assertEqual(attempt.state, "cancelled")
        withdraw_msg = self.confirmation()
        self.assertIn(withdraw_msg["message_id"], self.tg.edits)  # Retrage disabled
        self.assertTrue(any(t.startswith(f"⏹ {IG_ID}") for t in self.tg.texts()))
        self.assertEqual(len(self.ig_cards()), 2 if expect_card else 1)
        self.poster.poll_git()
        self.assertEqual(len(self.ig_cards()), 2 if expect_card else 1)  # exactly one, not per poll
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.no_external_effects()
        # A late press on the old withdraw control does nothing.
        self.withdraw(withdraw_msg)
        self.assertIsNone(self.ledger.block_reason(IG_ID))

    def test_text_change(self):
        self.approve()
        self.write_ig(self.due, text=b"Text nou #focalabs\n")
        self.repo.commit_and_push("agent: edit text")
        self.poster.poll_git()
        self.assert_cancelled_and_one_new_card()
        self.assertIn("text", self.ledger.attempts()[0].error)

    def test_media_change(self):
        self.approve()
        self.write_ig(self.due, media=make_jpeg(1080, 1350, b"other"))
        self.repo.commit_and_push("agent: edit media")
        self.poster.poll_git()
        self.assert_cancelled_and_one_new_card()
        self.assertIn("media", self.ledger.attempts()[0].error)

    def test_schedule_change_even_if_equivalent(self):
        self.approve()
        self.write_ig(raw_schedule=bucharest_iso(self.due, seconds=False))  # same instant, other spelling
        self.repo.commit_and_push("agent: rewrite time")
        self.poster.poll_git()
        self.assert_cancelled_and_one_new_card()
        self.assertIn("scheduled_at", self.ledger.attempts()[0].error)

    def test_schedule_moved_shows_new_time_on_new_card(self):
        self.approve()
        self.write_ig(self.due + 24 * HOUR)
        self.repo.commit_and_push("agent: move a day")
        self.poster.poll_git()
        self.assert_cancelled_and_one_new_card()
        self.assertIn("sâmbătă 16 ian 2027, 12:00", self.tg.latest_card(IG_ID)["text"])

    def test_status_change_cancels_without_card(self):
        self.approve()
        self.write_ig(self.due, status="draft")
        self.repo.commit_and_push("agent: back to draft")
        self.poster.poll_git()
        self.assert_cancelled_and_one_new_card(expect_card=False)

    def test_invalid_new_version_cancels_without_card(self):
        self.approve()
        self.write_ig(raw_schedule="2027-01-15T12:00:00Z")
        self.repo.commit_and_push("agent: bad time")
        self.poster.poll_git()
        self.assert_cancelled_and_one_new_card(expect_card=False)

    def test_change_between_last_poll_and_due_is_caught_at_due(self):
        self.approve()
        self.write_ig(self.due, text=b"Schimbat chiar inainte #focalabs\n")
        self.repo.commit_and_push("agent: last-minute edit")  # no poll
        self.at(self.due)
        self.poster.run_due()
        self.assert_cancelled_and_one_new_card()
        # The new version's own slot already passed: only the explicit past form.
        card = self.tg.latest_card(IG_ID)
        self.assertIsNotNone(self.tg.button(card, "n"))

    def test_change_racing_the_due_recheck(self):
        self.approve()
        self.at(self.due)
        start = self.git.fetches

        def race(n):
            if n == start + 2:  # after the due poll, before the version recheck
                self.write_ig(self.due, text=b"Race #focalabs\n")
                self.repo.commit_and_push("agent: race")
        self.git.before_fetch = race
        self.poster.run_due()
        self.git.before_fetch = None
        a = self.ledger.attempts()[0]
        self.assertEqual(a.state, "cancelled")
        self.assertTrue(a.error.startswith("recheck:"))
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.no_external_effects()


class WithdrawTest(ScheduledCase):
    def test_withdraw_is_terminal_even_after_new_commit(self):
        self.approve()
        self.withdraw()
        a = self.ledger.attempts()[0]
        self.assertEqual(a.state, "withdrawn")
        self.assertEqual(self.ledger.block_reason(IG_ID), "withdrawn_by_owner")
        self.assertIn(self.confirmation()["message_id"], self.tg.edits)
        self.write_ig(self.due + HOUR, text=b"Versiune noua #focalabs\n")
        self.repo.commit_and_push("agent: new version after withdraw")
        self.poster.poll_git()
        self.assertEqual(len(self.ig_cards()), 1)  # no replacement card
        self.at(self.due)
        self.assertEqual(self.poster.run_due(), 0)
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.no_external_effects()

    def test_rearm_is_a_separate_explicit_action(self):
        self.approve()
        self.withdraw()
        self.assertTrue(self.ledger.rearm_withdrawn(IG_ID))
        self.poster.poll_git()
        self.assertEqual(len(self.ig_cards()), 2)

    def test_forged_and_repeated_withdraw(self):
        self.approve()
        msg = self.confirmation()
        data = self.tg.button(msg, "w")
        self.tg.press(msg, data, user_id=INTRUDER)
        self.tg.press(msg, data, user_id=OWNER, message_id=msg["message_id"] + 1)
        self.tg.press(msg, data, user_id=OWNER, chat_id=-100)
        self.poster.process_updates()
        self.assertEqual(self.ledger.attempts()[0].state, "scheduled")
        self.withdraw(msg)
        self.withdraw(msg)
        codes = [e["code"] for e in self.events("callback_denied")]
        self.assertEqual(codes, ["unauthorized_sender", "message_mismatch", "unauthorized_sender", "card_used"])

    def test_withdraw_queued_before_due_wins(self):
        self.approve()
        msg = self.confirmation()
        self.tg.press(msg, self.tg.button(msg, "w"), user_id=OWNER)
        self.poster.process_updates()
        self.at(self.due)
        self.poster.run_due()
        self.assertEqual(self.ledger.attempts()[0].state, "withdrawn")
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])

    def test_withdraw_after_due_claim_is_refused_and_does_not_block(self):
        self.approve()
        msg = self.confirmation()
        self.at(self.due)
        self.poster.run_due()
        self.withdraw(msg)
        self.assertEqual(self.ledger.attempts()[0].state, "dry_run")
        self.assertIsNone(self.ledger.block_reason(IG_ID))

    def test_withdraw_allowed_during_fail_closed(self):
        self.approve()
        self.poster._fail_closed("test")
        self.withdraw()
        self.assertEqual(self.ledger.attempts()[0].state, "withdrawn")


class PastSlotTest(ScheduledCase):
    def test_past_at_issue_offers_only_explicit_actions(self):
        self.write_ig(self.clock_value - HOUR)
        self.repo.commit_and_push("agent: time already passed")
        self.poster.poll_git()
        card = self.tg.latest_card(IG_ID)
        self.assertIn("ORA A TRECUT", card["text"])
        self.assertIsNone(self.tg.button(card, "p"))
        self.assertIsNotNone(self.tg.button(card, "n"))
        self.assertIsNotNone(self.tg.button(card, "w"))
        self.no_external_effects()
        self.press(IG_ID, "n")
        a = [x for x in self.ledger.attempts() if x.draft_id == IG_ID][-1]
        self.assertEqual((a.kind, a.state), ("publish_now", "dry_run"))
        self.assertEqual(a.scheduled_at, bucharest_iso(self.clock_value - HOUR))

    def test_past_card_withdraw_is_terminal(self):
        self.write_ig(self.clock_value - HOUR)
        self.repo.commit_and_push("agent: past")
        self.poster.poll_git()
        self.press(IG_ID, "w")
        self.assertEqual(self.ledger.block_reason(IG_ID), "withdrawn_by_owner")
        self.assertEqual([a for a in self.ledger.attempts() if a.draft_id == IG_ID], [])
        self.repo.commit_and_push("agent: later")
        self.poster.poll_git()
        self.assertEqual(len(self.ig_cards()), 2)  # first future card + past card, nothing after

    def test_stale_future_publish_after_crossing_is_reissued_in_past_form(self):
        card = self.tg.latest_card(IG_ID)
        data = self.tg.button(card, "p")
        self.at(self.due)
        self.tg.press(card, data, user_id=OWNER)
        self.poster.process_updates()
        self.assertEqual(self.ledger.attempts(), [])
        self.assertIn("slot_time_passed", [e["code"] for e in self.events("callback_denied")])
        new = self.tg.latest_card(IG_ID)
        self.assertNotEqual(new["message_id"], card["message_id"])
        self.assertIsNotNone(self.tg.button(new, "n"))
        self.tg.press(card, data, user_id=OWNER)  # the old callback again
        self.poster.process_updates()
        self.assertEqual(self.ledger.attempts(), [])
        self.assertEqual(len(self.ig_cards()), 2)
        self.no_external_effects()

    def test_open_future_card_crossing_time_is_reissued_by_poll(self):
        self.at(self.due + 1)
        self.poster.poll_git()
        cards = self.ig_cards()
        self.assertEqual(len(cards), 2)
        self.assertIn(cards[0]["message_id"], self.tg.edits)
        self.assertIsNotNone(self.tg.button(cards[1], "n"))


class DowntimeRecoveryTest(ScheduledCase):
    def restart(self, mode=None):
        self.ledger.close()
        self.start(mode or self.mode)

    def test_missed_while_down_is_never_caught_up(self):
        self.approve()
        self.at(self.due + 60)
        self.restart()
        self.assertEqual(self.ledger.attempts()[0].state, "missed")
        self.assertTrue(any("ratat" in t for t in self.tg.texts()))
        self.poster.poll_git()
        self.poster.run_due()
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        card = self.tg.latest_card(IG_ID)
        self.assertIsNotNone(self.tg.button(card, "n"))
        self.assertIsNotNone(self.tg.button(card, "w"))
        self.no_external_effects()

    def test_restart_before_due_keeps_and_revalidates(self):
        self.approve()
        self.at(self.due - 60)
        self.restart()
        self.assertEqual(self.ledger.attempts()[0].state, "scheduled")
        self.at(self.due)
        self.poster.run_due()  # reconciles first (fresh process) and then publishes once
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 1)

    def test_git_unavailable_at_due_marks_missed(self):
        self.approve()
        self.at(self.due)

        def down(n):
            raise GitError("network unreachable")
        self.git.before_fetch = down
        self.poster.run_due()
        self.assertEqual(self.ledger.attempts()[0].state, "missed")
        self.assertIn("git_unavailable", self.ledger.attempts()[0].error)
        self.git.before_fetch = None
        self.at(self.due + 120)
        self.poster.poll_git()
        self.poster.run_due()
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.assertIsNotNone(self.tg.button(self.tg.latest_card(IG_ID), "n"))

    def test_unreconciled_restart_at_due_is_missed(self):
        self.approve()
        self.at(self.due - 10)
        self.restart()

        def down(n):
            raise GitError("down")
        self.git.before_fetch = down
        self.at(self.due)
        self.poster.run_due()
        self.assertEqual(self.ledger.attempts()[0].state, "missed")
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])

    def test_interrupted_after_claim_is_not_retried(self):
        self.approve()
        aid = self.ledger.attempts()[0].attempt_id
        self.ledger.claim_scheduled(aid)  # crash right after the slot was claimed, before any Meta call
        self.restart()
        a = self.ledger.attempt(aid)
        self.assertEqual((a.state, a.error), ("missed", "interrupted_before_meta"))
        self.poster.run_due()
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])

    def test_interrupted_while_publishing_is_outcome_unknown(self):
        self.approve()
        aid = self.ledger.attempts()[0].attempt_id
        self.ledger.claim_scheduled(aid)
        self.ledger.mark_publishing(aid)
        self.restart()
        self.assertEqual(self.ledger.attempt(aid).state, "outcome_unknown")
        self.assertTrue(self.ledger.block_reason(IG_ID))

    def test_mode_change_cancels_schedule_from_other_mode(self):
        self.approve()
        self.ledger.close()
        self.start(LIVE)
        a = self.ledger.attempts()[0]
        self.assertEqual(a.state, "cancelled")
        self.assertIn("mode_changed", a.error)
        self.at(self.due)
        self.poster.run_due()
        self.assertEqual(self.cloud.mutating_meta_calls(), [])


class LiveScheduledTest(ScheduledCase):
    mode = LIVE

    def result(self, draft_id):
        raw = self.repo.remote_file("poster-results", f"published/{draft_id}.json")
        return json.loads(raw) if raw else None

    def test_no_meta_or_r2_until_due_then_exactly_one_publish(self):
        calls_before = len(self.cloud.calls)
        results_before = self.repo.remote_head("poster-results")
        self.approve()
        self.poster.poll_git()
        self.at(self.due - 1)
        self.poster.run_due()
        new_calls = self.cloud.calls[calls_before:]
        self.assertEqual([c for c in new_calls if c.host != "0" * 32 + ".r2.cloudflarestorage.com"
                          or c.method != "GET"], [])
        self.assertEqual(self.repo.remote_head("poster-results"), results_before)
        self.at(self.due)
        self.poster.run_due()
        publishes = [c for c in self.cloud.mutating_meta_calls() if c.path.endswith("media_publish")]
        self.assertEqual(len(publishes), 1)
        a = self.ledger.attempts()[0]
        self.assertEqual((a.state, a.kind), ("published", "scheduled"))
        rec = self.result(IG_ID)
        self.assertEqual((rec["state"], rec["attempt_id"], rec["content_sha256"]),
                         ("published", a.attempt_id, a.content_hash))
        self.poster.run_due()
        self.poster.poll_git()
        self.assertEqual(len([c for c in self.cloud.mutating_meta_calls() if c.path.endswith("media_publish")]), 1)

    def test_cancelled_withdrawn_and_missed_write_no_result(self):
        results_before = self.repo.remote_head("poster-results")
        self.approve()
        self.write_ig(self.due, text=b"edit #focalabs\n")
        self.repo.commit_and_push("agent: edit")
        self.poster.poll_git()
        self.assertEqual(self.ledger.attempts()[0].state, "cancelled")
        self.press(IG_ID)
        self.withdraw()
        self.assertEqual([a.state for a in self.ledger.attempts()], ["cancelled", "withdrawn"])
        self.assertEqual(self.cloud.mutating_meta_calls(), [])
        self.assertEqual(self.repo.remote_head("poster-results"), results_before)
        self.assertIsNone(self.result(IG_ID))

    def test_meta_unavailable_at_due_cancels_without_mutation(self):
        self.approve()
        self.cloud.identity_unavailable = True
        self.at(self.due)
        self.poster.run_due()
        a = self.ledger.attempts()[0]
        self.assertEqual((a.state, a.error), ("cancelled", "recheck:meta_unavailable"))
        self.assertEqual(self.cloud.mutating_meta_calls(), [])
        self.assertIsNone(self.result(IG_ID))


class TimerThreadTest(ScheduledCase):
    moving_from = None

    def clock(self):
        if self.moving_from is None:
            return self.clock_value
        return self.moving_from + (time.monotonic() - self.t0)

    def test_due_fires_while_telegram_long_poll_blocks(self):
        self.approve()
        release = threading.Event()
        polls = []

        def blocking_get_updates(offset, timeout):
            polls.append(offset)
            release.wait(5)
            return []
        self.tg.get_updates = blocking_get_updates
        self.t0 = time.monotonic()
        self.moving_from = self.due - 0.5
        stop = threading.Event()
        runner = threading.Thread(target=self.poster.run_forever, args=(3600, stop),
                                  kwargs={"sleep": lambda s: stop.wait(s)})
        runner.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not self.events("dry_run_publish_suppressed"):
            time.sleep(0.05)
        fired_during_long_poll = bool(polls) and not release.is_set()
        stop.set()
        release.set()
        runner.join(10)
        self.assertFalse(runner.is_alive())
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 1)
        self.assertTrue(fired_during_long_poll)
        self.assertEqual(self.ledger.attempts()[0].state, "dry_run")


class ReviewFindingsTest(ScheduledCase):
    """Regression tests for the independent review findings."""

    def restart(self):
        self.ledger.close()
        self.start(self.mode)

    def test_crash_before_confirmation_cancels_on_restart(self):
        card = self.tg.latest_card(IG_ID)
        # Simulate: schedule transaction committed, process died before the confirmation was sent.
        db_card = [c for c in self.ledger.open_cards() if c.draft_id == IG_ID][0]
        self.assertTrue(self.ledger.consume_card(db_card.nonce_sha256, OWNER, card["message_id"]))
        aid = self.ledger.schedule_attempt(self.ledger.get_card(db_card.nonce_sha256), self.mode, "w" * 64, OWNER)
        self.restart()
        a = self.ledger.attempt(aid)
        self.assertEqual((a.state, a.error), ("cancelled", "confirmation_unconfirmed"))
        self.poster.poll_git()
        self.assertEqual(len(self.ig_cards()), 1)  # fresh card on the new Telegram fake
        self.at(self.due)
        self.poster.run_due()
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])

    def test_unconfirmed_slot_is_not_executed_at_due(self):
        card = self.tg.latest_card(IG_ID)
        db_card = [c for c in self.ledger.open_cards() if c.draft_id == IG_ID][0]
        self.ledger.consume_card(db_card.nonce_sha256, OWNER, card["message_id"])
        aid = self.ledger.schedule_attempt(self.ledger.get_card(db_card.nonce_sha256), self.mode, "w" * 64, OWNER)
        self.at(self.due)
        self.poster.run_due()
        self.assertEqual(self.ledger.attempt(aid).state, "cancelled")
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])

    def test_interrupted_scheduled_claim_becomes_missed_with_alert_and_new_card(self):
        self.approve()
        aid = self.ledger.attempts()[0].attempt_id
        self.at(self.due)
        self.ledger.claim_scheduled(aid)  # claimed at the slot, then the process died
        self.restart()
        a = self.ledger.attempt(aid)
        self.assertEqual((a.state, a.error), ("missed", "interrupted_before_meta"))
        self.assertTrue(any("ratat" in t or "întrerupt" in t for t in self.tg.texts()))
        self.poster.poll_git()
        card = self.tg.latest_card(IG_ID)
        self.assertIsNotNone(self.tg.button(card, "n"))  # explicit choice, never an automatic retry
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])

    def test_withdraw_after_claim_reports_refusal(self):
        self.approve()
        msg = self.confirmation()
        self.at(self.due)
        self.poster.run_due()
        self.withdraw(msg)
        self.assertIn("withdraw_refused_dry_run", [e["code"] for e in self.events("callback_denied")])
        self.assertTrue(any("„Retrage” refuzat" in t for t in self.tg.texts()))
        self.assertIsNone(self.ledger.block_reason(IG_ID))

    def test_withdraw_processed_while_unreconciled_after_fail_closed_restart(self):
        self.approve()
        msg = self.confirmation()
        self.poster._fail_closed("operator_investigating")
        self.ledger.close()
        old_tg = self.tg
        self.start(self.mode)
        self.poster.telegram = old_tg
        self.tg = old_tg
        self.poster.poll_git()  # fail-closed: never reconciled
        self.assertFalse(self.poster._reconciled)
        self.tg.updates.clear()
        self.tg.press(msg, self.tg.button(msg, "w"), user_id=OWNER)
        offset_before = self.ledger.telegram_offset()
        self.poster.process_withdrawals_while_unreconciled()
        self.assertEqual(self.ledger.attempts()[0].state, "withdrawn")
        self.assertEqual(self.ledger.telegram_offset(), offset_before)  # other updates stay queued
        self.poster.process_withdrawals_while_unreconciled()  # not handled twice
        self.assertEqual(len(self.events("schedule_withdrawn")), 1)

    def test_publish_press_still_queued_while_unreconciled(self):
        self.approve()
        self.poster._reconciled = False
        card = self.tg.latest_card(FB_ID)
        self.tg.press(card, self.tg.button(card, "p"), user_id=OWNER)
        self.poster.process_withdrawals_while_unreconciled()
        self.assertEqual([a.draft_id for a in self.ledger.attempts()], [IG_ID])
        self.assertEqual(self.events("callback_denied"), [])

    def test_due_slot_runs_before_new_cards_are_uploaded(self):
        self.approve()
        self.repo.write_draft("2027-01-15-nou", "facebook", "feed_post", FB_TEXT, "media.png", FB_PNG)
        self.repo.commit_and_push("agent: another draft right at the slot")
        self.at(self.due)
        self.poster.run_due()
        kinds = [e["event"] for e in self.audit.events]
        published = kinds.index("dry_run_publish_suppressed")
        new_card = [i for i, e in enumerate(self.audit.events)
                    if e["event"] == "card_issued" and e["draft_id"] == "2027-01-15-nou"]
        self.assertEqual(len(new_card), 1)
        self.assertLess(published, new_card[0])

    def test_timer_loop_survives_errors(self):
        calls = []

        def tick():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("ledger busy")
            stop.set()
            return 0.0
        import threading as _t
        stop = _t.Event()
        self.poster.timer_tick = tick
        self.poster._timer_loop(stop, error_wait=0.0)
        self.assertEqual(len(calls), 2)
        self.assertTrue(self.events("timer_error"))


class ReviewRound2Test(ScheduledCase):
    def test_retrage_after_claim_then_cancel_still_withdraws_draft(self):
        self.approve()
        msg = self.confirmation()
        self.at(self.due)
        start = self.git.fetches

        def race(n):
            if n == start + 2:
                self.write_ig(self.due, text=b"Race #focalabs\n")
                self.repo.commit_and_push("agent: race")
        self.git.before_fetch = race
        self.poster.run_due()
        self.git.before_fetch = None
        self.assertEqual(self.ledger.attempts()[0].state, "cancelled")
        self.withdraw(msg)
        self.assertEqual(self.ledger.block_reason(IG_ID), "withdrawn_by_owner")
        self.assertFalse(any("apel Meta deja pornit" in t for t in self.tg.texts()))
        cards = len(self.ig_cards())
        self.poster.poll_git()
        self.assertEqual(len(self.ig_cards()), cards)

    def test_early_withdraw_that_raises_is_retried(self):
        self.approve()
        msg = self.confirmation()
        self.poster._reconciled = False
        self.tg.press(msg, self.tg.button(msg, "w"), user_id=OWNER)
        original = self.poster.handle_update
        calls = []

        def flaky(update):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("transient")
            return original(update)
        self.poster.handle_update = flaky
        self.poster.process_withdrawals_while_unreconciled()
        self.poster.process_withdrawals_while_unreconciled()
        self.assertEqual(self.ledger.attempts()[0].state, "withdrawn")


class NullScheduleTest(PosterTestCase):
    """JSON null scheduled_at means immediate, exactly like an absent key."""

    def write_ig(self, text=IG_TEXT, **meta):
        self.repo.write_draft(IG_ID, "instagram", "feed_post", text, "media.jpg", IG_JPEG, meta=meta)

    def rejections(self):
        return self.ledger._conn.execute("SELECT draft_id, content_hash FROM rejections").fetchall()

    def test_validation_rejection_is_not_terminal_and_corrected_commit_gets_card(self):
        self.write_ig(scheduled_at="2027-01-15T12:00:00Z")
        self.repo.commit_and_push("agent: bad time")
        self.start(DRY_RUN)
        self.poster.poll_git()
        self.assertEqual(self.tg.decision_cards(IG_ID), [])
        self.assertEqual([e["code"] for e in self.events("draft_rejected")], ["scheduled_at_utc_designator"])
        self.assertEqual(self.rejections(), [])
        self.write_ig(text=b"Automatizare revizuita #focalabs\n", scheduled_at=None)
        self.repo.commit_and_push("agent: immediate, revised caption")
        self.poster.poll_git()
        self.assertEqual([e["code"] for e in self.events("draft_rejected")], ["scheduled_at_utc_designator"])
        card = self.tg.latest_card(IG_ID)
        self.assertIsNotNone(self.tg.button(card, "p"))
        issued = self.events("card_issued")
        self.assertEqual([(e["draft_id"], e["card_kind"], e["scheduled_at"]) for e in issued],
                         [(IG_ID, "publish", None)])
        self.assertEqual(self.cloud.calls, [])

    def test_human_reject_stays_terminal_when_absent_schedule_is_rewritten_as_null(self):
        self.write_ig()
        self.repo.commit_and_push("agent: immediate")
        self.start(DRY_RUN)
        self.poster.poll_git()
        self.press(IG_ID, "r")
        self.assertEqual(len(self.rejections()), 1)
        self.write_ig(scheduled_at=None)
        self.repo.commit_and_push("agent: explicit null")
        self.poster.poll_git()
        self.assertEqual(self.events("draft_rejected"), [])
        self.assertEqual(len(self.tg.decision_cards(IG_ID)), 1)
        self.assertEqual([e["reason"] for e in self.events("card_not_issued")], ["version_rejected"])
        self.assertEqual(self.cloud.calls, [])
