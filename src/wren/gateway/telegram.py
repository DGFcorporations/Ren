"""Default-off Telegram long-poll gateway (api.telegram.org ONLY, read + handoff-create only).

Security invariants (contract S7, owner 2A):
- Only HTTPS requests to ``https://api.telegram.org`` are allowed.
- Bot token is fetched from Ren's S3 SealedSecretStore bound to ``https://api.telegram.org``.
- Only explicitly allowlisted ``chat_id`` values are processed.
- Dedicated ``read`` principal; mutating commands are refused.
- Network failures degrade to a local outbox queue with zero resend retry storms.
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable
from typing import Any

import httpx

from wren.core.audit_md import append_audit_entry
from wren.core.secrets import SealedSecretStore, SecretStoreError

ALLOWED_TELEGRAM_ORIGIN = "https://api.telegram.org"
DEFAULT_SECRET_NAME = "telegram_bot_token"


class GatewayError(ValueError):
    """Raised when Telegram gateway configuration violates policy."""


def _validate_api_base(api_base: str) -> str:
    raw = (api_base or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(raw)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "api.telegram.org"
        or parsed.port not in (None, 443)
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
    ):
        raise GatewayError(f"Telegram gateway only permits {ALLOWED_TELEGRAM_ORIGIN}")
    return ALLOWED_TELEGRAM_ORIGIN


def _default_transport(method: str, url: str, payload: dict) -> dict:
    with httpx.Client(timeout=30.0) as client:
        res = client.request(method, url, json=payload)
        res.raise_for_status()
        data = res.json()
        return data if isinstance(data, dict) else {"ok": False}


class TelegramGateway:
    """Long-polling Telegram gateway bound to a dedicated read-only principal."""

    def __init__(
        self,
        *,
        allowed_chat_ids: set[int],
        memory: Any,
        status_fn: Callable[[], dict] | None = None,
        converse_fn: Callable[[str], str] | None = None,
        secret_store: SealedSecretStore | None = None,
        secret_name: str = DEFAULT_SECRET_NAME,
        api_base: str = ALLOWED_TELEGRAM_ORIGIN,
        transport: Callable[[str, str, dict], dict] | None = None,
        enabled: bool = False,
    ) -> None:
        self.api_base = _validate_api_base(api_base)
        self.allowed_chat_ids = {int(cid) for cid in (allowed_chat_ids or set())}
        self.memory = memory
        self.status_fn = status_fn
        self.converse_fn = converse_fn
        self.secret_store = secret_store or SealedSecretStore()
        self.secret_name = secret_name
        self._transport = transport or _default_transport
        self.enabled = bool(enabled)
        self.offset = 0
        self.outbox_queue: list[tuple[int, str]] = []
        self.principal = {
            "principal_id": "gateway:telegram",
            "name": "telegram-gateway",
            "scopes": ["read"],
        }

    def _bot_token(self) -> str:
        try:
            return self.secret_store.resolve_for_origin(self.secret_name, self.api_base)
        except SecretStoreError as exc:
            raise GatewayError("Telegram bot token unavailable in sealed secret store") from exc

    def _api_call(self, method_name: str, payload: dict) -> dict:
        if not self.enabled:
            raise GatewayError("Telegram gateway is disabled")
        token = self._bot_token()
        url = f"{self.api_base}/bot{token}/{method_name}"
        return self._transport("POST", url, payload)

    def send_message(self, chat_id: int, text: str) -> bool:
        if not self.enabled:
            return False
        cid = int(chat_id)
        if cid not in self.allowed_chat_ids:
            return False
        try:
            self._api_call("sendMessage", {"chat_id": cid, "text": str(text)[:4000]})
            return True
        except Exception:
            # Degrade to queued; never spin in resend retry loops.
            self.outbox_queue.append((cid, str(text)[:4000]))
            return False

    def _handle_text(self, chat_id: int, text: str) -> str:
        cleaned = (text or "").strip()
        if not cleaned:
            return ""
        if cleaned.startswith("/status"):
            data = self.status_fn() if self.status_fn else {"status": "ready"}
            return f"Status: {json.dumps(data, sort_keys=True)}"
        if cleaned.startswith("/handoff"):
            task = cleaned[len("/handoff") :].strip()
            if not task:
                return "Usage: /handoff <task description>"
            created = self.memory.create_handoff(
                task,
                requires=[],
                created_by=self.principal["name"],
                creator_principal=self.principal["principal_id"],
            )
            append_audit_entry(
                "gateway.handoff_create",
                principal_id=self.principal["principal_id"],
                actor_name=self.principal["name"],
                summary=f"id={created.get('id')} chat_id={chat_id}",
            )
            return f"Handoff queued (id {created.get('id')}): {task}"
        if cleaned.startswith("/"):
            return "Command not allowed: Telegram gateway is read-only (+ /handoff)."
        if self.converse_fn is not None:
            return str(self.converse_fn(cleaned))
        return "Converse handler is not configured."

    def poll_once(self, timeout_s: int = 1) -> int:
        """Fetch and handle one batch of Telegram updates."""
        if not self.enabled:
            return 0
        try:
            resp = self._api_call(
                "getUpdates",
                {"offset": self.offset, "timeout": max(0, min(30, int(timeout_s)))},
            )
        except Exception:
            return 0
        updates = resp.get("result") if isinstance(resp, dict) else None
        if not isinstance(updates, list):
            return 0
        handled = 0
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            uid = int(upd.get("update_id") or 0)
            if uid >= self.offset:
                self.offset = uid + 1
            msg = upd.get("message") or {}
            chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            if chat_id is None or int(chat_id) not in self.allowed_chat_ids:
                continue
            reply = self._handle_text(int(chat_id), str(msg.get("text") or ""))
            if reply:
                self.send_message(int(chat_id), reply)
            handled += 1
        return handled
