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
        enabled=True,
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
        enabled=True,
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

    # tick() executes allowed jobs and skips/rejects disallowed jobs when enabled
    sched.enabled = True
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


def test_disabled_gateway_poll_once_performs_zero_transport_or_secret_calls():
    from wren.gateway.telegram import TelegramGateway
    transport_calls = []
    secret_calls = []

    def transport(url, payload, timeout_s):
        transport_calls.append((url, payload, timeout_s))
        return {"ok": True, "result": []}

    def secret_store(name):
        secret_calls.append(name)
        return "tok"

    gw = TelegramGateway(
        enabled=False,
        allowed_chat_ids=[],
        memory=None,
        transport=transport,
        secret_store=secret_store,
    )
    assert gw.poll_once() == 0
    assert transport_calls == []
    assert secret_calls == []


def test_enabled_gateway_poll_once_uses_configured_transport(tmp_path, monkeypatch):
    from wren.gateway.telegram import TelegramGateway

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    SealedSecretStore().set_secret(
        "telegram_bot_token", "tok-123", "https://api.telegram.org"
    )
    transport_calls = []

    def transport(method: str, url: str, payload: dict) -> dict:
        transport_calls.append((method, url, payload))
        return {"ok": True, "result": []}

    gw = TelegramGateway(
        enabled=True,
        allowed_chat_ids=[],
        memory=None,
        transport=transport,
    )
    assert gw.poll_once() == 0
    assert len(transport_calls) == 1
    assert transport_calls[0][1].startswith("https://api.telegram.org/bot")


def test_disabled_scheduler_tick_performs_zero_job_executions_or_file_reads(tmp_path):
    from wren.gateway.scheduler import LocalScheduler

    sched_path = tmp_path / "schedules.json"
    sched_path.write_text(
        json.dumps([{"id": "j1", "action": "status", "interval_s": 1}]),
        encoding="utf-8",
    )
    status_calls = []
    sched = LocalScheduler(
        enabled=False,
        schedules_path=sched_path,
        status_fn=lambda: status_calls.append(1) or {"ok": True},
    )
    original_load = sched.load_jobs
    load_calls = []
    sched.load_jobs = lambda: load_calls.append(1) or original_load()

    assert sched.tick(now=100.0) == []
    assert load_calls == []
    assert status_calls == []


def test_enabled_scheduler_tick_runs_only_allowlisted_jobs(tmp_path):
    from wren.gateway.scheduler import LocalScheduler

    sched_path = tmp_path / "schedules.json"
    sched_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "jobs": [
                    {"id": "j1", "action": "ren_status", "interval_s": 60, "args": {}},
                    {"id": "j2", "action": "delete_everything", "interval_s": 60, "args": {}},
                ],
            }
        ),
        encoding="utf-8",
    )
    sched = LocalScheduler(
        enabled=True,
        schedules_path=sched_path,
        status_fn=lambda: {"status": "ok"},
    )
    results = sched.tick(now=100.0)
    assert len(results) == 2
    by_id = {r["id"]: r for r in results}
    assert by_id["j1"]["ok"] is True
    assert by_id["j2"]["ok"] is False


def test_cli_optional_runtime_services_wiring_respects_flags():
    import threading
    from types import SimpleNamespace

    from wren.cli import start_optional_runtime_services

    controller = SimpleNamespace(
        get_status=lambda: {"ok": True},
        converse=lambda text: f"echo:{text}",
    )

    off_args = SimpleNamespace(enable_telegram_gateway=False, enable_scheduler=False)
    off_res = start_optional_runtime_services(off_args, controller)
    assert off_res["telegram_gateway"] is None
    assert off_res["scheduler"] is None
    assert off_res["threads"] == []

    stop_ev = threading.Event()
    stop_ev.set()
    on_args = SimpleNamespace(enable_telegram_gateway=True, enable_scheduler=True)
    on_res = start_optional_runtime_services(on_args, controller, stop_event=stop_ev)
    assert on_res["telegram_gateway"] is not None
    assert on_res["telegram_gateway"].enabled is True
    assert on_res["scheduler"] is not None
    assert on_res["scheduler"].enabled is True
    assert len(on_res["threads"]) == 2
    for t in on_res["threads"]:
        t.join(timeout=1.0)


def test_disabled_gateway_send_message_performs_zero_transport_or_secret_calls():
    from wren.gateway.telegram import GatewayError, TelegramGateway

    transport_calls = []
    secret_calls = []

    class FakeSecretStore:
        def resolve_for_origin(self, name: str, origin: str) -> str:
            secret_calls.append((name, origin))
            return "tok"

    def transport(method: str, url: str, payload: dict) -> dict:
        transport_calls.append((method, url, payload))
        return {"ok": True}

    gw = TelegramGateway(
        enabled=False,
        allowed_chat_ids={12345},
        memory=None,
        secret_store=FakeSecretStore(),
        transport=transport,
    )
    assert gw.send_message(12345, "probe") is False
    assert gw.outbox_queue == []
    assert transport_calls == []
    assert secret_calls == []
    with pytest.raises(GatewayError, match="disabled"):
        gw._api_call("sendMessage", {"chat_id": 12345, "text": "probe"})
    assert transport_calls == []
    assert secret_calls == []


def test_cli_telegram_converse_is_readonly_and_blocks_mutations(tmp_path):
    from types import SimpleNamespace

    from wren.cli import build_readonly_converse_fn

    mem = MemoryStore(str(tmp_path / "memory.db"))
    mem.remember("pilot_note", "Ren S7 stays read-only")
    calls: list[str] = []

    class FakeElevator:
        def converse(self, user_text: str, screen_note: str = "", history=None):
            calls.append(f"elevator:{user_text}")
            return SimpleNamespace(elevated_text=f"ro:{user_text}|has_note={bool(screen_note)}")

    controller = SimpleNamespace(
        memory=mem,
        elevator=FakeElevator(),
        converse=lambda *_a, **_kw: calls.append("raw_converse") or "bad",
        remember=lambda *_a, **_kw: calls.append("remember") or "bad",
        edit_clipboard=lambda *_a, **_kw: calls.append("edit_clipboard") or {"chars": 1},
        delegate=lambda *_a, **_kw: calls.append("delegate") or "bad",
    )
    fn = build_readonly_converse_fn(controller)
    before_facts = mem.fact_count()

    for phrase in (
        "remember that gateway probe is unsafe",
        "fix the spelling in my clipboard",
        "paste secret into terminal",
        "approve this change",
        "open browser to example.com",
        "run command ls",
        "ask bart to check the tunnel",
    ):
        reply = fn(phrase)
        assert "read-only" in reply.lower()

    assert mem.fact_count() == before_facts
    assert calls == []

    normal_reply = fn("what is my pilot note")
    assert normal_reply.startswith("ro:what is my pilot note|has_note=")
    assert calls == ["elevator:what is my pilot note"]


def test_cli_scheduler_receives_memory_and_status_dict(tmp_path):
    import threading
    from types import SimpleNamespace

    from wren.cli import start_optional_runtime_services

    mem = MemoryStore(str(tmp_path / "memory.db"))
    mem.remember("gateway_status", "read-only verified")
    sched_path = tmp_path / "schedules.json"
    sched_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "jobs": [
                    {
                        "id": "j-mem",
                        "interval_s": 60,
                        "action": "ren_memory_recall",
                        "args": {"query": "gateway_status", "limit": 3},
                    },
                    {"id": "j-status", "interval_s": 60, "action": "ren_status", "args": {}},
                ],
            }
        ),
        encoding="utf-8",
    )

    controller = SimpleNamespace(
        memory=mem,
        status_dict=lambda mcp_http_mounted=False: {
            "state": "idle",
            "mcp_http_mounted": mcp_http_mounted,
            "memory_facts": mem.fact_count(),
        },
    )
    stop_ev = threading.Event()
    stop_ev.set()
    args = SimpleNamespace(
        enable_telegram_gateway=True,
        enable_scheduler=True,
        telegram_allowed_chat_ids="12345",
    )
    res = start_optional_runtime_services(args, controller, stop_event=stop_ev)
    for t in res["threads"]:
        t.join(timeout=1.0)

    sched = res["scheduler"]
    assert sched.memory is mem
    sched.schedules_path = sched_path
    results = {r["id"]: r for r in sched.tick(now=1000.0)}
    assert results["j-mem"]["ok"] is True
    assert results["j-status"]["ok"] is True
    assert results["j-status"]["result"]["state"] == "idle"
    assert results["j-status"]["result"]["memory_facts"] == 1

    gw = res["telegram_gateway"]
    assert gw._handle_text(12345, "/status") == (
        'Status: {"mcp_http_mounted": false, "memory_facts": 1, "state": "idle"}'
    )


def test_cli_telegram_allowed_chat_ids_cli_env_and_fail_closed(monkeypatch):
    import threading
    from types import SimpleNamespace

    from wren.cli import build_arg_parser, parse_allowed_chat_ids, start_optional_runtime_services

    assert parse_allowed_chat_ids(None) == set()
    assert parse_allowed_chat_ids("   ") == set()
    assert parse_allowed_chat_ids("12345, -100998877") == {12345, -100998877}
    with pytest.raises(ValueError, match="Invalid Telegram chat ID"):
        parse_allowed_chat_ids("12345,not-an-id")

    monkeypatch.delenv("WREN_TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    controller = SimpleNamespace(memory=None, status_dict=lambda mcp_http_mounted=False: {"ok": 1})
    stop_ev = threading.Event()
    stop_ev.set()

    # Unset/empty fails closed
    args_empty = build_arg_parser().parse_args(["--enable-telegram-gateway"])
    res_empty = start_optional_runtime_services(args_empty, controller, stop_event=stop_ev)
    for t in res_empty["threads"]:
        t.join(timeout=1.0)
    assert res_empty["telegram_gateway"].allowed_chat_ids == set()

    # Env var used when CLI flag omitted
    monkeypatch.setenv("WREN_TELEGRAM_ALLOWED_CHAT_IDS", "111,222")
    res_env = start_optional_runtime_services(args_empty, controller, stop_event=stop_ev)
    for t in res_env["threads"]:
        t.join(timeout=1.0)
    assert res_env["telegram_gateway"].allowed_chat_ids == {111, 222}

    # Explicit CLI flag overrides env var
    args_cli = build_arg_parser().parse_args(
        ["--enable-telegram-gateway", "--telegram-allowed-chat-ids", "333,-444"]
    )
    res_cli = start_optional_runtime_services(args_cli, controller, stop_event=stop_ev)
    for t in res_cli["threads"]:
        t.join(timeout=1.0)
    assert res_cli["telegram_gateway"].allowed_chat_ids == {333, -444}


def test_scheduler_malformed_interval_returns_per_job_error_and_preserves_valid_jobs(tmp_path):
    from wren.gateway.scheduler import LocalScheduler

    sched_path = tmp_path / "schedules.json"
    sched_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "jobs": [
                    {"id": "j-alpha", "interval_s": "abc", "action": "ren_status", "args": {}},
                    {"id": "j-none", "interval_s": None, "action": "ren_status", "args": {}},
                    {"id": "j-nan", "interval_s": "nan", "action": "ren_status", "args": {}},
                    {"id": "j-inf", "interval_s": "inf", "action": "ren_status", "args": {}},
                    "not-a-dict",
                    {"id": "j-good", "interval_s": 60, "action": "ren_status", "args": {}},
                ],
            }
        ),
        encoding="utf-8",
    )
    sched = LocalScheduler(
        enabled=True,
        schedules_path=sched_path,
        status_fn=lambda: {"state": "ok"},
    )
    results = sched.tick(now=1000.0)
    assert len(results) == 6
    by_id = {r["id"]: r for r in results}
    assert by_id["j-alpha"]["ok"] is False
    assert "numeric" in by_id["j-alpha"]["error"].lower()
    assert by_id["j-none"]["ok"] is False
    assert by_id["j-nan"]["ok"] is False
    assert by_id["j-inf"]["ok"] is False
    assert by_id["unknown"]["ok"] is False
    assert by_id["j-good"]["ok"] is True
    assert by_id["j-good"]["result"] == {"state": "ok"}
