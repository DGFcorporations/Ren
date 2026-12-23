"""Tests for S7 Telegram gateway and local scheduler (mocked HTTP only; zero network)."""

from __future__ import annotations

import json

import pytest

from wren.core.secrets import SealedSecretStore
from wren.memory.store import MemoryStore


def test_telegram_rejects_non_telegram_hosts_and_fetches_s3_secret(tmp_path, monkeypatch):
    from wren.gateway.telegram import GatewayError, TelegramGateway

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    SealedSecretStore().set_secret(
        "telegram_bot_token", "BOT_TOKEN_TEST_123", "https://api.telegram.org"
    )
    mem = MemoryStore(str(tmp_path / "memory.db"))

    # Any host other than api.telegram.org MUST fail closed
    for bad in ("https://evil.example.com", "http://api.telegram.org", "https://api.telegram.org.evil.com"):
        with pytest.raises(GatewayError):
            TelegramGateway(
                allowed_chat_ids={12345},
                memory=mem,
                api_base=bad,
            )

    gw = TelegramGateway(allowed_chat_ids={12345}, memory=mem)
    assert gw.principal["scopes"] == ["read"]
    assert gw.enabled is False  # Default OFF


def test_telegram_allowlist_read_only_handoff_and_error_queuing(tmp_path, monkeypatch):
    from wren.gateway.telegram import TelegramGateway

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    SealedSecretStore().set_secret(
        "telegram_bot_token", "BOT_TOKEN_TEST_456", "https://api.telegram.org"
    )
    mem = MemoryStore(str(tmp_path / "memory.db"))
    sent: list[tuple[int, str]] = []
    calls: list[str] = []

    def fake_transport(method: str, url: str, payload: dict) -> dict:
        calls.append(url)
        assert url.startswith("https://api.telegram.org/bot")
        if url.endswith("/sendMessage"):
            sent.append((payload["chat_id"], payload["text"]))
            return {"ok": True, "result": {"message_id": 1}}
        if url.endswith("/getUpdates"):
            return {
                "ok": True,
                "result": [
                    {
                        "update_id": 1,
                        "message": {"chat": {"id": 99999}, "text": "unauthorized chat"},
                    },
                    {
                        "update_id": 2,
                        "message": {"chat": {"id": 12345}, "text": "/status"},
                    },
                    {
                        "update_id": 3,
                        "message": {"chat": {"id": 12345}, "text": "/handoff check backups"},
                    },
                    {
                        "update_id": 4,
                        "message": {"chat": {"id": 12345}, "text": "/paste secret"},
                    },
                ],
            }
        raise AssertionError(f"unexpected url: {url}")

    gw = TelegramGateway(
        allowed_chat_ids={12345},
        memory=mem,
        status_fn=lambda: {"state": "idle"},
        converse_fn=lambda text: f"echo:{text}",
        transport=fake_transport,
    )
    processed = gw.poll_once()
    assert processed == 3  # update 1 ignored (non-allowlisted chat)
    assert gw.offset == 5
    # Verify non-allowlisted chat never received a reply
    assert all(cid == 12345 for cid, _ in sent)
    # Handoff created with gateway's read principal
    handoffs = mem.list_handoffs()
    assert len(handoffs) == 1
    assert handoffs[0]["task"] == "check backups"
    # Mutating command (/paste) refused
    assert any("not allowed" in text.lower() or "read-only" in text.lower() for _, text in sent)

    # Network failure degrades to queued with NO resend retry storm
    def failing_transport(method: str, url: str, payload: dict) -> dict:
        raise ConnectionError("network down")

    gw_fail = TelegramGateway(
        allowed_chat_ids={12345},
        memory=mem,
        transport=failing_transport,
    )
    assert gw_fail.send_message(12345, "queued hello") is False
    assert len(gw_fail.outbox_queue) == 1


def test_local_scheduler_allows_only_read_or_handoff_jobs(tmp_path, monkeypatch):
    from wren.gateway.scheduler import LocalScheduler, SchedulerError

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    sched_file = tmp_path / "wren" / "schedules.json"
    sched_file.parent.mkdir(parents=True, exist_ok=True)
    sched_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "jobs": [
                    {
                        "id": "j-status",
                        "interval_s": 60,
                        "action": "ren_status",
                        "args": {},
                    },
                    {
                        "id": "j-handoff",
                        "interval_s": 60,
                        "action": "ren_handoff_create",
                        "args": {"task": "daily check", "requires": []},
                    },
                    {
                        "id": "j-bad",
                        "interval_s": 60,
                        "action": "ren_paste_commit",
                        "args": {"confirm": True},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    mem = MemoryStore(str(tmp_path / "memory.db"))
    sched = LocalScheduler(
        schedules_path=sched_file,
        memory=mem,
        status_fn=lambda: {"state": "idle"},
    )
    assert sched.enabled is False  # Default OFF

    # Direct validation rejects mutating actions
    with pytest.raises(SchedulerError):
        sched.validate_job({"id": "x", "interval_s": 10, "action": "ren_browser", "args": {}})

    # tick() executes allowed jobs and skips/rejects disallowed jobs
    results = sched.tick(now=1000.0)
    by_id = {r["id"]: r for r in results}
    assert by_id["j-status"]["ok"] is True
    assert by_id["j-handoff"]["ok"] is True
    assert by_id["j-bad"]["ok"] is False
    assert "not allowed" in by_id["j-bad"]["error"].lower()
    assert len(mem.list_handoffs()) == 1

    # Immediate re-tick respects interval_s (does not re-run)
    assert sched.tick(now=1010.0) == []


def test_cli_gateway_and_scheduler_default_off():
    from wren.cli import build_arg_parser

    args = build_arg_parser().parse_args([])
    assert args.enable_telegram_gateway is False
    assert args.enable_scheduler is False
    enabled = build_arg_parser().parse_args(
        ["--enable-telegram-gateway", "--enable-scheduler"]
    )
    assert enabled.enable_telegram_gateway is True
    assert enabled.enable_scheduler is True
