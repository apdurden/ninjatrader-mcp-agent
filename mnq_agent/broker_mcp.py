"""Official NinjaTrader Demo OAuth 2.1 + Streamable HTTP MCP client.

Strictly locked to the NinjaTrader / Tradovate DEMO environment:
  - MCP Server: https://mcp-demo.tradovateapi.com/mcp
  - OAuth Issuer: https://demo.tradovateapi.com
  - Auth Portal: https://web.ninjatrader.com/oauth?env=demo

Never connects to live endpoints.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests

from .file_lock import exclusive_file_lock

# Immutable Demo-only endpoints (verified live against RFC 9728 / RFC 8414 metadata)
DEMO_MCP_URL = "https://mcp-demo.tradovateapi.com/mcp"
DEMO_PROTECTED_RESOURCE_URL = (
    "https://mcp-demo.tradovateapi.com/.well-known/oauth-protected-resource/mcp"
)
DEMO_AUTH_ISSUER = "https://demo.tradovateapi.com"
DEMO_AUTH_SERVER_METADATA_URL = (
    "https://demo.tradovateapi.com/.well-known/oauth-authorization-server"
)
DEMO_AUTHORIZATION_ENDPOINT = "https://web.ninjatrader.com/oauth?env=demo"
DEMO_TOKEN_ENDPOINT = "https://demo.tradovateapi.com/auth/oauthtoken"
DEMO_REGISTRATION_ENDPOINT = "https://demo.tradovateapi.com/auth/register"
DEMO_DEFAULT_SCOPE = "mcp:connect"
MCP_PROTOCOL_VERSION = "2025-03-26"

ALLOWED_DEMO_HOSTS = frozenset(
    {
        "mcp-demo.tradovateapi.com",
        "demo.tradovateapi.com",
        "web.ninjatrader.com",
    }
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOKEN_PATH = PROJECT_ROOT / "data" / "nt_demo_oauth.json"


class DemoEnvironmentViolation(RuntimeError):
    """Raised if any URL or OAuth response attempts to point outside Demo."""


class OAuthError(RuntimeError):
    """Raised when OAuth discovery, registration, exchange, or refresh fails."""


class MCPClientError(RuntimeError):
    """Raised when an MCP Streamable HTTP call fails."""


def assert_demo_only_url(url: str) -> str:
    """Enforce that every network URL strictly targets NinjaTrader Demo."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in ALLOWED_DEMO_HOSTS:
        raise DemoEnvironmentViolation(
            f"Refusing non-Demo endpoint URL: {url!r}"
        )
    lowered = url.lower()
    if "mcp-live" in lowered or "live.tradovateapi.com" in lowered or "env=live" in lowered:
        raise DemoEnvironmentViolation(
            f"Refusing Live trading URL in Demo-only agent: {url!r}"
        )
    if host == "web.ninjatrader.com":
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        if q.get("env") != "demo":
            raise DemoEnvironmentViolation(
                f"Authorization portal URL must specify env=demo: {url!r}"
            )
    return url


def generate_pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, S256 code_challenge) compliant with RFC 7636."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


@dataclass(frozen=True)
class OAuthMetadata:
    resource: str
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    scope: str = DEMO_DEFAULT_SCOPE


def discover_oauth_metadata(
    session: requests.Session | None = None,
    timeout: float = 10.0,
) -> OAuthMetadata:
    """Fetch and validate RFC 9728 + RFC 8414 OAuth metadata from Demo endpoints."""
    http = session or requests.Session()
    pr_resp = http.get(assert_demo_only_url(DEMO_PROTECTED_RESOURCE_URL), timeout=timeout)
    pr_resp.raise_for_status()
    pr = pr_resp.json()

    resource = assert_demo_only_url(str(pr.get("resource") or DEMO_MCP_URL))
    auth_servers = pr.get("authorization_servers") or [DEMO_AUTH_ISSUER]
    issuer = assert_demo_only_url(str(auth_servers[0]).rstrip("/"))
    scopes = pr.get("scopes_supported") or [DEMO_DEFAULT_SCOPE]
    scope = str(scopes[0]) if scopes else DEMO_DEFAULT_SCOPE

    as_url = assert_demo_only_url(f"{issuer}/.well-known/oauth-authorization-server")
    as_resp = http.get(as_url, timeout=timeout)
    as_resp.raise_for_status()
    meta = as_resp.json()

    resolved_issuer = assert_demo_only_url(str(meta.get("issuer") or issuer).rstrip("/"))
    auth_ep = assert_demo_only_url(
        str(meta.get("authorization_endpoint") or DEMO_AUTHORIZATION_ENDPOINT)
    )
    token_ep = assert_demo_only_url(
        str(meta.get("token_endpoint") or DEMO_TOKEN_ENDPOINT)
    )
    reg_ep = assert_demo_only_url(
        str(meta.get("registration_endpoint") or DEMO_REGISTRATION_ENDPOINT)
    )
    return OAuthMetadata(
        resource=resource,
        issuer=resolved_issuer,
        authorization_endpoint=auth_ep,
        token_endpoint=token_ep,
        registration_endpoint=reg_ep,
        scope=scope,
    )


def register_loopback_client(
    redirect_uri: str,
    registration_endpoint: str = DEMO_REGISTRATION_ENDPOINT,
    client_name: str = "NinjaTrader MNQ Demo Agent",
    session: requests.Session | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Register an RFC 8252 loopback OAuth client via Demo DCR."""
    parts = urlsplit(redirect_uri)
    if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost"}:
        raise OAuthError(
            f"Loopback redirect_uri must use http://127.0.0.1 or http://localhost, got {redirect_uri!r}"
        )
    ep = assert_demo_only_url(registration_endpoint)
    http = session or requests.Session()
    payload = {
        "client_name": client_name,
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    resp = http.post(ep, json=payload, timeout=timeout)
    try:
        data = resp.json()
    except ValueError as exc:
        raise OAuthError(
            f"DCR returned non-JSON (HTTP {resp.status_code}): {resp.text[:250]}"
        ) from exc

    if resp.status_code >= 400 or data.get("error") or data.get("errorText") or not data.get("client_id"):
        desc = data.get("error_description") or data.get("errorText") or data.get("error") or resp.text[:250]
        raise OAuthError(f"Dynamic client registration failed: {desc}")
    return data


def build_authorization_url(
    meta: OAuthMetadata,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
) -> str:
    """Build the NinjaTrader Demo OAuth 2.1 authorization URL, preserving ?env=demo."""
    ep = assert_demo_only_url(meta.authorization_endpoint)
    split = urlsplit(ep)
    params = parse_qsl(split.query, keep_blank_values=True)
    existing_keys = {k for k, _ in params}
    if "env" not in existing_keys:
        params.append(("env", "demo"))
    params.extend(
        [
            ("response_type", "code"),
            ("client_id", client_id),
            ("redirect_uri", redirect_uri),
            ("scope", meta.scope),
            ("state", state),
            ("code_challenge", code_challenge),
            ("code_challenge_method", "S256"),
            ("resource", meta.resource),
        ]
    )
    url = urlunsplit((split.scheme, split.netloc, split.path, urlencode(params), ""))
    return assert_demo_only_url(url)


def parse_oauth_callback_input(raw_input: str, expected_state: str | None = None) -> str:
    """Extract authorization code from either a full callback URL or a bare code."""
    text = raw_input.strip()
    if not text:
        raise OAuthError("Empty callback input")

    if "://" in text or text.startswith("?") or "code=" in text:
        parsed = urlsplit(text if "://" in text else f"http://127.0.0.1/{text.lstrip('?')}")
        query = dict(parse_qsl(parsed.query, keep_blank_values=True))
        if query.get("error"):
            desc = query.get("error_description") or query["error"]
            raise OAuthError(f"OAuth authorization rejected: {desc}")
        iss = query.get("iss")
        if iss and iss.rstrip("/") != DEMO_AUTH_ISSUER:
            raise DemoEnvironmentViolation(
                f"Callback issuer {iss!r} does not match Demo issuer {DEMO_AUTH_ISSUER!r}"
            )
        if expected_state is not None and query.get("state") != expected_state:
            raise OAuthError("OAuth state mismatch — please restart login")
        code = query.get("code", "").strip()
        if not code:
            raise OAuthError("Callback URL did not contain a `code` query parameter")
        return code

    # Bare authorization code pasted directly
    return text


def exchange_authorization_code(
    meta: OAuthMetadata,
    client_id: str,
    redirect_uri: str,
    code: str,
    code_verifier: str,
    session: requests.Session | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Exchange an OAuth 2.1 authorization code + PKCE verifier for Demo tokens."""
    token_ep = assert_demo_only_url(meta.token_endpoint)
    http = session or requests.Session()
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
        "resource": meta.resource,
    }
    resp = http.post(token_ep, data=form, timeout=timeout)
    try:
        data = resp.json()
    except ValueError as exc:
        raise OAuthError(
            f"Token endpoint returned non-JSON (HTTP {resp.status_code}): {resp.text[:250]}"
        ) from exc

    if resp.status_code >= 400 or data.get("error") or data.get("errorText") or not data.get("access_token"):
        desc = data.get("error_description") or data.get("errorText") or data.get("error") or resp.text[:250]
        raise OAuthError(f"Token exchange failed (HTTP {resp.status_code}): {desc}")

    now = time.time()
    expires_in = int(data.get("expires_in") or 4800)
    return {
        "environment": "demo",
        "resource": meta.resource,
        "issuer": meta.issuer,
        "token_endpoint": token_ep,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": data.get("scope") or meta.scope,
        "token_type": data.get("token_type") or "Bearer",
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token"),
        "expires_in": expires_in,
        "obtained_at": int(now),
        "expires_at": int(now + expires_in),
    }


class DemoTokenStore:
    """Thread-safe, process-safe (`exclusive_file_lock`) OAuth 2.1 Demo token store with auto-refresh."""

    def __init__(
        self,
        token_path: Path = DEFAULT_TOKEN_PATH,
        refresh_margin_seconds: int = 300,
    ) -> None:
        self.token_path = Path(token_path)
        self.lock_path = self.token_path.parent / f".{self.token_path.name}.lock"
        self.refresh_margin_seconds = refresh_margin_seconds
        self._thread_lock = threading.Lock()

    def has_tokens(self) -> bool:
        return self.token_path.is_file() and self.token_path.stat().st_size > 0

    def mtime(self) -> float:
        try:
            return self.token_path.stat().st_mtime
        except OSError:
            return 0.0

    def load_raw(self) -> dict[str, Any] | None:
        if not self.token_path.is_file():
            return None
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("environment") != "demo":
            raise DemoEnvironmentViolation("Stored token file is not marked environment='demo'")
        if data.get("resource"):
            assert_demo_only_url(str(data["resource"]))
        return data

    def save(self, record: dict[str, Any]) -> None:
        if record.get("environment") != "demo":
            raise DemoEnvironmentViolation("Refusing to store non-Demo OAuth token")
        assert_demo_only_url(str(record.get("resource") or DEMO_MCP_URL))
        assert_demo_only_url(str(record.get("token_endpoint") or DEMO_TOKEN_ENDPOINT))

        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(record, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".nt_demo_oauth.",
            dir=str(self.token_path.parent),
        )
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.token_path)
            if os.name != "nt":
                os.chmod(self.token_path, 0o600)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def status_summary(self) -> dict[str, Any]:
        """Return safe non-secret token metadata for status checks."""
        data = self.load_raw()
        if not data:
            return {
                "authenticated": False,
                "token_path": str(self.token_path),
                "environment": "demo",
            }
        now = time.time()
        expires_at = float(data.get("expires_at") or 0)
        remaining = int(expires_at - now)
        return {
            "authenticated": bool(data.get("access_token")),
            "environment": data.get("environment"),
            "resource": data.get("resource"),
            "issuer": data.get("issuer"),
            "client_id": data.get("client_id"),
            "scope": data.get("scope"),
            "has_refresh_token": bool(data.get("refresh_token")),
            "expires_in_seconds": remaining,
            "expired": remaining <= 0,
            "token_path": str(self.token_path),
        }

    def get_access_token(
        self,
        *,
        force_refresh: bool = False,
        session: requests.Session | None = None,
        timeout: float = 15.0,
    ) -> str:
        """Return a valid Demo access token, refreshing safely under an exclusive lock if needed."""
        with self._thread_lock:
            with exclusive_file_lock(self.lock_path):
                data = self.load_raw()
                if not data or not data.get("access_token"):
                    raise OAuthError(
                        "Not authenticated with NinjaTrader Demo MCP. "
                        "Run: python -m mnq_agent.mcp_auth login"
                    )
                now = time.time()
                expires_at = float(data.get("expires_at") or 0)
                needs_refresh = force_refresh or (now >= expires_at - self.refresh_margin_seconds)
                if not needs_refresh:
                    return str(data["access_token"])

                refresh_token = data.get("refresh_token")
                if not refresh_token:
                    if not force_refresh and now < expires_at:
                        return str(data["access_token"])
                    raise OAuthError(
                        "Demo access token expired and no refresh_token is available. "
                        "Re-run: python -m mnq_agent.mcp_auth login"
                    )

                refreshed = self._refresh_locked(data, session=session, timeout=timeout)
                self.save(refreshed)
                return str(refreshed["access_token"])

    def _refresh_locked(
        self,
        data: dict[str, Any],
        *,
        session: requests.Session | None,
        timeout: float,
    ) -> dict[str, Any]:
        token_ep = assert_demo_only_url(str(data.get("token_endpoint") or DEMO_TOKEN_ENDPOINT))
        resource = assert_demo_only_url(str(data.get("resource") or DEMO_MCP_URL))
        http = session or requests.Session()
        form = {
            "grant_type": "refresh_token",
            "refresh_token": str(data["refresh_token"]),
            "client_id": str(data["client_id"]),
            "resource": resource,
        }
        resp = http.post(token_ep, data=form, timeout=timeout)
        try:
            body = resp.json()
        except ValueError as exc:
            raise OAuthError(
                f"Token refresh returned non-JSON (HTTP {resp.status_code}): {resp.text[:250]}"
            ) from exc

        if resp.status_code >= 400 or body.get("error") or body.get("errorText") or not body.get("access_token"):
            desc = body.get("error_description") or body.get("errorText") or body.get("error") or resp.text[:250]
            raise OAuthError(
                f"Demo token refresh failed (HTTP {resp.status_code}): {desc}. "
                "Re-run: python3 -m mnq_agent.mcp_auth login"
            )

        now = time.time()
        expires_in = int(body.get("expires_in") or data.get("expires_in") or 4800)
        updated = dict(data)
        updated["access_token"] = body["access_token"]
        # Preserve existing refresh_token if provider does not rotate it on refresh
        if body.get("refresh_token"):
            updated["refresh_token"] = body["refresh_token"]
        if body.get("scope"):
            updated["scope"] = body["scope"]
        updated["expires_in"] = expires_in
        updated["obtained_at"] = int(now)
        updated["expires_at"] = int(now + expires_in)
        return updated


def parse_sse_jsonrpc(body: str, expected_id: int | str | None = None) -> dict[str, Any] | None:
    """Parse Streamable HTTP `text/event-stream` SSE response into the JSON-RPC message."""
    messages: list[dict[str, Any]] = []
    data_lines: list[str] = []

    def _flush() -> None:
        if not data_lines:
            return
        raw = "\n".join(data_lines).strip()
        data_lines.clear()
        if not raw:
            return
        try:
            obj = json.loads(raw)
        except ValueError:
            return
        if isinstance(obj, dict):
            messages.append(obj)

    for line in body.splitlines():
        if line == "":
            _flush()
        elif line.startswith(":"):
            continue
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    _flush()

    if not messages:
        return None
    if expected_id is not None:
        for msg in messages:
            if msg.get("id") == expected_id:
                return msg
    return messages[-1]


def extract_tool_payload(call_result: dict[str, Any]) -> Any:
    """Extract structured JSON or plain text from an MCP `tools/call` result."""
    if not isinstance(call_result, dict):
        return call_result
    if "structuredContent" in call_result and call_result["structuredContent"] is not None:
        return call_result["structuredContent"]
    content = call_result.get("content")
    if isinstance(content, list):
        texts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                texts.append(item["text"])
        combined = "\n".join(texts).strip()
        if combined:
            try:
                return json.loads(combined)
            except ValueError:
                return combined
    return call_result


class NinjaTraderDemoMCPClient:
    """Fast deterministic Streamable HTTP client for NinjaTrader Demo MCP."""

    def __init__(
        self,
        token_store: DemoTokenStore | None = None,
        mcp_url: str = DEMO_MCP_URL,
        timeout: float = 30.0,
        session: requests.Session | None = None,
    ) -> None:
        self.mcp_url = assert_demo_only_url(mcp_url)
        self.token_store = token_store or DemoTokenStore()
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session_id: str | None = None
        self.protocol_version: str = MCP_PROTOCOL_VERSION
        self.server_info: dict[str, Any] = {}
        self.server_capabilities: dict[str, Any] = {}
        self.server_instructions: str | None = None
        self._initialized = False
        self._id_counter = 0
        self._rpc_lock = threading.Lock()

    def _next_id(self) -> int:
        self._id_counter += 1
        return self._id_counter

    def _post_jsonrpc(
        self,
        payload: dict[str, Any],
        *,
        allow_session_recovery: bool = True,
    ) -> dict[str, Any] | None:
        expected_id = payload.get("id")
        refreshed_auth = False
        reinitialized_session = False

        while True:
            token = self.token_store.get_access_token(
                force_refresh=refreshed_auth,
                session=self.session,
            )
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            if self._initialized and self.protocol_version:
                headers["MCP-Protocol-Version"] = self.protocol_version

            resp = self.session.post(
                self.mcp_url,
                headers=headers,
                json=payload,
                timeout=self.timeout,
            )

            # Capture session header whenever the server sets or rotates it
            hdr_session = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
            if hdr_session:
                self.session_id = hdr_session

            if resp.status_code == 401 and not refreshed_auth:
                refreshed_auth = True
                continue

            if resp.status_code == 404 and allow_session_recovery and not reinitialized_session:
                reinitialized_session = True
                self.session_id = None
                self._initialized = False
                self._initialize_unlocked()
                continue

            if resp.status_code == 202 or (resp.status_code == 200 and not resp.text.strip()):
                return None

            if resp.status_code >= 400:
                raise MCPClientError(
                    f"NinjaTrader Demo MCP HTTP {resp.status_code}: {resp.text[:400]}"
                )

            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in ctype:
                parsed = parse_sse_jsonrpc(resp.text, expected_id=expected_id)
                if parsed is None and expected_id is not None:
                    raise MCPClientError(
                        f"Empty or unparseable SSE response from MCP server: {resp.text[:300]}"
                    )
                return parsed

            try:
                data = resp.json()
            except ValueError as exc:
                raise MCPClientError(
                    f"Non-JSON response from MCP server ({ctype}): {resp.text[:300]}"
                ) from exc
            if not isinstance(data, dict):
                raise MCPClientError(f"Unexpected MCP response type: {type(data).__name__}")
            return data

    def _initialize_unlocked(
        self,
        protocol_version: str = MCP_PROTOCOL_VERSION,
        client_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        init_req = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": "initialize",
            "params": {
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": client_info
                or {"name": "mnq-demo-agent", "version": "0.1.0"},
            },
        }
        resp = self._post_jsonrpc(init_req, allow_session_recovery=False)
        if not resp or "error" in resp:
            err = (resp or {}).get("error", "no initialize response")
            raise MCPClientError(f"MCP initialize failed: {err}")

        result = resp.get("result") or {}
        if result.get("protocolVersion"):
            self.protocol_version = str(result["protocolVersion"])
        self.server_info = result.get("serverInfo") or {}
        self.server_capabilities = result.get("capabilities") or {}
        self.server_instructions = result.get("instructions")
        self._initialized = True

        # MCP lifecycle notification
        self._post_jsonrpc(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            allow_session_recovery=False,
        )
        return result

    def initialize(
        self,
        protocol_version: str = MCP_PROTOCOL_VERSION,
        client_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._rpc_lock:
            return self._initialize_unlocked(
                protocol_version=protocol_version,
                client_info=client_info,
            )

    def ensure_initialized(self) -> None:
        if not self._initialized:
            self.initialize()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a JSON-RPC request and return its `result` dict (raises on JSON-RPC error)."""
        with self._rpc_lock:
            if not self._initialized:
                self._initialize_unlocked()
            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": method,
            }
            if params is not None:
                payload["params"] = params
            resp = self._post_jsonrpc(payload)
            if not resp:
                raise MCPClientError(f"Empty JSON-RPC response for {method}")
            if "error" in resp and resp["error"] is not None:
                raise MCPClientError(f"MCP error for {method}: {resp['error']}")
            return resp.get("result") or {}

    def forward_jsonrpc(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Forward a raw JSON-RPC message (used by the stdio MCP bridge)."""
        with self._rpc_lock:
            method = message.get("method")
            if method == "initialize":
                params = message.get("params") or {}
                result = self._initialize_unlocked(
                    protocol_version=str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION),
                    client_info=params.get("clientInfo"),
                )
                return {
                    "jsonrpc": "2.0",
                    "id": message.get("id"),
                    "result": result,
                }
            if method == "notifications/initialized":
                return None

            if not self._initialized:
                self._initialize_unlocked()
            resp = self._post_jsonrpc(message)
            if resp is not None and "id" in message:
                resp = dict(resp)
                resp["id"] = message["id"]
            return resp

    def list_tools(self) -> list[dict[str, Any]]:
        result = self.request("tools/list")
        return list(result.get("tools") or [])

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
        )

    def list_resources(self) -> list[dict[str, Any]]:
        result = self.request("resources/list")
        return list(result.get("resources") or [])

    def read_resource(self, uri: str) -> dict[str, Any]:
        return self.request("resources/read", {"uri": uri})

    def list_prompts(self) -> list[dict[str, Any]]:
        result = self.request("prompts/list")
        return list(result.get("prompts") or [])
