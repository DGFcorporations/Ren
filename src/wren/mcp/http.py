"""Streamable-HTTP MCP transport for the Ren tool catalog.

Serves the same tools as the stdio ``ren-mcp`` bridge at ``/mcp`` inside the
Wren FastAPI app, so remote MCP clients (cloud agents via a future public
ingress, LAN/Tailscale agents today) can drive the running workstation.
Tool semantics, confirm gates, and error mapping are identical to stdio —
this module is transport only and never reimplements ``dispatch``.
"""

from __future__ import annotations

import asyncio
import json
import logging

from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import CallToolResult, TextContent, Tool
from starlette.responses import JSONResponse

from wren.core.auth import ADMIN_TOOLS, APPROVE_TOOLS, KNOWN_TOOLS, WRITE_TOOLS, tool_allowed
from wren.mcp import server as bridge
from wren.mcp.server import TOOLS

logger = logging.getLogger(__name__)

MUTATING_TOOLS = WRITE_TOOLS | APPROVE_TOOLS | ADMIN_TOOLS


def _base_url_from_scope(scope: dict) -> str:
    headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in scope.get("headers", [])
    }
    host = headers.get("host", "")
    if not host:
        server = scope.get("server") or ("127.0.0.1", 8765)
        host = f"{server[0]}:{server[1]}"
    scheme = scope.get("scheme") or "http"
    return f"{scheme}://{host}"


class McpHttpTransport:
    """ASGI endpoint + session manager exposing the Ren tool catalog over MCP.

    Created inside the Ren server process, so it holds the live controller:
    tool calls run directly against it (``wren.mcp.server.local_controller``)
    instead of HTTP-calling the REST API. A remote MCP client behind a proxy
    therefore cannot break the tools by blocking the self-call.
    """

    def __init__(self, controller=None, auth_token: str | None = None) -> None:
        self.controller = controller
        self.auth_token = auth_token
        self.server = Server("ren", version="0.1.0a3")

        @self.server.list_tools()
        async def _list_tools() -> list[Tool]:
            return [
                Tool(
                    name=tool["name"],
                    description=tool.get("description", ""),
                    inputSchema=tool.get("inputSchema", {"type": "object"}),
                )
                for tool in TOOLS
            ]

        @self.server.call_tool()
        async def _call_tool(name: str, arguments: dict) -> CallToolResult:
            agent = bridge.current_agent.get()
            if name not in KNOWN_TOOLS:
                return CallToolResult(
                    content=[TextContent(type="text", text=f"Unknown tool {name}")],
                    isError=True,
                )
            if not tool_allowed(agent, name, arguments):
                label = (agent or {}).get("name", "unauthenticated")
                return CallToolResult(
                    content=[TextContent(type="text", text=f"agent '{label}' scope denied tool {name}")],
                    isError=True,
                )
            if name in MUTATING_TOOLS:
                touch = getattr(self.controller, "touch_remote_session", None)
                if touch is not None:
                    touch()
            try:
                # dispatch() is sync. When this transport holds the live
                # controller it runs the tool directly (no HTTP self-call);
                # the stdio bridge falls back to the loopback API. Either
                # way it must not run on the event loop, or it deadlocks.
                result = await asyncio.to_thread(bridge.dispatch, name, arguments or {})
            except bridge.MCPError as exc:
                return CallToolResult(
                    content=[TextContent(type="text", text=str(exc))], isError=True
                )
            except Exception as exc:
                logger.warning("ren-mcp tool %s failed: %s", name, exc)
                return CallToolResult(
                    content=[
                        TextContent(type="text", text=f"{type(exc).__name__}: {exc}")
                    ],
                    isError=True,
                )
            # Format result: separate screenshot into image block if present
            if isinstance(result, dict) and "screenshot_b64" in result:
                blocks = bridge._format_tool_content(result)
                from mcp.types import ImageContent
                content_parts = []
                for block in blocks:
                    if block.get("type") == "image":
                        content_parts.append(
                            ImageContent(
                                data=block["data"],
                                mimeType=block.get("mimeType", "image/png"),
                            )
                        )
                    else:
                        content_parts.append(
                            TextContent(type=block["type"], text=block["text"])
                        )
                return CallToolResult(content=content_parts, isError=False)
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps(result))],
                isError=False,
            )

        self.manager = StreamableHTTPSessionManager(app=self.server, json_response=True)

    async def __call__(self, scope: dict, receive, send) -> None:
        agent_token = None
        for hname, hval in scope.get("headers", []):
            if hname.lower() == b"authorization" and hval.lower().startswith(b"bearer "):
                agent_token = hval[7:].decode("utf-8", "replace").strip()
                break
        agent = None
        if agent_token:
            try:
                from wren.core.auth import resolve_agent

                agent = resolve_agent(agent_token, self.auth_token)
            except Exception:
                logger.warning("ren-mcp credential resolution failed")
        if agent is None:
            response = JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized: valid bearer token required"},
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        token = bridge.request_base_url.set(_base_url_from_scope(scope))
        local_token = bridge.local_controller.set(self.controller)
        agent_ctx = bridge.current_agent.set(agent)
        try:
            await self.manager.handle_request(scope, receive, send)
        finally:
            bridge.current_agent.reset(agent_ctx)
            bridge.local_controller.reset(local_token)
            bridge.request_base_url.reset(token)


def create_mcp_transport(controller=None, auth_token=None) -> McpHttpTransport | None:
    """Build the HTTP MCP transport, or None when the ``mcp`` package is absent.

    ``controller`` is the live WrenController from ``create_app``; when given,
    MCP tool calls run directly against it instead of HTTP-calling the API.
    ``auth_token`` lets the transport resolve bearer tokens to agent
    identities for per-agent scope enforcement.
    """
    try:
        import mcp  # noqa: F401
    except ImportError:
        logger.warning("mcp package not installed; /mcp HTTP transport disabled")
        return None
    return McpHttpTransport(controller, auth_token)
