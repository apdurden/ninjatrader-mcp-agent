#!/usr/bin/env python3
"""Stdio-to-Streamable-HTTP MCP bridge for NinjaTrader Demo (`ninjatrader-mcp`).

Exposes all official NinjaTrader Demo MCP tools to any MCP-compatible host or CLI
client while sharing the single auto-refreshing OAuth 2.1 Demo token stored at
`data/nt_demo_oauth.json`.

All JSON-RPC frames go strictly over stdin/stdout (newline-delimited UTF-8).
All diagnostics go strictly to stderr.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Ensure project root is importable regardless of the caller's cwd.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from mnq_agent.broker_mcp import (  # noqa: E402
    DEFAULT_TOKEN_PATH,
    DEMO_MCP_URL,
    DemoTokenStore,
    MCP_PROTOCOL_VERSION,
    MCPClientError,
    NinjaTraderDemoMCPClient,
    OAuthError,
)

AUTH_STATUS_TOOL: dict[str, Any] = {
    "name": "auth_status",
    "description": (
        "Check NinjaTrader Demo MCP OAuth authentication status. "
        "Shown only while Demo OAuth login has not yet been completed."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
}

LOGIN_COMMAND = "python -m mnq_agent.mcp_auth login"


class NinjaTraderStdioBridge:
    """Bridges newline-delimited stdio JSON-RPC to NinjaTrader Demo Streamable HTTP MCP."""

    def __init__(
        self,
        token_store: DemoTokenStore | None = None,
        client: NinjaTraderDemoMCPClient | None = None,
        out_stream: Any = None,
        err_stream: Any = None,
    ) -> None:
        self.token_store = token_store or DemoTokenStore(DEFAULT_TOKEN_PATH)
        self.client = client or NinjaTraderDemoMCPClient(token_store=self.token_store)
        self.out = out_stream or sys.stdout
        self.err = err_stream or sys.stderr
        self._write_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._was_authenticated = self.token_store.has_tokens()
        self._last_token_mtime = self.token_store.mtime()
        self._client_init_params: dict[str, Any] = {}

    def _log(self, msg: str) -> None:
        try:
            self.err.write(f"[ninjatrader-mcp] {msg}\n")
            self.err.flush()
        except Exception:
            pass

    def _send(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        with self._write_lock:
            self.out.write(line + "\n")
            self.out.flush()

    def _error_response(self, req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }

    def _start_token_watcher(self) -> None:
        """Notify MCP client when Demo OAuth tokens appear so tools reload cleanly."""

        def _watch() -> None:
            while not self._stop_event.wait(2.0):
                has_now = self.token_store.has_tokens()
                mtime_now = self.token_store.mtime()
                if has_now and (not self._was_authenticated or mtime_now > self._last_token_mtime):
                    self._was_authenticated = True
                    self._last_token_mtime = mtime_now
                    # Reset upstream session so next tools/list initializes with fresh tokens
                    self.client.session_id = None
                    self.client._initialized = False
                    try:
                        self._send(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/tools/list_changed",
                            }
                        )
                        self._log("Detected NinjaTrader Demo OAuth tokens; emitted tools/list_changed")
                    except Exception:
                        return

        t = threading.Thread(target=_watch, name="nt-token-watcher", daemon=True)
        t.start()

    def _unauthenticated_init_result(self, protocol_version: str) -> dict[str, Any]:
        return {
            "protocolVersion": protocol_version or MCP_PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": True},
            },
            "serverInfo": {
                "name": "ninjatrader-mcp",
                "version": "0.1.0",
            },
            "instructions": (
                "NinjaTrader Demo MCP bridge is running, awaiting one-time Demo OAuth login. "
                f"Run in terminal: {LOGIN_COMMAND}"
            ),
        }

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        req_id = msg.get("id")
        method = msg.get("method")
        is_notification = "id" not in msg or req_id is None

        if not method:
            return None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        if method == "initialize":
            params = msg.get("params") or {}
            self._client_init_params = dict(params)
            proto = str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION)
            if self.token_store.has_tokens():
                try:
                    resp = self.client.forward_jsonrpc(msg)
                    if resp and isinstance(resp.get("result"), dict):
                        caps = dict(resp["result"].get("capabilities") or {})
                        tools_cap = dict(caps.get("tools") or {})
                        tools_cap["listChanged"] = True
                        caps["tools"] = tools_cap
                        resp["result"]["capabilities"] = caps
                        return resp
                except (OAuthError, MCPClientError, Exception) as exc:
                    self._log(f"Upstream initialize deferred (auth pending/expired): {exc}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": self._unauthenticated_init_result(proto),
            }

        # Handle fallback auth_status tool cleanly when unauthenticated
        if not self.token_store.has_tokens():
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": [AUTH_STATUS_TOOL]}}
            if method == "resources/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}
            if method == "resources/templates/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"resourceTemplates": []}}
            if method == "prompts/list":
                return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}
            if method == "tools/call":
                params = msg.get("params") or {}
                tool_name = params.get("name")
                summary = self.token_store.status_summary()
                summary["mcp_url"] = DEMO_MCP_URL
                summary["login_command"] = LOGIN_COMMAND
                if tool_name == "auth_status":
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(summary, indent=2),
                                }
                            ],
                            "isError": False,
                        },
                    }
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "NinjaTrader Demo MCP is not authenticated yet. "
                                    f"Run in your terminal: {LOGIN_COMMAND}"
                                ),
                            }
                        ],
                        "isError": True,
                    },
                }
            if is_notification:
                return None
            return self._error_response(
                req_id,
                -32001,
                f"NinjaTrader Demo MCP not authenticated yet. Run: {LOGIN_COMMAND}",
            )

        # Authenticated path: forward directly to NinjaTrader Demo MCP over Streamable HTTP
        if method == "tools/call" and (msg.get("params") or {}).get("name") == "auth_status":
            summary = self.token_store.status_summary()
            summary["mcp_url"] = DEMO_MCP_URL
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(summary, indent=2)}],
                    "isError": False,
                },
            }

        try:
            resp = self.client.forward_jsonrpc(msg)
            if is_notification:
                return None
            if resp is None:
                return {"jsonrpc": "2.0", "id": req_id, "result": {}}
            return resp
        except (OAuthError, MCPClientError) as exc:
            self._log(f"Upstream error on {method}: {exc}")
            if is_notification:
                return None
            if method == "tools/list":
                # Surface auth_status fallback if token expired & refresh failed
                return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": [AUTH_STATUS_TOOL]}}
            if method == "tools/call":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"NinjaTrader Demo MCP error: {exc}"}],
                        "isError": True,
                    },
                }
            return self._error_response(req_id, -32000, str(exc))
        except Exception as exc:
            self._log(f"Unexpected error on {method}: {exc}")
            if is_notification:
                return None
            return self._error_response(req_id, -32603, f"Internal bridge error: {exc}")

    def run_forever(self, in_stream: Any = None) -> None:
        src = in_stream or sys.stdin
        self._start_token_watcher()
        try:
            for raw_line in src:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError as exc:
                    self._log(f"Ignoring invalid JSON frame: {exc}")
                    continue
                if not isinstance(msg, dict):
                    continue
                reply = self.handle_message(msg)
                if reply is not None:
                    self._send(reply)
        finally:
            self._stop_event.set()


def main() -> None:
    bridge = NinjaTraderStdioBridge()
    bridge.run_forever()


if __name__ == "__main__":
    main()
