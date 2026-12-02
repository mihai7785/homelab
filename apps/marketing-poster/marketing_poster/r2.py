"""Temporary Instagram image hosting on the approved R2 bucket.

S3 API with SigV4 (stdlib), bucket-scoped Object Read & Write keys, and the
bucket's public r2.dev URL for Meta's fetch. Upload only after a verified
approval, verify the public bytes, delete immediately after Instagram
confirms ingestion/publication, verify a public 404. r2.dev is rate-limited
by Cloudflare: 429 and access failures fail closed, never fall back.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
import urllib.parse
import xml.etree.ElementTree as ET
from calendar import timegm
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .config import APPROVED_R2_BUCKET, Secret
from .http import HttpResponse, Transport, TransportError

KEY_PREFIX = "ig-temp/"
REGION = "auto"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class R2Error(Exception):
    def __init__(self, code: str, status: Optional[int] = None, maybe_sent: bool = False):
        super().__init__(f"{code} status={status}")
        self.code = code
        self.status = status
        self.maybe_sent = maybe_sent


def _enc(value: str, safe: str = "-_.~") -> str:
    return urllib.parse.quote(value, safe=safe)


def sigv4_headers(method: str, url: str, headers: Dict[str, str], payload_sha256: str,
                  access_key: str, secret_key: str, region: str, amz_date: str,
                  service: str = "s3") -> Dict[str, str]:
    parts = urllib.parse.urlsplit(url)
    canon = {k.lower(): " ".join(str(v).strip().split()) for k, v in headers.items()}
    canon["host"] = parts.netloc
    canon["x-amz-content-sha256"] = payload_sha256
    canon["x-amz-date"] = amz_date
    signed = sorted(canon)
    canonical_headers = "".join(f"{k}:{canon[k]}\n" for k in signed)
    signed_headers = ";".join(signed)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    canonical_query = "&".join(f"{_enc(k)}={_enc(v)}" for k, v in sorted(query))
    canonical_request = "\n".join([method, _enc(parts.path or "/", safe="/-_.~"), canonical_query,
                                   canonical_headers, signed_headers, payload_sha256])
    date = amz_date[:8]
    scope = f"{date}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                                hashlib.sha256(canonical_request.encode()).hexdigest()])
    key = ("AWS4" + secret_key).encode()
    for part in (date, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    out = {k: v for k, v in headers.items()}
    out["x-amz-date"] = amz_date
    out["x-amz-content-sha256"] = payload_sha256
    out["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                            f"SignedHeaders={signed_headers}, Signature={signature}")
    return out


class R2Client:
    def __init__(self, transport: Transport, endpoint: str, bucket: str, access_key: Secret,
                 secret_key: Secret, clock=time.time):
        if bucket != APPROVED_R2_BUCKET:
            raise ValueError("only the approved temporary bucket may be used")
        self._t = transport
        self._endpoint = endpoint.rstrip("/")
        self._bucket = bucket
        self._ak = access_key
        self._sk = secret_key
        self._clock = clock

    def _request(self, method: str, key: str = "", query: str = "", body: bytes = b"",
                 headers: Optional[Dict[str, str]] = None, stage: str = "r2") -> HttpResponse:
        if key and not key.startswith(KEY_PREFIX):
            raise R2Error("key_outside_prefix")
        url = f"{self._endpoint}/{self._bucket}" + (f"/{key}" if key else "") + (f"?{query}" if query else "")
        amz_date = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self._clock()))
        signed = sigv4_headers(method, url, headers or {}, hashlib.sha256(body).hexdigest(),
                               self._ak.reveal(), self._sk.reveal(), REGION, amz_date)
        try:
            return self._t.request(method, url, signed, body if body or method == "PUT" else None, 60)
        except TransportError as exc:
            raise R2Error(f"{stage}_transport", maybe_sent=exc.maybe_sent) from None

    def put_object(self, key: str, data: bytes, content_type: str) -> None:
        resp = self._request("PUT", key, body=data, stage="r2_put",
                             headers={"content-type": content_type, "cache-control": "no-store"})
        if resp.status != 200:
            raise R2Error("r2_put_failed", resp.status, maybe_sent=resp.status >= 500)

    def delete_object(self, key: str) -> None:
        resp = self._request("DELETE", key, stage="r2_delete")
        if resp.status not in (200, 204, 404):
            raise R2Error("r2_delete_failed", resp.status)

    def list_objects(self) -> List[Tuple[str, float]]:
        out: List[Tuple[str, float]] = []
        token = None
        for _ in range(20):
            query = "list-type=2&prefix=" + _enc(KEY_PREFIX)
            if token:
                query += "&continuation-token=" + _enc(token)
            resp = self._request("GET", query=query, stage="r2_list")
            if resp.status != 200:
                raise R2Error("r2_list_failed", resp.status)
            root = ET.fromstring(resp.body)
            ns = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
            for item in root.findall(f"{ns}Contents"):
                key = item.findtext(f"{ns}Key") or ""
                modified = item.findtext(f"{ns}LastModified") or ""
                try:
                    ts = timegm(time.strptime(modified[:19], "%Y-%m-%dT%H:%M:%S"))
                except ValueError:
                    ts = float(self._clock())  # unknown age: treat as fresh, i.e. retain
                out.append((key, float(ts)))
            if (root.findtext(f"{ns}IsTruncated") or "false").lower() != "true":
                return out
            token = root.findtext(f"{ns}NextContinuationToken")
        raise R2Error("r2_list_too_long")


class PublicFetcher:
    """Unauthenticated GET through the bucket's r2.dev URL, as Meta sees it."""

    def __init__(self, transport: Transport, base_url: str):
        self._t = transport
        self.base_url = base_url.rstrip("/")

    def url(self, key: str) -> str:
        return f"{self.base_url}/{key}"

    def get(self, key: str) -> HttpResponse:
        try:
            return self._t.request("GET", self.url(key), {"Cache-Control": "no-cache"}, None, 30)
        except TransportError:
            raise R2Error("public_get_transport") from None


@dataclass(frozen=True)
class Staged:
    key: str
    url: str


class TempMediaHost:
    def __init__(self, r2: R2Client, public: PublicFetcher, ledger, audit, clock=time.time):
        self.r2 = r2
        self.public = public
        self.ledger = ledger
        self.audit = audit
        self.clock = clock

    def stage(self, attempt_id: str, data: bytes, mime: str = "image/jpeg") -> Staged:
        key = f"{KEY_PREFIX}{secrets.token_hex(32)}.jpg"
        digest = hashlib.sha256(data).hexdigest()
        self.ledger.r2_record(key, attempt_id, digest)  # intent first: sweeper sees crashes
        try:
            self.r2.put_object(key, data, mime)
            self.ledger.r2_set(key, "uploaded")
            resp = self.public.get(key)
            if resp.status == 429:
                raise R2Error("r2_dev_rate_limited", 429)
            if resp.status != 200:
                raise R2Error("r2_public_unavailable", resp.status)
            if hashlib.sha256(resp.body).hexdigest() != digest:
                raise R2Error("r2_public_hash_mismatch", resp.status)
            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype and ctype != mime:
                raise R2Error("r2_public_content_type", resp.status)
        except R2Error as exc:
            self.audit.event("r2_stage_failed", attempt_id=attempt_id, code=exc.code, status=exc.status,
                             object_key_sha256=hashlib.sha256(key.encode()).hexdigest()[:16])
            self.remove(key, "stage_failed")
            raise
        self.audit.event("r2_staged", attempt_id=attempt_id, sha256=digest,
                         object_key_sha256=hashlib.sha256(key.encode()).hexdigest()[:16])
        return Staged(key, self.public.url(key))

    def remove(self, key: str, reason: str) -> bool:
        """Delete and verify a public 404. False means an alert is required."""
        tag = hashlib.sha256(key.encode()).hexdigest()[:16]
        try:
            self.r2.delete_object(key)
            resp = self.public.get(key)
        except R2Error as exc:
            self.ledger.r2_set(key, "delete_unverified", exc.code)
            self.audit.event("r2_delete_unverified", object_key_sha256=tag, reason=reason, code=exc.code)
            return False
        if resp.status == 404:
            self.ledger.r2_set(key, "deleted", reason)
            self.audit.event("r2_deleted", object_key_sha256=tag, reason=reason)
            return True
        code = "r2_dev_rate_limited" if resp.status == 429 else f"public_status_{resp.status}"
        self.ledger.r2_set(key, "delete_unverified", code)
        self.audit.event("r2_delete_unverified", object_key_sha256=tag, reason=reason, code=code)
        return False

    def retain(self, key: str, reason: str) -> None:
        self.ledger.r2_set(key, "retained_ambiguous", reason)
        self.audit.event("r2_retained_ambiguous", object_key_sha256=hashlib.sha256(key.encode()).hexdigest()[:16],
                         reason=reason)

    def sweep(self, ambiguous_max_age: float, list_bucket: bool = True, expired_only: bool = False) -> dict:
        """Conservative safety net. Call only after a successful whole-branch
        poster-results/ledger reconciliation and never concurrently with a publish.

        Deleted now: objects whose deletion was already decided (delete_unverified)
        and objects of attempts that are terminally published/failed (Meta ingested
        the image or is provably no longer fetching it). Everything else (interrupted,
        outcome_unknown, unknown attempt, untracked listing) may still be fetched by
        Meta: it is kept and reported as unresolved until it is reconciled, or until
        `ambiguous_max_age` (> Instagram's 24 h container lifetime) has elapsed since
        upload, after which it is deleted and reported. DeleteObject removes the
        bucket object; it does not recall copies Meta or caches already hold.

        `expired_only=True` is the only mode allowed before reconciliation (fail-closed,
        Git down): it deletes nothing younger than `ambiguous_max_age`, so the public
        exposure stays bounded without trusting the possibly stale ledger.
        """
        now = self.clock()
        summary = {"deleted": 0, "unverified": 0, "kept": 0, "expired_deleted": 0,
                   "untracked_deleted": 0, "untracked_kept": 0, "unresolved": 0, "oldest_unresolved_age": 0.0}

        def keep(age: float) -> None:
            summary["kept"] += 1
            summary["unresolved"] += 1
            summary["oldest_unresolved_age"] = max(summary["oldest_unresolved_age"], age)

        for row in self.ledger.r2_objects():
            key, age = row["object_key"], now - row["created_at"]
            attempt = self.ledger.attempt(row["attempt_id"])
            if expired_only:
                if age < ambiguous_max_age:
                    keep(age)
                    continue
                reason = "ambiguous_retention_expired"
            elif row["state"] == "delete_unverified":
                reason = "sweep_retry_delete"
            elif attempt is not None and attempt.state in ("published", "failed"):
                reason = f"sweep_attempt_{attempt.state}"
            elif age >= ambiguous_max_age:
                reason = "ambiguous_retention_expired"
            else:
                if row["state"] in ("intent", "uploaded"):
                    # Upload of an interrupted/unknown attempt: Meta may have the URL.
                    self.ledger.r2_set(key, "retained_ambiguous", "interrupted_or_unknown_attempt")
                    self.audit.event("r2_retained_ambiguous", object_key_sha256=hashlib.sha256(
                        key.encode()).hexdigest()[:16], reason="interrupted_or_unknown_attempt")
                keep(age)
                continue
            ok = self.remove(key, reason)
            summary["deleted" if ok else "unverified"] += 1
            if ok and reason == "ambiguous_retention_expired":
                summary["expired_deleted"] += 1
        if list_bucket:
            for key, modified in self.r2.list_objects():
                if self.ledger.r2_known(key) or not key.startswith(KEY_PREFIX):
                    continue
                # Unknown to this ledger (e.g. restored from an older backup): it may
                # belong to a publication Meta is still processing. Age by upload time.
                age = now - modified
                if age < ambiguous_max_age:
                    self.ledger.r2_record(key, "untracked", "unknown", state="retained_ambiguous",
                                          created_at=modified, reason="untracked_listing")
                    self.audit.event("r2_untracked_retained",
                                     object_key_sha256=hashlib.sha256(key.encode()).hexdigest()[:16])
                    summary["untracked_kept"] += 1
                    keep(age)
                    continue
                self.ledger.r2_record(key, "untracked", "unknown", created_at=modified, reason="untracked_listing")
                if self.remove(key, "untracked_retention_expired"):
                    summary["untracked_deleted"] += 1
                    summary["expired_deleted"] += 1
                else:
                    summary["unverified"] += 1
        return summary
