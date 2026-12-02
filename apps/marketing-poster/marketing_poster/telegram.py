"""Telegram Bot API (long polling only) for the dedicated poster bot."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Protocol

from .config import Secret
from .http import Transport, encode_multipart

API_BASE = "https://api.telegram.org"
MESSAGE_LIMIT_UTF16 = 4096
DOCUMENT_CAPTION_LIMIT = 1024


class TelegramError(Exception):
    pass


class TelegramApi(Protocol):
    def get_updates(self, offset: int, timeout: int) -> List[Dict[str, Any]]: ...
    def send_document(self, chat_id: int, filename: str, data: bytes, mime: str, caption: str) -> Dict[str, Any]: ...
    def send_message(self, chat_id: int, text: str, reply_markup: Optional[dict] = None,
                     reply_to: Optional[int] = None) -> Dict[str, Any]: ...
    def remove_buttons(self, chat_id: int, message_id: int) -> None: ...
    def answer_callback(self, callback_id: str, text: str) -> None: ...


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


class HttpTelegramApi:
    def __init__(self, transport: Transport, token: Secret):
        self._transport = transport
        self._token = token

    def _call(self, method: str, payload: Dict[str, Any], files=None, timeout: float = 30.0):
        url = f"{API_BASE}/bot{self._token.reveal()}/{method}"
        if files:
            body, ctype = encode_multipart({k: str(v) for k, v in payload.items()}, files)
        else:
            body, ctype = json.dumps(payload).encode("utf-8"), "application/json"
        resp = self._transport.request("POST", url, {"Content-Type": ctype}, body, timeout)
        try:
            data = json.loads(resp.body.decode("utf-8"))
        except ValueError:
            raise TelegramError(f"{method}: non-JSON response status={resp.status}") from None
        if not isinstance(data, dict) or not data.get("ok"):
            code = data.get("error_code") if isinstance(data, dict) else None
            raise TelegramError(f"{method}: rejected error_code={code}")
        return data["result"]

    def get_updates(self, offset: int, timeout: int) -> List[Dict[str, Any]]:
        result = self._call("getUpdates", {"offset": offset, "timeout": timeout,
                                           "allowed_updates": ["callback_query", "message"]},
                            timeout=timeout + 15)
        return result if isinstance(result, list) else []

    def send_document(self, chat_id, filename, data, mime, caption):
        return self._call("sendDocument",
                          {"chat_id": chat_id, "caption": caption, "disable_content_type_detection": "true"},
                          files={"document": (filename, data, mime)}, timeout=120)

    def send_message(self, chat_id, text, reply_markup=None, reply_to=None):
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": text,
                                   "link_preview_options": {"is_disabled": True}}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if reply_to is not None:
            payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": False}
        return self._call("sendMessage", payload)

    def remove_buttons(self, chat_id, message_id):
        self._call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id,
                                              "reply_markup": {"inline_keyboard": []}})

    def answer_callback(self, callback_id, text):
        self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190]})
