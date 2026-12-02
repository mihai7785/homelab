"""Minimal HTTPS transport: no redirects, URLs never placed in errors."""
from __future__ import annotations

import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Dict, Optional, Protocol, Tuple

MAX_RESPONSE_BYTES = 64 * 1024 * 1024


@dataclass
class HttpResponse:
    status: int
    headers: Dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    def json(self):
        return json.loads(self.body.decode("utf-8"))


class TransportError(Exception):
    """Network failure. maybe_sent=True means the server may have acted."""

    def __init__(self, host: str, maybe_sent: bool, kind: str):
        super().__init__(f"transport error to {host}: {kind} (maybe_sent={maybe_sent})")
        self.host = host
        self.maybe_sent = maybe_sent
        self.kind = kind


class Transport(Protocol):
    def request(self, method: str, url: str, headers: Optional[Dict[str, str]] = None,
                body: Optional[bytes] = None, timeout: float = 30.0) -> HttpResponse: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class UrllibTransport:
    def __init__(self, user_agent: str = "focalabs-marketing-poster/1"):
        self._opener = urllib.request.build_opener(_NoRedirect())
        self._ua = user_agent

    def request(self, method, url, headers=None, body=None, timeout=30.0) -> HttpResponse:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or "?"
        if parts.scheme != "https":
            raise ValueError("only https URLs are allowed")
        hdrs = {"User-Agent": self._ua}
        hdrs.update(headers or {})
        req = urllib.request.Request(url, data=body, method=method, headers=hdrs)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                data = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(data) > MAX_RESPONSE_BYTES:
                    raise TransportError(host, True, "response_too_large")
                return HttpResponse(resp.status, {k.lower(): v for k, v in resp.headers.items()}, data)
        except TransportError:
            raise
        except urllib.error.HTTPError as exc:
            data = exc.read(MAX_RESPONSE_BYTES + 1) if exc.fp else b""
            hdrs_out = {k.lower(): v for k, v in (exc.headers or {}).items()}
            return HttpResponse(exc.code, hdrs_out, data)
        except urllib.error.URLError as exc:
            reason = exc.reason
            not_sent = isinstance(reason, (ConnectionRefusedError, socket.gaierror,
                                           ssl.SSLCertVerificationError))
            raise TransportError(host, not not_sent, type(reason).__name__) from None
        except (socket.timeout, TimeoutError, ConnectionError, OSError, http.client.HTTPException) as exc:
            # Never chain: some messages (e.g. InvalidURL) would contain the URL/token.
            raise TransportError(host, True, type(exc).__name__) from None


_SAFE_PART = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


def encode_multipart(fields: Dict[str, str], files: Dict[str, Tuple[str, bytes, str]]) -> Tuple[bytes, str]:
    boundary = "----focalabsposter" + uuid.uuid4().hex
    out = []
    for name, value in fields.items():
        out += [f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                value.encode("utf-8"), b"\r\n"]
    for name, (filename, data, ctype) in files.items():
        if not set(filename) <= _SAFE_PART or not set(name) <= _SAFE_PART:
            raise ValueError("unsafe multipart name")
        out += [f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n".encode(),
                data, b"\r\n"]
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def decode_multipart(body: bytes, content_type: str) -> Dict[str, bytes]:
    """Parse our own multipart encoding (used by offline fakes)."""
    boundary = content_type.split("boundary=", 1)[1].encode()
    parts: Dict[str, bytes] = {}
    for chunk in body.split(b"--" + boundary):
        if not chunk.startswith(b"\r\n"):
            continue
        head, _, value = chunk[2:].partition(b"\r\n\r\n")
        name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
        parts[name] = value[:-2] if value.endswith(b"\r\n") else value
    return parts
