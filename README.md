# Ren

**Ren is a self-hosted personal voice and workstation agent for your own desktop and phone — it listens, remembers, reads the screen, works your handoffs, and drives an owned browser, and nothing is pasted, clicked, written, or sent until you confirm it.**

[![License: MIT](https://img.shields.io/badge/License-MIT-2ea44f.svg?style=flat-square)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-blue.svg?style=flat-square)](pyproject.toml)
[![Beta 0.2.0b1](https://img.shields.io/badge/status-beta%200.2.0b1-yellowgreen.svg?style=flat-square)](pyproject.toml)
[![MCP tools: 38](https://img.shields.io/badge/MCP%20tools-38-informational.svg?style=flat-square)](src/wren/mcp/server.py)
[![Android API 26+](https://img.shields.io/badge/Android-API%2026+-green.svg?style=flat-square)](android/app/build.gradle.kts)

Ren runs as one local process on your computer. The Android app is a companion. Other agents connect
over MCP (stdio or streamable HTTP). There is no cloud account, no hosted backend, and no telemetry
sent to a third party.

> **Status: beta.** The Python workstation service, MCP bridge, owned-browser workflow, sealed
> secrets, and E2EE device pairing are implemented and covered by tests. Live model and speech
> providers depend on what you run locally or configure explicitly; they are not bundled. See
> [Tests and limitations](#tests-and-limitations).

**Naming:** the product is Ren. The Python distribution is `workbench-offline-pilot`, the importable
packages are `wren` and `workbench_pilot`, and the console commands are `wren`, `ren-mcp`,
`workbench-pilot`, and `ren-monitor` (all four are declared in `pyproject.toml`).

## Video walkthrough

> **Placeholder — no recording is published yet.** Replace the link below once a capture exists.
> Film: launch `./run_ren.sh`, hold `Ctrl+Shift` and dictate a sentence, click **Paste** in the
> approval preview, show the deny path on a changed target, then pair a phone with a 12-character code.

https://youtu.be/REPLACE_WITH_VIDEO_ID

## What it is / Who it's for

- **A local voice workstation, not a chatbot.** Push-to-talk and wake-word dictation feed an
  approval-gated action loop that can paste text, drive a Chromium instance Ren owns, read the active
  screen, and file handoffs.
- **Single-operator by design.** The server trusts loopback; anything else needs a bearer token or a
  paired-device envelope. It is not multi-user authentication.
- **Built to be delegated to.** 38 MCP tools let other agents use Ren's voice, memory, browser, and
  handoff queue over `ren-mcp` (stdio) or `/mcp` (HTTP) with scoped tokens.
- **Privacy is the feature:** sealed origin-bound secrets, an append-only redacted daily audit log,
  E2EE phone pairing, and no shell or arbitrary-JavaScript tool at all.
- **Who it's for:** developers and power users on Linux/POSIX with Python 3.12 who want a persistent
  voice assistant and automation surface on their own machine, plus an Android companion.

| Classification | Value (verified in-repo) |
|---|---|
| Category | Self-hosted personal agent / voice workstation assistant |
| Domain | Speech input and output, agent memory, approval-gated automation, MCP tool server |
| Interface | Floating orb UI (GTK3/WebKit2 native, or browser at `http://127.0.0.1:8765`), global hotkeys, REST API, MCP, Android companion |
| Language / runtime | Python 3.12 (`>=3.12,<3.13`), FastAPI + uvicorn, SQLite, Playwright Chromium; Kotlin for Android |
| Maturity | Beta, version `0.2.0b1`, MIT, CI runs ruff + pytest + gitleaks, 51 test files |

## What ships in the repo

### Ren assistant — `src/wren/`

| Subsystem | Path | Responsibility |
|---|---|---|
| Voice pipeline | `src/wren/voice/` | `pipeline.py`, `streaming_tts.py`, `vad.py`, `wake.py` (openWakeWord "Hey Ren"), `commands.py`, `frames.py` |
| Audio capture | `src/wren/audio/capture.py` | Microphone capture feeding STT |
| Speech to text | `src/wren/stt/` | `engine.py` transcription, `correct.py` spelling correction |
| Speech to speech | `src/wren/tts/engine.py` | Spoken replies; provider selectable |
| Core services | `src/wren/core/` | `controller.py`, `auth.py`, `identity.py`, `pairing.py`, `secrets.py`, `conversation.py`, `live_context.py`, `audit_md.py`, `state.py`, `buffer.py`, `canonical.py`, `runtime_lock.py` |
| Memory | `src/wren/memory/store.py` | SQLite facts with an FTS5 index (`facts_fts USING fts5(key, value, tags)`) |
| MCP server | `src/wren/mcp/` | `server.py` (stdio + tool schemas), `http.py` (streamable HTTP at `/mcp`) |
| Owned browser | `src/wren/browser/session.py` | Ren's own Chromium session, never your daily profile |
| Screen reading | `src/wren/screen/inspector.py` | Active-window / phone screen context |
| Clipboard | `src/wren/clipboard/` | `factory.py`, `x11.py`, `windows.py` |
| Paste targets | `src/wren/targets/` | `factory.py`, `x11.py`, `win32.py` — remembered target window activation |
| File ingest | `src/wren/files/ingest.py` | Root-scoped file search and attach |
| Workspace bridge | `src/wren/bridge/workspace.py` | Read/write inside `WREN_WORKSPACE` only |
| Agent work ledger | `src/wren/agentwork.py` | Durable proposal → approval → execution → receipt flow |
| Skill proposals | `src/wren/skills/proposals.py` | Proposed reusable skills |
| LLM routing | `src/wren/llm/elevate.py` | Model selection for elevated replies |
| Orb UI | `src/wren/ui/` | `native_orb.py` (GTK3/WebKit2 frameless orb), `orb_preview.py` (web surface, REST routes) |
| Opt-in gateway | `src/wren/gateway/` | `telegram.py` and `scheduler.py`, both **default off** |
| Operational controls | `src/wren/wave3/` | `approvals.py`, `budget.py`, `telemetry.py`, `eval_harness.py` |
| CLI | `src/wren/cli.py` | `wren` entry point and global hotkey listener |

### Reference workflow — `src/workbench_pilot/`

The G1 approval-gated pilot: `controller.py`, `policy.py`, `ledger.py`, `browser.py`, `adapters.py`,
`web.py`, `cli.py`, a Streamlit monitor (`monitor_app.py`, `monitor_bridge.py`, `monitor_launcher.py`,
`process_monitor.py`), and the static UI in `src/workbench_pilot/static/`.

### MCP tool surface — 38 declared tools in `src/wren/mcp/server.py`

| Group | Tools |
|---|---|
| State and conversation | `ren_status`, `ren_converse`, `ren_speak`, `ren_set_mode`, `ren_agent_hello` |
| Dictation and paste | `ren_dictate`, `ren_paste_preview`, `ren_paste_commit` |
| Screen and live context | `ren_screen_read`, `ren_live_context`, `ren_live_converse`, `ren_live_history`, `ren_visual_query` |
| Memory | `ren_memory_remember`, `ren_memory_recall`, `ren_memory_forget` |
| Handoffs | `ren_handoff_create`, `ren_handoff_claim`, `ren_handoff_complete`, `ren_handoff_list` |
| Agent-work ledger | `ren_work_begin`, `ren_work_actions`, `ren_work_status`, `ren_work_poll`, `ren_work_approvals`, `ren_work_resolve`, `ren_work_policy`, `ren_work_route`, `ren_approval_revise` |
| Browser and files | `ren_browser`, `ren_files` |
| Secrets and traces | `ren_secret_list`, `ren_secret_request`, `ren_trace_list` |
| Skills | `ren_skill_list`, `ren_skill_read`, `ren_skill_promote` |

`ren_work_*` and `ren_visual_query` need the live in-process HTTP MCP transport; the standalone stdio
bridge rejects them because it has no controller to drive the ledger.

## Get it

<details>
<summary><b>Clone with git</b></summary>

```bash
git clone https://github.com/DGFcorporations/Ren.git
cd Ren
```

</details>

<details>
<summary><b>Clone with the GitHub CLI</b></summary>

```bash
gh repo clone DGFcorporations/Ren
cd Ren
```

</details>

<details>
<summary><b>Download ZIP</b></summary>

On `github.com/DGFcorporations/Ren`, press the green **Code** button and choose **Download ZIP**.
You get a snapshot of the current branch with no git history, so `git pull` will not work afterwards.

</details>

<details>
<summary><b>Sparse checkout — docs and contracts only</b></summary>

```bash
git clone --filter=blob:none --sparse https://github.com/DGFcorporations/Ren.git
cd Ren
git sparse-checkout set docs
```

</details>

<details>
<summary><b>Sparse checkout — Android companion source only</b></summary>

```bash
git clone --filter=blob:none --sparse https://github.com/DGFcorporations/Ren.git
cd Ren
git sparse-checkout set android
```

</details>

<details>
<summary><b>Sparse checkout — Python packages plus fixtures</b></summary>

```bash
git clone --filter=blob:none --sparse https://github.com/DGFcorporations/Ren.git
cd Ren
git sparse-checkout set src fixtures
```

</details>

## Installation and first run

Requirements: Python 3.12 on Linux/POSIX, and a desktop session if you want the floating orb. For the
native GTK orb install `python3-gi`, `python3-gi-cairo`, and `gir1.2-webkit2-4.1`.

### One command

```bash
./run_ren.sh
```

The script creates `.venv`, installs the hash-pinned `requirements-g1.lock`, links system GTK bindings
when present, runs `python -m playwright install chromium`, and starts Ren. On first start Ren writes
a bearer token to `~/.config/wren/auth-token` and prints it. Open `http://127.0.0.1:8765` on the same
computer.

### Manual setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements-g1.lock
pip install --no-deps -e .
python -m playwright install chromium
wren --host 127.0.0.1 --port 8765          # or: wren --native
```

Other launchers in the repo: `./run_wren.sh` picks native orb when `$DISPLAY` exists and web mode on
port 8765 otherwise, `run_wren.bat` is the Windows equivalent, and `scripts/install_desktop_launcher.sh`
copies `wren.desktop` into `~/.local/share/applications`. `wren.spec` is a PyInstaller recipe for a
`wren-desktop` bundle.

### Optional dependency extras (from `pyproject.toml`)

| Extra | Adds | Use for |
|---|---|---|
| `dev` | httpx, pytest, ruff | Running the suite and linter |
| `monitor` | streamlit | The `ren-monitor` stdout dashboard |
| `desktop` | streamlit, pywebview | Windowed/desktop shell |
| `voice` | openwakeword | Hands-free "Hey Ren" wake word |

```bash
pip install -e ".[dev,desktop]"
```

### CLI flags

`--host`, `--port` (default 8765), `--token`, `--model`, `--stt`, `--native`,
`--enable-telegram-gateway`, `--telegram-allowed-chat-ids`, `--enable-scheduler`. The Telegram gateway
and scheduler are off unless you pass the flags, and an empty allowed-chat list fails closed.

### Desktop hotkeys

| Gesture | Action | Override variable |
|---|---|---|
| Hold `Ctrl+Shift` | Dictate into the preview pill | `WREN_HOTKEY` |
| Hold `Alt+Space` | Two-way voice conversation | `WREN_TALK_HOTKEY` |
| Tap `Ctrl+Alt+Q` | Quit cleanly | `WREN_QUIT_HOTKEY` |

A modifier-only hold is chord-taint protected: pressing any extra key (for example `Ctrl+Shift+C`)
aborts the capture so clipboard shortcuts never collide. `Ctrl+Alt` stays free for OpenWhispr.

### Environment variables

| Variable | Purpose |
| --- | --- |
| `WREN_AUTH_TOKEN` | Choose the bearer token instead of the generated file. |
| `WREN_WORKSPACE` | Folder Ren may read/write with file tools. Defaults to the launch directory. |
| `WREN_TTS_PROVIDER` | `qwen` (default), `deepgram`, `voicestudio`, or `auto`. |
| `WREN_ORB_TEXTURE` | Optional path to a JPEG orb texture; procedural plasma renders if absent. |
| `WREN_TTS_ARCHIVE_DIR` | Optional directory for audio archival; disabled when unset. |
| `WREN_INGEST_LOCAL_ROOTS`, `WREN_INGEST_CLOUD_ROOTS` | `os.pathsep`-separated roots for file search/attach. |
| `WREN_MEMORY_DB`, `WREN_AGENTWORK_DB` | Relocate the memory and agent-work SQLite files. |
| `WREN_LLM_BASE_URL`, `WREN_LLM_API_KEY`, `WREN_LLM_TIMEOUT`, `WREN_CONVERSE_MODEL` | Point Ren at your own OpenAI-compatible model. |
| `WREN_VOICE_BRIDGE_URL`, `WREN_VOICE_BRIDGE_HOST`, `WREN_HANDS_FREE`, `WREN_WAKE_WORD`, `WREN_WAKE_WORD_MODEL`, `WREN_STT_CORRECTIONS` | Voice bridge and wake-word tuning. |
| `WREN_TELEGRAM_ALLOWED_CHAT_IDS`, `WREN_REMOTE_SESSION_TTL`, `WREN_STDIO_TOKEN` | Gateway and session controls. |

## Phone companion and E2EE pairing

Build the debug APK with `scripts/build_android.sh` or the GitHub Actions workflow **Ren Android APK**
(`.github/workflows/android-apk.yml`, which uploads a `ren-android` artifact). The Gradle project
targets `minSdk = 26` (Android 8.0) and `targetSdk = 34`.

1. On the workstation, open the local Orb and request a pairing code (trusted-local Orb cookie lane:
   `POST /api/pair/challenge`; the 12-character code expires after 120 seconds and works once).
2. On the phone, enter the workstation URL and the 12-character code, then tap **Pair this phone**.
3. The phone sends a code-derived HMAC proof (not the raw code), a fresh nonce, and an ECDSA signature
   proving possession of its P-256 key. The workstation returns its identity public key, the device key
   generation, an ECDSA signature over the pairing confirmation transcript, and a key-confirmation MAC
   bound to the code. The phone verifies both before it stores the workstation key.
4. Paired calls go to `POST /api/pair/envelope` as AES-256-GCM envelopes with a per-device monotonic
   counter. Replays, tampered envelopes, expired or used codes, and revoked generations fail closed
   with HTTP 401/403.
5. Paired devices get a deterministic principal with `read` and `write` scopes. They never get `admin`
   or `approve`, and consequential actions still pass the existing approval gates.
6. Revoke a device from the local Orb (`POST /api/pair/revoke`). Revocation bumps its key generation,
   so a stolen phone can no longer decrypt or submit envelopes.

A plain bearer token still works for clients that do not pair. Do not expose port 8765 to the public
internet.

## Safety boundaries

- **Local by default:** the server is for one owner on your computer. The local Orb cookie is not
  multi-user authentication.
- **Approval before side effects:** paste, browser clicks/typing, and workspace writes need explicit
  confirmation and are bound to the reviewed target and content.
- **Loopback trust only:** non-loopback requests need a bearer token or a paired device envelope.
  Proxy headers (`x-forwarded-for`, `cf-connecting-ip`, and friends) remove loopback trust on purpose.
- **Cross-origin protection:** browser WebSockets and local mutations require an exact matching Origin.
- **Read-scoped tokens cannot mutate:** unknown MCP tools deny by default; every registered tool is
  classified by scope and operation.
- **Secrets stay sealed:** secrets live only in `wren/secrets.json` under `XDG_CONFIG_HOME`
  (`~/.config/wren/secrets.json`) at mode `0600`, bound to one origin, never echoed in API responses,
  prompts, traces, or audit logs.
- **No shell tool:** Ren exposes fixed, reviewed operations, not arbitrary shell commands or
  JavaScript evaluation.
- **Honest failures:** an uncertain action is recorded as uncertain; Ren never claims to undo an action
  it cannot undo.

Details in [`docs/architecture/safety-boundaries.md`](docs/architecture/safety-boundaries.md) and the
[`docs/REN_AGENT.md`](docs/REN_AGENT.md) runbook.

## Approval workspace

![G1 approval workspace showing a proposal, approve/deny buttons, and an observed receipt](docs/assets/g1-approval-workspace.png)

The bundled `workbench_pilot` reference workflow renders the approval workspace above: choose a
synthetic request, review the exact proposed action, approve once, and inspect the observed receipt.
It runs locally with a real sandboxed Chromium against an owned fixture — see
[`docs/G1_PILOT.md`](docs/G1_PILOT.md) and the synthetic catalogue in
[`fixtures/scenarios.json`](fixtures/scenarios.json) (marked "synthetic fixtures, not a
speech-recognition dataset"; `real_accounts: false`, `provider_calls: false`).

## Other agents (MCP)

```json
{
  "mcpServers": {
    "ren": {
      "command": "ren-mcp",
      "env": {"REN_URL": "http://127.0.0.1:8765"}
    }
  }
}
```

Remote clients can use `http://workstation:8765/mcp` with `Authorization: Bearer <token>`. Tool
behaviour and confirmation gates are identical on both transports. See
[`docs/REN_AGENT.md`](docs/REN_AGENT.md) and [`docs/MCP_SERVER.md`](docs/MCP_SERVER.md).

## Tests and limitations

```bash
ruff check src tests
pytest -q -m "not browser and not monitor"   # core suite, no Chromium/Streamlit
pytest -q                                     # full suite with browser + monitor deps
```

Tests live in `tests/` (Ren suite under `tests/wren/`) and are marked `browser` or `monitor` so the
core lane runs without Chromium or Streamlit. The core suite covers identity, scopes, approvals,
handoff ownership, traces, sealed secrets, device pairing, the voice pipeline, and the HTTP/orb
surface. Browser and monitor tests need Chromium and the optional monitor dependencies
(`requirements-monitor.lock`).

Known limits:

- Live speech and LLM providers are optional and depend on local services or credentials you
  configure. Without them, Ren answers with a local fallback and still previews dictation.
- [`docs/LIVE_INTEGRATIONS_UNVERIFIED.md`](docs/LIVE_INTEGRATIONS_UNVERIFIED.md) states plainly which
  capabilities are fixture implementations: the G1 lane is an offline controller, its "voice output"
  is a deterministic 250 ms tone, and its transcripts are authored fixtures. Do not read them as
  natural speech or real speech recognition.
- The native GTK/WebKit orb requires a desktop session and was not verified headless.
- The Android debug APK builds locally with the Android SDK (API 34) and Gradle, and in CI.
- `workbench_pilot` is a deterministic fixture demo, not a general live-agent implementation.

## Repository structure

```text
src/wren/                Ren assistant: core, voice, audio, stt, tts, memory, mcp, browser,
                         screen, files, clipboard, targets, gateway, orb UI, wave3
src/workbench_pilot/     G1 approval-gated reference workflow, Streamlit monitor, static UI
android/                 Android companion app (Kotlin, com.dgf.wren, minSdk 26 / targetSdk 34)
docs/                    Runbook, MCP notes, monitor notes, G1 contract/pilot/verification,
                         architecture/ designs, assets/, live-candidates.{in,lock}
fixtures/                scenarios.json — synthetic G1 scenario and safety-case catalogue
tests/                   Pytest suites (tests/ for the pilot, tests/wren/ for Ren)
scripts/                 build_android.sh, build_desktop.py, install_desktop_launcher.sh
.github/workflows/       python-ci.yml (ruff + pytest + gitleaks), android-apk.yml
pyproject.toml           hatchling build, extras, console scripts, pytest markers, ruff config
requirements-g1.lock     Hash-pinned runtime lock used by run_ren.sh and CI
requirements-monitor.lock  Optional monitor/streamlit lock
run_ren.sh               Create .venv, install lock, link GTK, launch wren
run_wren.sh / run_wren.bat  Linux / Windows one-click launchers
wren.desktop             Freedesktop launcher with a Web-mode action
wren.spec                PyInstaller recipe for wren-desktop
LICENSE                  MIT
```

Key docs: [`docs/REN_AGENT.md`](docs/REN_AGENT.md) ·
[upgrade roadmap](docs/architecture/ren-upgrade-roadmap.md) ·
[safety boundaries](docs/architecture/safety-boundaries.md) ·
[`docs/MCP_SERVER.md`](docs/MCP_SERVER.md) · [`docs/MONITOR.md`](docs/MONITOR.md) ·
[release gate log](docs/RELEASE_GATE_LOG.md).

## FAQ

<details>
<summary>Does Ren run a model on my machine?</summary>

No model is bundled. Live replies use whatever you configure — an OpenAI-compatible endpoint through
`WREN_LLM_BASE_URL` / `WREN_LLM_API_KEY`, or local services you run yourself. With none of them
available, Ren answers with a local fallback sentence and still previews dictation. The optional
speech stack (`faster-whisper`, `openwakeword`) does run locally when you install the extras.

</details>

<details>
<summary>Why does nothing happen when I ask Ren to paste or click?</summary>

By design. Paste, browser clicks/typing, and workspace writes are consequential actions: Ren shows the
exact proposed action and target, and executes only after explicit confirmation. If the target changed
or the digest no longer matches, the action aborts rather than running against something you did not
review. `ren_paste_commit` additionally requires `confirm: true` after a clipboard preview.

</details>

<details>
<summary>Can Ren attach to the browser I already use?</summary>

No. Ren launches its own Chromium through `src/wren/browser/session.py` and Playwright. It does not
attach to your signed-in daily browser, and there is no shell or arbitrary-JavaScript tool.

</details>

<details>
<summary>Is it safe to expose port 8765?</summary>

Do not expose it to the public internet. Loopback requests are trusted; anything else must present a
bearer token (generated into `~/.config/wren/auth-token` on first start, or set via `WREN_AUTH_TOKEN`)
or a paired-device E2EE envelope. Requests carrying proxy headers such as `x-forwarded-for` or
`cf-connecting-ip` deliberately lose loopback trust.

</details>

<details>
<summary>What is `workbench_pilot` and do I need it?</summary>

It is the G1 reference workflow that ships in the same repo: an approval-gated controller with a
deterministic fixture catalogue, a sandboxed Chromium demo, and the optional `ren-monitor` Streamlit
dashboard. It is included as a worked example of the approval contract, not as a required runtime
component of Ren.

</details>

---

**Support** — open an issue at
[github.com/DGFcorporations/Ren/issues](https://github.com/DGFcorporations/Ren/issues). Part of the
[DGFcorporations](https://github.com/DGFcorporations) fleet.

**License** — [MIT](LICENSE), "Copyright (c) 2026 DGFcorporations".
