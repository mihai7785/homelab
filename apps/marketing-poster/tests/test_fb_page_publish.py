"""Facebook Page-token routing and sanitized Meta error diagnostics (offline fakes only).

Every token, PII value and URL below is synthetic and assembled at runtime from
short literals; nothing credential-shaped is committed.
"""
import json
import sqlite3
import unicodedata
import unittest
from unittest import mock

from marketing_poster import meta
from marketing_poster.config import LIVE
from marketing_poster.fakes import PAGE_TASKS
from marketing_poster.meta import MAX_GRAPH_MESSAGE, MetaCallError, sanitize_graph_message

from tests.helpers import FB_ID, IG_ID, PAGE, REEL_ID, PosterTestCase

PERMISSION_MSG = ("(#200) If posting to a page, requires both pages_read_engagement and "
                  "pages_manage_posts permission with page token")


# Header/scheme labels are assembled at runtime so no source line reads like a
# credential header (and no diff viewer masks the real test input).
AUTH_HEADER = "Author" + "ization"
BEARER = "Bear" + "er"
OAUTH = "OA" + "uth"
API_KEY_HEADER = "x-api" + "-key"
NAME_MSG = "(#200) Missing permission for " + "Jane" + " Doe at " + "Corvinia" + " Trading"
NAME_PARTS = ("Jane", "Doe", "Corvinia", "Trading")


def _windows(value, size=10):
    return {value[i:i + size] for i in range(max(1, len(value) - size + 1))}


def _fake_meta_token():
    return "EA" + "AG" + "x9Q" * 12


def _fake_email():
    return "ana.pop" + "@" + "exemplu" + ".ro"


def _fake_phone():
    return "+40 7" + "21 234 " + "567"


class PageTokenBase(PosterTestCase):
    def setUp(self):
        super().setUp()
        self.add_standard_drafts()
        self.start(LIVE)
        self.poster.poll_git()

    def graph(self):
        return [c for c in self.cloud.meta_calls()]

    def mutations(self, suffix=""):
        return [c for c in self.cloud.mutating_meta_calls() if c.path.endswith(suffix)]

    def attempt(self):
        attempts = self.ledger.attempts()
        self.assertEqual(len(attempts), 1)
        return attempts[0]

    def result(self, draft_id):
        raw = self.repo.remote_file("poster-results", f"published/{draft_id}.json")
        return json.loads(raw) if raw else None

    def persisted_text(self):
        """Everything the poster wrote or said: audit file, ledger rows, results, Telegram."""
        audit = (self.tmp / "data" / "audit.jsonl").read_text(encoding="utf-8")
        conn = sqlite3.connect(str(self.tmp / "data" / "ledger.sqlite3"))
        try:
            ledger = "\n".join(conn.iterdump())
        finally:
            conn.close()
        results = "\n".join(self.repo.remote_file("poster-results", f"published/{d}.json").decode()
                            for d in (FB_ID, IG_ID, REEL_ID)
                            if self.repo.remote_file("poster-results", f"published/{d}.json"))
        return "\n".join([audit, ledger, results, "\n".join(self.tg.texts())])

    def assert_no_tokens_anywhere(self):
        blob = self.persisted_text()
        for token in (self.cloud.page_token, self.cloud.system_token):
            self.assertNotIn(token, blob)
            for call in self.cloud.calls:
                self.assertNotIn(token, call.query)
                self.assertNotIn(token, call.path)


class PageTokenRoutingTest(PageTokenBase):
    def test_facebook_photo_posts_with_verified_page_token(self):
        self.press(FB_ID)
        a = self.attempt()
        self.assertEqual(a.state, "published", a.error)
        calls = [(c.method, c.path.split("/", 2)[-1], c.auth) for c in self.graph()]
        accounts = calls.index(("GET", "me/accounts", "system"))
        me = calls.index(("GET", "me", "page"))
        post = calls.index(("POST", f"{PAGE}/photos", "page"))
        self.assertLess(accounts, me)
        self.assertLess(me, post)
        self.assertEqual([c.auth for c in self.mutations()], ["page"])
        self.assertTrue(all("access_token=" not in c.query for c in self.cloud.calls))
        self.assert_no_tokens_anywhere()

    def test_page_token_derived_before_the_final_recheck(self):
        # The guard (fresh recheck + mark_publishing) stays immediately before the POST.
        self.press(FB_ID)
        stages = [e["stage"] for e in self.events("recheck_ok")]
        self.assertEqual(stages[-1], "meta_first_mutation")
        calls = self.graph()
        idx = [i for i, c in enumerate(calls) if c.path.endswith("/me") and c.auth == "page"]
        post = [i for i, c in enumerate(calls) if c.method == "POST"][0]
        # The last system-token identity read (the guard's) sits between the Page check and the POST.
        guard_read = [i for i, c in enumerate(calls) if c.path.endswith(f"/{PAGE}") and c.method == "GET"][-1]
        self.assertLess(idx[0], guard_read)
        self.assertLess(guard_read, post)

    def test_instagram_image_and_reel_keep_the_system_token(self):
        self.press(IG_ID)
        self.press(REEL_ID)
        self.assertEqual([a.state for a in self.ledger.attempts()], ["published", "published"])
        meta = self.graph()
        self.assertTrue(meta)
        self.assertEqual({c.auth for c in meta}, {"system"})
        self.assertFalse(any(c.path.endswith("/me/accounts") or c.path.endswith("/me") for c in meta))
        self.assert_no_tokens_anywhere()


class PageTokenFailClosedTest(PageTokenBase):
    def other_page(self, **kw):
        return dict({"id": "100000000000002", "access_token": "pg-other", "tasks": list(PAGE_TASKS)}, **kw)

    def ours(self, **kw):
        return dict({"id": PAGE, "access_token": self.cloud.page_token, "tasks": list(PAGE_TASKS)}, **kw)

    def assert_failed_without_post(self, code_prefix):
        a = self.attempt()
        self.assertEqual(a.state, "failed")
        self.assertTrue(a.error.startswith("fb_page_token:" + code_prefix), a.error)
        self.assertEqual(self.mutations(), [])
        self.assertNotIn("meta_first_mutation", [e["stage"] for e in self.events("recheck_ok")])
        self.assertIsNone(self.ledger.slot_owner(FB_ID))
        self.assertEqual(self.result(FB_ID)["state"], "failed")
        self.assertTrue(any("eșuată" in t and "fb_page_token" in t for t in self.tg.texts()))
        self.assertFalse(any(c.auth == "page" and c.method != "GET" for c in self.cloud.calls))
        self.assert_no_tokens_anywhere()

    def test_accounts_response_shapes_fail_closed(self):
        cases = {
            "not_found": {"data": [self.other_page()]},
            "empty": {"data": []},
            "near_miss_id": {"data": [self.ours(id=PAGE + "0"), self.ours(id=PAGE[:-1])]},
            "numeric_id": {"data": [self.ours(id=int(PAGE))]},
            "duplicate": {"data": [self.ours(), self.ours()]},
            "empty_token": {"data": [self.ours(access_token="")]},
            "missing_token": {"data": [{"id": PAGE, "tasks": list(PAGE_TASKS)}]},
            "non_string_token": {"data": [self.ours(access_token=12345)]},
            "spaced_token": {"data": [self.ours(access_token="pg x")]},
            "no_create_content": {"data": [self.ours(tasks=["ANALYZE", "MODERATE"])]},
            "tasks_missing": {"data": [{"id": PAGE, "access_token": self.cloud.page_token}]},
            "paginated_with_target": {"data": [self.ours()], "paging": {"next": "https://graph.facebook.com/x"}},
            "paginated_without_target": {"data": [self.other_page()], "paging": {"next": "https://g/x"}},
            "data_not_list": {"data": {"id": PAGE}},
            "no_data": {"id": PAGE},
        }
        expected = {"not_found": "page_not_found", "empty": "page_not_found", "near_miss_id": "page_not_found",
                    "numeric_id": "page_not_found", "duplicate": "page_duplicate", "empty_token": "page_token_invalid",
                    "missing_token": "page_token_invalid", "non_string_token": "page_token_invalid",
                    "spaced_token": "page_token_invalid", "no_create_content": "page_task_missing",
                    "tasks_missing": "page_task_missing", "paginated_with_target": "accounts_paginated",
                    "paginated_without_target": "accounts_paginated", "data_not_list": "accounts_malformed",
                    "no_data": "accounts_malformed"}
        for name, body in cases.items():
            with self.subTest(case=name):
                self.setUp()
                self.cloud.accounts_override = body
                self.press(FB_ID)
                self.assert_failed_without_post(expected[name])
                # The Page token never reaches /me when the account entry was rejected.
                self.assertFalse(any(c.auth == "page" for c in self.cloud.calls))

    def test_transient_or_error_accounts_read_fails_closed(self):
        for name, mode in (("http500", "http500"), ("timeout", "timeout_before_effect"),
                           ("http400", "http400")):
            with self.subTest(case=name):
                self.setUp()
                self.cloud.fail["fb_page_accounts"] = mode
                self.press(FB_ID)
                self.assert_failed_without_post("accounts_unavailable")

    def test_page_token_identity_mismatch_fails_closed(self):
        self.cloud.page_me_id = "100000000000002"
        self.press(FB_ID)
        self.assert_failed_without_post("page_identity_mismatch")

    def test_page_token_identity_unreadable_fails_closed(self):
        for name, mode in (("http500", "http500"), ("timeout", "timeout_before_effect")):
            with self.subTest(case=name):
                self.setUp()
                self.cloud.fail["fb_page_identity"] = mode
                self.press(FB_ID)
                self.assert_failed_without_post("page_identity_unavailable")

    def test_failed_page_token_does_not_touch_instagram(self):
        self.cloud.accounts_override = {"data": []}
        self.press(FB_ID)
        self.press(IG_ID)
        ig = [a for a in self.ledger.attempts() if a.draft_id == IG_ID][0]
        self.assertEqual(ig.state, "published")
        self.assertEqual({c.auth for c in self.mutations()}, {"system"})


class ScheduledPageTokenTest(PosterTestCase):
    def test_scheduled_facebook_page_token_failure_is_cancelled_without_mutation(self):
        from marketing_poster.fixtures import make_png
        from tests.test_scheduled_service import bucharest_iso
        draft = "2027-01-15-fb-programat"
        self.repo.write_draft(draft, "facebook", "feed_post", b"Programat\n", "media.png", make_png(12, 10),
                              meta={"scheduled_at": bucharest_iso(self.clock_value + 7200)})
        self.repo.commit_and_push("agent: scheduled fb")
        self.start(LIVE)
        self.poster.poll_git()
        self.press(draft)  # schedule
        self.cloud.accounts_override = {"data": []}
        attempt = self.ledger.attempts()[0]
        self.assertEqual(attempt.state, "scheduled")
        self.clock_value = attempt.scheduled_utc + 1
        self.poster.timer_tick()
        a = self.ledger.attempt(attempt.attempt_id)
        self.assertEqual((a.state, a.error), ("cancelled", "fb_page_token:page_not_found"))
        self.assertEqual(self.cloud.mutating_meta_calls(), [])
        self.assertIsNone(self.ledger.slot_owner(draft))
        self.assertIsNone(self.repo.remote_file("poster-results", f"published/{draft}.json"))


class GraphErrorMessageTest(PageTokenBase):
    def test_genuine_permission_message_kept_with_code_and_subcode(self):
        self.cloud.fail["fb_photo"] = (403, {"code": 200, "error_subcode": 1404078, "type": "OAuthException",
                                              "message": PERMISSION_MSG, "fbtrace_id": "AbCdEf"})
        self.press(FB_ID)
        a = self.attempt()
        self.assertEqual(a.state, "failed")  # definitive classification preserved
        self.assertEqual(a.error, f"fb_photo:http403/graph200/1404078 msg={PERMISSION_MSG}")
        self.assertEqual(len(self.mutations("/photos")), 1)  # no automatic retry
        self.assertEqual(self.result(FB_ID)["error"], a.error)
        self.assertIn(a.error, self.events("publish_failed")[0]["error"])
        self.assertTrue(any(PERMISSION_MSG in t and "Fără retry" in t for t in self.tg.texts()))
        self.assertNotIn("fbtrace", self.persisted_text())

    def test_message_without_subcode(self):
        self.cloud.fail["fb_photo"] = (403, {"code": 200, "message": "(#200) Requires pages_manage_posts permission"})
        self.press(FB_ID)
        self.assertEqual(self.attempt().error,
                         "fb_photo:http403/graph200/None msg=(#200) Requires pages_manage_posts permission")

    def adversarial(self):
        return {
            "meta": _fake_meta_token(),
            "page": self.cloud.page_token,
            "system": self.cloud.system_token,
            "bearer": "z" + "Q7" * 10,
            "oauth": "k" + "M4" * 10,
            "query": "qv" + "8" * 6 + "w" * 6,
            "form": "fv" + "5" * 6 + "y" * 6,
            "secret": "sv" + "3" * 6 + "u" * 6,
            "email": _fake_email(),
            "phone": _fake_phone(),
            "url": "https://ex" + "ample.test/p?" + "x=" + "1" * 4,
        }

    def adversarial_messages(self, v):
        """Two shapes: one with '&' residue (whole-message fallback) and one that
        goes through the per-pattern and word-policy path."""
        return {
            "with_form_residue":
                f"(#100) Invalid parameter token {v['meta']} echoed {v['page']} and {v['system']}; "
                f"{AUTH_HEADER}: {BEARER} {v['bearer']} {OAUTH} {v['oauth']} "
                f"see https://graph.facebook.com/v24.0/me?fields=id&access_token={v['query']} "
                f"body access_token={v['form']}&client_secret={v['secret']} contact {v['email']} "
                f"or {v['phone']} at {v['url']}",
            "word_policy_path":
                f"(#100) Invalid parameter token {v['meta']} {AUTH_HEADER}: {BEARER} {v['bearer']} "
                f"{OAUTH} {v['oauth']} see https://graph.facebook.com/v24.0/me?fields=id&access_token={v['query']} "
                f"{v['page']} {v['system']} client_secret: {v['secret']} contact {v['email']} or {v['phone']} "
                f"at {v['url']} for Jane Doe at Corvinia Trading",
        }

    def segments(self, v):
        out = {name: _windows(v[name]) for name in ("meta", "page", "system", "bearer", "oauth", "query",
                                                     "form", "secret")}
        out.update(email={v["email"], "ana.pop", "exemplu"}, phone={v["phone"], "721 234", "234 567", "+40 7"},
                   url={v["url"], "example.test", "x=1111"}, names=set(NAME_PARTS))
        return out

    def assert_nothing_sensitive(self, v, text):
        for name, parts in self.segments(v).items():
            for part in parts:
                self.assertNotIn(part, text, name)
        self.assertNotIn("access_token=", text)
        self.assertNotIn(f"{BEARER} {v['bearer'][:4]}", text)
        self.assertNotIn(f"{AUTH_HEADER}: {BEARER}", text)

    def test_leak_check_detects_an_unsanitized_path(self):
        # Guard on the guard: with sanitization bypassed, the same assertions must fail.
        v = self.adversarial()
        with mock.patch.object(meta, "sanitize_graph_message", lambda m: m if isinstance(m, str) else None):
            self.cloud.fail["fb_photo"] = (400, {"code": 100,
                                                  "message": self.adversarial_messages(v)["word_policy_path"]})
            self.press(FB_ID)
        with self.assertRaises(AssertionError):
            self.assert_nothing_sensitive(v, self.persisted_text())

    def test_adversarial_definitive_message_is_redacted_everywhere(self):
        for shape in ("with_form_residue", "word_policy_path"):
            with self.subTest(shape=shape):
                self.setUp()
                v = self.adversarial()
                self.cloud.fail["fb_photo"] = (400, {"code": 100, "error_subcode": 33,
                                                      "message": self.adversarial_messages(v)[shape]})
                self.press(FB_ID)
                a = self.attempt()
                self.assertEqual(a.state, "failed")
                self.assertTrue(a.error.startswith("fb_photo:http400/graph100/33 msg="), a.error)
                self.assertLessEqual(len(a.error), 80 + MAX_GRAPH_MESSAGE)
                self.assertEqual(len(self.mutations("/photos")), 1)
                self.assertEqual(self.result(FB_ID)["error"], a.error)
                self.assertTrue(any(a.error in t for t in self.tg.texts()))
                self.assert_nothing_sensitive(v, self.persisted_text())
                self.assert_no_tokens_anywhere()
                if shape == "word_policy_path":
                    self.assertIn("msg=(#100) Invalid parameter token [REDACTED]", a.error)

    def test_adversarial_ambiguous_message_stays_outcome_unknown(self):
        for shape in ("with_form_residue", "word_policy_path"):
            with self.subTest(shape=shape):
                self.setUp()
                v = self.adversarial()
                self.cloud.fail["fb_photo"] = (500, {"code": 2, "is_transient": True,
                                                      "message": self.adversarial_messages(v)[shape]})
                self.press(FB_ID)
                a = self.attempt()
                self.assertEqual(a.state, "outcome_unknown")
                self.assertTrue(a.error.startswith("fb_photo:http500/graph2/None msg="), a.error)
                self.assertEqual(len(self.mutations("/photos")), 1)
                self.assertTrue(self.ledger.block_reason(FB_ID))
                self.assertTrue(any("AMBIGUU" in t for t in self.tg.texts()))
                self.assert_nothing_sensitive(v, self.persisted_text())

    def test_names_redacted_but_codes_kept(self):
        self.cloud.fail["fb_photo"] = (403, {"code": 200, "error_subcode": 77, "message": NAME_MSG})
        self.press(FB_ID)
        a = self.attempt()
        self.assertEqual(a.state, "failed")
        self.assertEqual(a.error, "fb_photo:http403/graph200/77 msg=(#200) Missing permission for [redacted] "
                                  "at [redacted]")
        blob = self.persisted_text()
        for part in NAME_PARTS:
            self.assertNotIn(part, blob)

    def test_unrecognized_message_fully_redacted_codes_kept(self):
        self.cloud.fail["fb_photo"] = (403, {"code": 200, "error_subcode": 78,
                                              "message": "Lipsește permisiunea pentru pagina " + "Corvinia"})
        self.press(FB_ID)
        self.assertEqual(self.attempt().error, "fb_photo:http403/graph200/78 msg=[redacted]")
        self.assertNotIn("Corvinia", self.persisted_text())
        self.assertNotIn("Lipsește", self.persisted_text())

    def test_instagram_error_message_redacted_and_not_retried(self):
        v = self.adversarial()
        self.cloud.fail["ig_container"] = (400, {"code": 9004, "error_subcode": 2207052,
                                                  "message": "Media download failed " + v["url"] + " " + v["email"]
                                                  + " for Jane Doe"})
        self.press(IG_ID)
        a = self.attempt()
        self.assertEqual(a.state, "failed")
        self.assertTrue(a.error.startswith("ig_container:http400/graph9004/2207052 msg=Media download failed"),
                        a.error)
        self.assertEqual(self.mutations("/media_publish"), [])
        self.assertEqual(len(self.mutations("/media")), 1)
        self.assert_nothing_sensitive(v, self.persisted_text())

    def test_page_token_lookup_error_message_sanitized(self):
        v = self.adversarial()
        self.cloud.fail["fb_page_accounts"] = (400, {"code": 190, "message": "Invalid token " + v["meta"]})
        self.press(FB_ID)
        a = self.attempt()
        self.assertTrue(a.error.startswith("fb_page_token:accounts_unavailable:http400/graph190/None msg="),
                        a.error)
        self.assertEqual(self.mutations(), [])
        self.assert_nothing_sensitive(v, self.persisted_text())

    def test_non_integer_code_and_subcode_are_not_echoed(self):
        self.cloud.fail["fb_photo"] = (400, {"code": "x" + _fake_email(), "error_subcode": {"a": 1},
                                              "message": "bad"})
        self.press(FB_ID)
        a = self.attempt()
        self.assertEqual(a.state, "outcome_unknown")  # a non-integer code is never treated as definitive
        self.assertEqual(a.error, "fb_photo:http400/graphNone/None msg=[redacted]")


class SanitizerUnitTest(unittest.TestCase):
    def test_genuine_messages_survive(self):
        for msg in (PERMISSION_MSG, "(#200) Requires pages_manage_posts permission",
                    "Invalid OAuth access token - Cannot parse access token",
                    "(#10) Application does not have permission for this action",
                    "Unsupported post request. Object with ID 'me' does not exist, cannot be loaded "
                    "due to missing permissions, or does not support this operation.",
                    "Error validating access token: Session has expired on Tuesday, 02-Dec-26 10:00:00 PST.",
                    "(#4) Application request limit reached",
                    "(#613) Calls to this api have exceeded the rate limit.",
                    "An unexpected error has occurred. Please retry your request later.",
                    "Media download has failed."):
            with self.subTest(msg=msg):
                self.assertEqual(sanitize_graph_message(msg), msg)

    def test_whitespace_and_controls_collapse(self):
        # Whitespace collapses; other control/format characters are dropped, not spaced.
        self.assertEqual(sanitize_graph_message("  missing\n\tper\x00mission  "), "missing permission")

    def test_absent_or_non_string(self):
        for value in (None, "", "   ", 5, ["x"], {"m": 1}):
            with self.subTest(value=value):
                self.assertIsNone(sanitize_graph_message(value))

    def test_redactions(self):
        tok = _fake_meta_token()
        cases = [
            ("token " + tok, tok),
            (f"{AUTH_HEADER}: {BEARER} " + "abc", "abc"),
            (f"{AUTH_HEADER.lower()}={BEARER} " + "q1" * 8, "q1q1"),
            (f"{BEARER} " + "short", "short"),
            (f"{OAUTH} " + "k" + "M4" * 10, "M4M4"),
            ("x access_token=" + "abc" + "def", "abcdef"),
            ('{"access_token": "' + "abc" + 'def"}', "abcdef"),
            ("client_secret=" + "s3" * 5, "s3s3"),
            ("appsecret_proof=" + "f0" * 8, "f0f0"),
            ("password: " + "hunter" + "22", "hunter22"),
            ("mail " + _fake_email(), _fake_email()),
            ("tel " + _fake_phone(), "234"),
            ("see https://ex" + "ample.test/a", "example"),
            ("see www." + "ex" + "ample.test", "example"),
            ("id " + "deadbeef" * 4, "deadbeef"),
            ("blob " + "Ab3" * 10, "Ab3Ab3"),
        ]
        for msg, secret in cases:
            with self.subTest(msg=msg):
                out = sanitize_graph_message(msg) or ""
                self.assertNotIn(secret, out)
                self.assertNotIn("access_token=", out)

    def test_review_bypass_forms_are_redacted(self):
        tok = _fake_meta_token()
        cases = [
            ("token: " + "abc" + "123secret", "123secret"),
            ("secret " + "abc123" + "def456", "def456"),
            ("key: " + "sk_" + "live_" + "ab1", "live_"),
            (f"{API_KEY_HEADER}: " + "q1w2" + "e3", "q1w2"),
            (f"{BEARER}:" + "abc" + "123", "abc123"),
            ("code " + "ABCD" + "EFGH1234", "EFGH1234"),
            ("blob " + "Qz" * 16, "QzQz"),
            ("split " + tok[:4] + "\u200b" + tok[4:16] + "\u200b" + tok[16:], tok[4:16]),
            ("wide " + "".join(chr(ord(c) + 0xFEE0) for c in tok), "x9Q"),
            ("host " + "10." + "1.2" + ".3", "1.2.3"),
            ("v6 " + "2001:" + "db8::1", "db8"),
            ("n " + "1234" + "567", "1234567"),
        ]
        for msg, secret in cases:
            with self.subTest(msg=msg):
                out = sanitize_graph_message(msg) or ""
                self.assertNotIn(secret, out)
                self.assertNotIn(secret, unicodedata.normalize("NFKC", out))

    def test_names_and_free_form_text_are_redacted(self):
        cases = {
            "(#200) Missing permission for Jane Doe at FocaLabs":
                "(#200) Missing permission for [redacted] at [redacted]",
            NAME_MSG: "(#200) Missing permission for [redacted] at [redacted]",
            "(#10) Application does not have permission for Corvinia Trading SRL":
                "(#10) Application does not have permission for [redacted]",
            "Lipsește permisiunea pentru pagina FocaLabs": "[redacted]",
            "Autorisation refusée pour la page": "[redacted]",
            "Hello from Jane, call me tomorrow": "[redacted]",
            "Jane": "[redacted]",
            "Invalid user May June August for page": "Invalid user [redacted] for page",
        }
        for msg, expected in cases.items():
            with self.subTest(msg=msg):
                self.assertEqual(sanitize_graph_message(msg), expected)

    def test_number_chains_and_mid_length_numbers_are_not_kept(self):
        chain = "/".join(["4111", "1111", "1111", "1111"])
        for msg, secret in (("(#100) Invalid parameter " + chain + " for page", "1111"),
                            ("(#100) Invalid parameter 1234 / 5678 / 9012 for page", "5678"),
                            ("(#100) Invalid parameter 12345 for page id 654321", "654321"),
                            ("(#100) Invalid parameter 12345 for page id 654321", "12345")):
            with self.subTest(msg=msg):
                out = sanitize_graph_message(msg)
                self.assertNotIn(secret, out)
                self.assertTrue(out.startswith("(#100) Invalid parameter"), out)

    def test_bounded_and_oversized_fallback(self):
        out = sanitize_graph_message("permission " * 50)
        self.assertLessEqual(len(out), MAX_GRAPH_MESSAGE)
        self.assertEqual(sanitize_graph_message("a" * 5000), "[redacted]")

    def test_uncertain_residue_falls_back(self):
        for msg in ("<script>x</script>", "a=b&c=d", "50% {weird}", "path\\to", "x`y`"):
            with self.subTest(msg=msg):
                self.assertEqual(sanitize_graph_message(msg), "[redacted]")

    def test_exception_repr_has_no_message(self):
        exc = MetaCallError("fb_photo", False, "http403/graph200/None", message="(#200) x")
        self.assertNotIn("(#200)", repr(exc))
        self.assertEqual(exc.diag, "http403/graph200/None msg=(#200) x")
        self.assertEqual(MetaCallError("s", True, "c").diag, "c")


if __name__ == "__main__":
    unittest.main()
