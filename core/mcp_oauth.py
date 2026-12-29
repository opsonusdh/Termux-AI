"""MCP OAuth for remote (http) servers — the authorize-and-store flow.

Remote MCP servers that need OAuth answer 401 with a
``WWW-Authenticate: Bearer resource_metadata="<url>"`` header (MCP
Authorization spec).  Claude Code, OpenCode and Cline all run this flow;
our http client only ever sent the static ``headers`` from config.json.
This module implements the spec: discovery, browser loopback, token
exchange, storage.

Flow (``authorize(server_name, config)``):

1. ``GET <server>/mcp`` with no credentials → 401 + the metadata URL.
2. ``GET <metadata>`` → the OAuth 2.1 authorization server metadata
   (``authorization_endpoint``, ``token_endpoint``, scopes…).
3. Open the authorization endpoint in the browser with the loopback
   redirect ``http://127.0.0.1:<port>/callback`` — the code comes back
   on the loopback port, exactly like the Google plugins do.
4. Exchange the code at the token endpoint (PKCE, ``client_id`` from the
   metadata or a loopback client id).
5. Store the token in the server's config entry under ``oauth`` —
   refreshed tokens are re-stored on every refresh.

Tokens are secrets: stored only through config.json's ``oauth`` block,
never printed, never logged.  A server entry that carries an ``oauth``
block authenticates with ``Authorization: Bearer <access_token>`` on
every call; the static ``headers`` still apply on top.
"""
import http.server
import json
import os
import secrets
import socket
import sys
import threading
import time
import re
import urllib.parse
import urllib.request
import webbrowser
from hashlib import sha256
from base64 import urlsafe_b64encode

from core.__main__ import VERSION  # the one place the version is written down

_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths


class OAuthError(Exception):
    pass


def _b64url(data: bytes) -> str:
    return urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = sha256(verifier.encode("ascii")).digest()
    return verifier, _b64url(digest)


def _http_json(url: str, method: str = "GET",
               headers: dict | None = None,
               body: dict | None = None,
               timeout: float = 20) -> tuple[int, dict | str]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={
            "Accept": "application/json",
            **(headers or {}),
        })
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(payload)
            except ValueError:
                parsed = payload
            return resp.status, parsed
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(payload)
        except ValueError:
            parsed = payload
        return exc.code, parsed
    except (urllib.error.URLError, OSError) as exc:
        raise OAuthError(f"cannot reach {url}: {exc}")


def _loopback_callback(port: int = 0) -> tuple[int, str]:
    """Bind a loopback listener; return (port, received_code_holder)."""
    holder = {"code": None, "error": None}
    ready = threading.Event()
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            if "code" in query:
                holder["code"] = query["code"][0]
            elif "error" in query:
                holder["error"] = query["error"][0]
            result["path"] = self.path
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(
                "Authorization complete - you can close this tab.".encode())
            ready.set()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, holder, ready


def _metadata_url_from_401(headers: list | dict) -> str | None:
    """resource_metadata from the WWW-Authenticate header of the 401."""
    if isinstance(headers, dict):
        values = [headers.get("www-authenticate", "")]
    else:
        values = [h for h in headers if h.lower().startswith("www-authenticate")]
    for value in values:
        if not value:
            continue
        # The header is `Bearer resource_metadata="<url>", realm="..."` — a
        # bare challenge, not a URL, so urlparse cannot split it. Match the
        # parameter directly, quoted or bare.
        match = re.search(r'resource_metadata="?([^",\s]+)"?', value)
        if match:
            raw = match.group(1)
            return raw if raw.startswith("http") else None
    return None


def _find_server_metadata(base_url: str) -> dict:
    """Fetch the OAuth authorization server metadata (RFC 8414 style)."""
    parsed = urllib.parse.urlparse(base_url)
    well_known = f"{parsed.scheme}://{parsed.netloc}/.well-known/oauth-authorization-server"
    status, body = _http_json(well_known)
    if status == 200 and isinstance(body, dict):
        return body
    raise OAuthError(
        f"no OAuth authorization server metadata at {well_known} "
        f"(status {status})")


def authorize(server_name: str, config) -> dict:
    """Run the MCP OAuth flow for one http server entry.

    ``config`` is the MCPServerConfig (or a dict with url/headers).
    Returns ``{"ok": True, "tokens_stored": bool, "message": ...}``.
    """
    url = str(getattr(config, "url", "") or "")
    if not url:
        return {"ok": False, "message": "no url configured for this server"}
    base = url.split("/mcp")[0].rstrip("/") or url.rstrip("/")

    # 1. Probe the server unauthenticated to learn the metadata URL from its
    # 401 WWW-Authenticate header.
    headers_out = {}
    try:
        req = urllib.request.Request(
            url, method="POST",
            data=json.dumps({"jsonrpc": "2.0", "id": 1,
                             "method": "initialize",
                             "params": {"protocolVersion": "2025-03-26",
                                        "capabilities": {},
                                        "clientInfo": {"name": "Termux-AI",
                                                       "version": VERSION}}}).encode(),
            headers={"Accept": "application/json, text/event-stream"})
        urllib.request.urlopen(req, timeout=15)
    except urllib.error.HTTPError as exc:
        headers_out = dict(exc.headers)
    except (urllib.error.URLError, OSError):
        pass
    metadata_url = _metadata_url_from_401(headers_out)
    if not metadata_url:
        try:
            metadata = _find_server_metadata(base)
            metadata_url = base + "/oauth-metadata"
        except OAuthError:
            return {"ok": False,
                    "message": ("server did not answer 401 with "
                                "resource_metadata and no well-known OAuth "
                                "metadata is available — cannot start OAuth")}

    try:
        status, metadata = _http_json(metadata_url)
        if status != 200 or not isinstance(metadata, dict):
            return {"ok": False,
                    "message": f"authorization metadata failed (status {status})"}
    except OAuthError as exc:
        return {"ok": False, "message": str(exc)}

    auth_endpoint = metadata.get("authorization_endpoint")
    token_endpoint = metadata.get("token_endpoint")
    if not auth_endpoint or not token_endpoint:
        return {"ok": False,
                "message": "metadata lacks authorization/token endpoints"}

    client_id = metadata.get("client_id") or "termux-ai"
    scopes = metadata.get("scopes_supported") or ["mcp"]
    redirect_port = 8923
    redirect_uri = f"http://127.0.0.1:{redirect_port}/callback"
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)

    server, holder, ready = _loopback_callback(redirect_port)

    query = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes) if isinstance(scopes, list) else str(scopes),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    auth_url = f"{auth_endpoint}?{query}"
    opened = webbrowser.open(auth_url)
    if not opened:
        server.shutdown()
        return {"ok": False,
                "message": f"open this URL in a browser to authorize: {auth_url}"}

    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and not ready.is_set():
        time.sleep(0.5)
    server.shutdown()
    code = holder["code"]
    if not code:
        server.server_close()
        return {"ok": False,
                "message": (f"authorization did not complete (error: "
                            f"{holder['error'] or 'no callback'})")}
    server.server_close()

    token_body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": verifier,
    }
    token_headers = {"Content-Type": "application/json"}
    if metadata.get("token_endpoint_auth_methods") and \
            "client_secret_basic" in metadata.get("token_endpoint_auth_methods"):
        token_headers["Authorization"] = "Basic " + _b64url(
            f"{client_id}:".encode())
    try:
        status, body = _http_json(token_endpoint, method="POST",
                                  headers=token_headers, body=token_body)
    except OAuthError as exc:
        return {"ok": False, "message": f"token exchange failed: {exc}"}
    if status != 200 or not isinstance(body, dict) or "access_token" not in body:
        detail = body if isinstance(body, str) else json.dumps(body)[:200]
        return {"ok": False,
                "message": f"token exchange failed (status {status}): {detail}"}

    tokens = {
        "access_token": body.get("access_token", ""),
        "token_type": body.get("token_type", "Bearer"),
        "refresh_token": body.get("refresh_token"),
        "expires_at": (time.time() + float(body.get("expires_in", 3600))
                       if body.get("expires_in") else None),
        "scope": body.get("scope", ""),
    }
    stored = _store_tokens(server_name, tokens)
    return {"ok": True, "tokens_stored": stored,
            "message": "OAuth completed; tokens stored for the server."}


def _store_tokens(server_name: str, tokens: dict) -> bool:
    """Persist tokens under the server's config entry (oauth block)."""
    try:
        import app_config
        config = app_config.load_config()
        servers = config.setdefault("mcp_servers", {})
        entry = servers.setdefault(server_name, {})
        entry["oauth"] = {
            "access_token": tokens.get("access_token", ""),
            "token_type": tokens.get("token_type", "Bearer"),
            "refresh_token": tokens.get("refresh_token"),
            "expires_at": tokens.get("expires_at"),
            "scope": tokens.get("scope", ""),
        }
        app_config.save_config(config)
        return True
    except Exception:
        return False


def bearer_header(server_name: str) -> dict | None:
    """The Authorization header for a server entry with stored tokens.

    Returns None when no stored tokens exist; a refresh happens in place
    when the access token is near expiry.
    """
    try:
        import app_config
        entry = app_config.load_config().get("mcp_servers", {}).get(
            str(server_name or ""), {})
    except Exception:
        return None
    oauth = entry.get("oauth") or {}
    access = oauth.get("access_token")
    if not access:
        return None
    expires_at = oauth.get("expires_at")
    if expires_at and time.time() > float(expires_at) - 60:
        refreshed = _refresh(str(server_name), oauth)
        if refreshed:
            access = refreshed
    return {"Authorization": f"Bearer {access}"}


def _refresh(server_name: str, oauth: dict) -> str | None:
    """Refresh an expired token; returns the new access token or None."""
    refresh_token = oauth.get("refresh_token")
    if not refresh_token:
        return None
    try:
        import app_config
        config = app_config.load_config()
        servers = config.get("mcp_servers", {})
        entry = servers.get(server_name, {})
        url = str(entry.get("url", ""))
        base = url.split("/mcp")[0].rstrip("/") or url.rstrip("/")
        metadata_url = base + "/oauth-metadata"
        status, metadata = _http_json(metadata_url)
        if status != 200 or not isinstance(metadata, dict):
            return None
        token_endpoint = metadata.get("token_endpoint")
        if not token_endpoint:
            return None
        body = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": metadata.get("client_id") or "termux-ai",
        }
        status, resp = _http_json(token_endpoint, method="POST",
                                  headers={"Content-Type": "application/json"},
                                  body=body)
        if status != 200 or not isinstance(resp, dict):
            return None
        new_access = resp.get("access_token")
        if not new_access:
            return None
        oauth["access_token"] = new_access
        if resp.get("refresh_token"):
            oauth["refresh_token"] = resp["refresh_token"]
        if resp.get("expires_in"):
            oauth["expires_at"] = time.time() + float(resp["expires_in"])
        entry["oauth"] = oauth
        app_config.save_config(config)
        return new_access
    except Exception:
        return None
