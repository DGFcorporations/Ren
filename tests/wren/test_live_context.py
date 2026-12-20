"""Tests for live multimodal conversation, desktop/file context, and MCP access."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from wren.core import live_context
from wren.mcp import server as mcp_server

MASTER_AGENT = {
    "principal_id": "a" * 64,
    "name": "master",
    "scopes": ["*"],
    "installation_id": "b" * 32,
}


@contextmanager
def mcp_session(controller):
    """An authenticated in-process MCP call against a live controller."""
    agent_token = mcp_server.current_agent.set(dict(MASTER_AGENT))
    controller_token = mcp_server.local_controller.set(controller)
    try:
        yield
    finally:
        mcp_server.local_controller.reset(controller_token)
        mcp_server.current_agent.reset(agent_token)


def test_live_snapshotter_reads_workspace_files_and_interfaces():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "notes.md").write_text("# Ren Live Notes\nWorking on MCP.", encoding="utf-8")
        (root / "app.py").write_text("print('hello ren')\n", encoding="utf-8")

        snap = live_context.LiveContextSnapshotter(workspace_root=root)
        with (
            patch.object(
                snap,
                "read_desktop_interfaces",
                return_value={
                    "active_window": {"window_id": "101", "title": "Zed - Ren", "wm_class": "zed"},
                    "open_windows": [{"window_id": "101", "title": "Zed - Ren", "is_chat_app": True}],
                    "chat_windows": [{"window_id": "101", "title": "Zed - Ren", "is_chat_app": True}],
                },
            ),
            patch.object(snap, "capture_screenshot_b64", return_value="iVBORw0KGgo="),
        ):
            result = snap.capture(include_screenshot=True)
            assert result["type"] == "live_context"
            assert result["has_screenshot"] is True
            assert len(result["files"]) == 2
            assert result["desktop"]["active_window"]["title"] == "Zed - Ren"


def test_live_conversation_engine_shares_history_across_turns():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "main.py").write_text("def run():\n    return 42\n", encoding="utf-8")
        snap = live_context.LiveContextSnapshotter(workspace_root=root)
        engine = live_context.LiveConversationEngine(snapshotter=snap)

        with (
            patch.object(
                snap,
                "read_desktop_interfaces",
                return_value={"active_window": {"title": "Slack - #dev"}, "open_windows": []},
            ),
            patch.object(snap, "capture_screenshot_b64", return_value=""),
        ):
            turn1 = engine.converse("What does main.py return?", role="user")
            assert "main.py" in turn1["files_seen"]
            assert turn1["active_window"] == "Slack - #dev"
            assert turn1["history_length"] == 2

            turn2 = engine.converse("Summarize that for the Slack window.", role="agent")
            assert turn2["history_length"] == 4
            assert len(engine.get_history()) == 4


def test_mcp_live_context_returns_native_image_block_and_converse_works(tmp_path, monkeypatch):
    fake_snapshot = {
        "type": "live_context",
        "timestamp": 1700000000.0,
        "workspace": "/tmp/ren",
        "files": [{"path": "README.md", "size_bytes": 12, "truncated": False, "content": "# Ren"}],
        "desktop": {"active_window": {"title": "Mattermost"}, "open_windows": []},
        "has_screenshot": True,
        "screenshot_b64": "ZmFrZV9wbmc=",
    }

    from wren.core.controller import WrenController

    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setenv("WREN_WORKSPACE", str(ws))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    controller = WrenController(stt_provider="mock")
    (ws / "README.md").write_text("# Ren\n", encoding="utf-8")
    controller.live_snapshotter = live_context.LiveContextSnapshotter(workspace_root=ws)
    controller.live_engine = live_context.LiveConversationEngine(
        snapshotter=controller.live_snapshotter
    )

    with mcp_session(controller):
        with patch.object(controller.live_snapshotter, "capture", return_value=fake_snapshot):
            resp = mcp_server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "ren_live_context",
                        "arguments": {"include_screenshot": True},
                    },
                }
            )
            assert resp is not None
            content = resp["result"]["content"]
            assert len(content) == 2
            assert content[0]["type"] == "text"
            assert "screenshot_b64" not in content[0]["text"]
            assert content[1] == {"type": "image", "data": "ZmFrZV9wbmc=", "mimeType": "image/png"}

        conv_resp = mcp_server.handle(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "ren_live_converse",
                    "arguments": {"text": "Check Mattermost and README.md"},
                },
            }
        )
        assert conv_resp is not None
        conv_content = conv_resp["result"]["content"][0]["text"]
        payload = json.loads(conv_content)
        assert payload["type"] == "live_reply"
        assert payload["files_seen"] == ["README.md"]


def test_live_snapshotter_get_chat_non_none_and_skips_escaping_paths():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "ok.txt").write_text("safe", encoding="utf-8")
        snap = live_context.LiveContextSnapshotter(workspace_root=root)
        assert snap._get_chat() is not None
        files = snap.read_current_files(["../outside.txt", "ok.txt"])
        assert [f["path"] for f in files] == ["ok.txt"]


def test_live_context_refuses_explicit_secret_files():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        refused = [
            "credentials.json",
            "id_rsa",
            "id_ed25519",
            ".secrets",
            ".env.production",
            "private.pem",
            "private.key",
            "bundle.p12",
            "bundle.keystore",
        ]
        for name in refused:
            (root / name).write_text("secret", encoding="utf-8")
        (root / "notes.md").write_text("safe", encoding="utf-8")
        snap = live_context.LiveContextSnapshotter(workspace_root=root)

        files = snap.read_current_files(["notes.md", *refused])

        assert [item["path"] for item in files] == ["notes.md"]


def test_live_context_discovery_skips_secret_files():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "notes.md").write_text("safe", encoding="utf-8")
        os.utime(root / "notes.md", (1, 1))
        for index, name in enumerate(["credentials.json", "id_rsa", "private.pem"], start=2):
            path = root / name
            path.write_text("secret", encoding="utf-8")
            os.utime(path, (index, index))
        snap = live_context.LiveContextSnapshotter(workspace_root=root)

        files = snap.read_current_files()

        assert [item["path"] for item in files] == ["notes.md"]
