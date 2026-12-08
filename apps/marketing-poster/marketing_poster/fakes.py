"""Offline fakes for Telegram, Meta Graph/rupload and Cloudflare R2/r2.dev.

FakeCloud is a Transport: the real GraphClient, R2Client and PublicFetcher
code paths run against it, and every request is recorded so tests can prove
that zero mutating Meta requests happened.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .http import HttpResponse, TransportError, decode_multipart

GRAPH = "graph.facebook.com"
RUPLOAD = "rupload.facebook.com"
SYSTEM_USER_ID = "900000000000001"
PAGE_TASKS = ["ADVERTISE", "ANALYZE", "CREATE_CONTENT", "MESSAGING", "MODERATE", "MANAGE"]


class FakeTelegram:
    def __init__(self, allowed_chat_id: int):
        self.chat_id = allowed_chat_id
        self._ids = itertools.count(1000)
        self._update_ids = itertools.count(1)
        self.messages: Dict[int, Dict[str, Any]] = {}
        self.updates: List[Dict[str, Any]] = []
        self.answers: List[Dict[str, Any]] = []
        self.edits: List[int] = []
        self.fail_next_document = False
        self.fail_answers = False

    def _store(self, chat_id, **fields) -> Dict[str, Any]:
        mid = next(self._ids)
        msg = {"message_id": mid, "chat": {"id": chat_id}, **fields}
        self.messages[mid] = msg
        return msg

    def send_document(self, chat_id, filename, data, mime, caption):
        if self.fail_next_document:
            self.fail_next_document = False
            raise RuntimeError("simulated Telegram document failure")
        msg = self._store(chat_id, kind="document", filename=filename, data=data, mime=mime, caption=caption,
                          document={"file_size": len(data), "file_name": filename})
        return {k: v for k, v in msg.items() if k != "data"}

    def send_message(self, chat_id, text, reply_markup=None, reply_to=None):
        # sent_markup keeps the original buttons: a stale client can still send old callback data.
        return self._store(chat_id, kind="text", text=text, reply_markup=reply_markup, reply_to=reply_to,
                           sent_markup=reply_markup)

    def remove_buttons(self, chat_id, message_id):
        self.edits.append(message_id)
        if message_id in self.messages:
            self.messages[message_id]["reply_markup"] = {"inline_keyboard": []}

    def answer_callback(self, callback_id, text):
        if self.fail_answers:
            raise RuntimeError("Bad Request: query is too old")
        self.answers.append({"id": callback_id, "text": text})

    def get_updates(self, offset, timeout):
        return [u for u in self.updates if u["update_id"] >= offset]

    # -- test helpers ------------------------------------------------------
    def decision_cards(self, draft_id: Optional[str] = None) -> List[Dict[str, Any]]:
        out = []
        for msg in self.messages.values():
            if msg.get("kind") == "text" and msg.get("text", "").startswith("Decizie pentru "):
                if draft_id is None or msg["text"].splitlines()[0] == f"Decizie pentru {draft_id}":
                    out.append(msg)
        return out

    def latest_card(self, draft_id: str) -> Dict[str, Any]:
        return self.decision_cards(draft_id)[-1]

    @staticmethod
    def button(card: Dict[str, Any], prefix: str) -> Optional[str]:
        markup = card.get("reply_markup") or {}
        if not markup.get("inline_keyboard"):
            markup = card.get("sent_markup") or {}
        for row in markup.get("inline_keyboard", []):
            for btn in row:
                if btn["callback_data"].startswith(prefix + ":"):
                    return btn["callback_data"]
        return None

    def press(self, card: Dict[str, Any], data: str, user_id: int, chat_id: Optional[int] = None,
              message_id: Optional[int] = None) -> Dict[str, Any]:
        update = {"update_id": next(self._update_ids), "callback_query": {
            "id": f"cb{len(self.updates)}", "from": {"id": user_id, "is_bot": False}, "data": data,
            "message": {"message_id": message_id if message_id is not None else card["message_id"],
                        "chat": {"id": chat_id if chat_id is not None else self.chat_id}}}}
        self.updates.append(update)
        return update

    def texts(self) -> List[str]:
        return [m["text"] for m in self.messages.values() if m.get("kind") == "text"]


@dataclass
class Call:
    method: str
    host: str
    path: str
    mutating_meta: bool
    auth: str = ""  # system | page | other | none: which Meta token was presented, never the value
    query: str = ""
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict, repr=False)  # Authorization removed
    body: bytes = field(default=b"", repr=False)


class FakeCloud:
    def __init__(self, page_id: str, ig_user_id: str, r2_host: str, public_host: str, bucket: str):
        self.page_id = page_id
        self.ig_user_id = ig_user_id
        self.identity_ig = ig_user_id
        self.identity_unavailable = False
        self.r2_host = r2_host
        self.public_host = public_host
        self.bucket = bucket
        self.calls: List[Call] = []
        self.objects: Dict[str, bytes] = {}
        self.containers: Dict[str, Dict[str, Any]] = {}
        self.published: List[Dict[str, Any]] = []
        self.fail: Dict[str, str] = {}
        self.public_status: Optional[int] = None
        self.public_corrupt = False
        self.delete_noop = False
        self.container_final_status = "FINISHED"
        self._ids = itertools.count(17841000000000001)
        self.on_request = None  # optional hook(call) for race injection
        self.modified: Dict[str, float] = {}
        self.clock = time.time
        self.publish_extra: Dict[str, Any] = {}  # extra fields in the media_publish response
        # Synthetic, per-instance opaque tokens: the system user's and the Page's own.
        self.system_token = "sys-" + uuid.uuid4().hex
        self.page_token = "pg-" + uuid.uuid4().hex
        self.accounts_override: Optional[Any] = None  # replaces the /me/accounts response body
        self.page_me_id: Optional[str] = None  # overrides the id /me returns for the Page token
        # Facebook Page Reels (video_reels start/upload/finish), knobs for tests.
        self.videos: Dict[str, Dict[str, Any]] = {}
        self.reel_forms: List[Dict[str, str]] = []
        self.reel_start_response = None      # optional callable(video_id) -> dict body
        self.reel_processing = "complete"    # processing_phase after the binary upload
        self.reel_publish_status = "complete"  # publishing_phase after finish
        self.reel_finish_success = True
        self.reel_description_override: Optional[str] = None
        self.reel_privacy = "EVERYONE"
        self.reel_status_unavailable = False
        self.reel_upload_success = True

    def mutating_meta_calls(self) -> List[Call]:
        return [c for c in self.calls if c.mutating_meta]

    def _id(self) -> str:
        return str(next(self._ids))

    @staticmethod
    def _json(status: int, obj: Any) -> HttpResponse:
        return HttpResponse(status, {"content-type": "application/json"}, json.dumps(obj).encode())

    def request(self, method, url, headers=None, body=None, timeout=30.0) -> HttpResponse:
        parts = urllib.parse.urlsplit(url)
        host, path = parts.hostname, parts.path
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        call = Call(method, host, path, host in (GRAPH, RUPLOAD) and method != "GET",
                    self._auth_kind(headers.get("authorization", "")), parts.query, url=url,
                    headers={k: v for k, v in headers.items() if k != "authorization"}, body=body or b"")
        self.calls.append(call)
        if self.on_request:
            self.on_request(call)
        if host == GRAPH:
            return self._graph(method, path, parts.query, headers, body or b"")
        if host == RUPLOAD:
            return self._rupload(path, headers, body or b"")
        if host == self.r2_host:
            return self._r2(method, path, parts.query, headers, body or b"")
        if host == self.public_host:
            return self._public(path)
        raise TransportError(host or "?", False, "unknown_host")

    # -- Meta ---------------------------------------------------------------
    def _auth_kind(self, value: str) -> str:
        scheme, _, token = value.partition(" ")
        if scheme not in ("Bearer", "OAuth"):
            return "none"
        return {self.system_token: "system", self.page_token: "page"}.get(token, "other")

    def meta_calls(self) -> List[Call]:
        return [c for c in self.calls if c.host in (GRAPH, RUPLOAD)]

    def _behave(self, stage: str, effect):
        mode = self.fail.pop(stage, None)
        if isinstance(mode, tuple):  # (status, error object): an arbitrary Graph error response
            return self._json(mode[0], {"error": mode[1]})
        if mode == "timeout_before_effect":
            raise TransportError(GRAPH, True, "timeout")
        if mode == "http500":
            return self._json(500, {"error": {"code": 2, "is_transient": True}})
        if mode == "http400":
            return self._json(400, {"error": {"code": 100, "error_subcode": 2207026}})
        if mode == "rate_limited":
            return self._json(400, {"error": {"code": 32, "message": "Page request limit reached"}})
        result = effect()
        if mode == "timeout_after_effect":
            raise TransportError(GRAPH, True, "timeout")
        if mode == "http400_after_effect":
            return self._json(400, {"error": {"code": 100, "error_subcode": 2207001}})
        return result

    def _graph(self, method, path, query, headers, body) -> HttpResponse:
        if not headers.get("authorization", "").startswith("Bearer "):
            return self._json(400, {"error": {"code": 190}})
        auth = self._auth_kind(headers["authorization"])
        if auth not in ("system", "page"):
            return self._json(400, {"error": {"code": 190}})
        segs = path.strip("/").split("/")[1:]  # drop version
        if method == "GET" and segs == ["me", "accounts"]:
            if auth != "system":
                return self._json(400, {"error": {"code": 100}})
            return self._behave("fb_page_accounts", lambda: self._json(200, self.accounts_override if
                                self.accounts_override is not None else {
                                    "data": [{"id": self.page_id, "access_token": self.page_token,
                                              "tasks": list(PAGE_TASKS)}],
                                    "paging": {"cursors": {"before": "QVFI", "after": "QVFI"}}}))
        if method == "GET" and segs == ["me"]:
            me = (self.page_me_id or self.page_id) if auth == "page" else SYSTEM_USER_ID
            return self._behave("fb_page_identity", lambda: self._json(200, {"id": me}))
        if method == "GET":
            obj = segs[0]
            if obj == self.page_id:
                if self.identity_unavailable:
                    return self._json(500, {"error": {"code": 2, "is_transient": True}})
                return self._json(200, {"id": self.page_id, "instagram_business_account": {"id": self.identity_ig}})
            if obj in self.videos:
                if auth != "page":  # Reel status/read-back is read with the Page token only
                    return self._json(400, {"error": {"code": 190}})
                return self._video_get(obj, query)
            if obj in self.containers:
                return self._json(200, {"status_code": self.containers[obj]["status"], "id": obj})
            for p in self.published:
                if p["id"] == obj:
                    if p["kind"] == "fb":
                        return self._json(200, {"permalink_url": f"https://www.facebook.com/{obj}", "is_published": True})
                    return self._json(200, {"permalink": f"https://www.instagram.com/p/{obj[-6:]}/"})
            return self._json(404, {"error": {"code": 803}})
        ctype = headers.get("content-type", "")
        if ctype.startswith("multipart/"):
            form = {k: v for k, v in decode_multipart(body, ctype).items()}
        else:
            form = {k: v[0].encode() for k, v in urllib.parse.parse_qs(body.decode(), keep_blank_values=True).items()}
        if segs == [self.page_id, "photos"]:
            if auth != "page" and "fb_photo" not in self.fail:
                # What production saw with the system-user token.
                return self._json(403, {"error": {"code": 200, "type": "OAuthException", "message":
                                                  "(#200) Requires pages_manage_posts permission"}})

            def effect():
                pid = self._id()
                self.published.append({"id": f"{self.page_id}_{pid}", "kind": "fb", "media": form["source"],
                                       "caption": form["caption"].decode(), "published": form["published"].decode()})
                return self._json(200, {"id": pid, "post_id": f"{self.page_id}_{pid}"})
            return self._behave("fb_photo", effect)
        if segs == [self.page_id, "video_reels"]:
            if auth != "page":  # Page Reels accept only the Page's own token
                return self._json(403, {"error": {"code": 200, "type": "OAuthException", "message":
                                                  "(#200) Requires pages_manage_posts permission"}})
            return self._video_reels({k: v.decode() for k, v in form.items()}, path.strip("/").split("/")[0])
        if auth != "system":  # Instagram never accepts the Page token here
            return self._json(400, {"error": {"code": 190}})
        if segs == [self.ig_user_id, "media"]:
            if form.get("media_type") == b"REELS":
                def effect():
                    cid = self._id()
                    self.containers[cid] = {"status": "IN_PROGRESS", "kind": "reel", "caption": form["caption"].decode()}
                    return self._json(200, {"id": cid, "uri": f"https://{RUPLOAD}/ig-api-upload/v24.0/{cid}"})
                return self._behave("ig_reel_container", effect)

            def effect():
                cid = self._id()
                key = urllib.parse.urlsplit(form["image_url"].decode()).path.lstrip("/")
                fetched = self._public(f"/{key}")  # Meta downloads the public URL
                status = self.container_final_status if fetched.status == 200 else "ERROR"
                self.containers[cid] = {"status": status, "kind": "image", "media": fetched.body,
                                        "caption": form["caption"].decode()}
                return self._json(200, {"id": cid})
            return self._behave("ig_container", effect)
        if segs == [self.ig_user_id, "media_publish"]:
            cid = form["creation_id"].decode()

            def effect():
                c = self.containers.get(cid)
                if not c or c["status"] != "FINISHED":
                    return self._json(400, {"error": {"code": 9007}})
                mid = self._id()
                c["status"] = "PUBLISHED"
                self.published.append({"id": mid, "kind": c["kind"], "media": c.get("media"), "caption": c["caption"]})
                return self._json(200, dict({"id": mid}, **self.publish_extra))
            return self._behave("ig_media_publish", effect)
        return self._json(400, {"error": {"code": 100}})

    def _video_reels(self, form: Dict[str, str], version: str) -> HttpResponse:
        self.reel_forms.append(dict(form))
        phase = form.get("upload_phase")
        if phase == "start":
            def effect():
                vid = self._id()
                self.videos[vid] = {"media": None, "upload": "not_started", "processing": "not_started",
                                    "publishing": "not_started", "description": None, "published": False}
                body = {"video_id": vid, "upload_url": f"https://{RUPLOAD}/video-upload/{version}/{vid}"}
                if self.reel_start_response:
                    body = self.reel_start_response(vid)
                return self._json(200, body)
            return self._behave("fb_reel_start", effect)
        if phase == "finish":
            vid = form.get("video_id", "")

            def effect():
                v = self.videos.get(vid)
                if not v or v["processing"] != "complete" or form.get("video_state") != "PUBLISHED":
                    return self._json(400, {"error": {"code": 100}})
                v["publishing"] = self.reel_publish_status
                if self.reel_publish_status == "complete":
                    v.update(published=True, description=form.get("description"))
                    self.published.append({"id": vid, "kind": "fb_reel", "media": v["media"],
                                           "caption": form.get("description")})
                return self._json(200, {"success": self.reel_finish_success})
            return self._behave("fb_reel_finish", effect)
        return self._json(400, {"error": {"code": 100}})

    def _video_get(self, vid: str, query: str) -> HttpResponse:
        if self.reel_status_unavailable:
            return self._json(500, {"error": {"code": 2, "is_transient": True}})
        v = self.videos[vid]
        fields = urllib.parse.parse_qs(query).get("fields", [""])[0].split(",")
        video_status = "error" if "error" in (v["upload"], v["processing"]) else \
            ("ready" if v["processing"] == "complete" else "processing")
        full = {"id": vid,
                "status": {"video_status": video_status, "uploading_phase": {"status": v["upload"]},
                           "processing_phase": {"status": v["processing"]},
                           "publishing_phase": {"status": v["publishing"]}},
                "published": v["published"],
                "description": self.reel_description_override if self.reel_description_override is not None
                else v["description"],
                "permalink_url": f"https://www.facebook.com/reel/{vid}",
                "privacy": {"value": self.reel_privacy}}
        return self._json(200, {k: full[k] for k in ["id"] + fields if k in full})

    def _rupload(self, path, headers, body) -> HttpResponse:
        if path.startswith("/video-upload/"):
            return self._video_upload(path, headers, body)
        cid = path.rstrip("/").split("/")[-1]
        if self._auth_kind(headers.get("authorization", "")) != "system" or not \
                headers.get("authorization", "").startswith("OAuth ") or headers.get("offset") != "0" \
                or headers.get("file_size") != str(len(body)) or cid not in self.containers:
            return self._json(400, {"error": {"code": 100}})

        def effect():
            self.containers[cid].update(media=body, status=self.container_final_status)
            return self._json(200, {"success": True})
        return self._behave("ig_reel_upload", effect)

    def _video_upload(self, path, headers, body) -> HttpResponse:
        segs = path.strip("/").split("/")
        vid = segs[-1] if len(segs) in (2, 3) else ""  # /video-upload/[<version>/]<video-id>, as Meta documents
        if not headers.get("authorization", "").startswith("OAuth ") \
                or self._auth_kind(headers["authorization"]) != "page":
            return self._json(400, {"error": {"code": 190}})  # only the Page's own token, OAuth scheme
        if headers.get("offset") != "0" or headers.get("file_size") != str(len(body)) or vid not in self.videos:
            return self._json(400, {"error": {"code": 100}})

        def effect():
            v = self.videos[vid]
            v.update(media=body, upload="complete", processing=self.reel_processing)
            return self._json(200, {"success": self.reel_upload_success})
        return self._behave("fb_reel_upload", effect)

    # -- R2 -----------------------------------------------------------------
    def _r2(self, method, path, query, headers, body) -> HttpResponse:
        if not headers.get("authorization", "").startswith("AWS4-HMAC-SHA256 Credential="):
            return HttpResponse(403)
        if headers.get("x-amz-content-sha256") != hashlib.sha256(body).hexdigest():
            return HttpResponse(400)
        prefix = f"/{self.bucket}"
        if not path.startswith(prefix):
            return HttpResponse(403)
        key = path[len(prefix) + 1:]
        if method == "PUT":
            if self.fail.pop("r2_put", None):
                return HttpResponse(500)
            self.objects[key] = body
            self.modified[key] = self.clock()
            return HttpResponse(200)
        if method == "DELETE":
            if not self.delete_noop:
                self.objects.pop(key, None)
            return HttpResponse(204)
        if method == "GET" and not key:
            def stamp(k):  # objects injected directly by tests default to year 2000
                return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(self.modified.get(k, 946684800.0)))
            items = "".join(f"<Contents><Key>{k}</Key><LastModified>{stamp(k)}</LastModified></Contents>"
                            for k in sorted(self.objects))
            xml = f'<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">' \
                  f"{items}<IsTruncated>false</IsTruncated></ListBucketResult>"
            return HttpResponse(200, {}, xml.encode())
        return HttpResponse(400)

    def _public(self, path) -> HttpResponse:
        if self.public_status is not None:
            return HttpResponse(self.public_status, {}, b"")
        key = path.lstrip("/")
        if key not in self.objects:
            return HttpResponse(404, {}, b"")
        data = self.objects[key]
        if self.public_corrupt:
            data = data[:-1] + b"\x00"
        return HttpResponse(200, {"content-type": "image/jpeg"}, data)
