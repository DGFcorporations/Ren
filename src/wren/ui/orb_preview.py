"""Wren Floating Chromatic Plasma Orb, Radial Menu, and REST/WS/MCP Server."""

import hashlib
import json
import logging
import os
import secrets
import socket
import stat
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from wren.core.controller import WrenController
from wren.core.live_context import (
    LiveContextError,
    LiveContextSnapshotter,
    LiveConversationEngine,
    LiveConverseRequest,
)
from wren.files.ingest import FileIngestError

# SHA-256 of the old built-in token. The token itself is not stored here.
RETIRED_TOKEN_SHA256 = "1843dd013bce8d1d9f0c9810a03895f67f0e718e016d2cfc81a2d28f8fbe1437"

def workstation_orb_texture_path() -> Path:
    """Optional plasma orb artwork; procedural plasma renders cleanly if absent."""
    override = os.environ.get("WREN_ORB_TEXTURE", "").strip()
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren" / "assets" / "orb-texture.jpg"


def is_loopback_client(client_host: str | None, request_host: str | None) -> bool:
    """Determine whether the request originates from a local loopback interface."""
    loopback_peers = {"127.0.0.1", "::1", "localhost", "testclient"}
    loopback_targets = {"127.0.0.1", "::1", "localhost", "testserver"}

    if not client_host or client_host not in loopback_peers:
        return False
    if request_host and request_host not in loopback_targets:
        return False
    return True


_PROXY_HEADERS = (
    "cf-connecting-ip",
    "cf-ray",
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
)
LOCAL_COOKIE_NAME = "wren_local"
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


def has_proxy_headers(headers) -> bool:
    """True when the request arrived through a forwarding proxy."""
    return any(name in headers for name in _PROXY_HEADERS)


def is_exact_loopback_request(request: Request) -> bool:
    client_host = request.client.host if request.client else None
    return (
        client_host in {"127.0.0.1", "::1", "localhost", "testclient"}
        and request.url.hostname in _LOOPBACK_HOSTS
        and not has_proxy_headers(request.headers)
    )


def origin_matches_request(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return False
    try:
        parsed = urlsplit(origin)
        return (
            parsed.scheme == request.url.scheme
            and parsed.hostname == request.url.hostname
            and _effective_port(parsed.scheme, parsed.port)
            == _effective_port(request.url.scheme, request.url.port)
            and not parsed.username
            and not parsed.password
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


def _effective_port(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme in {"https", "wss"} else 80


def is_allowed_websocket_origin(websocket: WebSocket, origin: str | None) -> bool:
    if not origin:
        return False
    try:
        parsed = urlsplit(origin)
        expected_scheme = {"ws": "http", "wss": "https"}.get(websocket.url.scheme)
        return (
            parsed.scheme == expected_scheme
            and parsed.hostname == websocket.url.hostname
            and _effective_port(parsed.scheme, parsed.port)
            == _effective_port(websocket.url.scheme, websocket.url.port)
            and not parsed.username
            and not parsed.password
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


def extract_token_from_request(request: Request) -> str | None:
    """Extract auth token from Authorization header, X-Wren-Token, or query parameter."""
    auth_hdr = request.headers.get("authorization", "")
    if auth_hdr.startswith("Bearer "):
        return auth_hdr[7:].strip()
    if "x-wren-token" in request.headers:
        return request.headers["x-wren-token"].strip()
    token_param = request.query_params.get("token")
    if token_param:
        return token_param.strip()
    return None


class ReviseRequest(BaseModel):
    instruction: str


class ReadFileRequest(BaseModel):
    file_path: str


class AttachFileRequest(BaseModel):
    file_path: str


class ModeRequest(BaseModel):
    mode: str


class LiveContextRequest(BaseModel):
    include_screenshot: bool = False
    include_files: bool = True
    include_windows: bool = True
    files: str = ""


class LiveHistoryRequest(BaseModel):
    op: str = "get"
    limit: int = 30


class ListenStartRequest(BaseModel):
    intent: str = "auto"


class DictateRequest(BaseModel):
    text: str
    source: str = "android"


class ConverseRequest(BaseModel):
    text: str
    speak: bool = False
    src: str = "orb"


class ClipboardEditRequest(BaseModel):
    instruction: str


class SpeakRequest(BaseModel):
    text: str
    provider: str | None = None


class VoiceConfigRequest(BaseModel):
    provider: str | None = None
    muted: bool | None = None
    hands_free: bool | None = None
    wake_word_enabled: bool | None = None
    barge_in_enabled: bool | None = None


class HitRegionRequest(BaseModel):
    mode: str = "orb"


class WindowMoveRequest(BaseModel):
    dx: int = 0
    dy: int = 0


class WindowFocusRequest(BaseModel):
    accept: bool = False


class PhoneScreenRequest(BaseModel):
    package: str = ""
    text: str = ""


class BrowserActRequest(BaseModel):
    op: str
    url: str | None = None
    selector: str | None = None
    text: str | None = None
    x: float | None = None
    y: float | None = None
    delta_y: float | None = None
    confirm: bool = False
    approval_id: str | None = None


class WorkspaceWriteRequest(BaseModel):
    path: str
    content: str = ""
    confirm: bool = False
    approval_id: str | None = None


class WorkspaceReadRequest(BaseModel):
    path: str


def token_store_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "wren" / "auth-token"


def _usable_token(candidate: str | None) -> str | None:
    if candidate is None:
        return None
    value = candidate.strip()
    if not value:
        return None
    digest = hashlib.sha256(value.encode()).hexdigest()
    if digest == RETIRED_TOKEN_SHA256:
        return None
    return value


def _write_token(path: Path, token: str) -> None:
    if path.is_symlink():
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    path.write_text(token + "\n", encoding="utf-8")
    path.chmod(0o600)


def resolve_auth_token(explicit: str | None = None, *, persist: bool = True) -> tuple[str, bool]:
    """Return the bearer token for non-loopback clients."""
    replaced = False
    if explicit is not None:
        chosen = _usable_token(explicit)
        if chosen:
            return chosen, False
        if explicit.strip():
            replaced = True
    else:
        env_token = os.environ.get("WREN_AUTH_TOKEN")
        chosen = _usable_token(env_token)
        if chosen:
            return chosen, False
        if env_token and env_token.strip():
            replaced = True

    path = token_store_path()
    if path.is_file() and not path.is_symlink():
        stored = _usable_token(path.read_text(encoding="utf-8"))
        if stored:
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                path.chmod(0o600)
            return stored, replaced

    generated = secrets.token_urlsafe(32)
    if persist:
        _write_token(path, generated)
    return generated, replaced


def get_network_ips() -> dict[str, str]:
    """Detect local LAN IP and Tailscale IP for mobile companion connection."""
    lan_ip = ""
    tailscale_ip = ""

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        detected_lan = s.getsockname()[0]
        s.close()
        if detected_lan and not detected_lan.startswith("127."):
            lan_ip = detected_lan
    except Exception:
        pass

    try:
        res = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=1)
        if res.returncode == 0 and res.stdout.strip():
            tailscale_ip = res.stdout.strip().split()[0]
    except Exception:
        pass

    return {"lan_ip": lan_ip, "tailscale_ip": tailscale_ip}


FLOATING_PLASMA_ORB_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no">
<title>Wren Assistant</title>
<style>
  :root {
    --obsidian: rgba(5, 10, 22, 0.92);
    --cyan: #38bdf8;
    --neon: #00f5ff;
    --violet: #a855f7;
    --magenta: #ff2bd6;
    --emerald: #10b981;
    --danger: #f43f5e;
    --fg: #e2e8f0;
    --muted: #94a3b8;
    --font: "JetBrains Mono", "Inter", system-ui, -apple-system, sans-serif;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    width: 100%;
    height: 100%;
    background: transparent !important;
    overflow: hidden;
    font-family: var(--font);
    color: var(--fg);
    user-select: none;
    -webkit-user-select: none;
  }

  #stage {
    position: relative;
    width: 340px;
    height: 390px;
    margin: 0 auto;
    background: transparent;
    pointer-events: none;
  }

  /* Floating Preview / Conversation Pill — only visible when active */
  #draft-box {
    position: absolute;
    left: 14px;
    right: 14px;
    bottom: 138px;
    background: var(--obsidian);
    border: 1px solid rgba(56, 189, 248, 0.62);
    border-radius: 14px;
    padding: 10px 12px;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.68), 0 0 22px rgba(0, 245, 255, 0.20);
    display: none;
    flex-direction: column;
    gap: 8px;
    pointer-events: auto;
    animation: floatIn 0.18s cubic-bezier(0.16, 1, 0.3, 1);
  }
  #draft-box.visible { display: flex; }

  @keyframes floatIn {
    from { opacity: 0; transform: translateY(10px) scale(0.96); }
    to { opacity: 1; transform: translateY(0) scale(1); }
  }

  .pill-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    font-size: 10px;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--cyan);
    font-weight: 700;
  }
  .target-chip {
    color: var(--muted);
    font-weight: 500;
    max-width: 170px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    text-transform: none;
  }
  .icon-close {
    background: none;
    border: none;
    color: var(--muted);
    cursor: pointer;
    font-size: 12px;
    padding: 0 3px;
    line-height: 1;
  }
  .icon-close:hover { color: #fff; }

  #pill-text {
    font-size: 12px;
    line-height: 1.45;
    color: var(--fg);
    max-height: 112px;
    overflow-y: auto;
    white-space: pre-wrap;
    word-break: break-word;
    user-select: text;
    -webkit-user-select: text;
  }

  .pill-actions {
    display: flex;
    align-items: center;
    gap: 5px;
    flex-wrap: wrap;
  }
  .pbtn {
    background: rgba(15, 25, 45, 0.9);
    color: var(--fg);
    border: 1px solid rgba(56, 189, 248, 0.35);
    border-radius: 8px;
    padding: 4px 9px;
    font: 700 10.5px var(--font);
    letter-spacing: 0.03em;
    cursor: pointer;
    transition: all 0.12s ease;
  }
  .pbtn:hover {
    border-color: var(--neon);
    color: #fff;
    box-shadow: 0 0 10px rgba(0, 245, 255, 0.28);
  }
  .pbtn.primary {
    background: linear-gradient(135deg, #0284c7, #00c8ff);
    color: #020813;
    border-color: var(--neon);
  }
  .pbtn.primary:hover {
    filter: brightness(1.1);
    color: #000;
  }

  /* Companion pairing drawer (mobile bridge info) */
  #pair-drawer {
    position: absolute;
    left: 16px;
    right: 16px;
    top: 8px;
    display: none;
    flex-direction: column;
    gap: 6px;
    background: var(--obsidian);
    border: 1px solid rgba(56, 189, 248, 0.55);
    border-radius: 12px;
    padding: 10px 12px;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.65), 0 0 16px rgba(0, 245, 255, 0.18);
    pointer-events: auto;
    animation: floatIn 0.18s cubic-bezier(0.16, 1, 0.3, 1);
  }
  #pair-drawer.visible { display: flex; }
  #connect-body {
    display: flex;
    flex-direction: column;
    gap: 4px;
    font-size: 10.5px;
  }
  .connect-item {
    display: flex;
    justify-content: space-between;
    gap: 8px;
    color: var(--muted);
  }
  .connect-val {
    color: var(--fg);
    font-weight: 700;
    text-align: right;
    word-break: break-all;
  }

  /* Compact 1-line floating prompt input */
  #ask-bar {
    position: absolute;
    left: 16px;
    right: 16px;
    bottom: 138px;
    display: none;
    align-items: center;
    gap: 6px;
    background: var(--obsidian);
    border: 1px solid var(--neon);
    border-radius: 999px;
    padding: 5px 8px 5px 13px;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.65), 0 0 18px rgba(0, 245, 255, 0.24);
    pointer-events: auto;
  }
  #ask-bar.visible { display: flex; }
  #ask-input {
    flex: 1;
    background: transparent;
    border: none;
    outline: none;
    color: #fff;
    font: 12px var(--font);
  }
  #ask-input::placeholder { color: var(--muted); }

  /* Radial Fan-Out Menu around the Plasma Orb */
  #radial-menu {
    position: absolute;
    left: 170px;
    top: 322px;
    width: 0;
    height: 0;
    pointer-events: none;
  }
  .rnode {
    position: absolute;
    left: -21px;
    top: -21px;
    width: 42px;
    height: 42px;
    border-radius: 50%;
    background: rgba(6, 12, 26, 0.92);
    border: 1px solid rgba(56, 189, 248, 0.55);
    color: var(--fg);
    font: 700 9.5px var(--font);
    letter-spacing: 0.04em;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    opacity: 0;
    transform: translate(0px, 0px) scale(0.35);
    transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1),
                opacity 0.16s ease,
                border-color 0.14s ease,
                box-shadow 0.14s ease;
    pointer-events: none;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.65), 0 0 10px rgba(56, 189, 248, 0.18);
  }
  #radial-menu.open .rnode {
    opacity: 1;
    transform: translate(var(--tx), var(--ty)) scale(1);
    pointer-events: auto;
  }
  .rnode:hover {
    border-color: var(--neon);
    color: #fff;
    box-shadow: 0 0 16px rgba(0, 245, 255, 0.52);
  }
  .rnode.active {
    background: rgba(0, 245, 255, 0.20);
    border-color: var(--neon);
    color: var(--neon);
  }
  .rnode.danger {
    border-color: var(--danger);
    color: var(--danger);
  }
  .rnode .ricon { font-size: 12px; line-height: 1; }
  .rnode .rlbl { font-size: 8px; margin-top: 2px; opacity: 0.9; }

  /* Core Chromatic Plasma Orb Anchor */
  #orb-anchor {
    position: absolute;
    left: 95px;
    top: 247px;
    width: 150px;
    height: 150px;
    display: flex;
    align-items: center;
    justify-content: center;
    pointer-events: none;
  }
  #plasma-canvas {
    width: 150px;
    height: 150px;
    display: block;
    pointer-events: none;
  }
  #orb-hit {
    position: absolute;
    width: 100px;
    height: 100px;
    border-radius: 50%;
    cursor: pointer;
    pointer-events: auto;
    background: transparent;
  }

  #micro-tag {
    position: absolute;
    left: 50%;
    bottom: 4px;
    transform: translateX(-50%);
    background: rgba(5, 10, 22, 0.80);
    border: 1px solid rgba(56, 189, 248, 0.35);
    border-radius: 999px;
    padding: 1px 8px;
    font: 700 9px var(--font);
    letter-spacing: 0.08em;
    color: var(--cyan);
    white-space: nowrap;
    pointer-events: none;
    transition: all 0.15s ease;
  }
  #micro-tag.listening {
    border-color: var(--neon);
    color: #fff;
    box-shadow: 0 0 12px rgba(0, 245, 255, 0.55);
  }
  #micro-tag.speaking {
    border-color: var(--magenta);
    color: #fff;
    box-shadow: 0 0 12px rgba(255, 43, 214, 0.50);
  }
</style>
</head>
<body>
<div id="stage">
  <!-- Floating Preview / Reply Pill -->
  <div id="draft-box">
    <div class="pill-head">
      <span id="pill-kind">DRAFT</span>
      <span class="target-chip" id="pill-target"></span>
      <button class="icon-close" title="Dismiss" onclick="dismissPill()">✕</button>
    </div>
    <div id="pill-text"></div>
    <div class="pill-actions" id="pill-actions-draft">
      <button class="pbtn primary" id="btn-paste" onclick="pasteDraft()">Paste</button>
      <button class="pbtn" id="btn-copy" onclick="copyDraft()">Copy</button>
      <button class="pbtn" onclick="askFromDraft()">Ask Ren</button>
      <button class="pbtn" onclick="revertDraft()">Raw</button>
    </div>
    <div class="pill-actions" id="pill-actions-reply" style="display:none;">
      <button class="pbtn primary" onclick="triggerListen('talk')">Reply</button>
      <button class="pbtn" id="btn-copy-reply" onclick="copyReply()">Copy</button>
      <button class="pbtn" onclick="ReplaySpeech()">Replay</button>
    </div>
  </div>

  <!-- Compact 1-line Ask Ren Input -->
  <div id="ask-bar">
    <input id="ask-input" type="text" placeholder="Ask Ren anything… (Enter)" />
    <button class="pbtn primary" onclick="submitAsk()">Send</button>
    <button class="icon-close" onclick="closeAsk()">✕</button>
  </div>

  <!-- 7-Node Radial Fan-Out Menu -->
  <div id="radial-menu">
    <button class="rnode" style="--tx:-100px; --ty:-18px;"
      title="Talk with Ren (Hold Alt+Space)" onclick="triggerListen('talk')">
      <span class="ricon">◉</span><span class="rlbl">TALK</span>
    </button>
    <button class="rnode" id="node-live" style="--tx:-100px; --ty:25px;"
      title="Gemini Live voice call (phone voice)" onclick="toggleLiveVoice()">
      <span class="ricon">☎</span><span class="rlbl" id="lbl-live">LIVE</span>
    </button>
    <button class="rnode" style="--tx:-82px; --ty:-61px;"
      title="Dictate to preview (Hold Ctrl+Shift)" onclick="triggerListen('dictate')">
      <span class="ricon">✦</span><span class="rlbl">DICT</span>
    </button>
    <button class="rnode" id="node-mode" style="--tx:-46px; --ty:-91px;"
      title="Cycle Dictation Mode" onclick="cycleMode()">
      <span class="ricon" id="lbl-mode-icon">⚡</span><span class="rlbl" id="lbl-mode">ELV</span>
    </button>
    <button class="rnode" style="--tx:0px; --ty:-102px;"
      title="Type a question to Ren" onclick="toggleAsk()">
      <span class="ricon">💬</span><span class="rlbl">ASK</span>
    </button>
    <button class="rnode" id="node-voice" style="--tx:46px; --ty:-91px;"
      title="Cycle Voice: Qwen / Deepgram / Studio / Mute" onclick="cycleVoice()">
      <span class="ricon">♫</span><span class="rlbl" id="lbl-voice">QWN</span>
    </button>
    <button class="rnode" id="node-pair" style="--tx:82px; --ty:-61px;"
      title="Pair phone / companion device" onclick="togglePair()">
      <span class="ricon">⇄</span><span class="rlbl">PAIR</span>
    </button>
    <button class="rnode" id="node-quit" style="--tx:100px; --ty:-18px;"
      title="Quit Ren (Ctrl+Alt+Q)" onclick="shutdownRen()">
      <span class="ricon" id="lbl-quit-icon">⏻</span><span class="rlbl" id="lbl-quit">QUIT</span>
    </button>
  </div>

  <!-- Companion Pairing Drawer -->
  <div id="pair-drawer">
    <div class="pill-head">
      <span>📱 COMPANION BRIDGE</span>
      <button class="icon-close" title="Close" onclick="togglePair()">✕</button>
    </div>
    <div id="connect-body">
      <div class="connect-item"><span>LAN IP:</span>
        <span class="connect-val" id="lan-ip">not detected</span></div>
      <div class="connect-item"><span>Tailscale IP:</span>
        <span class="connect-val" id="tailscale-ip">not detected</span></div>
      <div class="connect-item"><span>WebSocket:</span><span class="connect-val">ws://…/ws/connect</span></div>
      <div class="connect-item"><span>Token:</span>
        <span class="connect-val">~/.config/wren/auth-token</span></div>
    </div>
  </div>

  <!-- Workstation Chromatic Plasma Orb + 48-Bar Radial Voice Equalizer -->
  <div id="orb-anchor">
    <canvas id="plasma-canvas" width="300" height="300"></canvas>
    <div id="orb-hit"
      title="Click for menu · Drag to move · Alt+Space Talk · Ctrl+Shift Dictate"></div>
  </div>
  <div id="micro-tag">REN</div>
  <div id="approval-card"
       style="display:none;margin-top:8px;padding:10px;border:1px solid #334155;
              border-radius:10px;background:#0f172a">
    <div style="font-size:11px;color:#94a3b8;margin-bottom:4px">Pending Approval (editable JSON args)</div>
    <textarea id="approval-args-input" rows="3"
              style="width:100%;background:#020617;color:#e2e8f0;border:1px solid #334155;
                     border-radius:6px;font-family:monospace;font-size:11px;padding:6px"></textarea>
    <div style="display:flex;gap:6px;margin-top:6px">
      <button id="approval-revise-btn" type="button">Revise &amp; Approve</button>
      <button id="approval-deny-btn" type="button">Deny</button>
    </div>
  </div>
</div>

<script>
const urlParams = new URLSearchParams(window.location.search);
const authToken = urlParams.get('token') || '';
if (authToken) {
  const originalFetch = window.fetch;
  window.fetch = function(url, options = {}) {
    const opts = { ...options };
    opts.headers = new Headers(opts.headers || {});
    if (!opts.headers.has('Authorization')) {
      opts.headers.set('Authorization', `Bearer ${authToken}`);
    }
    return originalFetch(url, opts);
  };
}

// ---- Gemini Live phone voice (owner 1B, contract wren-gemini-live-voice) ----
// Transport: LiveKit room through the loopback bridge token relay. Wren never
// holds credentials — the minted session JWT passes through untouched.
// NOTE: browser mic capture needs a secure context (https or localhost) —
// plain http on a Tailnet IP blocks getUserMedia in most browsers.
let lkRoom = null;
let lkActive = false;
let lkAudioEls = [];

function liveVoiceSetState(label, color) {
  const lbl = document.getElementById('lbl-live');
  const node = document.getElementById('node-live');
  if (lbl) lbl.textContent = label;
  if (node) node.style.filter = color ? `drop-shadow(0 0 8px ${color})` : '';
}

function liveVoiceTeardown() {
  lkActive = false;
  try { lkAudioEls.forEach(el => { el.pause(); el.remove(); }); } catch (e) {}
  lkAudioEls = [];
  if (lkRoom) {
    try { lkRoom.disconnect(); } catch (e) {}
    lkRoom = null;
  }
  liveVoiceSetState('LIVE', '');
}

async function liveVoiceLoadClient() {
  if (window.LivekitClient) return;
  await new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = '/assets/livekit-client.js';
    s.onload = resolve;
    s.onerror = () => reject(new Error('livekit client asset failed to load'));
    document.head.appendChild(s);
  });
}

async function toggleLiveVoice() {
  if (lkActive) { liveVoiceTeardown(); return; }
  liveVoiceSetState('...', '#f59e0b');
  try {
    const tokResp = await fetch('/api/voice/livekit-token', { method: 'POST' });
    const tok = await tokResp.json();
    if (!tok || !tok.available || !tok.url || !tok.token) {
      const reason = (tok && tok.reason) || 'voice transport unavailable';
      console.warn('live voice unavailable:', reason);
      liveVoiceSetState('LIVE', '');
      return;
    }
    await liveVoiceLoadClient();
    const room = new LivekitClient.Room({ adaptiveStream: true, dynacast: true });
    lkRoom = room;
    room.on(LivekitClient.RoomEvent.TrackSubscribed, (track) => {
      if (track.kind === 'audio') {
        const el = track.attach();
        el.autoplay = true;
        document.body.appendChild(el);
        lkAudioEls.push(el);
      }
    });
    room.on(LivekitClient.RoomEvent.Disconnected, () => liveVoiceTeardown());
    await room.connect(tok.url, tok.token);
    await room.localParticipant.setMicrophoneEnabled(true);
    lkActive = true;
    liveVoiceSetState('END', '#22c55e');
  } catch (err) {
    console.warn('live voice failed:', err && err.message ? err.message : err);
    liveVoiceTeardown();
  }
}

// Reconcile WebKit DPI/text-scaling zoom with the native X11 input-shape rects,
// which are defined in device pixels. Scale #stage so stage px == device px.
(function fitStageToWindow() {
  const stage = document.getElementById('stage');
  const apply = () => {
    stage.style.position = 'absolute';
    stage.style.left = '0px';
    stage.style.top = '0px';
    stage.style.margin = '0';
    stage.style.transformOrigin = '0 0';
    const zx = window.innerWidth / 340;
    const zy = window.innerHeight / 390;
    stage.style.zoom = String(Math.min(zx, zy));
  };
  apply();
  window.addEventListener('resize', apply);
})();

const canvas = document.getElementById('plasma-canvas');
const ctx = canvas.getContext('2d');
const orbImg = new Image();
orbImg.src = '/api/orb-texture';

let appState = 'IDLE';
let appMode = 'elevate';
let ttsProvider = 'qwen';
let ttsMuted = false;
let isSpeaking = false;
let targetLevel = 0.0;
let smoothLevel = 0.0;

let menuOpen = false;
let askOpen = false;
let pairOpen = false;
let pillMode = null; // null | 'draft' | 'reply'
let currentDraftId = null;
let dismissedDraftId = null;
let lastSeenReply = '';
let firstPoll = true;
let replyHideTimer = null;
let quitArmed = false;
let quitTimer = null;
let lastRegion = '';

function syncHitRegion() {
  let next = 'orb';
  if (pillMode !== null || askOpen || pairOpen) next = 'expanded';
  else if (menuOpen) next = 'radial';
  if (next === lastRegion) return;
  lastRegion = next;
  fetch('/api/ui/hitregion', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mode: next })
  }).catch(() => {});
}

function setMenuOpen(v) {
  menuOpen = v;
  document.getElementById('radial-menu').classList.toggle('open', menuOpen);
  syncHitRegion();
}

// Drag-to-move vs click-to-bloom on the Orb
(function wireOrbPointer() {
  const hit = document.getElementById('orb-hit');
  let down = false;
  let dragged = false;
  let lastX = 0, lastY = 0;

  hit.addEventListener('mousedown', (e) => {
    if (e.button !== 0) return;
    down = true;
    dragged = false;
    lastX = e.screenX;
    lastY = e.screenY;
  });

  window.addEventListener('mousemove', (e) => {
    if (!down) return;
    const dx = e.screenX - lastX;
    const dy = e.screenY - lastY;
    if (Math.abs(dx) + Math.abs(dy) >= 4) {
      dragged = true;
      lastX = e.screenX;
      lastY = e.screenY;
      fetch('/api/ui/move', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dx, dy })
      }).catch(() => {});
    }
  });

  window.addEventListener('mouseup', async () => {
    if (!down) return;
    down = false;
    if (dragged) return;
    if (appState === 'LISTENING') {
      await fetch('/api/listen/stop', { method: 'POST' });
      pollStatus();
      return;
    }
    if (isSpeaking) {
      await fetch('/api/cancel', { method: 'POST' });
      pollStatus();
      return;
    }
    setMenuOpen(!menuOpen);
  });
})();

async function triggerListen(intent) {
  setMenuOpen(false);
  if (appState === 'LISTENING') {
    await fetch('/api/listen/stop', { method: 'POST' });
  } else {
    await fetch('/api/listen/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ intent })
    });
  }
  pollStatus();
}

const MODES = ['elevate', 'agent', 'brainstorm'];
const MODE_SHORT = { elevate: 'ELV', agent: 'AGT', brainstorm: 'BRN', talk: 'TLK' };
async function cycleMode() {
  const idx = (MODES.indexOf(appMode) + 1) % MODES.length;
  const next = MODES[idx];
  const r = await fetch('/api/mode', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mode: next })
  });
  if (r.ok) {
    appMode = next;
    document.getElementById('lbl-mode').innerText = MODE_SHORT[next] || 'ELV';
  }
}

const VOICES = [
  { provider: 'qwen', muted: false, label: 'QWN' },
  { provider: 'deepgram', muted: false, label: 'DGM' },
  { provider: 'voicestudio', muted: false, label: 'VST' },
  { provider: 'qwen', muted: true, label: 'OFF' },
];
let voiceIdx = 0;
async function cycleVoice() {
  voiceIdx = (voiceIdx + 1) % VOICES.length;
  const v = VOICES[voiceIdx];
  const r = await fetch('/api/voice/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider: v.provider, muted: v.muted })
  });
  if (r.ok) {
    ttsProvider = v.provider;
    ttsMuted = v.muted;
    document.getElementById('lbl-voice').innerText = v.label;
    document.getElementById('node-voice').classList.toggle('active', !v.muted);
  }
}

async function fetchConnect() {
  try {
    const res = await fetch('/api/connect');
    const data = await res.json();
    if (data.lan_ip) {
      document.getElementById('lan-ip').innerText = `${data.lan_ip}:${data.port}`;
    }
    if (data.tailscale_ip) {
      document.getElementById('tailscale-ip').innerText = `${data.tailscale_ip}:${data.port}`;
    }
  } catch (_) {}
}

function togglePair() {
  pairOpen = !pairOpen;
  document.getElementById('pair-drawer').classList.toggle('visible', pairOpen);
  if (pairOpen) { setMenuOpen(false); fetchConnect(); }
  syncHitRegion();
}

function toggleAsk() {
  if (askOpen) { closeAsk(); return; }
  setMenuOpen(false);
  askOpen = true;
  document.getElementById('ask-bar').classList.add('visible');
  syncHitRegion();
  fetch('/api/ui/focus', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ accept: true })
  }).then(() => {
    setTimeout(() => document.getElementById('ask-input').focus(), 60);
  }).catch(() => {});
}

function closeAsk() {
  askOpen = false;
  document.getElementById('ask-bar').classList.remove('visible');
  fetch('/api/ui/focus', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ accept: false })
  }).catch(() => {});
  syncHitRegion();
}

async function submitAsk() {
  const inp = document.getElementById('ask-input');
  const text = inp.value.trim();
  if (!text) return;
  inp.value = '';
  closeAsk();
  const r = await fetch('/api/converse', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text, speak: true })
  });
  if (r.ok) {
    const d = await r.json();
    lastSeenReply = d.text || '';
    showReplyPill(lastSeenReply);
  }
}

document.getElementById('ask-input').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') { e.preventDefault(); submitAsk(); }
  if (e.key === 'Escape') { e.preventDefault(); closeAsk(); }
});

function showDraftPill(draft, target) {
  clearTimeout(replyHideTimer);
  pillMode = 'draft';
  document.getElementById('pill-kind').innerText =
    (appMode || 'elevate').toUpperCase() + ' · R' + draft.revision;
  document.getElementById('pill-target').innerText = target ? ('→ ' + target.wm_class) : '';
  document.getElementById('pill-text').innerText = draft.text;
  document.getElementById('pill-actions-draft').style.display = 'flex';
  document.getElementById('pill-actions-reply').style.display = 'none';
  document.getElementById('draft-box').classList.add('visible');
  syncHitRegion();
}

function showReplyPill(replyText) {
  if (!replyText) return;
  clearTimeout(replyHideTimer);
  pillMode = 'reply';
  document.getElementById('pill-kind').innerText = 'REN · ' + (ttsProvider || 'VOICE').toUpperCase();
  document.getElementById('pill-target').innerText = '';
  document.getElementById('pill-text').innerText = replyText;
  document.getElementById('pill-actions-draft').style.display = 'none';
  document.getElementById('pill-actions-reply').style.display = 'flex';
  document.getElementById('draft-box').classList.add('visible');
  syncHitRegion();
  replyHideTimer = setTimeout(() => {
    if (pillMode === 'reply' && !isSpeaking) hidePill();
  }, 16000);
}

function hidePill() {
  pillMode = null;
  document.getElementById('draft-box').classList.remove('visible');
  syncHitRegion();
}

async function dismissPill() {
  if (pillMode === 'draft' && currentDraftId) {
    dismissedDraftId = currentDraftId;
    await fetch('/api/dismiss', { method: 'POST' }).catch(() => {});
  }
  hidePill();
}

async function pasteDraft() {
  const btn = document.getElementById('btn-paste');
  btn.innerText = '…';
  const r = await fetch('/api/paste', { method: 'POST' });
  if (r.ok) {
    btn.innerText = 'Pasted ✓';
    dismissedDraftId = currentDraftId;
    setTimeout(() => { btn.innerText = 'Paste'; hidePill(); }, 550);
  } else {
    const err = await r.json().catch(() => ({}));
    btn.innerText = 'Retry';
    document.getElementById('pill-target').innerText = err.detail ? err.detail.slice(0, 34) : 'focus app';
    setTimeout(() => { btn.innerText = 'Paste'; }, 1600);
  }
}

async function copyDraft() {
  const btn = document.getElementById('btn-copy');
  const r = await fetch('/api/copy', { method: 'POST' });
  if (r.ok) {
    btn.innerText = 'Copied ✓';
    setTimeout(() => { btn.innerText = 'Copy'; }, 1100);
  }
}

async function copyReply() {
  const txt = document.getElementById('pill-text').innerText;
  try { await navigator.clipboard.writeText(txt); } catch (_) {}
  const btn = document.getElementById('btn-copy-reply');
  btn.innerText = 'Copied ✓';
  setTimeout(() => { btn.innerText = 'Copy'; }, 1100);
}

async function ReplaySpeech() {
  const txt = document.getElementById('pill-text').innerText;
  if (!txt) return;
  await fetch('/api/speak', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text: txt })
  });
}

async function revertDraft() {
  await fetch('/api/revert', { method: 'POST' });
  pollStatus();
}

async function askFromDraft() {
  const txt = document.getElementById('pill-text').innerText.trim();
  if (!txt) return;
  dismissedDraftId = currentDraftId;
  const r = await fetch('/api/converse', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      text: `Discuss this draft I just dictated:\n>>>\n${txt}\n<<<`,
      src: 'draft', speak: true
    })
  });
  if (r.ok) {
    const d = await r.json();
    lastSeenReply = d.text || '';
    showReplyPill(lastSeenReply);
  }
}

async function shutdownRen() {
  const node = document.getElementById('node-quit');
  const lbl = document.getElementById('lbl-quit');
  if (!quitArmed) {
    quitArmed = true;
    node.classList.add('danger');
    lbl.innerText = 'SURE?';
    quitTimer = setTimeout(() => {
      quitArmed = false;
      node.classList.remove('danger');
      lbl.innerText = 'QUIT';
    }, 3000);
    return;
  }
  clearTimeout(quitTimer);
  await fetch('/api/shutdown', { method: 'POST' });
  document.getElementById('micro-tag').innerText = 'OFF';
}

// Workstation Chromatic Plasma Orb + 48-bar Radial Voice Equalizer
function renderOrb(nowMs) {
  const W = canvas.width, H = canvas.height;
  const cx = W * 0.5, cy = H * 0.5;
  const t = nowMs * 0.001;

  smoothLevel += (targetLevel - smoothLevel) * 0.28;
  const active = appState === 'LISTENING' || appState === 'PROCESSING' || isSpeaking || smoothLevel > 0.04;
  const lvl = Math.min(1.0, smoothLevel + (appState === 'PROCESSING' ? 0.25 : 0.0));

  ctx.clearRect(0, 0, W, H);

  const baseHue = isSpeaking ? (290 + Math.sin(t * 2.2) * 35)
    : (appState === 'LISTENING' ? ((t * 58) % 360) : (198 + Math.sin(t * 1.1) * 24));
  const coreR = 54 * (1.0 + Math.sin(t * 2.8) * 0.03 + lvl * 0.16);

  // 1. Soft outer plasma corona (fades strictly to alpha 0 inside canvas)
  const bloom = ctx.createRadialGradient(cx, cy, coreR * 0.35, cx, cy, 138);
  bloom.addColorStop(0, `hsla(${baseHue}, 100%, 66%, ${active ? 0.42 + lvl * 0.32 : 0.22})`);
  bloom.addColorStop(0.5, `hsla(${(baseHue + 95) % 360}, 100%, 58%, ${active ? 0.20 + lvl * 0.22 : 0.08})`);
  bloom.addColorStop(1, 'rgba(0,0,0,0)');
  ctx.fillStyle = bloom;
  ctx.beginPath();
  ctx.arc(cx, cy, 140, 0, Math.PI * 2);
  ctx.fill();

  // 2. Concentric shockwave rings when listening or speaking
  const ringCount = active ? 3 : 1;
  for (let rIdx = 0; rIdx < ringCount; rIdx++) {
    const ringR = coreR + 8 + rIdx * 16
      + (active ? ((t * 36 + rIdx * 14) % 22) + lvl * 12 : Math.sin(t * 2) * 2);
    ctx.beginPath();
    ctx.arc(cx, cy, Math.min(138, ringR), 0, Math.PI * 2);
    const ringAlpha = active ? (0.45 - rIdx * 0.11 + lvl * 0.2) : 0.22;
    ctx.strokeStyle = `hsla(${(baseHue + rIdx * 80) % 360}, 100%, 70%, ${ringAlpha})`;
    ctx.lineWidth = active ? (1.6 + lvl * 1.6) : 1.1;
    ctx.stroke();
  }

  // 3. Spherical clipped plasma core (Workstation ag-plasma-orb + procedural ribbons)
  ctx.save();
  ctx.beginPath();
  ctx.arc(cx, cy, coreR, 0, Math.PI * 2);
  ctx.clip();

  const coreBg = ctx.createRadialGradient(cx - coreR * 0.25, cy - coreR * 0.25, 4, cx, cy, coreR);
  coreBg.addColorStop(0, `hsla(${baseHue}, 95%, 62%, 0.95)`);
  coreBg.addColorStop(0.55, `hsla(${(baseHue + 65) % 360}, 90%, 28%, 0.95)`);
  coreBg.addColorStop(1, 'rgba(4, 8, 22, 0.96)');
  ctx.fillStyle = coreBg;
  ctx.fillRect(cx - coreR, cy - coreR, coreR * 2, coreR * 2);

  if (orbImg.complete && orbImg.naturalWidth > 0) {
    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(t * (active ? 0.35 : 0.12));
    ctx.globalCompositeOperation = 'screen';
    const hue = Math.round((baseHue - 195 + 360) % 360);
    const sat = 135 + Math.round(lvl * 85);
    const bri = 105 + Math.round(lvl * 35);
    ctx.filter = `hue-rotate(${hue}deg) saturate(${sat}%) brightness(${bri}%)`;
    const drawS = coreR * 2.55;
    ctx.drawImage(orbImg, -drawS * 0.5, -drawS * 0.5, drawS, drawS);
    ctx.restore();
  }

  // Procedural plasma energy filaments inside the sphere
  ctx.globalCompositeOperation = 'lighter';
  for (let f = 0; f < 4; f++) {
    ctx.beginPath();
    const fHue = (baseHue + f * 58) % 360;
    for (let x = -coreR; x <= coreR; x += 3) {
      const y = Math.sin(x * 0.065 + t * (2.6 + f * 0.7) + f) * (coreR * (0.28 + lvl * 0.32));
      const rot = t * 0.4 + f * 0.85;
      const rx = cx + x * Math.cos(rot) - y * Math.sin(rot);
      const ry = cy + x * Math.sin(rot) + y * Math.cos(rot);
      if (x === -coreR) ctx.moveTo(rx, ry);
      else ctx.lineTo(rx, ry);
    }
    ctx.strokeStyle = `hsla(${fHue}, 100%, 72%, ${0.42 + lvl * 0.38})`;
    ctx.lineWidth = 2.6 + lvl * 2.2;
    ctx.stroke();
  }

  // Specular 3D glass rim & crown highlight
  ctx.globalCompositeOperation = 'source-over';
  const gloss = ctx.createRadialGradient(cx - coreR * 0.32, cy - coreR * 0.36, 2, cx, cy, coreR);
  gloss.addColorStop(0, 'rgba(255, 255, 255, 0.55)');
  gloss.addColorStop(0.28, 'rgba(255, 255, 255, 0.08)');
  gloss.addColorStop(0.85, 'rgba(0, 0, 0, 0)');
  gloss.addColorStop(1, `hsla(${baseHue}, 100%, 76%, 0.55)`);
  ctx.fillStyle = gloss;
  ctx.fillRect(cx - coreR, cy - coreR, coreR * 2, coreR * 2);
  ctx.restore();

  // 4. 48-bar radial voice equalizer around the Plasma Orb
  const bars = 48;
  const rBase = coreR + 6;
  for (let i = 0; i < bars; i++) {
    const ang = (i / bars) * Math.PI * 2 + t * (active ? 0.55 : 0.18);
    const wave = 0.25 + 0.75 * Math.abs(Math.sin(i * 0.55 + t * (active ? 7.2 : 2.0)));
    const amp = active ? wave * (8 + lvl * 34) : wave * 3.0;
    ctx.beginPath();
    ctx.moveTo(cx + Math.cos(ang) * rBase, cy + Math.sin(ang) * rBase);
    ctx.lineTo(cx + Math.cos(ang) * (rBase + amp), cy + Math.sin(ang) * (rBase + amp));
    ctx.strokeStyle = `hsla(${(baseHue + i * 5) % 360}, 100%, 72%, ${active ? 0.88 : 0.36})`;
    ctx.lineWidth = active ? 2.1 : 1.3;
    ctx.stroke();
  }

  // 5. Spinning orbital arcs while synthesizing/processing
  if (appState === 'PROCESSING') {
    for (let k = 0; k < 2; k++) {
      ctx.beginPath();
      const a0 = t * (4.2 - k * 7.5) + k * Math.PI;
      ctx.arc(cx, cy, coreR + 16 + k * 7, a0, a0 + 1.35);
      ctx.strokeStyle = k === 0 ? '#00f5ff' : '#ffd166';
      ctx.lineWidth = 2.6;
      ctx.stroke();
    }
  }

  requestAnimationFrame(renderOrb);
}
requestAnimationFrame(renderOrb);

async function pollStatus() {
  try {
    const r = await fetch('/api/status');
    if (!r.ok) return;
    const d = await r.json();

    appState = d.state || 'IDLE';
    appMode = d.mode || 'elevate';
    isSpeaking = Boolean(d.is_speaking);
    targetLevel = Number(d.voice_level || 0);
    ttsProvider = d.tts_provider || 'qwen';
    ttsMuted = Boolean(d.tts_muted);

    document.getElementById('lbl-mode').innerText = MODE_SHORT[appMode] || 'ELV';
    document.getElementById('lbl-voice').innerText = ttsMuted ? 'OFF'
      : (ttsProvider === 'deepgram' ? 'DGM' : (ttsProvider === 'voicestudio' ? 'VST' : 'QWN'));

    const tag = document.getElementById('micro-tag');
    tag.className = '';
    if (appState === 'LISTENING') {
      tag.innerText = 'LISTENING';
      tag.classList.add('listening');
    } else if (appState === 'PROCESSING') {
      tag.innerText = 'THINKING';
      tag.classList.add('listening');
    } else if (isSpeaking) {
      tag.innerText = 'SPEAKING';
      tag.classList.add('speaking');
    } else if (d.current_draft && d.current_draft.id !== dismissedDraftId) {
      tag.innerText = 'READY';
    } else {
      tag.innerText = 'REN';
    }

    if (d.current_draft && d.current_draft.id !== dismissedDraftId) {
      currentDraftId = d.current_draft.id;
      showDraftPill(d.current_draft, d.active_target);
    } else if (pillMode === 'draft' && !d.current_draft) {
      hidePill();
    }

    if (d.last_reply && d.last_reply !== lastSeenReply) {
      const wasFirst = firstPoll;
      lastSeenReply = d.last_reply;
      if (!wasFirst) showReplyPill(d.last_reply);
    }
    firstPoll = false;
  } catch (_) {
  } finally {
    const fast = appState === 'LISTENING' || appState === 'PROCESSING' || isSpeaking;
    setTimeout(pollStatus, fast ? 130 : 600);
  }
}

syncHitRegion();
pollStatus();
</script>
</body>
</html>
"""


def create_app(
    controller: WrenController | None = None,
    auth_token: str | None = None,
    window_hooks: Any = None,
) -> FastAPI:
    if controller is None:
        controller = WrenController()
    controller.live_snapshotter = LiveContextSnapshotter()
    controller.live_engine = LiveConversationEngine(
        controller=controller, snapshotter=controller.live_snapshotter
    )

    from wren.core.pairing import PairingError, PairingManager

    pairing = PairingManager()

    active_auth_token, _replaced = resolve_auth_token(auth_token, persist=False)
    local_capability = secrets.token_urlsafe(32)
    local_principal_id = hashlib.sha256(
        b"wren-local-operator-v1\0" + local_capability.encode("ascii")
    ).hexdigest()
    local_agent = {
        "principal_id": local_principal_id,
        "installation_id": hashlib.sha256(
            b"wren-local-install-v1\0" + local_capability.encode("ascii")
        ).hexdigest()[:32],
        "name": "local",
        "scopes": ["*"],
        "local_operator": True,
    }

    mcp_transport = None
    try:
        from wren.mcp.http import create_mcp_transport

        mcp_transport = create_mcp_transport(controller, active_auth_token)
    except Exception as exc:
        logging.getLogger(__name__).warning("Ren MCP HTTP transport unavailable: %s", exc)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if mcp_transport is not None:
            async with mcp_transport.manager.run():
                yield
        else:
            yield

    from wren.wave3.telemetry import TaskTelemetry, default_traces_path, read_traces

    telemetry = getattr(controller, "telemetry", None)
    if telemetry is None:
        telemetry = TaskTelemetry(audit_log_path=default_traces_path())
        controller.telemetry = telemetry

    app = FastAPI(title="Wren Assistant", lifespan=lifespan)

    # While a remote MCP agent holds the session lease, these local action
    # endpoints yield (409) so the agent runs uncontested. Deliberately NOT
    # blocked: GETs (monitoring), /api/ui/* (orb geometry must stay live),
    # /api/screen/phone (pushes context the agent reads), /api/shutdown and
    # /api/conversation/clear and /api/session/release (user escape hatches).
    REMOTE_YIELD_PATHS = {
        "/api/listen/start", "/api/listen/stop",
        "/api/dictate",
        "/api/revise", "/api/revert", "/api/copy", "/api/paste",
        "/api/dismiss", "/api/cancel", "/api/speak",
        "/api/mode", "/api/voice/config",
        "/api/files/read", "/api/files/attach",
        "/api/clipboard/edit", "/api/browser/act",
        "/api/workspace/read", "/api/workspace/write",
    }

    @app.middleware("http")
    async def enforce_nonloopback_auth(request: Request, call_next):
        t0 = time.monotonic()
        path = request.url.path
        skip_trace = path in {"/mcp", "/mcp/"}
        agent = None
        response = None
        err_name: str | None = None
        try:
            local_request = is_exact_loopback_request(request)
            anonymous_surface = (
                local_request
                and request.method == "GET"
                and path in {"/", "/api/orb-texture"}
            )
            pair_public = path in {"/api/pair/complete", "/api/pair/envelope"}
            token = extract_token_from_request(request)
            if pair_public:
                if request.method != "POST":
                    response = JSONResponse(
                        status_code=405, content={"detail": "Method not allowed"}
                    )
                    return response
                agent = None
            elif token:
                from wren.core.auth import resolve_agent

                try:
                    agent = resolve_agent(token, active_auth_token)
                except Exception:
                    agent = None
                if agent is None:
                    response = JSONResponse(
                        status_code=401,
                        content={"detail": "Unauthorized: valid bearer token required"},
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                    return response
            elif (
                local_request
                and path not in {"/mcp", "/mcp/"}
                and secrets.compare_digest(
                    request.cookies.get(LOCAL_COOKIE_NAME, ""), local_capability
                )
            ):
                agent = local_agent
                if request.method not in {"GET", "HEAD"} and not origin_matches_request(request):
                    response = JSONResponse(
                        status_code=403,
                        content={"detail": "Exact same-origin Origin required for local actions"},
                    )
                    return response
            elif not anonymous_surface:
                response = JSONResponse(
                    status_code=401,
                    content={"detail": "Unauthorized: local capability or bearer token required"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
                return response
            request.state.agent = agent

            scopes = set((agent or {}).get("scopes") or [])
            approval_post = "approve" in scopes and path.startswith("/api/approvals/")
            if (
                agent is not None
                and not agent.get("local_operator")
                and request.method != "GET"
                and path.startswith("/api/")
                and "*" not in scopes
                and "write" not in scopes
                and not approval_post
            ):
                response = JSONResponse(
                    status_code=403,
                    content={"detail": f"agent '{agent.get('name')}' has read-only scope"},
                )
                return response

            if (
                agent is not None
                and agent.get("local_operator")
                and controller.remote_session_active
                and request.method != "GET"
                and path in REMOTE_YIELD_PATHS
            ):
                response = JSONResponse(
                    status_code=409,
                    content={
                        "error": "remote_agent_session",
                        "detail": (
                            "A remote MCP agent is driving Ren; "
                            "local actions yield until it disconnects."
                        ),
                        "retry_after_s": round(
                            max(0.0, controller._remote_session_until - time.time()), 1
                        ),
                    },
                )
                return response

            response = await call_next(request)
            return response
        except Exception as exc:
            err_name = type(exc).__name__
            raise
        finally:
            if not skip_trace:
                status_code = response.status_code if response is not None else 500
                trace_agent = agent or getattr(request.state, "agent", None) or {}
                telemetry.record_span(
                    "http.request",
                    {
                        "route": path,
                        "method": request.method,
                        "principal_id": trace_agent.get("principal_id") or "anonymous",
                        "http.status_code": status_code,
                    },
                    status="ok" if status_code < 400 and err_name is None else "error",
                    duration_ms=round((time.monotonic() - t0) * 1000.0, 3),
                    error=err_name,
                )

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        response = HTMLResponse(content=FLOATING_PLASMA_ORB_HTML)
        if is_exact_loopback_request(request):
            response.set_cookie(
                key=LOCAL_COOKIE_NAME,
                value=local_capability,
                httponly=True,
                samesite="strict",
                path="/",
            )
        return response

    @app.get("/api/orb-texture")
    def get_orb_texture():
        texture = workstation_orb_texture_path()
        if texture.is_file():
            return Response(
                content=texture.read_bytes(),
                media_type="image/jpeg",
                headers={"Cache-Control": "public, max-age=3600"},
            )
        return Response(status_code=204)

    @app.get("/api/connect")
    def get_connect_info():
        ips = get_network_ips()
        return {
            "status": "ready",
            "state": controller.state.value,
            "mode": controller.mode,
            "lan_ip": ips["lan_ip"],
            "tailscale_ip": ips["tailscale_ip"],
            "port": 8765,
            "auth_required": True,
            "endpoints": {
                "ws_connect": "/ws/connect",
                "status": "/api/status",
                "mode": "/api/mode",
                "listen_start": "/api/listen/start",
                "listen_stop": "/api/listen/stop",
                "screen_active": "/api/screen/active",
                "files_search": "/api/files/search",
                "dictate": "/api/dictate",
                "converse": "/api/converse",
                "paste_preview": "/api/paste/preview",
                "screen_phone": "/api/screen/phone",
                "browser": "/api/browser/act",
                "workspace": "/api/workspace/list",
                "mcp": "stdio ren-mcp",
            },
        }

    @app.get("/api/whoami")
    def whoami(request: Request):
        """Echo the principal the workstation resolved for this request."""
        agent = getattr(request.state, "agent", None)
        if agent is None:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return {
            "principal_id": agent.get("principal_id"),
            "name": agent.get("name"),
            "scopes": list(agent.get("scopes") or []),
            "installation_id": agent.get("installation_id"),
            "local_operator": bool(agent.get("local_operator")),
        }

    class PairCompleteRequest(BaseModel):
        code_proof: str
        client_nonce: str
        device_id: str
        device_public_key: str
        signature: str
        device_name: str = ""
        client_time: float | None = None

    class PairRevokeRequest(BaseModel):
        device_id: str

    def _require_local_orb(request: Request) -> dict:
        agent = getattr(request.state, "agent", None) or {}
        if not agent.get("local_operator") or not is_exact_loopback_request(request):
            raise HTTPException(
                status_code=403,
                detail="Pairing management requires the trusted-local Orb",
            )
        return agent

    def _run_paired_op(op: str, args: dict, agent: dict) -> dict:
        if op == "whoami":
            return {
                "principal_id": agent.get("principal_id"),
                "name": agent.get("name"),
                "scopes": list(agent.get("scopes") or []),
                "installation_id": agent.get("installation_id"),
                "paired_device": True,
            }
        if op == "status":
            return controller.status_dict(mcp_transport is not None)
        if op == "converse":
            text = str(args.get("text") or "")[:8000]
            if not text.strip():
                raise HTTPException(status_code=400, detail="text is required")
            reply = controller.converse(text, source="paired-device")
            return {"type": "assistant_message", "text": reply, "requires_confirm": True}
        if op == "dictate":
            text = str(args.get("text") or "")[:20000]
            draft = controller.accept_dictation(text, source="paired-device")
            return {
                "type": "paste_preview",
                "requires_confirm": True,
                "raw": text,
                "draft": {"id": draft.id, "text": draft.text, "revision": draft.revision},
            }
        if op == "screen_context":
            return controller.note_phone_screen(
                str(args.get("package") or ""), str(args.get("text") or "")
            )
        if op == "handoff_list":
            return {
                "handoffs": controller.memory.list_handoffs(
                    args.get("status"), principal=agent
                )
            }
        if op == "handoff_create":
            from wren.core.audit_md import append_audit_entry

            created = controller.memory.create_handoff(
                str(args.get("task") or ""),
                args.get("requires"),
                created_by=agent.get("name", "device"),
                creator_principal=agent.get("principal_id"),
            )
            append_audit_entry(
                "handoff.create",
                principal_id=created.get("creator_principal") or agent.get("principal_id") or "anonymous",
                actor_name=agent.get("name", "device"),
                summary=f"id={created.get('id')} task={args.get('task', '')}",
            )
            return created
        if op == "handoff_claim":
            from wren.core.audit_md import append_audit_entry
            from wren.mcp.server import _trusted_capabilities

            caps = _trusted_capabilities(agent, controller.memory)
            claimed = controller.memory.claim_handoff(
                agent.get("name", "device"), caps, claimant_principal=agent.get("principal_id")
            )
            if claimed:
                append_audit_entry(
                    "handoff.claim",
                    principal_id=(
                        claimed.get("claimant_principal")
                        or agent.get("principal_id")
                        or "anonymous"
                    ),
                    actor_name=agent.get("name", "device"),
                    summary=f"id={claimed.get('id')} task={claimed.get('task', '')}",
                )
            return claimed or {"status": "no_open_handoffs"}
        if op == "handoff_complete":
            from wren.core.audit_md import append_audit_entry

            hid = int(args.get("id") or 0)
            result_text = str(args.get("result") or "")
            ok = bool(args.get("ok", True))
            done = controller.memory.complete_handoff(
                hid, result_text, ok, claimant_principal=agent.get("principal_id")
            )
            append_audit_entry(
                "handoff.complete",
                principal_id=agent.get("principal_id") or "anonymous",
                actor_name=agent.get("name", "device"),
                summary=f"id={hid} status={done.get('status')}",
            )
            return done
        raise HTTPException(
            status_code=403,
            detail=f"Operation '{op}' is not allowed for paired devices",
        )

    @app.post("/api/pair/challenge")
    def pair_challenge(request: Request):
        from wren.core.audit_md import append_audit_entry

        agent = _require_local_orb(request)
        try:
            out = pairing.create_challenge()
        except PairingError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e)) from e
        append_audit_entry(
            "pairing.challenge",
            principal_id=agent.get("principal_id") or "local:orb",
            actor_name=agent.get("name") or "local",
            summary=f"pairing_id={out['pairing_id']} expires_at={out['expires_at']}",
        )
        return out

    @app.get("/api/pair/devices")
    def pair_devices(request: Request):
        _require_local_orb(request)
        return {"devices": pairing.list_devices()}

    @app.post("/api/pair/revoke")
    def pair_revoke(req: PairRevokeRequest, request: Request):
        from wren.core.audit_md import append_audit_entry

        agent = _require_local_orb(request)
        try:
            out = pairing.revoke_device(req.device_id)
        except PairingError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e)) from e
        append_audit_entry(
            "pairing.revoke",
            principal_id=agent.get("principal_id") or "local:orb",
            actor_name=agent.get("name") or "local",
            summary=f"device_id={out['device_id']} generation={out['key_generation']}",
        )
        return out

    @app.post("/api/pair/complete")
    def pair_complete(req: PairCompleteRequest, request: Request):
        from wren.core.audit_md import append_audit_entry

        try:
            out = pairing.complete_pairing(
                code_proof=req.code_proof,
                client_nonce=req.client_nonce,
                device_id=req.device_id,
                device_public_key=req.device_public_key,
                signature=req.signature,
                device_name=req.device_name,
                client_time=req.client_time,
            )
        except PairingError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e)) from e
        append_audit_entry(
            "pairing.complete",
            principal_id=out["principal_id"],
            actor_name=f"device:{out['device_id']}",
            summary=f"device_id={out['device_id']} generation={out['key_generation']}",
        )
        return out

    @app.post("/api/pair/envelope")
    async def pair_envelope(request: Request):
        from wren.core.audit_md import append_audit_entry

        try:
            envelope = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="malformed envelope") from exc
        try:
            payload, device = pairing.open_from_device(envelope)
        except PairingError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e)) from e
        agent = pairing.device_agent(device)
        request.state.agent = agent
        op = str(payload.get("op") or "")
        args = payload.get("args") or {}
        if not isinstance(args, dict):
            raise HTTPException(status_code=400, detail="args must be an object")
        try:
            result = _run_paired_op(op, args, agent)
        except HTTPException:
            raise
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e)) from e
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        try:
            sealed = pairing.seal_for_device(
                device["device_id"],
                {"ok": True, "op": op, "result": result},
                counter=int(envelope["counter"]),
            )
        except PairingError as e:
            raise HTTPException(status_code=e.status_code, detail=str(e)) from e
        append_audit_entry(
            "pairing.envelope",
            principal_id=agent["principal_id"],
            actor_name=agent["name"],
            summary=f"op={op} device={device['device_id']}",
        )
        return sealed

    @app.get("/api/traces")
    def get_traces(request: Request, limit: int = 50):
        agent = getattr(request.state, "agent", None)
        scopes = set((agent or {}).get("scopes") or [])
        if agent is None or (
            not agent.get("local_operator")
            and "*" not in scopes
            and "admin" not in scopes
        ):
            raise HTTPException(status_code=403, detail="Admin or local operator scope required")
        return {"traces": read_traces(path=telemetry.audit_log_path, limit=limit)}

    class SecretSetRequest(BaseModel):
        name: str
        value: str
        origin: str
        note: str = ""

    class SecretRequestPayload(BaseModel):
        name: str
        origin: str
        reason: str = ""

    @app.get("/api/secrets")
    def secrets_list():
        from wren.core.secrets import SealedSecretStore, SecretStoreError

        try:
            return {"secrets": SealedSecretStore().list_secrets()}
        except SecretStoreError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/secrets")
    def secrets_set(req: SecretSetRequest, request: Request):
        from wren.core.audit_md import append_audit_entry
        from wren.core.secrets import SealedSecretStore, SecretStoreError

        agent = getattr(request.state, "agent", None) or {}
        if not agent.get("local_operator"):
            raise HTTPException(
                status_code=403,
                detail="Secrets may only be entered locally via the Orb",
            )
        try:
            meta = SealedSecretStore().set_secret(
                req.name, req.value, req.origin, note=req.note
            )
            append_audit_entry(
                "secret.store",
                principal_id=agent.get("principal_id") or "local:orb",
                actor_name=agent.get("name") or "local",
                summary=f"name={meta['name']} origin={meta['origin']}",
            )
            return {"status": "stored", **meta}
        except SecretStoreError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.delete("/api/secrets/{name}")
    def secrets_delete(name: str, request: Request):
        from wren.core.audit_md import append_audit_entry
        from wren.core.secrets import SealedSecretStore, SecretStoreError

        agent = getattr(request.state, "agent", None) or {}
        if not agent.get("local_operator"):
            raise HTTPException(
                status_code=403,
                detail="Secrets may only be deleted locally via the Orb",
            )
        try:
            deleted = SealedSecretStore().delete_secret(name)
            append_audit_entry(
                "secret.delete",
                principal_id=agent.get("principal_id") or "local:orb",
                actor_name=agent.get("name") or "local",
                summary=f"name={name} deleted={deleted}",
            )
            return {"status": "deleted", "name": name, "deleted": deleted}
        except SecretStoreError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/secrets/request")
    def secrets_request(req: SecretRequestPayload, request: Request):
        import uuid

        from wren.core.audit_md import append_audit_entry
        from wren.core.secrets import SecretStoreError, normalize_origin, validate_secret_name

        agent = getattr(request.state, "agent", None) or {}
        try:
            clean_name = validate_secret_name(req.name)
            clean_origin = normalize_origin(req.origin)
        except SecretStoreError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        reason = str(req.reason or "")[:200]
        session_id = uuid.uuid4().hex
        ws = controller.agentwork
        ws.begin(session_id, agent, None)
        action, _created = ws.ledger.reserve_action(
            session_id,
            agent,
            "ren_secret_request",
            {"name": clean_name, "origin": clean_origin, "reason": reason},
        )
        approval = ws.bridge.open(
            action["id"],
            expected_postcondition={
                "type": "local_orb_secret_entry",
                "name": clean_name,
                "origin": clean_origin,
            },
        )
        append_audit_entry(
            "secret.request",
            principal_id=agent.get("principal_id") or "anonymous",
            actor_name=agent.get("name") or "agent",
            summary=f"name={clean_name} origin={clean_origin}",
        )
        return {
            "type": "secret_request_pending",
            "action_id": action["id"],
            "approval_id": approval.get("approval_id") or action["id"],
            "session_id": session_id,
            "name": clean_name,
            "origin": clean_origin,
            "requires_local_orb_entry": True,
        }

    class ApprovalReviseRequest(BaseModel):
        revised_args: dict
        approve: bool = False
        reason: str | None = None
        expected_digest: str | None = None

    class ApprovalResolveRequest(BaseModel):
        approved: bool
        reason: str | None = None
        expected_digest: str | None = None

    @app.get("/api/approvals")
    def approvals_list(request: Request):
        agent = getattr(request.state, "agent", None)
        if agent is None:
            raise HTTPException(status_code=401, detail="Unauthorized")
        return {"approvals": controller.agentwork.bridge.list_pending(agent)}

    @app.post("/api/approvals/{action_id}/revise")
    def approvals_revise(action_id: str, req: ApprovalReviseRequest, request: Request):
        from wren.agentwork import ActionNotFound, AgentWorkError
        from wren.core.audit_md import append_audit_entry

        agent = getattr(request.state, "agent", None) or {}
        scopes = set(agent.get("scopes") or [])
        if not agent.get("local_operator") and not scopes.intersection({"approve", "*"}):
            raise HTTPException(status_code=403, detail="approval scope required")
        try:
            out = controller.agentwork.bridge.revise(
                action_id,
                req.revised_args,
                agent,
                approve=req.approve,
                reason=req.reason,
                expected_digest=req.expected_digest,
            )
            append_audit_entry(
                "approval.revise",
                principal_id=agent.get("principal_id") or "anonymous",
                actor_name=agent.get("name") or "approver",
                summary=(
                    f"action_id={action_id} "
                    f"ver={out.get('approval_version')} status={out.get('status')}"
                ),
            )
            return out
        except ActionNotFound as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except AgentWorkError as e:
            code = 403 if ("self approval" in str(e) or "scope required" in str(e)) else 400
            raise HTTPException(status_code=code, detail=str(e)) from e

    @app.post("/api/approvals/{action_id}/resolve")
    def approvals_resolve(action_id: str, req: ApprovalResolveRequest, request: Request):
        from wren.agentwork import ActionNotFound, AgentWorkError

        agent = getattr(request.state, "agent", None) or {}
        scopes = set(agent.get("scopes") or [])
        if not agent.get("local_operator") and not scopes.intersection({"approve", "*"}):
            raise HTTPException(status_code=403, detail="approval scope required")
        try:
            return controller.agentwork.bridge.resolve(
                action_id,
                req.approved,
                agent,
                reason=req.reason,
                expected_digest=req.expected_digest,
            )
        except ActionNotFound as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except AgentWorkError as e:
            code = 403 if ("self approval" in str(e) or "scope required" in str(e)) else 400
            raise HTTPException(status_code=code, detail=str(e)) from e

    @app.post("/api/mode")
    def set_mode(req: ModeRequest):
        try:
            new_mode = controller.set_mode(req.mode)
            return {"status": "ok", "mode": new_mode}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/assets/livekit-client.js")
    def livekit_client_asset():
        """Vendored pinned LiveKit browser client (2.15.8) — zero CDN dependency."""
        from fastapi.responses import FileResponse
        asset = Path(__file__).parent / "assets" / "livekit-client.umd.js"
        if not asset.is_file():
            raise HTTPException(status_code=404, detail="livekit client asset missing")
        return FileResponse(asset, media_type="application/javascript")

    @app.post("/api/voice/livekit-token")
    def voice_livekit_token(request: Request):
        """Broker a LiveKit session token through the loopback bridge relay.

        Wren never holds LiveKit credentials — the minted JWT passes through
        untouched, with only the loopback URL rewritten for the client's host.
        """
        try:
            body_host = ""
            try:
                client_host = request.client.host if request.client else ""
                body_host = client_host or ""
            except Exception:
                body_host = ""
            from wren.voice.livekit_relay import LivekitRelay

            relay = LivekitRelay()
            # the phone reaches LiveKit on the same host it reaches Wren —
            # use the request's target host, not the client source address
            target_host = (request.url.hostname or "").strip()
            out = relay.mint(room="dgf-workstation", client_host=target_host or body_host)
            return out
        except Exception as exc:
            return {"ok": False, "available": False, "reason": f"relay_error:{type(exc).__name__}"}

    @app.get("/api/voice/livekit-config")
    def voice_livekit_config():
        """Voice surface state for the phone UI — backend mode and breaker state."""
        sess = getattr(controller, "live_session", None)
        return {
            "voice_backend": getattr(controller, "voice_backend_mode", "cascade"),
            "live_session_present": sess is not None,
            "breaker": sess.breaker.state() if sess is not None else "closed",
            "livekit_endpoint": True,
        }

    @app.get("/api/voice/config")
    def get_voice_config():
        cfg = {
            "provider": controller.tts.provider,
            "muted": controller.tts.muted,
            "last_provider_used": controller.tts.last_provider_used,
        }
        vp = getattr(controller, "voice_pipeline", None)
        if vp is not None:
            cfg.update(vp.config_dict())
        return cfg

    @app.post("/api/voice/config")
    def set_voice_config(req: VoiceConfigRequest):
        try:
            if req.provider is not None:
                controller.tts.set_provider(req.provider)
            if req.muted is not None:
                controller.tts.muted = bool(req.muted)
                if controller.tts.muted:
                    controller.tts.stop()
            vp = getattr(controller, "voice_pipeline", None)
            if vp is not None:
                if req.hands_free is not None:
                    vp.hands_free = bool(req.hands_free)
                if req.wake_word_enabled is not None:
                    vp.wake_word_enabled = bool(req.wake_word_enabled)
                if req.barge_in_enabled is not None:
                    vp.barge_in_enabled = bool(req.barge_in_enabled)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        resp = {
            "status": "ok",
            "provider": controller.tts.provider,
            "muted": controller.tts.muted,
        }
        vp = getattr(controller, "voice_pipeline", None)
        if vp is not None:
            resp.update(vp.config_dict())
        return resp

    @app.post("/api/ui/hitregion")
    def set_ui_hitregion(req: HitRegionRequest):
        if window_hooks is not None and hasattr(window_hooks, "set_hit_region"):
            window_hooks.set_hit_region(req.mode)
        return {"status": "ok", "mode": req.mode}

    @app.post("/api/ui/move")
    def move_ui_window(req: WindowMoveRequest):
        if window_hooks is not None and hasattr(window_hooks, "move_by"):
            window_hooks.move_by(req.dx, req.dy)
        return {"status": "ok"}

    @app.post("/api/ui/focus")
    def focus_ui_window(req: WindowFocusRequest):
        if window_hooks is not None and hasattr(window_hooks, "set_focusable"):
            window_hooks.set_focusable(req.accept)
        return {"status": "ok", "accept": req.accept}

    @app.get("/api/status")
    def get_status():
        return controller.status_dict(mcp_transport is not None)

    @app.post("/api/listen/start")
    def start_listen(req: ListenStartRequest | None = None):
        intent = req.intent if req is not None else "auto"
        try:
            controller.start_listening(intent=intent)
            return {"status": "listening", "intent": intent}
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/listen/stop")
    def stop_listen():
        try:
            draft = controller.stop_listening()
            if draft is not None:
                return {
                    "status": "draft_ready",
                    "revision": draft.revision,
                    "text": draft.text,
                }
            return {
                "status": "idle",
                "reply": controller.last_reply,
                "text": controller.last_reply,
            }
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/revise")
    def revise_draft(req: ReviseRequest):
        try:
            draft = controller.revise(req.instruction)
            return {
                "status": "revised",
                "revision": draft.revision,
                "text": draft.text,
            }
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/revert")
    def revert_draft():
        try:
            draft = controller.revert_to_raw()
            return {
                "status": "reverted",
                "revision": draft.revision if draft else 0,
                "text": draft.text if draft else "",
            }
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/copy")
    def copy_draft():
        try:
            whash = controller.copy_current_draft()
            return {"status": "copied", "hash": whash}
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/paste")
    def paste_draft():
        try:
            receipt = controller.paste_current_draft()
            return {"status": "pasted", "outcome": receipt.outcome, "evidence": receipt.evidence}
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/dismiss")
    def dismiss_draft():
        controller.buffer.clear()
        controller.cancel()
        return {"status": "dismissed"}

    @app.post("/api/cancel")
    def cancel():
        controller.cancel()
        return {"status": "cancelled"}

    @app.post("/api/speak")
    def speak(req: SpeakRequest):
        """Speak text aloud via Qwen primary -> Deepgram Aura fallback."""
        text = req.text.strip()[:2000]
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        controller.speak_async(text, provider=req.provider)
        return {"status": "speaking", "provider": req.provider or controller.tts.provider}

    @app.post("/api/shutdown")
    def shutdown():
        """Stop the Ren service cleanly."""
        def _stop():
            time.sleep(0.6)
            try:
                subprocess.run(
                    ["systemctl", "--user", "stop", "wren.service"],
                    timeout=10,
                    capture_output=True,
                )
            except Exception:
                pass
            os._exit(0)

        threading.Thread(target=_stop, daemon=True).start()
        return {"status": "stopping"}

    @app.get("/api/files/roots")
    def get_file_roots():
        return {"roots": controller.file_ingest.get_available_roots()}

    @app.get("/api/files/search")
    def search_files(q: str = ""):
        results = controller.file_ingest.search(q)
        return {"results": results}

    @app.post("/api/files/read")
    def read_file(req: ReadFileRequest):
        try:
            content = controller.file_ingest.read_file(req.file_path)
            return {"path": req.file_path, "content": content}
        except FileIngestError as e:
            raise HTTPException(status_code=403, detail=str(e)) from e
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e)) from e

    @app.post("/api/files/attach")
    def attach_file(req: AttachFileRequest):
        try:
            attached = controller.attach_file(req.file_path)
            return {"ok": True, "attached_name": attached["name"], "path": attached["path"]}
        except FileIngestError as e:
            raise HTTPException(status_code=403, detail=str(e)) from e
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e)) from e

    @app.get("/api/screen/active")
    def get_screen_active():
        ctx = controller.get_screen_context(capture_screenshot=False)
        return {
            "app_name": ctx.app_name,
            "window_title": ctx.window_title,
            "window_id": ctx.window_id,
            "is_browser": ctx.is_browser,
            "is_editor": ctx.is_editor,
            "is_terminal": ctx.is_terminal,
            "timestamp": ctx.timestamp,
        }

    @app.get("/api/screen/capture")
    def get_screen_capture():
        ctx = controller.get_screen_context(capture_screenshot=True)
        return {
            "app_name": ctx.app_name,
            "window_title": ctx.window_title,
            "screenshot_b64": ctx.screenshot_b64,
            "timestamp": ctx.timestamp,
        }

    @app.get("/api/screen/phone")
    def get_phone_screen():
        return controller.phone_screen

    @app.post("/api/screen/phone")
    def post_phone_screen(req: PhoneScreenRequest):
        return controller.note_phone_screen(req.package, req.text)

    @app.post("/api/dictate")
    def dictate(req: DictateRequest):
        try:
            draft = controller.accept_dictation(req.text, source=req.source)
            return {
                "type": "paste_preview",
                "requires_confirm": True,
                "raw": req.text,
                "status": "draft_ready",
                "revision": draft.revision,
                "text": draft.text,
            }
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/converse")
    def converse(req: ConverseRequest):
        try:
            reply = controller.converse(req.text, source=req.src)
            if req.speak:
                controller.speak_async(reply)
            return {"type": "assistant_message", "text": reply, "requires_confirm": True}
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/clipboard/edit")
    def clipboard_edit(req: ClipboardEditRequest):
        try:
            return controller.edit_clipboard(req.instruction)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/conversation/clear")
    def clear_conversation():
        controller.conversation.clear()
        controller.last_reply = ""
        return {"type": "conversation_cleared"}

    @app.post("/api/session/release")
    def release_session():
        """User kill-switch: end a remote-agent yield lease immediately."""
        controller.release_remote_session()
        return {"status": "released", "remote_session": {"active": False, "ttl_s": 0.0}}

    class MemoryRememberRequest(BaseModel):
        key: str
        value: str
        tags: str = ""

    @app.post("/api/memory/remember")
    def memory_remember(req: MemoryRememberRequest, request: Request):
        try:
            return controller.memory.remember(req.key, req.value, req.tags)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/memory/recall")
    def memory_recall(query: str = "", limit: int = 5):
        return {"facts": controller.memory.recall(query, limit)}

    @app.post("/api/memory/forget")
    def memory_forget(req: dict):
        return {"forgotten": controller.memory.forget(req.get("key", ""))}

    class AgentHelloRequest(BaseModel):
        name: str
        capabilities: list[str] = []

    @app.post("/api/agents/hello")
    def agents_hello(req: AgentHelloRequest, request: Request):
        agent = getattr(request.state, "agent", None) or {}
        try:
            return controller.memory.upsert_agent(
                req.name, req.capabilities, principal_id=agent.get("principal_id")
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    class HandoffCreateRequest(BaseModel):
        task: str
        requires: list[str] = []

    @app.post("/api/handoffs")
    def handoff_create(req: HandoffCreateRequest, request: Request):
        from wren.core.audit_md import append_audit_entry

        agent = getattr(request.state, "agent", None) or {}
        actor = agent.get("name", "rest")
        pid = agent.get("principal_id")
        try:
            created = controller.memory.create_handoff(
                req.task, req.requires, created_by=actor, creator_principal=pid
            )
            append_audit_entry(
                "handoff.create",
                principal_id=created.get("creator_principal") or pid or "anonymous",
                actor_name=actor,
                summary=f"id={created.get('id')} task={req.task}",
            )
            return created
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/handoffs")
    def handoff_list(request: Request, status: str | None = None):
        agent = getattr(request.state, "agent", None)
        return {"handoffs": controller.memory.list_handoffs(status, principal=agent)}

    class HandoffClaimRequest(BaseModel):
        agent: str = ""
        capabilities: list[str] = []

    @app.post("/api/handoffs/claim")
    def handoff_claim(req: HandoffClaimRequest, request: Request):
        from wren.core.audit_md import append_audit_entry

        agent = getattr(request.state, "agent", None) or {}
        actor = agent.get("name", "agent")
        pid = agent.get("principal_id")
        caps_set: set[str] = set()
        token_caps = agent.get("capabilities")
        if isinstance(token_caps, list):
            caps_set.update(str(c) for c in token_caps if isinstance(c, str))
        if pid:
            caps_set.update(controller.memory.capabilities_for_principal(pid))
        claimed = controller.memory.claim_handoff(
            actor, sorted(caps_set), claimant_principal=pid
        )
        if claimed:
            append_audit_entry(
                "handoff.claim",
                principal_id=claimed.get("claimant_principal") or pid or "anonymous",
                actor_name=actor,
                summary=f"id={claimed.get('id')} task={claimed.get('task', '')}",
            )
        return claimed or {"status": "no_open_handoffs"}

    class HandoffCompleteRequest(BaseModel):
        result: str = ""
        ok: bool = True

    @app.post("/api/handoffs/{handoff_id}/complete")
    def handoff_complete(handoff_id: int, req: HandoffCompleteRequest, request: Request):
        from wren.core.audit_md import append_audit_entry

        agent = getattr(request.state, "agent", None) or {}
        actor = agent.get("name", "agent")
        pid = agent.get("principal_id")
        try:
            done = controller.memory.complete_handoff(
                handoff_id, req.result, req.ok, claimant_principal=pid
            )
            append_audit_entry(
                "handoff.complete",
                principal_id=pid or "anonymous",
                actor_name=actor,
                summary=f"id={handoff_id} status={done.get('status')} result={req.result}",
            )
            return done
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e)) from e
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/paste/preview")
    def paste_preview():
        return controller.paste_preview()

    @app.post("/api/browser/act")
    def browser_act(req: BrowserActRequest):
        try:
            return controller.browser.act(
                req.op,
                confirm=req.confirm,
                approval_id=req.approval_id,
                url=req.url,
                selector=req.selector,
                text=req.text,
                x=req.x,
                y=req.y,
                delta_y=req.delta_y,
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/live/context")
    def get_live_context(
        include_screenshot: bool = False,
        include_files: bool = True,
        include_windows: bool = True,
        files: str = "",
    ):
        file_list = [f.strip() for f in files.split(",") if f.strip()] if files else None
        try:
            return controller.live_snapshotter.capture(
                include_files=include_files,
                include_windows=include_windows,
                include_screenshot=include_screenshot,
                file_paths=file_list,
            )
        except LiveContextError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/live/converse")
    def post_live_converse(req: LiveConverseRequest):
        try:
            return controller.live_engine.converse(
                req.text,
                role=req.role,
                include_screenshot=req.include_screenshot,
                include_files=req.include_files,
                include_windows=req.include_windows,
                file_paths=req.file_paths or None,
            )
        except LiveContextError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/history")
    def get_live_history(limit: int = 30):
        return {"turns": controller.live_engine.get_history(limit=max(1, min(limit, 80)))}

    @app.delete("/api/live/history")
    def clear_live_history():
        return controller.live_engine.clear_history()

    @app.get("/api/workspace/list")
    def workspace_list(path: str = "."):
        try:
            return controller.workspace.list_dir(path)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/workspace/read")
    def workspace_read(req: WorkspaceReadRequest):
        try:
            return controller.workspace.read(req.path)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/workspace/write")
    def workspace_write(req: WorkspaceWriteRequest):
        try:
            if req.approval_id:
                return controller.workspace.commit_write(req.approval_id)
            return controller.workspace.write(req.path, req.content, confirm=req.confirm)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.websocket("/ws/connect")
    async def websocket_connect(websocket: WebSocket):
        """Bidirectional WebSocket for mobile companion streaming and synchronization."""
        origin = websocket.headers.get("origin")
        if origin and not is_allowed_websocket_origin(websocket, origin):
            await websocket.close(code=1008, reason="Origin rejected")
            return

        client_host = websocket.client.host if websocket.client else None
        local_request = (
            client_host in {"127.0.0.1", "::1", "localhost", "testclient"}
            and websocket.url.hostname in _LOOPBACK_HOSTS
            and not has_proxy_headers(websocket.headers)
        )
        token = websocket.query_params.get("token") or websocket.headers.get("x-wren-token")
        auth_hdr = websocket.headers.get("authorization", "")
        if auth_hdr.startswith("Bearer "):
            token = auth_hdr[7:].strip()
        agent = None
        if token:
            from wren.core.auth import resolve_agent

            try:
                agent = resolve_agent(token, active_auth_token)
            except Exception:
                agent = None
        elif local_request and secrets.compare_digest(
            websocket.cookies.get(LOCAL_COOKIE_NAME, ""), local_capability
        ):
            agent = local_agent
        if agent is None:
            await websocket.close(
                code=1008,
                reason="Unauthorized: local capability or valid token required",
            )
            return
        websocket.state.agent = agent
        # The local capability rides a cookie, so its WebSocket must come from the Orb's own origin.
        if agent.get("local_operator") and not is_allowed_websocket_origin(websocket, origin):
            await websocket.close(code=1008, reason="Origin rejected")
            return

        await websocket.accept()
        await websocket.send_json({
            "type": "handshake",
            "state": controller.state.value,
            "mode": controller.mode,
            "active_draft": {
                "text": controller.current_draft.text,
                "revision": controller.current_draft.revision,
            } if controller.current_draft else None,
        })

        try:
            while True:
                data = await websocket.receive_text()
                msg = json.loads(data)
                action = msg.get("action")

                if action == "ping":
                    await websocket.send_json({"type": "pong"})

                elif action == "set_mode":
                    mode = msg.get("mode", "elevate")
                    controller.set_mode(mode)
                    await websocket.send_json({"type": "mode_updated", "mode": controller.mode})

                elif action == "start_listen":
                    controller.start_listening(intent=msg.get("intent", "auto"))
                    await websocket.send_json({"type": "state_changed", "state": controller.state.value})

                elif action == "stop_listen":
                    draft = controller.stop_listening()
                    if draft is not None:
                        await websocket.send_json({
                            "type": "draft_ready",
                            "draft": {
                                "id": draft.id,
                                "text": draft.text,
                                "revision": draft.revision,
                            },
                        })
                        await websocket.send_json({
                            "type": "paste_preview",
                            "requires_confirm": True,
                            "raw": draft.text,
                            "draft": {"id": draft.id, "text": draft.text, "revision": draft.revision},
                        })
                    else:
                        await websocket.send_json({
                            "type": "assistant_message",
                            "text": controller.last_reply,
                            "requires_confirm": True,
                        })

                elif action == "elevate_text":
                    raw = msg.get("text", "")
                    mode = msg.get("mode", controller.mode)
                    elev_res = controller.elevator.elevate(raw, mode=mode)
                    await websocket.send_json({
                        "type": "elevated",
                        "raw_text": raw,
                        "elevated_text": elev_res.elevated_text,
                        "diff": elev_res.diff,
                        "mode": mode,
                    })

                elif action == "copy":
                    controller.copy_current_draft()
                    await websocket.send_json({"type": "copied", "state": controller.state.value})

                elif action == "paste":
                    receipt = controller.paste_current_draft()
                    await websocket.send_json({
                        "type": "pasted",
                        "outcome": receipt.outcome,
                        "evidence": receipt.evidence,
                    })

                elif action == "dictate":
                    if msg.get("screen"):
                        controller.note_phone_screen(msg.get("package", ""), msg.get("screen", ""))
                    draft = controller.accept_dictation(
                        msg.get("text", ""), source=msg.get("source", "android")
                    )
                    await websocket.send_json({
                        "type": "paste_preview",
                        "requires_confirm": True,
                        "raw": msg.get("text", ""),
                        "draft": {"id": draft.id, "text": draft.text, "revision": draft.revision},
                    })

                elif action == "screen_context":
                    stored = controller.note_phone_screen(msg.get("package", ""), msg.get("text", ""))
                    await websocket.send_json(stored)

                elif action == "converse":
                    if msg.get("screen"):
                        controller.note_phone_screen(msg.get("package", ""), msg.get("screen", ""))
                    reply = controller.converse(msg.get("text", ""))
                    if msg.get("speak"):
                        controller.speak_async(reply)
                    await websocket.send_json({
                        "type": "assistant_message",
                        "text": reply,
                        "requires_confirm": True,
                    })

                elif action == "live_converse":
                    result = controller.live_engine.converse(
                        msg.get("text", ""),
                        role=msg.get("role", "user"),
                        include_screenshot=bool(msg.get("include_screenshot", False)),
                        include_files=bool(msg.get("include_files", True)),
                        include_windows=bool(msg.get("include_windows", True)),
                        file_paths=msg.get("file_paths"),
                    )
                    await websocket.send_json(result)

                elif action == "live_snapshot":
                    snap = controller.live_snapshotter.capture(
                        include_files=bool(msg.get("include_files", True)),
                        include_windows=bool(msg.get("include_windows", True)),
                        include_screenshot=bool(msg.get("include_screenshot", False)),
                        file_paths=msg.get("file_paths"),
                    )
                    await websocket.send_json(snap)

                elif action == "request_screen":
                    await websocket.send_json({"type": "screen_request"})

                else:
                    await websocket.send_json({"type": "error", "message": f"Unknown action {action}"})

        except WebSocketDisconnect:
            pass
        except Exception as e:
            try:
                await websocket.send_json({"type": "error", "message": str(e)})
            except Exception:
                pass

    if mcp_transport is not None:
        app.add_route("/mcp", mcp_transport, methods=["GET", "POST", "DELETE"])
        app.add_route("/mcp/", mcp_transport, methods=["GET", "POST", "DELETE"])

    return app
