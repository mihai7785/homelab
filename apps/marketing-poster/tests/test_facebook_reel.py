"""Facebook Page Reel (platform=facebook, format=reel): probe, drafts, card,
offline live path and every ambiguous stage. No network, no credentials."""
import json
import re
import struct
import unittest

from marketing_poster.canonical import content_hash_v2
from marketing_poster.config import DRY_RUN, LIVE
from marketing_poster.drafts import DraftRejected, load_draft, scan_drafts, validate_media, FORMATS
from marketing_poster.fixtures import _box, make_mp4, make_reel_mp4
from marketing_poster.gitrepo import SubprocessGit
from marketing_poster.media import MediaError, video_profile

from tests.helpers import IG, IG_ID, OWNER, PAGE, PosterTestCase, REEL_ID, REEL_MP4, REEL_TEXT
from tests.test_scheduled_service import HOUR, bucharest_iso

FBR_ID = "2026-12-03-fb-reel"
FBR_TEXT = "Reel FocaLabs 🎬 — 60 de secunde\n#focalabs\n".encode("utf-8")
FBR_MP4 = make_reel_mp4(12.0, payload=b"\x00\xffexact-reel-bytes\r\n\x00")
SPEC = FORMATS[("facebook", "reel")]


def reject_code(media: bytes, name: str = "media.mp4", spec=SPEC, platform="facebook") -> str:
    try:
        validate_media(media, name, platform, spec)
    except DraftRejected as exc:
        return exc.code
    return "accepted"


class ProbeTest(unittest.TestCase):
    def test_accepts_portrait_h264_aac_and_hevc_without_audio(self):
        p = video_profile(FBR_MP4)
        self.assertEqual((p.width, p.height, p.fps, p.video_codec, p.audio_codec),
                         (1080, 1920, 30.0, "avc1", "aac-lc"))
        p = video_profile(make_reel_mp4(video_codec=b"hvc1", audio=None, fps=60))
        self.assertEqual((p.video_codec, p.audio_codec, p.fps), ("hvc1", None, 60.0))
        self.assertEqual(reject_code(make_reel_mp4(width=540, height=960, fps=24)), "accepted")
        self.assertEqual(reject_code(make_reel_mp4(fps=24000 / 1001)), "accepted")

    def test_coded_size_must_agree_with_display_size_and_square_pixels(self):
        media = bytearray(make_reel_mp4())
        entry = media.index(b"avc1", media.index(b"stsd")) + 4
        media[entry + 24:entry + 28] = struct.pack(">HH", 1920, 1080)  # landscape stream, portrait tkhd
        self.assertEqual(reject_code(bytes(media)), "reel_display_size_mismatch")
        pasp = lambda h, v: _box(b"pasp", struct.pack(">II", h, v))  # noqa: E731
        self.assertEqual(reject_code(make_reel_mp4(visual_extra=pasp(4, 3))), "reel_pixel_aspect_unsupported")
        self.assertEqual(reject_code(make_reel_mp4(visual_extra=pasp(1, 1))), "accepted")
        self.assertEqual(reject_code(make_reel_mp4(visual_extra=pasp(0, 0))), "reel_pixel_aspect_unsupported")

    def test_rotation_matrix_applied_and_unknown_transform_rejected(self):
        rotated = make_reel_mp4(width=1920, height=1080, matrix=(0, 0x10000, -0x10000, 0))
        self.assertEqual((video_profile(rotated).width, video_profile(rotated).height), (1080, 1920))
        sheared = make_reel_mp4(matrix=(0x10000, 0x8000, 0, 0x10000))
        self.assertEqual(reject_code(sheared), "reel_transform_unsupported")

    def test_metadata_rejections(self):
        cases = {
            "reel_duration_out_of_range": [make_reel_mp4(2.9), make_reel_mp4(90.5)],
            "reel_not_portrait": [make_reel_mp4(width=1920, height=1080), make_reel_mp4(width=1080, height=1080)],
            "reel_aspect_not_9_16": [make_reel_mp4(width=1080, height=1350)],
            "reel_resolution_too_low": [make_reel_mp4(width=360, height=640)],
            "reel_frame_rate_out_of_range": [make_reel_mp4(fps=15), make_reel_mp4(fps=120), make_reel_mp4(fps=23.5)],
            "reel_video_codec_unsupported": [make_reel_mp4(video_codec=b"mp4v"), make_reel_mp4(video_codec=b"vp09"),
                                             make_reel_mp4(video_codec=b"encv")],
            "reel_audio_codec_unsupported": [make_reel_mp4(audio=b"ac-3"), make_reel_mp4(audio_object_type=5),
                                             make_reel_mp4(audio_object_type=29), make_reel_mp4(audio_object_type=31)],
            "reel_fragmented_unsupported": [make_reel_mp4(moov_extra=_box(b"mvex", b""))],
            # The generic header-only MP4 (enough for the existing Instagram Reel rule) proves nothing here.
            "reel_no_video_track": [make_mp4(8.0)],
            "reel_unexpected_track": [make_reel_mp4(extra_traks=self._trak(b"sbtl"))],
        }
        for code, samples in cases.items():
            for media in samples:
                self.assertEqual(reject_code(media), code)

    @staticmethod
    def _trak(handler: bytes) -> bytes:
        from marketing_poster.fixtures import _full
        hdlr = _full(b"hdlr", b"\x00" * 4 + handler + b"\x00" * 12 + b"x\x00")
        return _box(b"trak", _box(b"mdia", hdlr))

    def test_multiple_tracks_and_ignored_metadata_track(self):
        two_video = make_reel_mp4()
        video_trak = two_video[two_video.index(b"trak") - 4:]
        size = struct.unpack(">I", video_trak[:4])[0]
        self.assertEqual(reject_code(make_reel_mp4(extra_traks=video_trak[:size])), "reel_multiple_video_tracks")
        self.assertEqual(reject_code(make_reel_mp4(extra_traks=self._trak(b"tmcd"))), "accepted")

    def test_truncated_or_malformed_never_crashes(self):
        for cut in range(0, len(FBR_MP4), 7):
            code = reject_code(FBR_MP4[:cut])
            self.assertNotEqual(code, "accepted")
        corrupt = bytearray(FBR_MP4)
        idx = corrupt.index(b"stts")
        corrupt[idx + 8:idx + 12] = b"\xff\xff\xff\xff"  # absurd entry_count
        self.assertEqual(reject_code(bytes(corrupt)), "reel_sample_table_invalid")

    def test_box_budget_is_bounded(self):
        many = make_reel_mp4(moov_extra=_box(b"free", b"") * 5000)
        with self.assertRaises(MediaError) as ctx:
            video_profile(many)
        self.assertEqual(ctx.exception.code, "mp4_too_complex")

    def test_instagram_reel_rules_not_broadened_or_narrowed(self):
        ig = FORMATS[("instagram", "reel")]
        self.assertEqual(reject_code(make_mp4(120.0), spec=ig, platform="instagram"), "accepted")
        self.assertEqual(reject_code(make_mp4(901.0), spec=ig, platform="instagram"), "reel_duration_out_of_range")
        self.assertIsNone(validate_media(make_mp4(8.0), "media.mp4", "instagram", ig).video)
        self.assertEqual(reject_code(make_mp4(120.0)), "reel_duration_out_of_range")
        # Real sample tables that fail every Facebook Reel profile rule still pass the unchanged IG rule.
        for media in (make_reel_mp4(120.0, width=1920, height=1080), make_reel_mp4(fps=15),
                      make_reel_mp4(video_codec=b"mp4v", audio=b"ac-3"), make_reel_mp4(width=360, height=640),
                      make_reel_mp4(moov_extra=_box(b"mvex", b""))):
            self.assertEqual(reject_code(media, spec=ig, platform="instagram"), "accepted")
            self.assertNotEqual(reject_code(media), "accepted")


class DraftTest(PosterTestCase):
    def setUp(self):
        super().setUp()
        self.git = SubprocessGit(self.tmp / "mirror.git", str(self.repo.remote))
        self.git.ensure_mirror()

    def head(self):
        head = self.repo.commit_and_push("agent: draft")
        self.git.fetch()
        return head

    def test_eligible_and_bound_by_canonical_hash(self):
        self.repo.write_draft(FBR_ID, "facebook", "reel", FBR_TEXT, "media.mp4", FBR_MP4)
        head = self.head()
        pkg = load_draft(self.git, head, FBR_ID)
        self.assertEqual((pkg.platform, pkg.fmt, pkg.media_type), ("facebook", "reel", "video"))
        self.assertEqual(pkg.content_hash, content_hash_v2(FBR_ID, "facebook", "reel", "media.mp4", None,
                                                           FBR_TEXT, FBR_MP4))
        self.assertNotEqual(pkg.content_hash, content_hash_v2(FBR_ID, "instagram", "reel", "media.mp4", None,
                                                              FBR_TEXT, FBR_MP4))
        self.assertEqual(pkg.media_info.video.width, 1080)

    def test_contract_rejections(self):
        self.repo.write_draft("a1", "facebook", "reel", FBR_TEXT, "media.mp4", FBR_MP4, media_type="image")
        self.repo.write_draft("a2", "facebook", "reel", FBR_TEXT, "media.mov", FBR_MP4)
        self.repo.write_draft("a3", "facebook", "reel", FBR_TEXT, "media.jpg", make_mp4(5).replace(b"isom", b"qt  ", 1))
        self.repo.write_draft("a4", "facebook", "reel", "x" .encode() * 2201, "media.mp4", FBR_MP4)
        self.repo.write_draft("a5", "facebook", "reel", FBR_TEXT, "media.mp4", make_reel_mp4(95.0))
        scan = scan_drafts(self.git, self.head())
        codes = {name: code for name, code, _ in scan.rejected}
        self.assertEqual(codes, {"a1": "media_type_mismatch", "a2": "media_extension_mismatch",
                                 "a3": "media_not_mp4", "a4": "caption_too_long",
                                 "a5": "reel_duration_out_of_range"})


class FbReelCase(PosterTestCase):
    mode = LIVE

    def setUp(self):
        super().setUp()
        self.write_reel()
        self.main_head = self.repo.commit_and_push("agent: fb reel")
        self.start(self.mode)
        self.poster.poll_git()

    def write_reel(self, text=FBR_TEXT, media=FBR_MP4, scheduled_at=None):
        meta = {"scheduled_at": scheduled_at} if scheduled_at else {}
        self.repo.write_draft(FBR_ID, "facebook", "reel", text, "media.mp4", media, meta=meta)

    def meta_posts(self, kind=None):
        calls = self.cloud.mutating_meta_calls()
        if kind in ("start", "finish"):  # counted on the wire, even if the request never got an answer
            return [c for c in calls if c.path.endswith("/video_reels")
                    and f"upload_phase={kind}".encode() in c.body]
        if kind == "upload":
            return [c for c in calls if c.host == "rupload.facebook.com"]
        return calls

    def attempt(self):
        attempts = [a for a in self.ledger.attempts() if a.draft_id == FBR_ID]
        self.assertEqual(len(attempts), 1)
        return attempts[0]

    def result(self):
        raw = self.repo.remote_file("poster-results", f"published/{FBR_ID}.json")
        return json.loads(raw) if raw else None

    def assert_no_token_leak(self):
        """Neither synthetic token (system user's, Page's) in a URL, header copy, audit, ledger or Telegram."""
        audit = json.dumps(self.audit.events, ensure_ascii=False)
        ledger = "\n".join(self.ledger._conn.iterdump())
        for token in (self.cloud.system_token, self.cloud.page_token):
            for c in self.cloud.calls:
                self.assertNotIn(token, c.url)
                self.assertNotIn(token, json.dumps(c.headers))
            self.assertNotIn(token, audit)
            self.assertNotIn(token, ledger)
            self.assertFalse(any(token in t for t in self.tg.texts()))

    def reel_calls(self):
        """Every Meta request about the Reel: video_reels start/finish, the binary upload, video reads."""
        video_ids = set(self.cloud.videos)
        return [c for c in self.cloud.meta_calls()
                if c.path.endswith("/video_reels") or c.path.startswith("/video-upload/")
                or c.path.rsplit("/", 1)[-1] in video_ids]

    def assert_unknown_blocked(self, error_prefix, starts=1, uploads=1, finishes=0, press=True, cards=1):
        if press:
            self.press(FBR_ID)
        a = self.attempt()
        self.assertEqual(a.state, "outcome_unknown")
        self.assertTrue(a.error.startswith(error_prefix), a.error)
        self.assertTrue(self.ledger.block_reason(FBR_ID))
        self.assert_calls(starts, uploads, finishes)
        self.assertEqual(self.result()["state"], "outcome_unknown")
        # Nothing re-publishes it: no new card, no further Meta mutation on later polls.
        self.repo.commit_and_push("agent: unrelated later commit")
        self.poster.poll_git()
        self.assertEqual(len(self.tg.decision_cards(FBR_ID)), cards)
        self.assert_calls(starts, uploads, finishes)
        self.assert_no_token_leak()
        return a

    def assert_url_audit_safe(self, video_id):
        for e in self.events("fb_reel_upload_url"):
            self.assertEqual(set(e) - {"ts", "event_id", "event"}, {"host", "path_form", "path_shape", "reasons"})
            self.assertIn(e["host"], URL_AUDIT_HOSTS)
            self.assertIn(e["path_form"], URL_AUDIT_PATH_FORMS)
            self.assertTrue(set(e["reasons"].split(",")) <= URL_AUDIT_REASONS, e["reasons"])
            assert_safe_path_shape(self, e["path_shape"])
            raw = json.dumps(e)
            self.assertNotIn("https:", raw)
            self.assertNotIn(video_id, raw)

    def assert_calls(self, starts, uploads, finishes):
        self.assertEqual((len(self.meta_posts("start")), len(self.meta_posts("upload")),
                          len(self.meta_posts("finish"))), (starts, uploads, finishes))
        self.assertEqual(len(self.meta_posts()), starts + uploads + finishes)


class CardTest(FbReelCase):
    mode = DRY_RUN

    def test_card_shows_page_public_audience_hash_and_revision(self):
        card = self.tg.latest_card(FBR_ID)["text"]
        self.assertIn("Destinație: Facebook Page FocaLabs — Reel (MP4 + descriere)", card)
        self.assertIn("Audiență: Public", card)
        self.assertIn("1080x1920, 30.00 fps, avc1, AAC-LC", card)
        pkg_hash = self.ledger.open_cards()[0].content_hash
        self.assertIn(f"Hash: {pkg_hash}", card)
        self.assertIn(f"Revizie: {self.main_head}", card)
        doc = [m for m in self.tg.messages.values() if m.get("kind") == "document"][0]
        self.assertEqual((doc["data"], doc["mime"]), (FBR_MP4, "video/mp4"))  # original MP4, no transcoding

    def test_dry_run_press_makes_no_meta_call(self):
        self.press(FBR_ID)
        self.assertEqual(self.attempt().state, "dry_run")
        self.assertEqual(self.cloud.calls, [])

    def test_existing_formats_cards_unchanged(self):
        self.add_standard_drafts()
        self.poster.poll_git()
        for draft in ("2026-12-02-fb", "2026-12-02-ig", REEL_ID):
            self.assertNotIn("Audiență", self.tg.latest_card(draft)["text"])


class HappyPathTest(FbReelCase):
    def test_exact_sequence_bytes_headers_and_result(self):
        self.press(FBR_ID)
        a = self.attempt()
        self.assertEqual((a.state, a.error), ("published", None))
        video_id = a.meta_id
        self.assertEqual(a.container_id, video_id)
        self.assertEqual(a.permalink, f"https://www.facebook.com/reel/{video_id}")
        meta = [(c.method, c.host, c.path) for c in self.cloud.calls
                if c.host in ("graph.facebook.com", "rupload.facebook.com")
                and not c.path.endswith((PAGE, "/me", "/me/accounts"))]  # token/identity reads: see PageTokenReelTest
        self.assertEqual(meta, [
            ("POST", "graph.facebook.com", f"/v24.0/{PAGE}/video_reels"),
            ("POST", "rupload.facebook.com", f"/v24.0/{video_id}".join(["/video-upload", ""])),
            ("GET", "graph.facebook.com", f"/v24.0/{video_id}"),
            ("POST", "graph.facebook.com", f"/v24.0/{PAGE}/video_reels"),
            ("GET", "graph.facebook.com", f"/v24.0/{video_id}"),
        ])
        upload = self.meta_posts("upload")[0]
        self.assertEqual(upload.url, f"https://rupload.facebook.com/video-upload/v24.0/{video_id}")
        self.assertEqual(upload.body, FBR_MP4)
        self.assertEqual((upload.auth, upload.headers["offset"], upload.headers["file_size"]),
                         ("page", "0", str(len(FBR_MP4))))
        self.assertNotIn("authorization", upload.headers)  # the fake never keeps the raw credential
        self.assertEqual(self.cloud.reel_forms, [
            {"upload_phase": "start"},
            {"upload_phase": "finish", "video_id": video_id, "video_state": "PUBLISHED",
             "description": FBR_TEXT.decode("utf-8")}])
        published = [p for p in self.cloud.published if p["kind"] == "fb_reel"]
        self.assertEqual((published[0]["media"], published[0]["caption"]), (FBR_MP4, FBR_TEXT.decode()))
        # No R2 / public hosting on this route.
        self.assertEqual([c for c in self.cloud.calls if "r2" in (c.host or "")
                          and c.method != "GET"], [])
        self.assertEqual(self.cloud.objects, {})
        rec = self.result()
        self.assertEqual((rec["state"], rec["platform"], rec["format"], rec["meta_id"], rec["container_id"]),
                         ("published", "facebook", "reel", video_id, video_id))
        self.assertEqual([e["phase"] for e in self.events("fb_reel_progress")], ["started", "uploaded", "finish_sent"])
        self.assertEqual(len(self.events("recheck_ok")), 3)  # callback, first mutation, before finish
        self.assert_no_token_leak()

    def test_replayed_callback_publishes_once(self):
        card = self.press(FBR_ID)
        self.tg.press(card, self.tg.button(card, "p"), user_id=OWNER)
        self.poster.process_updates()
        self.assertEqual([e["code"] for e in self.events("callback_denied")], ["card_used"])
        self.assert_calls(1, 1, 1)
        self.repo.commit_and_push("agent: later")
        self.poster.poll_git()
        self.assertEqual(len(self.tg.decision_cards(FBR_ID)), 1)

    def assert_upload_url_form(self, form, path):
        self.cloud.reel_start_response = lambda vid: {"video_id": vid,
                                                      "upload_url": f"https://rupload.facebook.com{path(vid)}"}
        self.press(FBR_ID)
        a = self.attempt()
        self.assertEqual((a.state, a.error), ("published", None))
        upload = self.meta_posts("upload")[0]
        self.assertEqual(upload.url, f"https://rupload.facebook.com{path(a.meta_id)}")  # returned URL, verbatim
        self.assertEqual((upload.body, upload.auth), (FBR_MP4, "page"))
        self.assert_calls(1, 1, 1)
        shape = {"unversioned": "/video-upload/<n>", "versioned": "/video-upload/v<n>.<n>/<n>"}[form]
        self.assertEqual([{k: e[k] for k in ("host", "path_form", "path_shape", "reasons")}
                          for e in self.events("fb_reel_upload_url")],
                         [{"host": "rupload.facebook.com", "path_form": form, "path_shape": shape, "reasons": "none"}])
        self.assert_url_audit_safe(a.meta_id)
        self.assert_no_token_leak()

    def test_versioned_upload_url_used_verbatim(self):
        self.assert_upload_url_form("versioned", lambda vid: f"/video-upload/v24.0/{vid}")

    def test_unversioned_upload_url_used_verbatim(self):
        # Meta's Reels guide shows this form in its start response example.
        self.assert_upload_url_form("unversioned", lambda vid: f"/video-upload/{vid}")


class PageTokenReelTest(FbReelCase):
    """Offline token-flow evidence (fake Meta, synthetic tokens): which token each request carried."""

    def test_every_reel_request_uses_the_verified_page_token(self):
        self.press(FBR_ID)
        a = self.attempt()
        self.assertEqual(a.state, "published", a.error)
        meta = [(c.method, c.path.split("/", 2)[-1], c.auth) for c in self.cloud.meta_calls()]
        accounts = meta.index(("GET", "me/accounts", "system"))
        page_me = meta.index(("GET", "me", "page"))
        start = meta.index(("POST", f"{PAGE}/video_reels", "page"))
        self.assertLess(accounts, page_me)
        self.assertLess(page_me, start)
        reel = self.reel_calls()
        self.assertEqual(len(reel), 5)  # start, upload, status, finish, read-back
        self.assertEqual({c.auth for c in reel}, {"page"})
        stages = [(c.method, c.host, c.path.rsplit("/", 1)[-1]) for c in reel]
        self.assertEqual([s[0] for s in stages], ["POST", "POST", "GET", "POST", "GET"])
        self.assertEqual(stages[1][1], "rupload.facebook.com")
        self.assertEqual([c.auth for c in self.cloud.mutating_meta_calls()], ["page"] * 3)
        # The system-user token only reads accounts and the guard's Page/IG identity; never a Reel.
        self.assertTrue({c.path.rsplit("/", 1)[-1] for c in self.cloud.meta_calls() if c.auth == "system"}
                        <= {"accounts", PAGE})
        self.assert_no_token_leak()

    def test_fake_rejects_system_token_on_reel_endpoints(self):
        # Guards the evidence above: the fake would reject a system-token Reel request.
        from marketing_poster.config import Secret
        from marketing_poster.meta import GraphClient, MetaCallError
        graph = GraphClient(self.cloud, Secret(self.cloud.system_token), "v24.0", mutations_enabled=True)
        with self.assertRaises(MetaCallError) as ctx:
            graph.post(f"{PAGE}/video_reels", {"upload_phase": "start"}, stage="probe")
        self.assertFalse(ctx.exception.ambiguous)
        self.assertEqual(self.cloud.videos, {})
        # A video started with the Page token is still refused upload/read with the system token.
        page = GraphClient(self.cloud, Secret(self.cloud.page_token), "v24.0", mutations_enabled=True)
        vid = page.post(f"{PAGE}/video_reels", {"upload_phase": "start"}, stage="probe")["video_id"]
        with self.assertRaises(MetaCallError) as ctx:
            graph.rupload(f"https://rupload.facebook.com/video-upload/v24.0/{vid}", FBR_MP4, stage="probe",
                          prefix="https://rupload.facebook.com/video-upload/")
        self.assertFalse(ctx.exception.ambiguous)
        self.assertIsNone(self.cloud.videos[vid]["media"])
        with self.assertRaises(MetaCallError):
            graph.get(vid, "status", stage="probe")

    def assert_page_token_failed(self, code):
        a = self.attempt()
        self.assertEqual((a.state, a.error), ("failed", "fb_page_token:" + code))
        self.assertEqual(self.cloud.mutating_meta_calls(), [])
        self.assertEqual(self.reel_calls(), [])
        self.assertNotIn("meta_first_mutation", [e["stage"] for e in self.events("recheck_ok")])
        self.assertIsNone(self.ledger.slot_owner(FBR_ID))
        self.assertIsNone(self.ledger.block_reason(FBR_ID))
        self.assertEqual(self.result()["state"], "failed")
        self.assert_no_token_leak()

    def test_missing_page_fails_closed_before_any_mutation(self):
        self.cloud.accounts_override = {"data": []}
        self.press(FBR_ID)
        self.assert_page_token_failed("page_not_found")

    def test_page_token_identity_mismatch_fails_closed(self):
        self.cloud.page_me_id = "100000000000002"
        self.press(FBR_ID)
        self.assert_page_token_failed("page_identity_mismatch")

    def test_page_without_create_content_fails_closed(self):
        self.cloud.accounts_override = {"data": [{"id": PAGE, "access_token": self.cloud.page_token,
                                                  "tasks": ["ANALYZE"]}]}
        self.press(FBR_ID)
        self.assert_page_token_failed("page_task_missing")

    def test_duplicate_page_entry_fails_closed(self):
        entry = {"id": PAGE, "access_token": self.cloud.page_token, "tasks": ["CREATE_CONTENT"]}
        self.cloud.accounts_override = {"data": [entry, dict(entry)]}
        self.press(FBR_ID)
        self.assert_page_token_failed("page_duplicate")

    def test_paginated_accounts_fail_closed(self):
        self.cloud.accounts_override = {"data": [{"id": PAGE, "access_token": self.cloud.page_token,
                                                  "tasks": ["CREATE_CONTENT"]}],
                                        "paging": {"next": "https://graph.facebook.com/next-page"}}
        self.press(FBR_ID)
        self.assert_page_token_failed("accounts_paginated")

    def test_malformed_page_token_fails_closed(self):
        self.cloud.accounts_override = {"data": [{"id": PAGE, "access_token": "not a token",
                                                  "tasks": ["CREATE_CONTENT"]}]}
        self.press(FBR_ID)
        self.assert_page_token_failed("page_token_invalid")

    def test_accounts_read_error_fails_closed(self):
        self.cloud.fail["fb_page_accounts"] = "http500"
        self.press(FBR_ID)
        a = self.attempt()
        self.assertTrue(a.error.startswith("fb_page_token:accounts_unavailable"), a.error)
        self.assertEqual(self.cloud.mutating_meta_calls(), [])

    def test_instagram_keeps_system_token_next_to_fb_reel(self):
        self.add_standard_drafts()
        self.poster.poll_git()
        self.press(IG_ID)
        self.press(REEL_ID)
        self.press(FBR_ID)
        self.assertEqual({a.draft_id: a.state for a in self.ledger.attempts()},
                         {IG_ID: "published", REEL_ID: "published", FBR_ID: "published"})
        ig = [c for c in self.cloud.meta_calls() if f"/{IG}/" in c.path or "/ig-api-upload/" in c.path]
        self.assertTrue(ig)
        self.assertEqual({c.auth for c in ig}, {"system"})
        self.assertEqual({c.auth for c in self.reel_calls()}, {"page"})
        self.assert_no_token_leak()

    def test_null_scheduled_at_is_immediate_and_uses_page_token(self):
        # #32: JSON null scheduled_at behaves exactly like absent (immediate card, same hash).
        draft = "2026-12-08-fb-reel-null"
        self.repo.write_draft(draft, "facebook", "reel", FBR_TEXT, "media.mp4", FBR_MP4,
                              meta={"scheduled_at": None})
        self.repo.commit_and_push("agent: null schedule reel")
        self.poster.poll_git()
        card = self.tg.latest_card(draft)
        self.assertNotIn("Programat", card["text"])
        self.assertEqual(self.ledger.open_cards()[-1].content_hash,
                         content_hash_v2(draft, "facebook", "reel", "media.mp4", None, FBR_TEXT, FBR_MP4))
        self.press(draft)
        a = [x for x in self.ledger.attempts() if x.draft_id == draft][0]
        self.assertEqual((a.state, a.kind), ("published", "immediate"))
        self.assertEqual({c.auth for c in self.reel_calls()}, {"page"})


class StartStageTest(FbReelCase):
    def test_start_timeout_is_unknown_without_upload(self):
        self.cloud.fail["fb_reel_start"] = "timeout_before_effect"
        self.assert_unknown_blocked("fb_reel_start:transport", uploads=0)

    def test_start_definitive_rejection_is_failed(self):
        self.cloud.fail["fb_reel_start"] = "http400"
        self.press(FBR_ID)
        a = self.attempt()
        self.assertEqual(a.state, "failed")
        self.assert_calls(1, 0, 0)

    def test_start_rate_limit_fails_closed_without_retry(self):
        self.cloud.fail["fb_reel_start"] = "rate_limited"
        self.assert_unknown_blocked("fb_reel_start:http400/graph32", uploads=0)

    def test_unparseable_video_id(self):
        self.cloud.reel_start_response = lambda vid: {"video_id": "../" + vid}
        self.assert_unknown_blocked("fb_reel_start:unparseable", uploads=0)

    BAD_UPLOAD_URLS = (
        "https://evil.example/video-upload/v24.0/{vid}",
        "https://evil.example/video-upload/{vid}",
        "https://rupload.facebook.com.evil.example/video-upload/v24.0/{vid}",
        "https://rupload.facebook.com.evil.example/video-upload/{vid}",
        "https://rupload-facebook.com/video-upload/{vid}",
        "https://graph.facebook.com/video-upload/{vid}",
        "https://upload.facebook.com/video-upload/{vid}",
        "https://RUPLOAD.facebook.com/video-upload/{vid}",
        "https://rupload.facebook.com./video-upload/{vid}",
        "HTTPS://rupload.facebook.com/video-upload/{vid}",
        "http://rupload.facebook.com/video-upload/v24.0/{vid}",
        "http://rupload.facebook.com/video-upload/{vid}",
        "//rupload.facebook.com/video-upload/{vid}",
        "/video-upload/{vid}",
        "{vid}",
        "https://user@rupload.facebook.com/video-upload/{vid}",
        "https://user:pw@rupload.facebook.com/video-upload/v24.0/{vid}",
        "https://evil.example@rupload.facebook.com/video-upload/{vid}",
        "https://rupload.facebook.com@evil.example/video-upload/{vid}",
        "https://rupload.facebook.com:8443/video-upload/v24.0/{vid}",
        "https://rupload.facebook.com:443/video-upload/{vid}",
        "https://rupload.facebook.com:/video-upload/{vid}",
        "https://rupload.facebook.com/video-upload/v24.0/{vid}?access_token=x",
        "https://rupload.facebook.com/video-upload/{vid}?access_token=x",
        "https://rupload.facebook.com/video-upload/{vid}?",
        "https://rupload.facebook.com/video-upload/v24.0/{vid}?",
        "https://rupload.facebook.com/video-upload/{vid}#",
        "https://rupload.facebook.com/video-upload/{vid}#frag",
        "https://rupload.facebook.com/video-upload/v24.0/{vid}#",
        "https://rupload.facebook.com/ig-api-upload/v24.0/{vid}",
        "https://rupload.facebook.com/ig-api-upload/{vid}",
        "https://rupload.facebook.com/Video-Upload/{vid}",
        "https://rupload.facebook.com/video-upload/V24.0/{vid}",
        "https://rupload.facebook.com/video-upload/v23.0/{vid}",
        "https://rupload.facebook.com/video-upload/v25.0/{vid}",
        "https://rupload.facebook.com/video-upload/v24/{vid}",
        "https://rupload.facebook.com/video-upload/24.0/{vid}",
        "https://rupload.facebook.com/video-upload/v24.0/999",
        "https://rupload.facebook.com/video-upload/999",
        "https://rupload.facebook.com/video-upload/0{vid}",
        "https://rupload.facebook.com/video-upload/{vid}0",
        "https://rupload.facebook.com/video-upload/{vid}/",
        "https://rupload.facebook.com/video-upload/v24.0/{vid}/",
        "https://rupload.facebook.com/video-upload//{vid}",
        "https://rupload.facebook.com//video-upload/{vid}",
        "https://rupload.facebook.com/video-upload/v24.0/v24.0/{vid}",
        "https://rupload.facebook.com/video-upload/x/{vid}",
        "https://rupload.facebook.com/video-upload/{vid}/v24.0",
        "https://rupload.facebook.com/video-upload/{vid}/extra",
        "https://rupload.facebook.com/video-upload/v24.0/{vid}/extra",
        "https://rupload.facebook.com/video-upload/./{vid}",
        "https://rupload.facebook.com/video-upload/../video-upload/{vid}",
        "https://rupload.facebook.com/video-upload/v24.0/../{vid}",
        "https://rupload.facebook.com/video-upload/%76ideo/{vid}",
        "https://rupload.facebook.com/video-upload/v24%2E0/{vid}",
        "https://rupload.facebook.com/video-upload/v24.0%2F{vid}",
        "https://rupload.facebook.com/video-upload%2F{vid}",
        "https://rupload.facebook.com/video%2Dupload/{vid}",
        "https://rupload.facebook.com/video-upload/%31{vid}",
        "https://rupload.facebook.com/video-upload/{vid};x",
        "https://rupload.facebook.com/video-upload/{vid}\\",
        "https://rupload.facebook.com\\video-upload\\{vid}",
        " https://rupload.facebook.com/video-upload/{vid}",
        "https://rupload.facebook.com/video-upload/{vid} ",
        "https://rupload.facebook.com/video-upload/{vid}\n",
        "https://rupload.facebook.com/video-upload/{vid}\x00",
        "https://rupload.facebook.com/video-upload/１{vid}",
        "",
    )

    def test_unexpected_upload_url_never_receives_token_or_bytes(self):
        bad_values = list(self.BAD_UPLOAD_URLS) + [None, 0, ["x"], {"u": "x"}, True]
        for bad in bad_values:
            with self.subTest(bad=bad):
                a = self.press_new_draft(lambda vid, bad=bad: {"video_id": vid, "upload_url":
                                                               bad.format(vid=vid) if isinstance(bad, str) else bad})
                self.assertEqual((a.state, a.error), ("outcome_unknown", "fb_reel_start:unexpected_upload_url"))
        self.assertEqual(self.meta_posts("upload"), [])

    def test_missing_upload_url_is_unknown_without_upload(self):
        self.cloud.reel_start_response = lambda vid: {"video_id": vid}
        a = self.assert_unknown_blocked("fb_reel_start:missing_upload_url", uploads=0)
        self.assertEqual(a.error, "fb_reel_start:missing_upload_url")
        self.assert_rejected_url_audit(a, ("missing", "missing", "<missing>", "missing"))

    def test_invalid_upload_url_blocks_draft_and_keeps_video_id(self):
        secret = "EA" + "Q" * 12 + "url" + "7" * 9  # runtime-built fake credential inside the rejected URL
        self.cloud.reel_start_response = lambda vid: {
            "video_id": vid, "upload_url": f"https://rupload.facebook.com/video-upload/{vid}?access_token={secret}"}
        a = self.assert_unknown_blocked("fb_reel_start:unexpected_upload_url", uploads=0)
        # The domain and the unversioned shape survive; only the fixed "query" reason says why it was refused.
        self.assert_rejected_url_audit(a, ("rupload.facebook.com", "unversioned", "/video-upload/<n>", "query"))
        for blob in (json.dumps(self.audit.events), self.audit.path.read_text(encoding="utf-8"),
                     "\n".join(self.ledger._conn.iterdump()), json.dumps(self.result()), "\n".join(self.tg.texts())):
            self.assertNotIn(secret, blob)
            self.assertNotIn("access_token", blob)
            self.assertNotIn("/video-upload/" + a.container_id, blob)
        for blob in ("\n".join(self.ledger._conn.iterdump()), json.dumps(self.result()), "\n".join(self.tg.texts())):
            self.assertNotIn("/video-upload/", blob)  # the masked shape is audit-only

    def test_observed_other_path_rejection_audits_masked_path_shape(self):
        # Live category: rupload.facebook.com, path_form=other_path, reasons=path. The raw URL is never kept.
        secret = "EA" + "Z" * 14 + "sig" + "4" * 8
        self.cloud.reel_start_response = lambda vid: {
            "video_id": vid, "upload_url": f"https://rupload.facebook.com/video-upload/{vid}/987654/{secret}"}
        a = self.assert_unknown_blocked("fb_reel_start:unexpected_upload_url", uploads=0)
        self.assert_rejected_url_audit(a, ("rupload.facebook.com", "other_path", "/video-upload/<n>/<n>/<seg>", "path"))
        on_disk = self.audit.path.read_text(encoding="utf-8")
        (record,) = [e for e in map(json.loads, on_disk.splitlines()) if e["event"] == "fb_reel_upload_url"]
        self.assertEqual(record["path_shape"], "/video-upload/<n>/<n>/<seg>")
        self.assertNotIn(a.container_id, json.dumps(record))  # other events keep the ID for reconciliation
        for leak in ("987654", secret, "Z" * 14, "https:"):
            self.assertNotIn(leak, on_disk)

    def test_rejected_upload_url_audit_keeps_domain_and_path_form(self):
        cases = (
            ("https://rupload.facebook.com:443/video-upload/v24.0/{vid}",
             ("rupload.facebook.com", "versioned", "/video-upload/v<n>.<n>/<n>", "port")),
            ("https://u:p@rupload.facebook.com/video-upload/{vid}",
             ("rupload.facebook.com", "unversioned", "/video-upload/<n>", "userinfo")),
            ("http://rupload.facebook.com/video-upload/{vid}",
             ("rupload.facebook.com", "unversioned", "/video-upload/<n>", "scheme")),
            ("https://rupload.facebook.com/video-upload/{vid}#",
             ("rupload.facebook.com", "unversioned", "/video-upload/<n>", "fragment")),
            ("https://rupload.facebook.com/video-upload/v23.0/{vid}",
             ("rupload.facebook.com", "other_path", "/video-upload/v<n>.<n>/<n>", "path")),
            ("https://evil.example/video-upload/v24.0/{vid}",
             ("other_host", "versioned", "/video-upload/v<n>.<n>/<n>", "host")),
            ("https://graph.facebook.com/video-upload/{vid}",
             ("graph.facebook.com", "unversioned", "/video-upload/<n>", "host")),
        )
        for bad, labels in cases:
            with self.subTest(bad=bad):
                a = self.press_new_draft(lambda vid, bad=bad: {"video_id": vid, "upload_url": bad.format(vid=vid)})
                e = self.events("fb_reel_upload_url")[-1]
                self.assertEqual((e["host"], e["path_form"], e["path_shape"], e["reasons"]), labels)
                self.assertNotIn("evil", json.dumps(e))
                self.assertNotIn("u:p", json.dumps(e))
                self.assertEqual(a.error, "fb_reel_start:unexpected_upload_url")
        self.assertEqual(self.meta_posts("upload"), [])

    def assert_rejected_url_audit(self, a, labels):
        self.assertEqual(a.container_id, self.cloud_video_id())  # video ID retained for reconciliation
        self.assertEqual([e["phase"] for e in self.events("fb_reel_progress")], ["started"])
        self.assertEqual([(e["host"], e["path_form"], e["path_shape"], e["reasons"])
                          for e in self.events("fb_reel_upload_url")], [labels])
        self.assert_url_audit_safe(a.container_id)
        self.assertEqual(self.cloud.videos[a.container_id]["media"], None)

    def cloud_video_id(self):
        (vid,) = self.cloud.videos
        return vid

    def press_new_draft(self, start_response):
        draft = f"fbr-url-{len(self.ledger.attempts())}"
        self.repo.write_draft(draft, "facebook", "reel", FBR_TEXT, "media.mp4", FBR_MP4)
        self.repo.commit_and_push("agent: another reel")
        self.poster.poll_git()
        calls_before = len(self.cloud.calls)
        events_before = len(self.audit.events)
        self.cloud.reel_start_response = start_response
        super().press(draft)
        a = [x for x in self.ledger.attempts() if x.draft_id == draft][0]
        new_calls = self.cloud.calls[calls_before:]
        self.assertTrue(a.container_id)  # video ID retained for reconciliation
        self.assertIn(a.container_id, self.cloud.videos)
        self.assertIsNone(self.cloud.videos[a.container_id]["media"])
        self.assertTrue(self.ledger.block_reason(draft))
        self.assertEqual([c.host for c in new_calls if c.host != "graph.facebook.com"], [])
        self.assertEqual([c.path.rsplit("/", 1)[-1] for c in new_calls if c.mutating_meta], ["video_reels"])
        new_events = [e for e in self.audit.events[events_before:] if e["event"] == "fb_reel_upload_url"]
        self.assertEqual(len(new_events), 1)
        self.assertNotEqual(new_events[0]["reasons"], "none")
        self.assert_url_audit_safe(a.container_id)
        self.assert_no_token_leak()
        return a


URL_AUDIT_HOSTS = {"rupload.facebook.com", "graph.facebook.com", "other_facebook_com", "other_host", "no_host",
                   "unparseable", "not_string", "missing"}
URL_AUDIT_PATH_FORMS = {"unversioned", "versioned", "other_path", "missing"}
URL_AUDIT_REASONS = {"none", "missing", "not_string", "unparseable", "scheme", "userinfo", "port", "host", "path",
                     "query", "fragment", "control_or_space", "non_ascii", "other"}
# A path shape is a fixed whole-path label or slash-joined tokens from a closed vocabulary: no digit, no free text.
URL_SHAPE_LABELS = {"<missing>", "<not_string>", "<unparseable>", "<empty>", "<too_long>", "<too_many_segments>",
                    "<control>", "<non_ascii>"}
URL_SHAPE_TOKENS = {"", "<n>", "<seg>", "<pct>", ".", "..", "v<n>.<n>", "v<n>", "<n>.<n>", "video-upload",
                    "ig-api-upload", "upload", "uploads", "rupload", "video", "videos", "reel", "reels", "video_reels"}


def assert_safe_path_shape(case, shape):
    case.assertIsInstance(shape, str)
    case.assertLessEqual(len(shape), 300)
    case.assertIsNone(re.search(r"[0-9%?#@:\\\s]", shape), shape)
    if shape not in URL_SHAPE_LABELS:
        case.assertTrue(set(shape.split("/")) <= URL_SHAPE_TOKENS, shape)


class UploadUrlFormTest(unittest.TestCase):
    def test_audit_labels_are_fixed_and_diagnostic(self):
        from marketing_poster.meta import fb_reel_upload_url_audit as labels
        base = "https://rupload.facebook.com/video-upload/"
        token = "EA" + "B" * 24
        for url, expected in (
                (base + "123", ("rupload.facebook.com", "unversioned", "none")),
                (base + "v24.0/123", ("rupload.facebook.com", "versioned", "none")),
                (base + "123?access_token=" + token, ("rupload.facebook.com", "unversioned", "query")),
                (base + "v24.0/123?", ("rupload.facebook.com", "versioned", "query")),
                (base + "123#x", ("rupload.facebook.com", "unversioned", "fragment")),
                ("https://rupload.facebook.com:443/video-upload/v24.0/123", ("rupload.facebook.com", "versioned", "port")),
                ("https://user:pw@rupload.facebook.com/video-upload/123",
                 ("rupload.facebook.com", "unversioned", "userinfo")),
                ("http://rupload.facebook.com/video-upload/123", ("rupload.facebook.com", "unversioned", "scheme")),
                ("HTTPS://rupload.facebook.com/video-upload/123", ("rupload.facebook.com", "unversioned", "scheme")),
                ("https://RUPLOAD.facebook.com/video-upload/123", ("rupload.facebook.com", "unversioned", "host")),
                (base + "v23.0/123", ("rupload.facebook.com", "other_path", "path")),
                (base + "999", ("rupload.facebook.com", "other_path", "path")),
                (base + "123/", ("rupload.facebook.com", "other_path", "path")),
                (base + "%31%32%33", ("rupload.facebook.com", "other_path", "path")),
                (base + "123\n", ("rupload.facebook.com", "unversioned", "control_or_space")),
                (" " + base + "123", ("rupload.facebook.com", "unversioned", "control_or_space")),
                (base + "\uff11" + "23", ("rupload.facebook.com", "other_path", "path,non_ascii")),
                ("https://evil.example/video-upload/123", ("other_host", "unversioned", "host")),
                ("https://rupload.facebook.com.evil.example/video-upload/v24.0/123", ("other_host", "versioned", "host")),
                ("https://rupload.facebook.com@evil.example/video-upload/123",
                 ("other_host", "unversioned", "userinfo,host")),
                ("https://graph.facebook.com/video-upload/123", ("graph.facebook.com", "unversioned", "host")),
                ("https://upload.facebook.com/video-upload/123", ("other_facebook_com", "unversioned", "host")),
                ("/video-upload/123", ("no_host", "unversioned", "scheme,host")),
                ("https://rupload.facebook.com:x/video-upload/123", ("rupload.facebook.com", "unversioned", "port")),
                ("https://rupload.facebook.com:99999/video-upload/v24.0/123",
                 ("rupload.facebook.com", "versioned", "port")),
                ("https://rupload.facebook.com:-1/video-upload/123", ("rupload.facebook.com", "unversioned", "port")),
                ("https://[rupload.facebook.com/video-upload/123?x", ("unparseable", "other_path", "query,unparseable")),
                (None, ("not_string", "missing", "not_string")),
                (b"https://rupload", ("not_string", "missing", "not_string"))):
            with self.subTest(url=url):
                got = labels(url, "v24.0", "123")
                self.assertEqual((got["host"], got["path_form"], got["reasons"]), expected)
        for bad in StartStageTest.BAD_UPLOAD_URLS:
            got = labels(bad.format(vid="123") + "?access_token=" + token, "v24.0", "123")
            self.assertIn(got["host"], URL_AUDIT_HOSTS - {"missing", "not_string"}, bad)
            self.assertIn(got["path_form"], URL_AUDIT_PATH_FORMS - {"missing"}, bad)
            self.assertTrue(set(got["reasons"].split(",")) <= URL_AUDIT_REASONS - {"none"}, bad)
            assert_safe_path_shape(self, got["path_shape"])
            for leak in ("123", "evil", "user@", ":pw", token, "access_token", "%"):
                self.assertNotIn(leak, json.dumps(got), bad)

    def test_path_shape_masks_digits_strips_query_and_redacts_unknowns(self):
        from marketing_poster.meta import fb_reel_upload_url_path_shape as shape
        base = "https://rupload.facebook.com"
        token = "EA" + "C" * 30
        for url, expected in (
                (base + "/video-upload/123/456", "/video-upload/<n>/<n>"),  # the owner's example
                (base + "/video-upload/v24.0/123", "/video-upload/v<n>.<n>/<n>"),
                (base + "/video-upload/123", "/video-upload/<n>"),
                (base + "/video-upload/123?access_token=" + token + "#frag", "/video-upload/<n>"),
                (base + "/video-upload/123?", "/video-upload/<n>"),
                (base + "/video-upload/123#" + token, "/video-upload/<n>"),
                ("https://u:pw@rupload.facebook.com:8443/video-upload/123", "/video-upload/<n>"),
                (base + "/video-upload/123/", "/video-upload/<n>/"),
                (base + "//video-upload//123", "//video-upload//<n>"),
                (base + "/ig-api-upload/V24.0/123", "/ig-api-upload/<seg>/<n>"),
                (base + "/Video-Upload/24.0/0123", "/<seg>/<n>.<n>/<n>"),
                (base + "/video-upload/" + token + "/123", "/video-upload/<seg>/<n>"),
                (base + "/video-upload/abc123def/123", "/video-upload/<seg>/<n>"),
                (base + "/hunter2/s3cr3t/123", "/<seg>/<seg>/<n>"),
                (base + "/video-upload/%31%32/123", "/video-upload/<pct>/<n>"),
                (base + "/video-upload%2F123", "/<pct>"),
                (base + "/video-upload/123;sig=abc", "/video-upload/<seg>"),
                (base + "/video-upload/../video-upload/./123", "/video-upload/../video-upload/./<n>"),
                (base + "/video-upload/123\\", "/video-upload/<seg>"),
                (base + "/video-upload/１" + "23", "<non_ascii>"),
                (base + "/video-upload/12\x003", "<control>"),
                (base + "/video-upload/12 3", "<control>"),
                (base + "/video-upload/12\x7f3", "<control>"),
                (base + "/video-upload/12\t3", "<control>"),  # urlsplit would silently drop these three
                (base + "/vid\neo-upload/1", "<control>"),
                (base + "/video-upload/1\r", "<control>"),
                (" " + base + "/video-upload/1", "<control>"),
                (base, "<empty>"),
                ("", "<empty>"),
                ("123", "<n>"),
                ("/video-upload/123", "/video-upload/<n>"),
                (base + "/" + "a" * 600, "<too_long>"),
                ("https://" + "a" * 5000 + "/video-upload/123", "<too_long>"),
                (base + "/1" * 17, "<too_many_segments>"),
                (base + "/video-upload" * 16, "/video-upload" * 16),
                ("https://[rupload.facebook.com/video-upload/123", "<unparseable>"),
                (None, "<not_string>"),
                (b"https://rupload.facebook.com/video-upload/123", "<not_string>"),
                (123, "<not_string>")):
            with self.subTest(url=url):
                got = shape(url)
                self.assertEqual(got, expected)
                assert_safe_path_shape(self, got)
        # The full audit carries the same masked shape on accepted and rejected URLs alike.
        from marketing_poster.meta import fb_reel_upload_url_audit as labels
        self.assertEqual(labels(base + "/video-upload/v24.0/123", "v24.0", "123")["path_shape"],
                         "/video-upload/v<n>.<n>/<n>")
        self.assertEqual(labels(base + "/video-upload/123/456?x=" + token, "v24.0", "123")["path_shape"],
                         "/video-upload/<n>/<n>")
        self.assertEqual(labels(None, "v24.0", "123")["path_shape"], "<not_string>")
        self.assertEqual(labels("https://[x/1?y", "v24.0", "123")["path_shape"], "<unparseable>")

    def test_exactly_two_documented_forms(self):
        from marketing_poster.meta import fb_reel_upload_url_form as form
        base = "https://rupload.facebook.com/video-upload/"
        self.assertEqual(form(base + "123", "v24.0", "123"), "unversioned")
        self.assertEqual(form(base + "v24.0/123", "v24.0", "123"), "versioned")
        self.assertEqual(form(base + "v27.0/123", "v27.0", "123"), "versioned")  # follows the configured version
        for url, version, vid in ((base + "v27.0/123", "v24.0", "123"), (base + "v24.0/123", "v27.0", "123"),
                                  (base + "123", "v24.0", "1234"), (base + "123\n", "v24.0", "123\n"),
                                  (base + "123", "v24.0", "../123"), (base + "x/123", "x", "123"),
                                  (base + "v24.0/123", "v24.0\n", "123"), (b"https://rupload", "v24.0", "123")):
            self.assertIsNone(form(url, version, vid), (url, version, vid))
        for bad in StartStageTest.BAD_UPLOAD_URLS:
            self.assertIsNone(form(bad.format(vid="123"), "v24.0", "123"), bad)

    def test_rupload_refuses_query_fragment_or_extra_segments(self):
        from marketing_poster.config import Secret
        from marketing_poster.fakes import FakeCloud
        from marketing_poster.meta import FB_VIDEO_UPLOAD_PREFIX, GraphClient, MetaCallError
        cloud = FakeCloud(PAGE, IG, "r2.invalid", "pub.invalid", "bucket")
        graph = GraphClient(cloud, Secret("fake-" + "page-token-" + str(len(FBR_MP4))), "v24.0",
                            mutations_enabled=True)
        for tail in ("123?", "123#", "123?access_token=x", "v24.0/123/", "a/123", "123/x", "v24.0/v24.0/123",
                     "%31", "123\n", ""):
            with self.subTest(tail=tail), self.assertRaises(MetaCallError) as ctx:
                graph.rupload(FB_VIDEO_UPLOAD_PREFIX + tail, FBR_MP4, stage="probe", prefix=FB_VIDEO_UPLOAD_PREFIX)
            self.assertEqual((ctx.exception.diag, ctx.exception.ambiguous), ("unexpected_upload_path", False))
        self.assertEqual(cloud.calls, [])


class UploadAndProcessingTest(FbReelCase):
    def test_upload_timeout_is_unknown_never_resumed(self):
        self.cloud.fail["fb_reel_upload"] = "timeout_after_effect"
        a = self.assert_unknown_blocked("fb_reel_upload:transport")
        self.assertTrue(a.container_id)

    def test_upload_5xx_is_unknown(self):
        self.cloud.fail["fb_reel_upload"] = "http500"
        self.assert_unknown_blocked("fb_reel_upload:http500")

    def test_upload_definitive_rejection_is_failed_without_finish(self):
        self.cloud.fail["fb_reel_upload"] = "http400"
        self.press(FBR_ID)
        a = self.attempt()
        self.assertEqual(a.state, "failed")
        self.assertTrue(a.container_id)
        self.assert_calls(1, 1, 0)

    def test_upload_without_success_flag(self):
        self.cloud.reel_upload_success = False
        self.assert_unknown_blocked("fb_reel_upload:no_success")

    def test_processing_error_fails_closed_without_finish(self):
        self.cloud.reel_processing = "error"
        self.press(FBR_ID)
        self.assertEqual((self.attempt().state, self.attempt().error), ("failed", "fb_reel_status:processing_error"))
        self.assert_calls(1, 1, 0)

    def test_processing_never_completes(self):
        self.cloud.reel_processing = "in_progress"
        self.assert_unknown_blocked("fb_reel_status:not_ready")

    def test_status_unreadable(self):
        self.cloud.reel_status_unavailable = True
        self.assert_unknown_blocked("fb_reel_status:unreadable")

    def test_publishing_started_before_finish_is_contradictory(self):
        original = self.cloud._video_upload

        def upload(path, headers, body):
            resp = original(path, headers, body)
            for v in self.cloud.videos.values():
                v["publishing"] = "in_progress"
            return resp
        self.cloud._video_upload = upload
        self.assert_unknown_blocked("fb_reel_status:publishing_before_finish")


class FinishStageTest(FbReelCase):
    def test_finish_timeout_before_effect_is_unknown(self):
        self.cloud.fail["fb_reel_finish"] = "timeout_before_effect"
        self.assert_unknown_blocked("fb_reel_finish:transport", finishes=1)

    def test_finish_timeout_after_effect_resolved_read_only(self):
        self.cloud.fail["fb_reel_finish"] = "timeout_after_effect"
        self.press(FBR_ID)
        a = self.attempt()
        self.assertEqual((a.state, a.error), ("published", "resolved_by_readback"))
        self.assert_calls(1, 1, 1)

    def test_finish_5xx_is_unknown(self):
        self.cloud.fail["fb_reel_finish"] = "http500"
        self.assert_unknown_blocked("fb_reel_finish:http500", finishes=1)

    def test_finish_definitive_rejection_is_still_unknown(self):
        # Even a 4xx with nothing visible yet cannot prove asynchronous publishing will not happen.
        self.cloud.fail["fb_reel_finish"] = "http400"
        self.assert_unknown_blocked("fb_reel_finish:http400/graph100", finishes=1)

    def test_finish_error_after_publication_is_contradictory(self):
        self.cloud.fail["fb_reel_finish"] = "http400_after_effect"
        a = self.assert_unknown_blocked("contradictory:fb_reel_finish", finishes=1)
        self.assertEqual(a.meta_id, a.container_id)

    def test_finish_rate_limited_is_unknown(self):
        self.cloud.fail["fb_reel_finish"] = "rate_limited"
        self.assert_unknown_blocked("fb_reel_finish:http400/graph32", finishes=1)

    def test_finish_without_success(self):
        self.cloud.reel_finish_success = False
        self.assert_unknown_blocked("fb_reel_finish:no_success", finishes=1)

    def test_readback_caption_mismatch(self):
        self.cloud.reel_description_override = FBR_TEXT.decode().rstrip()
        self.assert_unknown_blocked("fb_reel_readback:caption_mismatch", finishes=1)
        self.assertTrue(any("descrierea citită diferă" in t for t in self.tg.texts()))

    def test_readback_publishing_in_progress(self):
        self.cloud.reel_publish_status = "in_progress"
        self.assert_unknown_blocked("fb_reel_readback:publishing_in_progress", finishes=1)

    def test_readback_not_public(self):
        self.cloud.reel_privacy = "SELF"
        self.assert_unknown_blocked("fb_reel_readback:not_public", finishes=1)

    def test_readback_without_privacy_proof(self):
        self.cloud.reel_privacy = None
        self.assert_unknown_blocked("fb_reel_readback:not_public", finishes=1)

    def test_readback_unavailable_after_finish(self):
        original = self.cloud._video_reels

        def finish_then_outage(form, version):
            resp = original(form, version)
            if form.get("upload_phase") == "finish":
                self.cloud.reel_status_unavailable = True
            return resp
        self.cloud._video_reels = finish_then_outage
        self.assert_unknown_blocked("fb_reel_readback:unavailable", finishes=1)


class RecheckTest(FbReelCase):
    def test_stale_hash_before_press_makes_no_meta_call(self):
        self.write_reel(text=FBR_TEXT + b"edited")
        self.repo.commit_and_push("agent: edit after card")
        self.press(FBR_ID, card=self.tg.decision_cards(FBR_ID)[0])
        self.assertEqual(self.meta_posts(), [])

    def test_draft_changed_during_upload_blocks_finish(self):
        def on_request(call):
            if call.host == "rupload.facebook.com":
                self.write_reel(text=b"changed caption\n")
                self.repo.commit_and_push("agent: change mid-publish")
        self.cloud.on_request = on_request
        self.press(FBR_ID)
        a = self.attempt()
        self.assertEqual((a.state, a.error), ("failed", "recheck:revision_changed"))
        self.assertTrue(a.container_id)  # the uploaded, never-finished video stays traceable
        self.assertEqual(self.events("publish_failed")[-1]["container_id"], a.container_id)
        self.assert_calls(1, 1, 0)
        self.assertEqual(self.result()["container_id"], a.container_id)

    def test_identity_mismatch_before_finish(self):
        def on_request(call):
            if call.host == "rupload.facebook.com":
                self.cloud.identity_ig = "17841499999999999"
        self.cloud.on_request = on_request
        self.press(FBR_ID)
        self.assertEqual(self.attempt().error, "recheck:meta_identity")
        self.assert_calls(1, 1, 0)


class CrashRecoveryTest(FbReelCase):
    def crash_on(self, predicate):
        class Crash(BaseException):
            pass

        def on_request(call):
            if predicate(call):
                raise Crash()
        self.cloud.on_request = on_request
        with self.assertRaises(Crash):
            self.press(FBR_ID)
        self.cloud.on_request = None
        self.ledger.close()
        self.start(LIVE, cloud=self.cloud)  # restart: same ledger/PVC, same Meta state
        self.poster.poll_git()

    def test_crash_during_upload_keeps_video_id_and_phase(self):
        self.crash_on(lambda c: c.host == "rupload.facebook.com")
        a = self.assert_unknown_blocked("interrupted_during_publish:started", uploads=1, press=False, cards=0)
        self.assertTrue(a.container_id)
        self.assertEqual(self.ledger.block_reason(FBR_ID), "interrupted_during_publish")

    def test_crash_during_finish_is_never_retried(self):
        self.crash_on(lambda c: c.method == "POST" and c.path.endswith("video_reels")
                      and b"finish" in c.body)
        a = self.assert_unknown_blocked("interrupted_during_publish:finish_sent", finishes=1,
                                       press=False, cards=0)
        self.assertTrue(a.container_id)

    def test_stale_ledger_restore_does_not_publish_twice(self):
        backup = self.backup_ledger()
        self.press(FBR_ID)
        self.assertEqual(self.attempt().state, "published")
        self.ledger.close()
        target = self.tmp / "data" / "ledger.sqlite3"
        target.write_bytes(backup.read_bytes())
        self.start(LIVE, cloud=self.cloud)
        self.poster.poll_git()
        self.assertEqual(len(self.tg.decision_cards(FBR_ID)), 0)  # result branch blocks a new card
        self.assert_calls(1, 1, 1)


class ProgressLedgerTest(FbReelCase):
    def test_progress_requires_publishing_and_never_replaces_id(self):
        from marketing_poster.ledger import LedgerRefusal
        card = self.ledger.open_cards()[0]
        attempt_id = self.ledger.begin_attempt(card, LIVE)
        with self.assertRaises(LedgerRefusal):
            self.ledger.record_progress(attempt_id, "1", "started")  # not yet publishing
        self.ledger.mark_publishing(attempt_id)
        self.ledger.record_progress(attempt_id, "123", "started")
        self.ledger.record_progress(attempt_id, "123", "uploaded")
        with self.assertRaises(LedgerRefusal):
            self.ledger.record_progress(attempt_id, "456", "uploaded")
        self.ledger.finish_attempt(attempt_id, "failed", error="x")
        self.assertEqual(self.ledger.attempt(attempt_id).container_id, "123")

    def test_ledger_failure_stops_before_next_mutation(self):
        from marketing_poster.ledger import LedgerRefusal

        def refuse(*_a):
            raise LedgerRefusal("disk")
        self.ledger.record_progress = refuse
        self.press(FBR_ID)
        a = self.attempt()
        self.assertEqual((a.state, a.error), ("outcome_unknown", "fb_reel_started:ledger_LedgerRefusal"))
        self.assertTrue(a.container_id)
        self.assert_calls(1, 0, 0)


class ScheduledFbReelTest(FbReelCase):
    def setUp(self):
        PosterTestCase.setUp(self)
        self.due = self.clock_value + 2 * HOUR
        self.write_reel(scheduled_at=bucharest_iso(self.due))
        self.repo.commit_and_push("agent: scheduled fb reel")
        self.start(LIVE)
        self.poster.poll_git()

    def confirmation(self):
        return [m for m in self.tg.messages.values() if m.get("kind") == "text"
                and self.tg.button(m, "w") and not m["text"].startswith("Decizie pentru ")][-1]

    def test_card_binds_schedule_and_nothing_happens_before_due(self):
        card = self.tg.latest_card(FBR_ID)["text"]
        self.assertIn("Programat: vineri 15 ian 2027, 12:00 (Europe/Bucharest, UTC+02:00)", card)
        self.assertIn("Audiență: Public", card)
        self.press(FBR_ID)
        self.assertEqual(self.attempt().state, "scheduled")
        self.clock_value = self.due - 1
        self.poster.run_due()
        self.assertEqual(self.meta_posts(), [])
        self.clock_value = self.due
        self.assertEqual(self.poster.run_due(), 1)
        a = self.attempt()
        self.assertEqual((a.state, a.kind), ("published", "scheduled"))
        self.assert_calls(1, 1, 1)
        self.poster.run_due()
        self.poster.poll_git()
        self.assert_calls(1, 1, 1)

    def test_withdraw_before_due_is_terminal(self):
        self.press(FBR_ID)
        msg = self.confirmation()
        self.tg.press(msg, self.tg.button(msg, "w"), user_id=OWNER)
        self.poster.process_updates()
        self.assertEqual(self.attempt().state, "withdrawn")
        self.clock_value = self.due
        self.poster.run_due()
        self.poster.poll_git()
        self.assertEqual(self.meta_posts(), [])

    def test_schedule_change_after_approval_cancels_without_meta(self):
        self.press(FBR_ID)
        self.write_reel(scheduled_at=bucharest_iso(self.due + 60))
        self.repo.commit_and_push("agent: move slot")
        self.poster.poll_git()
        self.assertEqual(self.attempt().state, "cancelled")
        self.clock_value = self.due
        self.poster.run_due()
        self.assertEqual(self.meta_posts(), [])

    def test_page_token_failure_at_due_cancels_without_mutation(self):
        self.press(FBR_ID)
        self.cloud.accounts_override = {"data": []}
        self.clock_value = self.due
        self.poster.run_due()
        a = self.attempt()
        self.assertEqual((a.state, a.error), ("cancelled", "fb_page_token:page_not_found"))
        self.assertEqual(self.meta_posts(), [])
        self.assertIsNone(self.ledger.slot_owner(FBR_ID))
        self.assertIsNone(self.result())

    def test_missed_slot_is_never_caught_up(self):
        self.press(FBR_ID)
        self.clock_value = self.due + 16 * 60
        self.poster.run_due()
        self.assertEqual(self.attempt().state, "missed")
        self.poster.poll_git()
        self.assertEqual(self.meta_posts(), [])
        card = self.tg.latest_card(FBR_ID)
        self.assertIsNotNone(self.tg.button(card, "n"))
        self.assertIsNone(self.tg.button(card, "p"))


class ExistingFormatsRegressionTest(FbReelCase):
    def test_three_existing_formats_publish_as_before_next_to_fb_reel(self):
        self.add_standard_drafts()
        self.poster.poll_git()
        for draft in ("2026-12-02-fb", "2026-12-02-ig", REEL_ID, FBR_ID):
            self.press(draft)
        states = {a.draft_id: a.state for a in self.ledger.attempts()}
        self.assertEqual(set(states.values()), {"published"})
        reel = [p for p in self.cloud.published if p["kind"] == "reel"]
        self.assertEqual((reel[0]["media"], reel[0]["caption"]), (REEL_MP4, REEL_TEXT.decode()))
        self.assertEqual(len(self.meta_posts("start")), 1)
        self.assertEqual(len([c for c in self.cloud.calls if "/ig-api-upload/" in c.path]), 1)
        self.assertEqual(len([c for c in self.cloud.calls if "/video-upload/" in c.path]), 1)


if __name__ == "__main__":
    unittest.main()
