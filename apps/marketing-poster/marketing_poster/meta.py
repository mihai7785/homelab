"""Meta Graph API publishing for the fixed FocaLabs Page and Instagram account.

Mutating calls exist only on a GraphClient constructed with
mutations_enabled=True, which only the gated live mode does. No mutating
request is ever retried; an ambiguous response becomes outcome_unknown and
is resolved only through read-only queries or manual reconciliation.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .config import Secret
from .http import Transport, TransportError, encode_multipart
from .r2 import R2Error, TempMediaHost

GRAPH_HOST = "https://graph.facebook.com"
RUPLOAD_PREFIX = "https://rupload.facebook.com/ig-api-upload/"
# Graph error codes that do not prove the request had no effect.
AMBIGUOUS_GRAPH_CODES = {-2, -1, 1, 2, 4, 17, 32, 341, 368, 613}
_ID_RE = re.compile(r"^[0-9]{1,30}$")
_POST_ID_RE = re.compile(r"^[0-9]{1,30}_[0-9]{1,30}$")


class DryRunViolation(Exception):
    """A mutating Meta call was attempted without the live gate."""


class MetaCallError(Exception):
    def __init__(self, stage: str, ambiguous: bool, code: str):
        super().__init__(f"{stage}: {code} ambiguous={ambiguous}")
        self.stage = stage
        self.ambiguous = ambiguous
        self.code = code


class IdentityMismatch(Exception):
    """Meta answered with a different Page/IG identity: fail closed globally."""


class MetaUnavailable(Exception):
    """Identity could not be read (network/transient): do not publish now."""


class RecheckFailed(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class PublishResult:
    state: str  # published | failed | outcome_unknown
    meta_id: Optional[str] = None
    container_id: Optional[str] = None
    permalink: Optional[str] = None
    error: Optional[str] = None
    alerts: List[str] = field(default_factory=list)


class GraphClient:
    def __init__(self, transport: Transport, token: Secret, version: str, *, mutations_enabled: bool):
        self._t = transport
        self._token = token
        self.version = version
        self._mutations_enabled = mutations_enabled

    def _auth(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._token.reveal()}"}

    @staticmethod
    def _decode(resp, stage: str) -> dict:
        try:
            data = json.loads(resp.body.decode("utf-8"))
        except ValueError:
            data = None
        if 200 <= resp.status < 300 and isinstance(data, dict) and "error" not in data:
            return data
        err = data.get("error") if isinstance(data, dict) else None
        code = err.get("code") if isinstance(err, dict) else None
        sub = err.get("error_subcode") if isinstance(err, dict) else None
        transient = bool(err.get("is_transient")) if isinstance(err, dict) else False
        definitive = (400 <= resp.status < 500 and isinstance(code, int)
                      and code not in AMBIGUOUS_GRAPH_CODES and not transient)
        raise MetaCallError(stage, not definitive, f"http{resp.status}/graph{code}/{sub}")

    def get(self, object_id: str, fields: str, stage: str = "read") -> dict:
        url = f"{GRAPH_HOST}/{self.version}/{object_id}?" + urllib.parse.urlencode({"fields": fields})
        try:
            resp = self._t.request("GET", url, self._auth(), None, 30)
        except TransportError as exc:
            raise MetaCallError(stage, True, f"transport/{exc.kind}") from None
        return self._decode(resp, stage)

    def post(self, path: str, form: Dict[str, str], stage: str,
             files: Optional[Dict[str, Tuple[str, bytes, str]]] = None) -> dict:
        if not self._mutations_enabled:
            raise DryRunViolation(stage)
        url = f"{GRAPH_HOST}/{self.version}/{path}"
        if files:
            body, ctype = encode_multipart(form, files)
        else:
            body, ctype = urllib.parse.urlencode(form).encode("utf-8"), "application/x-www-form-urlencoded"
        headers = dict(self._auth(), **{"Content-Type": ctype})
        try:
            resp = self._t.request("POST", url, headers, body, 120)
        except TransportError as exc:
            raise MetaCallError(stage, exc.maybe_sent, f"transport/{exc.kind}") from None
        return self._decode(resp, stage)

    def rupload(self, url: str, data: bytes, stage: str) -> dict:
        if not self._mutations_enabled:
            raise DryRunViolation(stage)
        if not url.startswith(RUPLOAD_PREFIX):
            raise MetaCallError(stage, False, "unexpected_upload_host")
        headers = {"Authorization": f"OAuth {self._token.reveal()}", "offset": "0",
                   "file_size": str(len(data)), "Content-Type": "application/octet-stream"}
        try:
            resp = self._t.request("POST", url, headers, data, 600)
        except TransportError as exc:
            raise MetaCallError(stage, exc.maybe_sent, f"transport/{exc.kind}") from None
        return self._decode(resp, stage)


Guard = Callable[[str], None]
_SAFE_ISSUE_RE = re.compile(r"[^A-Za-z0-9_.:-]")
# Values of caption_add_on_attachment_status treated as clean; anything else is
# ambiguous. Field semantics must be re-verified against Meta docs at the Meta gate.
_CAPTION_STATUS_OK = {"SUCCESS", "ATTACHED"}


def _config_issue(resp: dict) -> Optional[str]:
    """Non-empty config_issue, or a non-success caption attachment status."""
    issue = resp.get("config_issue")
    if issue not in (None, "", [], {}):
        return _SAFE_ISSUE_RE.sub("_", str(issue))[:80]
    caption_status = resp.get("caption_add_on_attachment_status")
    if caption_status not in (None, "") and str(caption_status).upper() not in _CAPTION_STATUS_OK:
        return "caption_status_" + _SAFE_ISSUE_RE.sub("_", str(caption_status))[:60]
    return None


class MetaPublisher:
    def __init__(self, graph: GraphClient, page_id: str, ig_user_id: str, temp_host: Optional[TempMediaHost],
                 audit, *, poll_seconds: float = 5.0, image_polls: int = 24, reel_polls: int = 120,
                 sleep: Callable[[float], None] = time.sleep):
        if not _ID_RE.match(page_id) or not _ID_RE.match(ig_user_id):
            raise ValueError("fixed numeric Page/IG IDs required")
        self.graph = graph
        self.page_id = page_id
        self.ig_user_id = ig_user_id
        self.temp_host = temp_host
        self.audit = audit
        self.poll_seconds = poll_seconds
        self.image_polls = image_polls
        self.reel_polls = reel_polls
        self.sleep = sleep

    # -- read-only ---------------------------------------------------------
    def verify_identity(self) -> None:
        try:
            page = self.graph.get(self.page_id, "id,instagram_business_account", stage="identity")
        except MetaCallError as exc:
            raise MetaUnavailable(f"identity_read_failed:{exc.code}") from None
        ig = page.get("instagram_business_account") or {}
        if page.get("id") != self.page_id or not isinstance(ig, dict) or ig.get("id") != self.ig_user_id:
            raise IdentityMismatch("page_or_instagram_id_mismatch")

    def _status(self, container_id: str) -> Optional[str]:
        try:
            return self.graph.get(container_id, "status_code", stage="container_status").get("status_code")
        except MetaCallError:
            return None

    def _wait_container(self, container_id: str, polls: int) -> Optional[str]:
        status = None
        for i in range(polls):
            status = self._status(container_id)
            if status in ("FINISHED", "ERROR", "EXPIRED", "PUBLISHED"):
                return status
            if i + 1 < polls:
                self.sleep(self.poll_seconds)
        return status

    def _permalink(self, object_id: str, field_name: str) -> Optional[str]:
        try:
            value = self.graph.get(object_id, field_name, stage="permalink").get(field_name)
        except MetaCallError:
            return None
        return value if isinstance(value, str) and value.startswith("https://") else None

    # -- publication -------------------------------------------------------
    def publish(self, attempt_id: str, snap, guard: Guard) -> PublishResult:
        key = (snap.platform, snap.fmt)
        if key == ("facebook", "feed_post"):
            return self._facebook_image(snap, guard)
        if key == ("instagram", "feed_post"):
            return self._instagram_image(attempt_id, snap, guard)
        if key == ("instagram", "reel"):
            return self._instagram_reel(snap, guard)
        return PublishResult("failed", error="unsupported_format")

    @staticmethod
    def _from_error(exc: MetaCallError, **kw) -> PublishResult:
        return PublishResult("outcome_unknown" if exc.ambiguous else "failed",
                             error=f"{exc.stage}:{exc.code}", **kw)

    def _facebook_image(self, snap, guard: Guard) -> PublishResult:
        guard("meta_first_mutation")
        try:
            resp = self.graph.post(f"{self.page_id}/photos", {"caption": snap.caption, "published": "true"},
                                   stage="fb_photo", files={"source": (snap.media_file, snap.media, snap.media_mime)})
        except MetaCallError as exc:
            return self._from_error(exc)
        photo_id, post_id = resp.get("id"), resp.get("post_id")
        if not isinstance(photo_id, str) or not _ID_RE.match(photo_id):
            return PublishResult("outcome_unknown", error="fb_photo:unparseable_success")
        if post_id is not None and (not isinstance(post_id, str) or not _POST_ID_RE.match(post_id)
                                    or not post_id.startswith(self.page_id + "_")):
            return PublishResult("outcome_unknown", meta_id=str(post_id)[:64], error="fb_photo:unexpected_page")
        object_id = post_id or photo_id
        try:
            check = self.graph.get(object_id, "permalink_url,is_published", stage="fb_readback")
        except MetaCallError:
            return PublishResult("published", meta_id=object_id, error=None,
                                 alerts=["Facebook read-back indisponibil; ID primit."])
        if check.get("is_published") is False:
            return PublishResult("outcome_unknown", meta_id=object_id, error="fb_readback:not_published")
        link = check.get("permalink_url")
        return PublishResult("published", meta_id=object_id,
                             permalink=link if isinstance(link, str) and link.startswith("https://") else None)

    def _media_publish(self, container_id: str, guard: Guard, on_definitive_fail, on_ambiguous,
                       on_published) -> PublishResult:
        guard("media_publish")
        try:
            resp = self.graph.post(f"{self.ig_user_id}/media_publish", {"creation_id": container_id},
                                   stage="ig_media_publish")
        except MetaCallError as exc:
            # Never re-POST. Resolve read-only through the container status,
            # even after an apparently definitive error.
            status = self._status(container_id)
            if status == "PUBLISHED":
                alerts = on_published()
                if not exc.ambiguous:
                    # Error response yet published: contradictory, needs a human.
                    return PublishResult("outcome_unknown", container_id=container_id,
                                         error=f"contradictory:{exc.stage}:{exc.code}", alerts=alerts)
                return PublishResult("published", container_id=container_id,
                                     error="resolved_by_container_status", alerts=alerts)
            if not exc.ambiguous and status is not None:
                alerts = on_definitive_fail() or []
                return self._from_error(exc, container_id=container_id, alerts=alerts)
            on_ambiguous()
            return PublishResult("outcome_unknown", container_id=container_id,
                                 error=f"{exc.stage}:{exc.code}")
        media_id = resp.get("id")
        if not isinstance(media_id, str) or not _ID_RE.match(media_id):
            on_ambiguous()
            return PublishResult("outcome_unknown", container_id=container_id, error="ig_media_publish:unparseable")
        # The ID proves something was published (ingest confirmed, so the temporary
        # media can go) but a configuration issue such as CAPTION_NOT_ATTACHED means
        # it is not provably the approved caption: keep the ID, never retry, human check.
        issue = _config_issue(resp)
        alerts = on_published() or []
        if issue:
            return PublishResult("outcome_unknown", meta_id=media_id, container_id=container_id,
                                 permalink=self._permalink(media_id, "permalink"),
                                 error=f"ig_media_publish:config_issue:{issue}",
                                 alerts=alerts + [f"Instagram a publicat media {media_id}, dar a raportat "
                                                  f"config_issue={issue}; caption-ul aprobat nu este confirmat. "
                                                  "Verificare manuală, fără retry."])
        return PublishResult("published", meta_id=media_id, container_id=container_id,
                             permalink=self._permalink(media_id, "permalink"), alerts=alerts)

    def _instagram_image(self, attempt_id: str, snap, guard: Guard) -> PublishResult:
        host = self.temp_host
        if host is None:
            return PublishResult("failed", error="r2_not_configured")
        if snap.media_mime != "image/jpeg":
            return PublishResult("failed", error="instagram_requires_jpeg")
        guard("r2_upload")  # the public URL is itself exposure: only after the recheck
        try:
            staged = host.stage(attempt_id, snap.media)
        except R2Error as exc:
            return PublishResult("failed", error=f"r2:{exc.code}",
                                 alerts=[f"R2/r2.dev a eșuat ({exc.code}); nu s-a apelat Meta, fără fallback."])

        def cleanup(reason: str) -> List[str]:
            if host.remove(staged.key, reason):
                return []
            return ["Obiectul R2 temporar nu a putut fi confirmat șters (GET public != 404); curățarea reîncearcă."]

        try:
            guard("meta_first_mutation")
        except Exception:
            cleanup("recheck_failed")  # no Meta call yet: the object must go
            raise
        try:
            resp = self.graph.post(f"{self.ig_user_id}/media", {"image_url": staged.url, "caption": snap.caption},
                                   stage="ig_container")
        except Exception as exc:  # noqa: BLE001
            if not isinstance(exc, MetaCallError):
                host.retain(staged.key, "container_unexpected_error")
                raise

            if exc.ambiguous:
                host.retain(staged.key, "container_ambiguous")
                return self._from_error(exc, alerts=["Obiect R2 păstrat până la reconciliere/curățare."])
            return self._from_error(exc, alerts=cleanup("container_rejected"))
        container_id = resp.get("id")
        if not isinstance(container_id, str) or not _ID_RE.match(container_id):
            host.retain(staged.key, "container_unparseable")
            return PublishResult("outcome_unknown", error="ig_container:unparseable")
        status = self._wait_container(container_id, self.image_polls)
        if status == "PUBLISHED":
            host.retain(staged.key, "container_unexpectedly_published")
            return PublishResult("outcome_unknown", container_id=container_id, error="ig_container:already_published")
        if status in ("ERROR", "EXPIRED"):
            # Terminal on Meta's side: it is no longer fetching the URL.
            return PublishResult("failed", container_id=container_id, error=f"ig_container:status_{status}",
                                 alerts=cleanup(f"container_{status}"))
        if status != "FINISHED":
            # Still IN_PROGRESS (or unreadable): Meta may still be fetching. Keep the
            # object for the bounded ambiguous-retention policy; human reconciliation.
            host.retain(staged.key, "container_not_terminal")
            return PublishResult("outcome_unknown", container_id=container_id,
                                 error=f"ig_container:status_{status}",
                                 alerts=["Container Instagram neterminat; obiect R2 păstrat până la "
                                         "reconciliere sau expirarea politicii de retenție."])
        try:
            return self._media_publish(
                container_id, guard,
                on_definitive_fail=lambda: cleanup("publish_rejected"),
                on_ambiguous=lambda: host.retain(staged.key, "publish_ambiguous"),
                on_published=lambda: cleanup("instagram_published"))
        except Exception:
            # Guard refusal before media_publish, or an unexpected error after the
            # container is FINISHED (Meta already ingested the image): remove it.
            cleanup("aborted_after_container")
            raise

    def _instagram_reel(self, snap, guard: Guard) -> PublishResult:
        if snap.media_mime != "video/mp4":
            return PublishResult("failed", error="reel_requires_mp4")
        guard("meta_first_mutation")
        try:
            resp = self.graph.post(f"{self.ig_user_id}/media",
                                   {"media_type": "REELS", "upload_type": "resumable", "caption": snap.caption},
                                   stage="ig_reel_container")
        except MetaCallError as exc:
            return self._from_error(exc)
        container_id = resp.get("id")
        if not isinstance(container_id, str) or not _ID_RE.match(container_id):
            return PublishResult("outcome_unknown", error="ig_reel_container:unparseable")
        uri = resp.get("uri")
        expected = f"{RUPLOAD_PREFIX}{self.graph.version}/{container_id}"
        upload_url = uri if isinstance(uri, str) and uri.startswith(RUPLOAD_PREFIX) else expected
        try:
            up = self.graph.rupload(upload_url, snap.media, stage="ig_reel_upload")
        except MetaCallError as exc:
            return self._from_error(exc, container_id=container_id)
        if up.get("success") is not True:
            return PublishResult("outcome_unknown", container_id=container_id, error="ig_reel_upload:no_success")
        status = self._wait_container(container_id, self.reel_polls)
        if status != "FINISHED":
            state = "failed" if status in ("ERROR", "EXPIRED") else "outcome_unknown"
            return PublishResult(state, container_id=container_id, error=f"ig_reel_container:status_{status}")
        return self._media_publish(container_id, guard, on_definitive_fail=lambda: None,
                                   on_ambiguous=lambda: None, on_published=lambda: [])
