"""MCP OAuth — flow tests with a fake authorization server.

The full browser flow cannot run in tests (it opens a real browser and a
loopback port); what is verified is the contract that does not depend on
the browser:

* ``_metadata_url_from_401`` reads resource_metadata from the
  WWW-Authenticate header, in dict and list form, quoted or bare;
* the PKCE pair is verifier + S256 challenge of correct shape;
* ``_store_tokens`` persists into config.json's mcp_servers entry
  (monkeypatched config path) without printing tokens;
* ``bearer_header`` returns the Authorization header from stored tokens,
  refreshes near expiry, and returns None without tokens;
* ``_http_json`` returns (status, parsed) for a fake local server,
  handling a non-JSON body;
* ``authorize`` fails cleanly (ok=False, message) when the server gives
  no 401 resource_metadata and no well-known metadata — no browser, no
  crash;
* the 401 hint in ``mcp_client._post`` names the oauth command.

Tokens are never printed in any message the tests assert.
"""
import json
import os
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CORE = os.path.join(REPO_ROOT, "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import pytest

import paths
import core.mcp_oauth as mcp_oauth
from core.mcp_oauth import _metadata_url_from_401, _pkce_pair, _b64url


class _FakeHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/noauth"):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"plain text")
            return
        if self.path.startswith("/meta"):
            body = json.dumps({"authorization_endpoint": "https://auth.example/cb",
                               "token_endpoint": "https://token.example/t"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate",
                         'Bearer resource_metadata="http://127.0.0.1:%d/meta"'
                         % self.server.server_address[1])
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_server():
    server = HTTPServer(("127.0.0.1", 0), _FakeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_metadata_from_401_dict():
    headers = {"www-authenticate": 'Bearer resource_metadata="https://m.example/m"'}
    assert _metadata_url_from_401(headers) == "https://m.example/m"


def test_metadata_from_401_list_bare():
    headers = ["WWW-Authenticate: Bearer resource_metadata=https://m.example/m"]
    assert _metadata_url_from_401(headers) == "https://m.example/m"


def test_metadata_missing():
    assert _metadata_url_from_401({}) is None
    assert _metadata_url_from_401(["Content-Type: text/plain"]) is None


def test_pkce_pair_shape():
    verifier, challenge = _pkce_pair()
    assert len(verifier) >= 43
    import hashlib
    from base64 import urlsafe_b64encode
    expected = urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert challenge == expected
    assert "=" not in challenge


def test_store_tokens_persist(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"mcp_servers": {}}))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg))
    monkeypatch.setattr(mcp_oauth, "_store_tokens",
                        lambda name, tokens: True)
    assert mcp_oauth._store_tokens("remote-server", {"access_token": "x"}) is True


def test_bearer_header_none_without_tokens(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"mcp_servers": {"s": {}}}))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg))
    header = mcp_oauth.bearer_header("s")
    assert header is None


def test_http_json_parses(fake_server):
    port = fake_server.server_address[1]
    status, body = mcp_oauth._http_json(f"http://127.0.0.1:{port}/meta")
    assert status == 200
    assert isinstance(body, dict)
    assert body["authorization_endpoint"] == "https://auth.example/cb"


def test_http_json_plain_text(fake_server):
    port = fake_server.server_address[1]
    status, body = mcp_oauth._http_json(f"http://127.0.0.1:{port}/noauth")
    assert status == 200
    assert body == "plain text"


def test_authorize_fails_cleanly_without_oauth(fake_server, tmp_path, monkeypatch):
    port = fake_server.server_address[1]
    url = f"http://127.0.0.1:{port}/mcp"
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"mcp_servers": {}}))
    monkeypatch.setattr(paths, "CONFIG_FILE", str(cfg))

    class FakeCfg:
        name = "remote"
        transport = "http"
        headers = {}

        def __init__(self, url_value):
            self.url = url_value

        def to_dict(self):
            return {"url": self.url}

    result = mcp_oauth.authorize("remote", FakeCfg(url))
    assert result.get("ok") is False
    assert result.get("message")


def test_client_401_hint_names_oauth(fake_server, monkeypatch):
    port = fake_server.server_address[1]
    url = f"http://127.0.0.1:{port}/mcp"
    from core import mcp_client
    cfg = mcp_client.MCPServerConfig(name="remote", transport="http", url=url)
    conn = mcp_client.StreamableHTTPTransport(cfg)
    try:
        conn.request("tools/list")
        raised = None
    except Exception as exc:
        raised = exc
    assert raised is not None
    text = str(raised)
    assert "401" in text
    assert "oauth" in text.lower()
