"""Interactive OAuth 2.1 Demo login, status, and live connectivity test CLI.

Usage:
    python3 -m mnq_agent.mcp_auth login
    python3 -m mnq_agent.mcp_auth status
    python3 -m mnq_agent.mcp_auth test
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import select
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from .broker_mcp import (
    DEFAULT_TOKEN_PATH,
    DEMO_MCP_URL,
    DemoTokenStore,
    MCPClientError,
    NinjaTraderDemoMCPClient,
    OAuthError,
    build_authorization_url,
    discover_oauth_metadata,
    exchange_authorization_code,
    generate_pkce_pair,
    parse_oauth_callback_input,
    register_loopback_client,
)

SUCCESS_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>NinjaTrader Demo MCP Connected</title></head>
<body style="font-family: -apple-system, system-ui, sans-serif; background:#0d1117; color:#e6edf3; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0;">
  <div style="max-width:460px; padding:28px 32px; border-radius:16px; background:#161b22; border:1px solid #30363d; text-align:center;">
    <h2 style="margin:0 0 10px; color:#3fb950;">NinjaTrader Demo Authorized</h2>
    <p style="margin:0; color:#8b949e; line-height:1.5;">
      Authorization code received by your MNQ Demo Agent. You can close this browser tab and return to your terminal.
    </p>
  </div>
</body>
</html>
"""


def _pick_loopback_port(preferred: int = 8765, max_tries: int = 12) -> int:
    for port in range(preferred, preferred + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise OAuthError(f"Could not bind any loopback port in {preferred}..{preferred + max_tries - 1}")


class _ReusableHTTPServer(HTTPServer):
    allow_reuse_address = True


def _start_callback_server(port: int) -> tuple[_ReusableHTTPServer, dict[str, str | None], threading.Event]:
    result: dict[str, str | None] = {"raw_url": None}
    received = threading.Event()

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/oauth/callback"):
                result["raw_url"] = f"http://127.0.0.1:{port}{self.path}"
                received.set()
                body = SUCCESS_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep terminal output clean

    server = _ReusableHTTPServer(("127.0.0.1", port), CallbackHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, result, received


def _wait_for_callback_or_stdin(
    received: threading.Event,
    callback_box: dict[str, str | None],
) -> str:
    """Wait concurrently for either the local HTTP callback OR a pasted URL/code on stdin."""
    print(
        "\nWaiting for browser callback on 127.0.0.1 — OR paste the redirected "
        "http://127.0.0.1:... URL below and press Enter:",
        flush=True,
    )
    print("> ", end="", flush=True)

    stdin_fd = sys.stdin.fileno() if hasattr(sys.stdin, "fileno") else None
    while True:
        if received.is_set() and callback_box.get("raw_url"):
            print("\n[Callback received automatically from browser!]", flush=True)
            return str(callback_box["raw_url"])
        if stdin_fd is not None and os.name != "nt":
            try:
                ready, _, _ = select.select([stdin_fd], [], [], 0.25)
            except (OSError, ValueError):
                ready = []
                time.sleep(0.25)
            if ready:
                line = sys.stdin.readline()
                if not line:
                    raise OAuthError("EOF received before OAuth callback completed")
                if line.strip():
                    return line.strip()
                print("> ", end="", flush=True)
        else:
            time.sleep(0.25)


def cmd_login(args: argparse.Namespace) -> int:
    token_store = DemoTokenStore(Path(args.token_path))
    port = _pick_loopback_port(args.port)
    redirect_uri = f"http://127.0.0.1:{port}/oauth/callback"

    print("1/4 Discovering NinjaTrader Demo OAuth 2.1 metadata...", flush=True)
    meta = discover_oauth_metadata()

    print(f"2/4 Registering loopback client ({redirect_uri})...", flush=True)
    reg = register_loopback_client(
        redirect_uri=redirect_uri,
        registration_endpoint=meta.registration_endpoint,
    )
    client_id = str(reg["client_id"])

    code_verifier, code_challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(24)
    auth_url = build_authorization_url(
        meta=meta,
        client_id=client_id,
        redirect_uri=redirect_uri,
        state=state,
        code_challenge=code_challenge,
    )

    server = None
    received = threading.Event()
    callback_box: dict[str, str | None] = {"raw_url": None}
    if not args.no_server:
        server, callback_box, received = _start_callback_server(port)

    print("\n" + "=" * 72, flush=True)
    print("3/4 Open this official NinjaTrader DEMO sign-in link in your browser:", flush=True)
    print("    (Verify the URL says env=demo — NEVER Live!)\n", flush=True)
    print(auth_url, flush=True)
    print("=" * 72, flush=True)
    print(
        "\nSign in with your NinjaTrader / Tradovate Demo account and approve permissions.\n"
        "After approving, your browser will redirect to http://127.0.0.1:... .\n"
        "If it says 'This site can't be reached' (normal over remote SSH), simply copy\n"
        "the full URL from your browser's address bar and paste it below.",
        flush=True,
    )

    try:
        raw_callback = _wait_for_callback_or_stdin(received, callback_box)
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()

    code = parse_oauth_callback_input(raw_callback, expected_state=state)
    print("\n4/4 Exchanging authorization code for Demo OAuth tokens...", flush=True)
    record = exchange_authorization_code(
        meta=meta,
        client_id=client_id,
        redirect_uri=redirect_uri,
        code=code,
        code_verifier=code_verifier,
    )
    token_store.save(record)
    print(
        f"Saved Demo OAuth token (chmod 600) to {token_store.token_path} "
        f"(refresh_token={'yes' if record.get('refresh_token') else 'no'}, "
        f"expires_in={record.get('expires_in')}s).",
        flush=True,
    )

    return cmd_test(args)


def cmd_status(args: argparse.Namespace) -> int:
    token_store = DemoTokenStore(Path(args.token_path))
    summary = token_store.status_summary()
    summary["mcp_url"] = DEMO_MCP_URL
    print(json.dumps(summary, indent=2))
    return 0 if summary.get("authenticated") else 1


def cmd_test(args: argparse.Namespace) -> int:
    token_store = DemoTokenStore(Path(args.token_path))
    client = NinjaTraderDemoMCPClient(token_store=token_store)
    t0 = time.perf_counter()
    try:
        init_result = client.initialize()
        t_init_ms = (time.perf_counter() - t0) * 1000
        t1 = time.perf_counter()
        tools = client.list_tools()
        t_list_ms = (time.perf_counter() - t1) * 1000
    except (OAuthError, MCPClientError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    server_info = init_result.get("serverInfo") or {}
    print(
        f"\nConnected to NinjaTrader DEMO MCP! "
        f"(server={server_info.get('name', 'unknown')} v{server_info.get('version', '?')}, "
        f"init={t_init_ms:.0f}ms, tools/list={t_list_ms:.0f}ms)",
        flush=True,
    )
    print(f"Discovered {len(tools)} Demo MCP tools:", flush=True)
    for tool in tools:
        desc = (tool.get("description") or "").splitlines()[0][:90]
        print(f"  - {tool.get('name')}: {desc}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m mnq_agent.mcp_auth",
        description="NinjaTrader Demo MCP OAuth 2.1 login & verification helper",
    )
    parser.add_argument(
        "--token-path",
        default=str(DEFAULT_TOKEN_PATH),
        help="Path to Demo OAuth token JSON file",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="Run official NinjaTrader Demo OAuth 2.1 login")
    p_login.add_argument("--port", type=int, default=8765, help="Loopback callback port")
    p_login.add_argument(
        "--no-server",
        action="store_true",
        help="Skip starting local HTTP listener (paste callback URL manually)",
    )
    p_login.set_defaults(func=cmd_login)

    p_status = sub.add_parser("status", help="Show non-secret Demo OAuth token status")
    p_status.set_defaults(func=cmd_status)

    p_test = sub.add_parser("test", help="Verify live Demo MCP initialize + tools/list")
    p_test.set_defaults(func=cmd_test)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OAuthError, MCPClientError, KeyboardInterrupt) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
