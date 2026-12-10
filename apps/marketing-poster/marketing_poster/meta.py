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
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .config import Secret
from .http import Transport, TransportError, encode_multipart
from .r2 import R2Error, TempMediaHost

GRAPH_HOST = "https://graph.facebook.com"
RUPLOAD_PREFIX = "https://rupload.facebook.com/ig-api-upload/"
FB_VIDEO_UPLOAD_HOST = "rupload.facebook.com"
FB_VIDEO_UPLOAD_PREFIX = f"https://{FB_VIDEO_UPLOAD_HOST}/video-upload/"
_GRAPH_VERSION_RE = re.compile(r"v[0-9]{1,3}\.[0-9]{1,3}")  # fullmatch only
_FB_VIDEO_UPLOAD_TAIL_RE = re.compile(r"(?:v[0-9]{1,3}\.[0-9]{1,3}/)?[0-9]{1,30}")  # fullmatch only
# Graph error codes that do not prove the request had no effect.
AMBIGUOUS_GRAPH_CODES = {-2, -1, 1, 2, 4, 17, 32, 341, 368, 613}
_ID_RE = re.compile(r"^[0-9]{1,30}$")
_POST_ID_RE = re.compile(r"^[0-9]{1,30}_[0-9]{1,30}$")


class DryRunViolation(Exception):
    """A mutating Meta call was attempted without the live gate."""


MAX_GRAPH_MESSAGE = 200
_MAX_RAW_MESSAGE = 1000
_REDACTED_MESSAGE = "[redacted]"
# Applied in order to Meta's error.message before it is formatted anywhere.
_MESSAGE_REDACTIONS = [
    (re.compile(r"(?i)\b(?:https?://|www\.)\S+"), "[url]"),
    (re.compile(r"(?i)\bauthorization\b[\"']?\s*[:=]\s*[\"']?(?:(?:bearer|oauth|basic)\s+)?[^\s\"',;&]+"),
     "[REDACTED]"),
    (re.compile(r"(?i)\bbearer\b\s*[:=]?\s*[^\s\"',;&]+"), "[REDACTED]"),
    (re.compile(r"(?i)\boauth\s+(?=\S*\d|\S{12,})[^\s\"',;&]+"), "OAuth [REDACTED]"),
    (re.compile(r"(?i)[\"']?\b(?:access_token|refresh_token|fb_exchange_token|client_secret|app_secret|appsecret"
                r"|appsecret_proof|secret|password|passwd|api_key)\b[\"']?\s*[=:]\s*[\"']?[^\s\"'&,;}]*[\"']?"),
     "[REDACTED]"),
    (re.compile(r"(?i)\b(?:token|code|key|signature|sig)\s*=\s*[^\s\"'&,;}]*"), "[REDACTED]"),
    # A credential-ish word followed by a value containing a digit, with or without ":".
    (re.compile(r"(?i)\b(token|code|key|secret|signature|sig|password|passwd)\b\s*:?\s*(?=[^\s\"',;]*\d)"
                r"[^\s\"',;&]+"), r"\1 [REDACTED]"),
    (re.compile(r"\bEA[A-Za-z0-9]{10,}"), "[REDACTED]"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[email]"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "[ip]"),
    (re.compile(r"(?i)\b(?:[0-9a-f]{1,4}:){3,7}[0-9a-f]{1,4}\b|[0-9a-f]{0,4}::[0-9a-f:]*"), "[ip]"),
    (re.compile(r"\+?\d[\d\s()./-]{5,}\d"), "[number]"),
    (re.compile(r"(?i)\b[0-9a-f]{16,}\b"), "[REDACTED]"),
    (re.compile(r"(?=[A-Za-z0-9_+/=-]*[0-9])(?=[A-Za-z0-9_+/=-]*[A-Za-z])[A-Za-z0-9_+/=-]{20,}"), "[REDACTED]"),
    (re.compile(r"[A-Za-z0-9_+/=-]{32,}"), "[REDACTED]"),
]
_MESSAGE_PUNCTUATION = set(" .,:;()#'\"!?/-_[]")
# Word policy: only generic Graph/permission vocabulary is kept verbatim. Every other
# word (people, businesses, places, localized or free-form text) becomes [redacted].
# A message that does not open with known wording, or has more unknown than known
# words, is not a recognized Graph message and is replaced entirely.
_SAFE_WORDS = frozenset("""
a about access account action actions after again allowed already an and any api app application are as
at attempted authorized be because been before belongs both business but by call calls can cannot can't
change changed could data deemed deleted denied developer does doesn't don't download due duplicate
error exceeded exist exists expired facebook failed fatal fetched field fields file for format from
graph has have id if image in instagram invalid is isn't it later limit loaded made malformed media
me message method missing more must no not oauth object occurred of on only operation or otherwise page
pages param
parameter parse permission permissions photo please post posting posts publish published publishing
rate reached read ready reason reasons reduce request requested requests required requires retry
security server service session size support supported temporarily the then this time to token too
try type unavailable unexpected unknown unsupported upload uri url user validating video wait was were
when with you you're your
jan feb mar apr jun jul aug sep oct nov dec january february march september october november december mon tue wed thu fri sat sun monday tuesday wednesday thursday friday saturday
sunday pst pdt utc gmt
""".split())
_SAFE_SCOPES = frozenset("""
pages_manage_posts pages_read_engagement pages_show_list pages_manage_metadata pages_read_user_content
pages_manage_engagement instagram_basic instagram_content_publish instagram_manage_comments
instagram_manage_insights business_management publish_video public_profile read_insights
""".split())
_PLACEHOLDERS = frozenset({"[url]", "[REDACTED]", "[email]", "[ip]", "[number]", _REDACTED_MESSAGE})
# Graph codes like (#613), short numbers and clock times; longer numbers are not kept.
_SAFE_NUMBER_RE = re.compile(r"^(?:#\d{1,6}|\d{1,4}|\d{1,2}:\d{2}(?::\d{2})?)$")
_WORD_EDGES = ".,:;!?'\"()"


def _word_kind(word: str) -> str:
    """'known' (generic vocabulary), 'neutral' (number/placeholder/punctuation) or 'unknown'."""
    core = word.strip(_WORD_EDGES)
    if core in _PLACEHOLDERS:
        return "neutral"
    core = core.strip("[]").strip(_WORD_EDGES)
    kinds = set()
    for part in re.split(r"[-/]", core):
        if not part or _SAFE_NUMBER_RE.match(part):
            kinds.add("neutral")
        elif part.lower() in _SAFE_WORDS or part.lower() in _SAFE_SCOPES:
            kinds.add("known")
        else:
            return "unknown"
    return "known" if "known" in kinds else "neutral"


def _apply_word_policy(text: str) -> str:
    out: List[str] = []
    known = unknown = 0
    for word in text.split(" "):
        kind = _word_kind(word)
        if kind == "unknown" and not known:
            return _REDACTED_MESSAGE
        if kind == "unknown":
            unknown += 1
            if not out or out[-1] != _REDACTED_MESSAGE:
                out.append(_REDACTED_MESSAGE)
            continue
        known += kind == "known"
        out.append(word)
    if not known or unknown > known:
        return _REDACTED_MESSAGE
    return " ".join(out)


def sanitize_graph_message(raw) -> Optional[str]:
    """Meta's error.message made safe to log, store and show; never the raw text.

    Tokens, credentials, URLs, emails and long numbers are redacted. Anything
    left outside a plain-text alphabet is uncertain, so the whole message is
    replaced by a fixed placeholder rather than partially kept. Finally only
    allowlisted generic wording survives (see _apply_word_policy).
    """
    if not isinstance(raw, str):
        return None
    if len(raw) > _MAX_RAW_MESSAGE:
        return _REDACTED_MESSAGE
    # NFKC folds fullwidth/compatibility forms to ASCII; invisible characters are
    # dropped (not spaced) so they cannot split a token into unredacted pieces.
    text = unicodedata.normalize("NFKC", raw)
    text = "".join(" " if ch.isspace() else ch for ch in text if ch.isspace()
                   or not unicodedata.category(ch).startswith("C"))
    text = " ".join(text.split())
    for pattern, replacement in _MESSAGE_REDACTIONS:
        text = pattern.sub(replacement, text)
    if not text:
        return None
    if any(not (ch.isalnum() or ch in _MESSAGE_PUNCTUATION) for ch in text):
        return _REDACTED_MESSAGE
    return _apply_word_policy(text)[:MAX_GRAPH_MESSAGE].rstrip() or None


class MetaCallError(Exception):
    def __init__(self, stage: str, ambiguous: bool, code: str, message: Optional[str] = None):
        super().__init__(f"{stage}: {code} ambiguous={ambiguous}")
        self.stage = stage
        self.ambiguous = ambiguous
        self.code = code
        self.message = message  # already sanitized; kept out of str()/repr()

    @property
    def diag(self) -> str:
        return f"{self.code} msg={self.message}" if self.message else self.code


class PageTokenUnavailable(Exception):
    """The configured Page's own token could not be derived and verified: no Facebook mutation."""

    def __init__(self, code: str):
        super().__init__(code)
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

    def with_token(self, token: Secret) -> "GraphClient":
        """Same transport, version and gate, another bearer (kept in memory only)."""
        return GraphClient(self._t, token, self.version, mutations_enabled=self._mutations_enabled)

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
        if not isinstance(err, dict):
            err = {}

        def integer(value):
            return value if isinstance(value, int) and not isinstance(value, bool) else None
        code, sub = integer(err.get("code")), integer(err.get("error_subcode"))
        transient = bool(err.get("is_transient"))
        definitive = (400 <= resp.status < 500 and code is not None
                      and code not in AMBIGUOUS_GRAPH_CODES and not transient)
        raise MetaCallError(stage, not definitive, f"http{resp.status}/graph{code}/{sub}",
                            message=sanitize_graph_message(err.get("message")))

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

    def rupload(self, url: str, data: bytes, stage: str, prefix: str = RUPLOAD_PREFIX) -> dict:
        if not self._mutations_enabled:
            raise DryRunViolation(stage)
        if prefix not in (RUPLOAD_PREFIX, FB_VIDEO_UPLOAD_PREFIX) or not url.startswith(prefix):
            raise MetaCallError(stage, False, "unexpected_upload_host")
        if prefix == FB_VIDEO_UPLOAD_PREFIX and not _FB_VIDEO_UPLOAD_TAIL_RE.fullmatch(url[len(prefix):]):
            # Defence in depth behind FacebookReel's exact match: no query, fragment or extra segment.
            raise MetaCallError(stage, False, "unexpected_upload_path")
        headers = {"Authorization": f"OAuth {self._token.reveal()}", "offset": "0",
                   "file_size": str(len(data)), "Content-Type": "application/octet-stream"}
        try:
            resp = self._t.request("POST", url, headers, data, 600)
        except TransportError as exc:
            raise MetaCallError(stage, exc.maybe_sent, f"transport/{exc.kind}") from None
        return self._decode(resp, stage)


Guard = Callable[[str], None]
Progress = Callable[[str, str], None]  # (provider object ID, phase) -> durable ledger note
_SAFE_ISSUE_RE = re.compile(r"[^A-Za-z0-9_.:-]")
_PAGE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{1,2048}$")
PAGE_PUBLISH_TASK = "CREATE_CONTENT"
# Values of caption_add_on_attachment_status treated as clean; anything else is
# ambiguous. Field semantics must be re-verified against Meta docs at the Meta gate.
_CAPTION_STATUS_OK = {"SUCCESS", "ATTACHED"}


def fb_reel_upload_url_form(url, version: str, video_id: str) -> Optional[str]:
    """"unversioned"/"versioned" when `url` is byte-for-byte one of the two forms in Meta's Reels guide, else None.

    Exact string equality only, never parsing or normalisation: another scheme, host, casing, userinfo, port,
    query/fragment (even empty), encoding, trailing slash, version or video ID is rejected, never repaired."""
    if not isinstance(url, str) or not _GRAPH_VERSION_RE.fullmatch(version) or not _ID_RE.fullmatch(video_id):
        return None
    if url == f"{FB_VIDEO_UPLOAD_PREFIX}{video_id}":
        return "unversioned"
    if url == f"{FB_VIDEO_UPLOAD_PREFIX}{version}/{video_id}":
        return "versioned"
    return None


# Fixed, ordered rejection reasons; no URL text is audited (the path only as a masked, closed-vocabulary shape).
_FB_UPLOAD_URL_REASONS = ("scheme", "userinfo", "port", "host", "path", "query", "fragment",
                          "control_or_space", "non_ascii", "unparseable")
_C0_OR_SPACE = "".join(map(chr, range(0x21)))
# Path shape: structural literals survive (after digit masking), every other segment is a fixed token.
_SHAPE_MAX_URL = 2048
_SHAPE_MAX_PATH = 512
_SHAPE_MAX_SEGMENTS = 16
_SHAPE_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SHAPE_DIGITS_RE = re.compile(r"[0-9]+")
_SHAPE_LITERALS = frozenset({"<n>", "v<n>.<n>", "v<n>", "<n>.<n>", ".", "..", "video-upload", "ig-api-upload",
                             "upload", "uploads", "rupload", "video", "videos", "reel", "reels", "video_reels"})


def _path_shape_segment(seg: str) -> str:
    if seg == "":
        return ""
    if "%" in seg:
        return "<pct>"  # never decoded
    if not _SHAPE_SEGMENT_RE.fullmatch(seg):
        return "<seg>"
    masked = _SHAPE_DIGITS_RE.sub("<n>", seg)
    return masked if masked in _SHAPE_LITERALS else "<seg>"


def fb_reel_upload_url_path_shape(url) -> str:
    """Bounded, digit-masked shape of the URL path, e.g. `/video-upload/<n>/<n>`; diagnostic only.

    Query, fragment, scheme, userinfo, host and port are dropped. Every ASCII digit run becomes `<n>`; a segment
    with a percent escape becomes `<pct>`; any segment that is not a known structural literal becomes `<seg>`, so
    no ID, token or free text survives. Malformed input yields one fixed `<label>` for the whole path."""
    if not isinstance(url, str):
        return "<not_string>"
    if len(url) > _SHAPE_MAX_URL:
        return "<too_long>"
    # Checked on the raw string: urlsplit silently drops tab/CR/LF and leading C0, which could forge a literal.
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        return "<control>"
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        return "<unparseable>"
    if not path:
        return "<empty>"
    if len(path) > _SHAPE_MAX_PATH:
        return "<too_long>"
    if not path.isascii():
        return "<non_ascii>"
    segments = path.split("/")
    if len(segments) > _SHAPE_MAX_SEGMENTS + 1:  # the leading "/" yields one empty first segment
        return "<too_many_segments>"
    return "/".join(_path_shape_segment(s) for s in segments)


def fb_reel_upload_url_audit(url, version: str, video_id: str) -> Dict[str, str]:
    """Fixed diagnostic labels for a returned upload URL: domain class, path form, path shape and rejection reasons.

    Diagnostic only; `fb_reel_upload_url_form` alone decides acceptance. Values come from fixed vocabularies so
    no host, userinfo, port, query, fragment or video ID from the response is ever copied; the path appears only
    as `fb_reel_upload_url_path_shape`, with digits masked and unknown segments redacted."""
    labels = _fb_reel_upload_url_labels(url, version, video_id)
    labels["path_shape"] = fb_reel_upload_url_path_shape(url)
    return labels


def _fb_reel_upload_url_labels(url, version: str, video_id: str) -> Dict[str, str]:
    if not isinstance(url, str):
        return {"host": "not_string", "path_form": "missing", "reasons": "not_string"}
    form = fb_reel_upload_url_form(url, version, video_id)
    if form is not None:
        return {"host": FB_VIDEO_UPLOAD_HOST, "path_form": form, "reasons": "none"}
    flags = set()
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        flags.add("control_or_space")
    if not url.isascii():
        flags.add("non_ascii")
    if "?" in url:
        flags.add("query")
    if "#" in url:
        flags.add("fragment")
    if not url.lstrip(_C0_OR_SPACE).startswith("https://"):
        flags.add("scheme")
    try:
        # No `.port` access: a bad port is flagged below without discarding the host and path labels.
        parts = urllib.parse.urlsplit(url)
        hostname = parts.hostname or ""
    except ValueError:
        flags.add("unparseable")
        return {"host": "unparseable", "path_form": "other_path",
                "reasons": ",".join(r for r in _FB_UPLOAD_URL_REASONS if r in flags)}
    hostport = parts.netloc.rpartition("@")[2]
    if "@" in parts.netloc:
        flags.add("userinfo")
    if ":" in hostport.rpartition("]")[2]:
        flags.add("port")
    if hostport.partition(":")[0] != FB_VIDEO_UPLOAD_HOST:
        flags.add("host")  # any byte difference, including case or a trailing dot
    if not hostname:
        host = "no_host"
    elif hostname in (FB_VIDEO_UPLOAD_HOST, "graph.facebook.com"):
        host = hostname
    elif hostname == "facebook.com" or hostname.endswith(".facebook.com"):
        host = "other_facebook_com"
    else:
        host = "other_host"
    path_form = "other_path"
    if _GRAPH_VERSION_RE.fullmatch(version) and _ID_RE.fullmatch(video_id):
        if parts.path == f"/video-upload/{video_id}":
            path_form = "unversioned"
        elif parts.path == f"/video-upload/{version}/{video_id}":
            path_form = "versioned"
    if path_form == "other_path":
        flags.add("path")
    reasons = ",".join(r for r in _FB_UPLOAD_URL_REASONS if r in flags) or "other"
    return {"host": host, "path_form": path_form, "reasons": reasons}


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
                 fb_publish_polls: int = 24, sleep: Callable[[float], None] = time.sleep):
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
        self.fb_publish_polls = fb_publish_polls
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

    def _page_graph(self) -> GraphClient:
        """Read-only: the configured Page's own token, derived from the system user's.

        Exactly one /me/accounts entry with the configured ID, a well-formed token
        and CREATE_CONTENT, on an unpaginated answer (a further page could hide a
        duplicate); then /me with that token must be the Page itself. The token
        lives only in the returned client, never in a URL, error or result.
        """
        try:
            resp = self.graph.get("me/accounts", "id,access_token,tasks", stage="fb_page_accounts")
        except MetaCallError as exc:
            raise PageTokenUnavailable(f"accounts_unavailable:{exc.diag}") from None
        data, paging = resp.get("data"), resp.get("paging")
        if not isinstance(data, list) or (paging is not None and not isinstance(paging, dict)):
            raise PageTokenUnavailable("accounts_malformed")
        if paging and paging.get("next"):
            raise PageTokenUnavailable("accounts_paginated")
        matches = [e for e in data if isinstance(e, dict) and e.get("id") == self.page_id]
        if not matches:
            raise PageTokenUnavailable("page_not_found")
        if len(matches) > 1:
            raise PageTokenUnavailable("page_duplicate")
        token, tasks = matches[0].get("access_token"), matches[0].get("tasks")
        if not isinstance(token, str) or not _PAGE_TOKEN_RE.match(token):
            raise PageTokenUnavailable("page_token_invalid")
        if not isinstance(tasks, list) or PAGE_PUBLISH_TASK not in tasks:
            raise PageTokenUnavailable("page_task_missing")
        page_graph = self.graph.with_token(Secret(token))
        try:
            me = page_graph.get("me", "id", stage="fb_page_identity")
        except MetaCallError as exc:
            raise PageTokenUnavailable(f"page_identity_unavailable:{exc.diag}") from None
        if me.get("id") != self.page_id:
            raise PageTokenUnavailable("page_identity_mismatch")
        return page_graph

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
    def publish(self, attempt_id: str, snap, guard: Guard, progress: Optional[Progress] = None) -> PublishResult:
        key = (snap.platform, snap.fmt)
        if key == ("facebook", "feed_post"):
            return self._facebook_image(snap, guard)
        if key == ("facebook", "reel"):
            if progress is None:
                return PublishResult("failed", error="fb_reel:no_progress_ledger")
            return FacebookReel(self, snap, guard, progress).run()
        if key == ("instagram", "feed_post"):
            return self._instagram_image(attempt_id, snap, guard)
        if key == ("instagram", "reel"):
            return self._instagram_reel(snap, guard)
        return PublishResult("failed", error="unsupported_format")

    @staticmethod
    def _from_error(exc: MetaCallError, **kw) -> PublishResult:
        return PublishResult("outcome_unknown" if exc.ambiguous else "failed",
                             error=f"{exc.stage}:{exc.diag}", **kw)

    def _facebook_image(self, snap, guard: Guard) -> PublishResult:
        # Read-only and before the guard: a failure here leaves no Meta mutation.
        try:
            page_graph = self._page_graph()
        except PageTokenUnavailable as exc:
            return PublishResult("failed", error=f"fb_page_token:{exc.code}")
        guard("meta_first_mutation")
        try:
            resp = page_graph.post(f"{self.page_id}/photos", {"caption": snap.caption, "published": "true"},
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
            check = page_graph.get(object_id, "permalink_url,is_published", stage="fb_readback")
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
                                         error=f"contradictory:{exc.stage}:{exc.diag}", alerts=alerts)
                return PublishResult("published", container_id=container_id,
                                     error="resolved_by_container_status", alerts=alerts)
            if not exc.ambiguous and status is not None:
                alerts = on_definitive_fail() or []
                return self._from_error(exc, container_id=container_id, alerts=alerts)
            on_ambiguous()
            return PublishResult("outcome_unknown", container_id=container_id,
                                 error=f"{exc.stage}:{exc.diag}")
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


def _phase_status(status: dict, phase: str) -> Optional[str]:
    value = status.get(phase)
    if isinstance(value, dict) and isinstance(value.get("status"), str):
        return value["status"]
    return None


class FacebookReel:
    """One Facebook Page Reel: start -> direct binary upload -> processing ->
    finish (exactly once) -> read-back. Each provider ID/phase is persisted
    through `progress` before the next mutation. Nothing is ever re-sent: once
    a request may have reached Meta, an unproven outcome is outcome_unknown.

    Every Reel request (start, upload, status, finish, read-back) uses only the
    configured Page's own token from MetaPublisher._page_graph; the system-user
    client (Instagram, identity checks) is never used for the Page here."""

    STATUS_FIELDS = "status"
    READBACK_FIELDS = "status,published,description,permalink_url,privacy"

    def __init__(self, publisher: MetaPublisher, snap, guard: Guard, progress: Progress):
        self.p = publisher
        self.graph: Optional[GraphClient] = None  # the Page token client, set by run() before any mutation
        self.snap = snap
        self.guard = guard
        self.progress = progress
        self.video_id: Optional[str] = None

    def _result(self, state: str, error: Optional[str] = None, **kw) -> PublishResult:
        return PublishResult(state, container_id=self.video_id, error=error, **kw)

    def _unknown(self, error: str, **kw) -> PublishResult:
        return self._result("outcome_unknown", error, **kw)

    def _note(self, phase: str) -> Optional[PublishResult]:
        try:
            self.progress(self.video_id, phase)
        except Exception as exc:  # noqa: BLE001 - cannot persist: stop before any further mutation
            return self._unknown(f"fb_reel_{phase}:ledger_{type(exc).__name__}")
        self.p.audit.event("fb_reel_progress", phase=phase, video_id=self.video_id)
        return None

    def _status(self, fields: str = STATUS_FIELDS) -> Optional[dict]:
        try:
            return self.graph.get(self.video_id, fields, stage="fb_reel_status")
        except MetaCallError:
            return None

    def run(self) -> PublishResult:
        if self.snap.media_mime != "video/mp4":
            return PublishResult("failed", error="reel_requires_mp4")
        # Read-only and before the guard: without a verified Page token there is no Meta mutation.
        try:
            self.graph = self.p._page_graph()
        except PageTokenUnavailable as exc:
            return PublishResult("failed", error=f"fb_page_token:{exc.code}")
        self.guard("meta_first_mutation")
        try:
            resp = self.graph.post(f"{self.p.page_id}/video_reels", {"upload_phase": "start"},
                                   stage="fb_reel_start")
        except MetaCallError as exc:
            # A definitive start rejection created nothing; anything else is unknown.
            return self.p._from_error(exc)
        video_id = resp.get("video_id")
        if not isinstance(video_id, str) or not _ID_RE.match(video_id):
            return self._unknown("fb_reel_start:unparseable")
        self.video_id = video_id
        stop = self._note("started")
        if stop:
            return stop
        upload_url = resp.get("upload_url")
        path_form = fb_reel_upload_url_form(upload_url, self.graph.version, video_id)
        # Only fixed labels and the digit-masked path shape are audited: never the URL, its query or the video ID.
        missing = "upload_url" not in resp
        labels = ({"host": "missing", "path_form": "missing", "path_shape": "<missing>", "reasons": "missing"}
                  if missing
                  else fb_reel_upload_url_audit(upload_url, self.graph.version, video_id))
        self.p.audit.event("fb_reel_upload_url", **labels)
        if path_form is None:
            return self._unknown("fb_reel_start:missing_upload_url" if missing
                                 else "fb_reel_start:unexpected_upload_url")
        try:
            # The returned URL verbatim: it is byte-equal to one of the two documented forms.
            up = self.graph.rupload(upload_url, self.snap.media, stage="fb_reel_upload",
                                    prefix=FB_VIDEO_UPLOAD_PREFIX)
        except MetaCallError as exc:
            # Without `finish` nothing is published, but an uncertain upload is never resumed blindly.
            return self._result("outcome_unknown" if exc.ambiguous else "failed", f"{exc.stage}:{exc.diag}")
        if up.get("success") is not True:
            return self._unknown("fb_reel_upload:no_success")
        stop = self._note("uploaded")
        if stop:
            return stop
        processed = self._wait_processed()
        if processed is not None:
            return processed
        try:
            self.guard("fb_reel_finish")
        except RecheckFailed as exc:
            # finish never sent: nothing can be published; keep the uploaded video ID visible.
            return self._result("failed", "recheck:" + exc.code)
        stop = self._note("finish_sent")
        if stop:
            return stop
        return self._finish()

    def _wait_processed(self) -> Optional[PublishResult]:
        """None when upload and processing are confirmed complete and nothing is published yet."""
        status = None
        for i in range(self.p.reel_polls):
            data = self._status()
            status = data.get("status") if isinstance(data, dict) else None
            if isinstance(status, dict):
                upload = _phase_status(status, "uploading_phase")
                processing = _phase_status(status, "processing_phase")
                publishing = _phase_status(status, "publishing_phase")
                if publishing not in (None, "not_started"):
                    return self._unknown(f"fb_reel_status:publishing_before_finish_{publishing}"[:80])
                if "error" in (upload, processing) or status.get("video_status") == "error":
                    # Meta rejected the upload/processing and `finish` was never sent.
                    return self._result("failed", "fb_reel_status:processing_error")
                if upload == "complete" and processing == "complete":
                    return None
            if i + 1 < self.p.reel_polls:
                self.p.sleep(self.p.poll_seconds)
        return self._unknown("fb_reel_status:not_ready" if isinstance(status, dict) else "fb_reel_status:unreadable")

    def _finish(self) -> PublishResult:
        form = {"upload_phase": "finish", "video_id": self.video_id, "video_state": "PUBLISHED",
                "description": self.snap.caption}
        try:
            resp = self.graph.post(f"{self.p.page_id}/video_reels", form, stage="fb_reel_finish")
        except MetaCallError as exc:
            # Never re-POST. Resolve read-only.
            proof = self._readback()
            if proof.state == "published":
                if not exc.ambiguous:
                    return self._unknown(f"contradictory:{exc.stage}:{exc.diag}", meta_id=self.video_id,
                                         permalink=proof.permalink)
                proof.error = "resolved_by_readback"
                return proof
            # Publishing is asynchronous: once `finish` may have reached Meta, an error
            # (even a definitive one) cannot prove the Reel will never appear.
            return self._unknown(f"{exc.stage}:{exc.diag}")
        if resp.get("success") is not True:
            return self._unknown("fb_reel_finish:no_success", meta_id=self.video_id)
        return self._readback()

    def _readback(self) -> PublishResult:
        """published only with positive proof of the exact approved caption, public and complete."""
        data = None
        for i in range(self.p.fb_publish_polls):
            data = self._status(self.READBACK_FIELDS)
            status = data.get("status") if isinstance(data, dict) else None
            phase = _phase_status(status, "publishing_phase") if isinstance(status, dict) else None
            if phase == "complete" or phase == "error":
                break
            if i + 1 < self.p.fb_publish_polls:
                self.p.sleep(self.p.poll_seconds)
        if not isinstance(data, dict) or not isinstance(data.get("status"), dict):
            return self._unknown("fb_reel_readback:unavailable", meta_id=self.video_id)
        phase = _phase_status(data["status"], "publishing_phase")
        if phase != "complete":
            return self._unknown(f"fb_reel_readback:publishing_{phase}"[:80], meta_id=self.video_id)
        link = data.get("permalink_url")
        permalink = link if isinstance(link, str) and link.startswith("https://www.facebook.com/") else None
        if data.get("published") is not True:
            return self._unknown("fb_reel_readback:not_published", meta_id=self.video_id, permalink=permalink)
        if data.get("description") != self.snap.caption:
            return self._unknown("fb_reel_readback:caption_mismatch", meta_id=self.video_id, permalink=permalink,
                                 alerts=[f"Reel Facebook {self.video_id} publicat, dar descrierea citită diferă de "
                                         "caption-ul aprobat. Verificare manuală, fără retry."])
        privacy = data.get("privacy")
        if not isinstance(privacy, dict) or privacy.get("value") != "EVERYONE":
            return self._unknown("fb_reel_readback:not_public", meta_id=self.video_id, permalink=permalink)
        return self._result("published", meta_id=self.video_id, permalink=permalink)
