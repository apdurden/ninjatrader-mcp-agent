"""Unit tests for NinjaTrader Demo OAuth 2.1, Streamable HTTP MCP client, and stdio bridge."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qsl, urlsplit

from mnq_agent.broker_mcp import (
    DEMO_AUTHORIZATION_ENDPOINT,
    DEMO_AUTH_ISSUER,
    DEMO_MCP_URL,
    DEMO_REGISTRATION_ENDPOINT,
    DEMO_TOKEN_ENDPOINT,
    DemoEnvironmentViolation,
    DemoTokenStore,
    NinjaTraderDemoMCPClient,
    OAuthError,
    OAuthMetadata,
    assert_demo_only_url,
    build_authorization_url,
    extract_tool_payload,
    generate_pkce_pair,
    parse_oauth_callback_input,
    parse_sse_jsonrpc,
)
from mnq_agent.mcp_bridge import NinjaTraderStdioBridge


class _FakeResp:
    def __init__(self, status_code: int = 200, body: Any = None, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.headers = headers or {"Content-Type": "application/json"}
        if isinstance(body, (dict, list)):
            self._json = body
            self.text = json.dumps(body)
        else:
            self._json = None
            self.text = "" if body is None else str(body)

    def json(self):
        if self._json is not None:
            return self._json
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestDemoSafetyAndOAuth(unittest.TestCase):
    def test_demo_url_guard_rejects_live_and_unknown_hosts(self) -> None:
        self.assertEqual(assert_demo_only_url(DEMO_MCP_URL), DEMO_MCP_URL)
        self.assertEqual(assert_demo_only_url(DEMO_TOKEN_ENDPOINT), DEMO_TOKEN_ENDPOINT)
        self.assertEqual(
            assert_demo_only_url(DEMO_AUTHORIZATION_ENDPOINT),
            DEMO_AUTHORIZATION_ENDPOINT,
        )

        for bad in [
            "https://mcp-live.tradovateapi.com/mcp",
            "https://live.tradovateapi.com/auth/oauthtoken",
            "https://web.ninjatrader.com/oauth?env=live",
            "https://web.ninjatrader.com/oauth",
            "http://mcp-demo.tradovateapi.com/mcp",
            "https://evil.example.com/mcp",
        ]:
            with self.assertRaises(DemoEnvironmentViolation, msg=f"Should reject {bad}"):
                assert_demo_only_url(bad)

    def test_authorization_url_preserves_env_demo_and_pkce(self) -> None:
        meta = OAuthMetadata(
            resource=DEMO_MCP_URL,
            issuer=DEMO_AUTH_ISSUER,
            authorization_endpoint=DEMO_AUTHORIZATION_ENDPOINT,
            token_endpoint=DEMO_TOKEN_ENDPOINT,
            registration_endpoint=DEMO_REGISTRATION_ENDPOINT,
        )
        verifier, challenge = generate_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertNotIn("=", challenge)

        url = build_authorization_url(
            meta=meta,
            client_id="15218",
            redirect_uri="http://127.0.0.1:8765/oauth/callback",
            state="state-123",
            code_challenge=challenge,
        )
        self.assertEqual(url.count("?"), 1)
        params = dict(parse_qsl(urlsplit(url).query))
        self.assertEqual(params["env"], "demo")
        self.assertEqual(params["client_id"], "15218")
        self.assertEqual(params["response_type"], "code")
        self.assertEqual(params["scope"], "mcp:connect")
        self.assertEqual(params["code_challenge_method"], "S256")
        self.assertEqual(params["code_challenge"], challenge)
        self.assertEqual(params["resource"], DEMO_MCP_URL)

    def test_parse_callback_input(self) -> None:
        code = parse_oauth_callback_input(
            "http://127.0.0.1:8765/oauth/callback?code=abc123&state=st1&iss=https%3A%2F%2Fdemo.tradovateapi.com",
            expected_state="st1",
        )
        self.assertEqual(code, "abc123")
        self.assertEqual(parse_oauth_callback_input("raw_code_999", expected_state="st1"), "raw_code_999")

        with self.assertRaises(OAuthError):
            parse_oauth_callback_input(
                "http://127.0.0.1:8765/oauth/callback?code=abc123&state=wrong",
                expected_state="st1",
            )
        with self.assertRaises(DemoEnvironmentViolation):
            parse_oauth_callback_input(
                "http://127.0.0.1:8765/oauth/callback?code=abc123&state=st1&iss=https%3A%2F%2Flive.tradovateapi.com",
                expected_state="st1",
            )

    def test_token_store_permissions_and_auto_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nt_demo_oauth.json"
            store = DemoTokenStore(path, refresh_margin_seconds=300)

            # Reject live record
            with self.assertRaises(DemoEnvironmentViolation):
                store.save({"environment": "live", "resource": DEMO_MCP_URL, "access_token": "x"})

            # Save near-expiring Demo token
            store.save(
                {
                    "environment": "demo",
                    "resource": DEMO_MCP_URL,
                    "issuer": DEMO_AUTH_ISSUER,
                    "token_endpoint": DEMO_TOKEN_ENDPOINT,
                    "client_id": "15218",
                    "access_token": "old-tok",
                    "refresh_token": "ref-1",
                    "expires_in": 4800,
                    "obtained_at": int(time.time()) - 4600,
                    "expires_at": int(time.time()) + 100,  # within 300s refresh margin
                }
            )
            if os.name != "nt":
                mode = stat.S_IMODE(os.stat(path).st_mode)
                self.assertEqual(mode, 0o600)

            fake_session = MagicMock()
            fake_session.post.return_value = _FakeResp(
                200,
                {"access_token": "new-tok", "expires_in": 4800},  # no rotated refresh_token
            )
            tok = store.get_access_token(session=fake_session)
            self.assertEqual(tok, "new-tok")
            saved = store.load_raw()
            self.assertIsNotNone(saved)
            self.assertEqual(saved["access_token"], "new-tok")
            self.assertEqual(saved["refresh_token"], "ref-1")  # preserved!


class TestStreamableHTTPAndBridge(unittest.TestCase):
    def test_parse_sse_jsonrpc(self) -> None:
        sse = (
            ": ping\n\n"
            "event: message\n"
            'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":1}}\n\n'
            "event: message\n"
            'data: {"jsonrpc":"2.0","id":7,"result":{"tools":[{"name":"my_portfolio"}]}}\n\n'
        )
        msg = parse_sse_jsonrpc(sse, expected_id=7)
        self.assertIsNotNone(msg)
        self.assertEqual(msg["id"], 7)
        self.assertEqual(msg["result"]["tools"][0]["name"], "my_portfolio")

        payload = extract_tool_payload(
            {"content": [{"type": "text", "text": '{"equity": 5000.0}'}]}
        )
        self.assertEqual(payload, {"equity": 5000.0})

    def test_client_handles_sse_and_404_session_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DemoTokenStore(Path(tmp) / "tok.json")
            store.save(
                {
                    "environment": "demo",
                    "resource": DEMO_MCP_URL,
                    "issuer": DEMO_AUTH_ISSUER,
                    "token_endpoint": DEMO_TOKEN_ENDPOINT,
                    "client_id": "15218",
                    "access_token": "valid-tok",
                    "refresh_token": "ref-1",
                    "expires_in": 4800,
                    "obtained_at": int(time.time()),
                    "expires_at": int(time.time()) + 4800,
                }
            )
            fake_session = MagicMock()
            # 1: initialize -> JSON + Mcp-Session-Id
            # 2: notifications/initialized -> 202
            # 3: tools/list -> 404 expired session
            # 4: re-initialize -> SSE + new Mcp-Session-Id
            # 5: notifications/initialized -> 202
            # 6: tools/list retry -> SSE result
            fake_session.post.side_effect = [
                _FakeResp(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "result": {
                            "protocolVersion": "2025-03-26",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "nt-demo", "version": "1.0"},
                        },
                    },
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-1"},
                ),
                _FakeResp(202, ""),
                _FakeResp(404, "Session expired"),
                _FakeResp(
                    200,
                    'event: message\ndata: {"jsonrpc":"2.0","id":3,"result":{"protocolVersion":"2025-03-26","capabilities":{"tools":{}},"serverInfo":{"name":"nt-demo","version":"1.0"}}}\n\n',
                    headers={"Content-Type": "text/event-stream", "Mcp-Session-Id": "sess-2"},
                ),
                _FakeResp(202, ""),
                _FakeResp(
                    200,
                    'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"search_contracts"}]}}\n\n',
                    headers={"Content-Type": "text/event-stream"},
                ),
            ]
            client = NinjaTraderDemoMCPClient(token_store=store, session=fake_session)
            tools = client.list_tools()
            self.assertEqual([t["name"] for t in tools], ["search_contracts"])
            self.assertEqual(client.session_id, "sess-2")

    def test_stdio_bridge_unauthenticated_and_subprocess_framing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DemoTokenStore(Path(tmp) / "missing.json")
            out = io.StringIO()
            err = io.StringIO()
            bridge = NinjaTraderStdioBridge(token_store=store, out_stream=out, err_stream=err)

            init_reply = bridge.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
                }
            )
            self.assertEqual(init_reply["id"], 1)
            self.assertEqual(init_reply["result"]["serverInfo"]["name"], "ninjatrader-mcp")

            tools_reply = bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            self.assertEqual([t["name"] for t in tools_reply["result"]["tools"]], ["auth_status"])

            call_reply = bridge.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "auth_status", "arguments": {}},
                }
            )
            self.assertFalse(call_reply["result"]["isError"])
            self.assertIn('"authenticated": false', call_reply["result"]["content"][0]["text"])

        # Subprocess end-to-end stdio test from an unrelated cwd (temp dir)
        script = str(Path(__file__).resolve().parent.parent / "mnq_agent" / "mcp_bridge.py")
        frames = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 11, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/list"}),
            ]
        ) + "\n"
        proc = subprocess.run(
            [sys.executable, script],
            input=frames,
            capture_output=True,
            text=True,
            cwd=tempfile.gettempdir(),
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
        self.assertEqual([m["id"] for m in lines], [10, 11, 12])
        self.assertEqual(lines[1]["result"], {})


if __name__ == "__main__":
    unittest.main()
