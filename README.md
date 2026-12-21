# Ren

**Ren is a self-hosted personal voice and workstation agent.** Talk or dictate on your desktop or phone. Ren remembers facts, reads the screen, works your handoffs, and drives an owned browser — and nothing is pasted, clicked, written, or sent until you confirm it.

Ren runs as one local process on your computer. The Android app is a companion. Other agents connect over MCP (stdio or streamable HTTP). There is no cloud account, no hosted backend, and no telemetry sent to a third party.

> **Status: beta.** The Python workstation service, MCP bridge, owned-browser workflow, and sealed secrets are implemented and covered by tests. Live model and speech providers depend on what you run locally or configure explicitly; they are not bundled. See [Tests and limitations](#tests-and-limitations).

## What Ren does

- **Voice and dictation:** push-to-talk hotkeys (`Ctrl+Shift` to dictate, `Alt+Space` to talk) and a hands-free `Hey Ren` wake-word pipeline with Silero VAD and barge-in.
- **Approval-gated actions:** paste, browser clicks/typing, and workspace writes require explicit confirmation. A failed or changed target aborts the action.
- **Memory and handoffs:** durable SQLite facts with FTS5 recall, spelling corrections, an agent registry, and a principal-bound handoff queue.
- **MCP bridge:** other agents call Ren's tools over stdio (`ren-mcp`) or `/mcp` HTTP with scoped bearer tokens.
- **Owned browser:** Ren launches its own Chromium. It does not attach to your signed-in daily browser.
- **Sealed secrets:** origin-bound secrets entered only through the local Orb, resolved only at type-time inside the owned browser, and never echoed in responses, logs, traces, or audit files.
- **Daily redacted audit:** append-only Markdown audit log for handoffs and governance events.

## Quick start (desktop)

Requirements: Python 3.12 on Linux/POSIX and a desktop session for the floating orb. For the native GTK orb, install `python3-gi`, `python3-gi-cairo`, and `gir1.2-webkit2-4.1`.

```bash
./run_ren.sh
```

The script creates `.venv`, installs the hash-pinned lockfile, links the system GTK bindings if present, and starts Ren. On first start Ren writes a bearer token to `~/.config/wren/auth-token` and prints it. Open `http://127.0.0.1:8765` on the same computer.

Manual setup:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements-g1.lock
pip install --no-deps -e .
python -m playwright install chromium
wren --host 127.0.0.1 --port 8765          # or: wren --native
```

Useful environment variables:

| Variable | Purpose |
| --- | --- |
| `WREN_AUTH_TOKEN` | Choose the bearer token instead of using the generated file. |
| `WREN_WORKSPACE` | Folder Ren may read/write with file tools. Defaults to the launch directory. |
| `WREN_TTS_PROVIDER` | `qwen` (default), `deepgram`, `voicestudio`, or `auto`. |
| `WREN_ORB_TEXTURE` | Optional path to a JPEG orb texture; procedural plasma renders if absent. |
| `WREN_TTS_ARCHIVE_DIR` | Optional directory for audio archival; disabled when unset. |
| `WREN_INGEST_LOCAL_ROOTS`, `WREN_INGEST_CLOUD_ROOTS` | `os.pathsep`-separated roots for file search/attach. Default: `~/Dev` and `~/g/My Drive` when present. |

## Safety boundaries

- **Local by default:** the server is for one owner on your computer. The local Orb cookie is not multi-user authentication.
- **Approval before side effects:** paste, browser clicks/typing, and workspace writes need explicit confirmation and are bound to the reviewed target and content.
- **Loopback trust only:** non-loopback requests need a bearer token. Proxy headers (`x-forwarded-for`, `cf-connecting-ip`, and friends) remove loopback trust on purpose.
- **Cross-origin protection:** browser WebSockets and local mutations require an exact matching Origin.
- **Read-scoped tokens cannot mutate:** unknown MCP tools deny by default; every registered tool is classified by scope and operation.
- **Secrets stay sealed:** secrets live only in `~/.config/wren/secrets.json` with mode `0600`, are bound to one origin, and never appear in API responses, prompts, traces, or audit logs.
- **No shell tool:** Ren exposes fixed, reviewed operations, not arbitrary shell commands or JavaScript evaluation.
- **Honest failures:** an uncertain action is recorded as uncertain; Ren never claims to undo an action it cannot undo.

See [safety boundaries contract](docs/architecture/safety-boundaries.md) and [Ren runbook](docs/REN_AGENT.md) for details.

## Screenshot

![G1 approval workspace showing a proposal, approve/deny buttons, and an observed receipt](docs/assets/g1-approval-workspace.png)

The bundled `workbench_pilot` reference workflow renders the approval workspace above: choose a synthetic request, review the exact proposed action, approve once, and inspect the observed receipt. It runs locally with a real sandboxed Chromium against an owned fixture; see [G1 pilot reference](docs/G1_PILOT.md).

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

Remote clients can use `<http://workstation:8765/mcp>` with `Authorization: Bearer <token>`. Tool behavior and confirmation gates are identical on both transports. See [Ren runbook](docs/REN_AGENT.md#other-agents-mcp) and [MCP server notes](docs/MCP_SERVER.md).

## Tests and limitations

```bash
ruff check src tests
pytest -q -m "not browser and not monitor"   # core suite, no Chromium/Streamlit
pytest -q                                     # full suite with browser + monitor deps
```

The core suite runs in about 25 seconds and covers identity, scopes, approvals, handoff ownership, traces, sealed secrets, the voice pipeline, and the HTTP/orb surface. Browser and monitor tests need Chromium and the optional monitor dependencies (`requirements-monitor.lock`).

Known limits:

- Live speech and LLM providers are optional and depend on local services or credentials you configure. Without them, Ren answers with a local fallback and still previews dictation.
- The native GTK/WebKit orb requires a desktop session and was not verified in a headless run.
- The Android APK is built in GitHub Actions.
- The `workbench_pilot` G1 workflow is a deterministic fixture demo, not a general live-agent implementation.

For historical G1 evidence and contracts, see [G1 pilot reference](docs/G1_PILOT.md), [G1 contract](docs/G1_CONTRACT.md), and [G1 verification](docs/G1_VERIFICATION.md).

## Repository layout

```text
src/wren/                  # Ren assistant: core, voice, memory, MCP, browser, files, orb UI, wave3
src/workbench_pilot/       # G1 approval-gated reference workflow and stdout monitor
android/                   # Android companion app (Kotlin, API 26+)
docs/                      # Runbook, MCP notes, architecture contracts, G1 evidence
fixtures/                  # Synthetic scenario catalogue for the G1 fixture
tests/                     # Pytest suites for Ren and the G1 reference
.github/workflows/         # Python CI (pytest + gitleaks) and Android APK build
```

Key docs: [Ren runbook](docs/REN_AGENT.md) · [upgrade roadmap](docs/architecture/ren-upgrade-roadmap.md) · [safety boundaries](docs/architecture/safety-boundaries.md) · [MCP server](docs/MCP_SERVER.md) · [monitor setup](docs/MONITOR.md).

## License

MIT. See [LICENSE](LICENSE).
