"""
GitHub OAuth plumbing for the GitHub plugin.

Why this module exists
-----------------------
The plugin manager only knows *that* a GitHub plugin exists — this module owns
the whole "connect the account" story, the same way :mod:`core.google_oauth`
does for the Google plugins:

  * ships with the OAuth **client** credentials of the app the maintainer
    registered once on GitHub (``BUILTIN_CLIENT_ID`` / ``BUILTIN_CLIENT_SECRET``
    below, the same public-native-client model as the GitHub CLI), so a fresh
    install connects with zero registration.  A device that prefers its own
    app overrides them through ``config/github_oauth.json`` or the
    ``GITHUB_CLIENT_ID`` / ``GITHUB_CLIENT_SECRET`` env vars,
  * stores the **tokens** (``data/github_tokens/github.json``) — an OAuth
    token, a GitHub App user access token, or a pasted fine-grained PAT,
  * runs the consent flow so the user clicks a URL and approves access,
  * refreshes expiring access tokens silently, and reports the current state.

Two consent flows exist:

  * **Browser redirect with a local callback** (the primary flow) — a
    throwaway ``127.0.0.1`` server catches GitHub's redirect.  GitHub
    *ignores the port* of a loopback redirect (documented "Loopback redirect
    urls"), so the app registers one callback such as
    ``http://127.0.0.1/oauth/callback`` once and every setup run can bind a
    random free port at runtime.
  * **Device flow** — the user opens ``https://github.com/login/device`` on
    any device, types the short user code and the app polls until the token
    arrives.  It must be enabled on the app ("Device Flow" / device grant);
    GitHub answers ``device_flow_disabled`` otherwise, which this module
    reports in plain language.

Both flows use PKCE + ``state`` (GitHub marks both "strongly recommended").
Tokens arrive in one of two shapes: classic non-expiring
(``access_token`` only) or expiring (``access_token`` + ``expires_in`` +
``refresh_token`` — the mandatory shape for apps registered after
2027-01-05).  Both are handled: a stored refresh token is used automatically
when the access token nears expiry.

Nothing here talks to the LLM and nothing here decides policy — the plugin
manager and the interfaces own that.  This module only performs the OAuth
dance and stores the result.
"""
import os
import sys
import json
import time
import base64
import hashlib
import secrets
import socket
import threading
import subprocess

# Path bootstrap (core first, project root second) — same convention as the
# rest of the package.
_CORE_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_CORE_DIR)
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)
if _ROOT_DIR not in sys.path:
    sys.path.insert(1, _ROOT_DIR)

import paths

# The client secret and the tokens are credentials this runtime holds, so
# they are registered with the redaction filter: a tool result that carries
# one of them is scrubbed by value, whatever its shape.
from core import confidential

try:
    import requests
except ImportError:  # pragma: no cover - requests is a hard dependency elsewhere
    requests = None


# ── GitHub endpoints ───────────────────────────────────────────────────────────
AUTH_ENDPOINT        = "https://github.com/login/oauth/authorize"
TOKEN_ENDPOINT       = "https://github.com/login/oauth/access_token"
DEVICE_CODE_ENDPOINT = "https://github.com/login/device/code"
DEVICE_URI           = "https://github.com/login/device"
API_BASE             = "https://api.github.com"

HTTP_TIMEOUT = 25          # seconds for every OAuth round trip
# How long a non-blocking 'finish' call may poll before giving up and telling
# the caller to ask again.  Bounded on purpose: a tool call must not hang.
DEVICE_FINISH_WAIT = 60
# How long a loopback capture stays usable.
LOOPBACK_TTL = 900

# The path of the callback the user registers ONCE on the GitHub app.  The
# port is ignored for loopback redirects, so every setup run can bind a
# random free local port against this one registration.
DEFAULT_CALLBACK_PATH = "/oauth/callback"

# ── The built-in OAuth app ─────────────────────────────────────────────────────
# Termux-AI ships with its own GitHub OAuth app, registered once by the
# maintainer and embedded here — the same model as the GitHub CLI, whose
# client credentials live in its public source.  A native app cannot keep a
# client secret confidential (RFC 8252 §8.5); what actually protects each
# user is PKCE + ``state`` below plus their own GitHub login on the consent
# screen.  Every install can therefore run '/plugin setup github' with zero
# registration: GitHub shows the *app*, the visitor logs in as *themselves*,
# and the token that comes back belongs to their account alone, stored only
# on their device.  That is what makes the co-author trailer universal — the
# app registration never pins commits to the maintainer.
#
# Override with your own app via config/github_oauth.json (client_id /
# client_secret) or the GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET env vars.
# The built-in secret is only ever paired with the built-in id, and if it
# is ever abused it is rotated at APP_SETTINGS_URL and re-committed.
BUILTIN_CLIENT_ID = "Ov23liIDGnDsVNZ2f4xM"
BUILTIN_CLIENT_SECRET = "db75973c81e88b867665c614c5e6c6b5ba9f98f2"

# Scopes requested for the GitHub plugin.  ``repo`` covers code (private and
# public), ``workflow`` lets a pushed commit touch .github/workflows, and
# ``read:user`` identifies the account.  Deliberately narrow: no
# ``delete_repo``, no admin scopes.  ``offline_access`` is NOT requested —
# with it GitHub issues non-expiring tokens for OAuth apps today, and the
# module still refreshes transparently when a token arrives with a refresh
# token (GitHub App user tokens, and every app registered after 2027-01-05).
DEFAULT_SCOPES = ["repo", "workflow", "read:user"]

# ── Setup guide links (one place, like the Google module) ──────────────────────
# Where OAuth apps are created and listed on GitHub.
APP_NEW_URL = "https://github.com/settings/applications/new"
APP_SETTINGS_URL = "https://github.com/settings/developers"
# Where GitHub Apps are created (the fine-grained alternative this module
# also accepts as a client).
GITHUB_APP_NEW_URL = "https://github.com/settings/apps/new"
# Where the user can review/revoke this app's grant, once connected.
TOKEN_REVIEW_URL = "https://github.com/settings/connections/applications/"
# The doc pages this module's behaviour is built on.
AUTH_DOC = ("https://docs.github.com/en/apps/oauth-apps/"
            "building-oauth-apps/authorizing-oauth-apps")
DEVICE_DOC = ("https://docs.github.com/en/apps/oauth-apps/"
              "building-oauth-apps/authorizing-oauth-apps#device-flow")

# The name the co-author trailer carries in every commit pushed through the
# plugin.  Both are configurable: for the co-author to render as a real
# GitHub profile, the email has to belong to a GitHub account (the dedicated
# "Orion-Termux-AI" account's noreply address is the clean choice).
DEFAULT_CO_AUTHOR_NAME = "Orion"
DEFAULT_CO_AUTHOR_EMAIL = "375087220+Orion-Termux-AI@users.noreply.github.com"

# Shown by the setup flow when the client is missing.
CLIENT_FILE_LABEL = "config/github_oauth.json"

SERVICE_LABEL = "GitHub"


class OAuthError(Exception):
    """Raised when an OAuth step fails in a way the caller should show."""


# ── Small filesystem helpers ───────────────────────────────────────────────────
def _read_json(path: str) -> dict:
    """Read a JSON file, returning ``{}`` when it is missing or unreadable."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[GitHub OAuth] Could not read {path}: {exc}")
        return {}


def _write_json(path: str, data: dict, mode: int = 0o600) -> bool:
    """Write JSON atomically with restrictive permissions.

    Credentials must never be world-readable, and the write has to be
    atomic: a half-written token file would leave the plugin in a state
    where it looks authorised but every API call fails.
    """
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
        return True
    except (OSError, TypeError, ValueError) as exc:
        print(f"[GitHub OAuth] Could not write {path}: {exc}")
        return False


def _post(url: str, data: dict) -> tuple[int, dict]:
    """POST a form-encoded request with ``Accept: application/json``.

    GitHub's token endpoints answer form-encoded by default; the Accept
    header is what makes the JSON shape documented in "Authorizing OAuth
    apps" come back.
    """
    if requests is None:
        raise OAuthError("The 'requests' package is not installed.")
    try:
        resp = requests.post(url, data=data, timeout=HTTP_TIMEOUT,
                             headers={"Accept": "application/json"})
    except Exception as exc:
        raise OAuthError(f"Could not reach GitHub ({url}): {exc}") from exc
    try:
        payload = resp.json()
    except ValueError:
        payload = {"error": "invalid_response",
                   "error_description": resp.text[:200]}
    if not isinstance(payload, dict):
        payload = {"error": "invalid_response",
                   "error_description": str(payload)[:200]}
    return resp.status_code, payload


# ── Client credentials ─────────────────────────────────────────────────────────
def load_client_config() -> dict:
    """Return the OAuth client id/secret plus the plugin's local settings.

    Resolution order: env var → ``config/github_oauth.json`` → the app
    Termux-AI ships with (``BUILTIN_CLIENT_ID``), so a fresh install is
    connectable with no registration while a user can still keep a secret
    out of the project entirely (``GITHUB_CLIENT_ID`` /
    ``GITHUB_CLIENT_SECRET``) or swap in a self-registered app.
    """
    client_id = (os.environ.get("GITHUB_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("GITHUB_CLIENT_SECRET") or "").strip()

    data = _read_json(paths.GITHUB_OAUTH_FILE)
    if not client_id:
        client_id = str(data.get("client_id") or "").strip()
    if not client_secret:
        client_secret = str(data.get("client_secret") or "").strip()

    # Fall back to the built-in app.  The built-in secret is only ever
    # paired with the built-in id: a self-registered client id without a
    # secret must not silently inherit it (the exchange would fail anyway).
    if not client_id:
        client_id = BUILTIN_CLIENT_ID
    if not client_secret and client_id == BUILTIN_CLIENT_ID:
        client_secret = BUILTIN_CLIENT_SECRET

    # ``co_author_email`` distinguishes "unset" (→ the default Orion
    # address) from "explicitly empty" (→ the trailer is disabled), so an
    # absent key and an empty string are handled differently here.
    raw_email = data.get("co_author_email")
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "callback_path": (str(data.get("callback_path") or "").strip()
                          or DEFAULT_CALLBACK_PATH),
        "co_author_name": (str(data.get("co_author_name") or "").strip()
                           or DEFAULT_CO_AUTHOR_NAME),
        "co_author_email": (DEFAULT_CO_AUTHOR_EMAIL if raw_email is None
                            else str(raw_email).strip()),
    }


def save_client_config(client_id: str, client_secret: str,
                       callback_path: str = "",
                       co_author_name: str = "",
                       co_author_email: str = "") -> bool:
    """Persist the OAuth client credentials and local settings (0600)."""
    existing = _read_json(paths.GITHUB_OAUTH_FILE)
    payload = {
        "client_id": (client_id or "").strip(),
        "client_secret": (client_secret or "").strip(),
        "callback_path": ((callback_path or "").strip()
                          or existing.get("callback_path")
                          or DEFAULT_CALLBACK_PATH),
        "co_author_name": ((co_author_name or "").strip()
                           or existing.get("co_author_name")
                           or DEFAULT_CO_AUTHOR_NAME),
        "co_author_email": ((co_author_email or "").strip()
                            or existing.get("co_author_email")
                            or DEFAULT_CO_AUTHOR_EMAIL),
        "saved_at": time.time(),
    }
    if payload["client_secret"]:
        confidential.register_secret(payload["client_secret"],
                                     "GitHub OAuth client secret")
    return _write_json(paths.GITHUB_OAUTH_FILE, payload)


def client_configured() -> bool:
    """True when an OAuth client id is available."""
    return bool(load_client_config().get("client_id"))


def registered_callback_hint() -> str:
    """The callback URL the user should register on the GitHub app."""
    path = load_client_config().get("callback_path") or DEFAULT_CALLBACK_PATH
    return f"http://127.0.0.1{path}"


def co_author() -> tuple[str, str]:
    """The ``(name, email)`` used in the Co-authored-by trailer.

    An explicitly empty ``co_author_email`` in ``config/github_oauth.json``
    disables the trailer entirely (see :func:`co_author_trailer`); only the
    name falls back to its default.
    """
    cfg = load_client_config()
    name = cfg.get("co_author_name") or DEFAULT_CO_AUTHOR_NAME
    return name, str(cfg.get("co_author_email") or "").strip()


def co_author_trailer() -> str:
    """The ``Co-authored-by`` trailer appended to every pushed commit.

    Git only recognises the co-author when the trailer sits after a blank
    line at the end of the message.  An empty configured email disables the
    trailer entirely.
    """
    name, email = co_author()
    if not email:
        return ""
    return f"\n\nCo-authored-by: {name} <{email}>"


def requested_scopes() -> list[str]:
    """Scopes requested for the GitHub plugin."""
    return list(DEFAULT_SCOPES)


# ── Secrets registration ───────────────────────────────────────────────────────
def register_stored_secrets() -> int:
    """Register every stored GitHub secret with the redaction filter.

    Called once at start-up.  The client secret and the tokens are read from
    disk by the runtime itself — the same way it reads ``config/api.keys`` —
    and handed to the redactor so a tool result that carries one of them is
    scrubbed by value.  GitHub token *shapes* (``ghp_``, ``github_pat_``, …)
    are already recognised by :mod:`core.confidential`; the client secret has
    no recognisable shape, so the literal value is the only defence for it.
    """
    registered = 0
    client = load_client_config()
    secret = str(client.get("client_secret") or "").strip()
    if secret:
        confidential.register_secret(secret, "GitHub OAuth client secret")
        registered += 1
    # The built-in app credentials live in source, but a tool result that
    # echoes this file would still carry them — register the literal so the
    # redactor scrubs it by value too.
    if BUILTIN_CLIENT_SECRET and secret != BUILTIN_CLIENT_SECRET:
        confidential.register_secret(BUILTIN_CLIENT_SECRET,
                                     "GitHub OAuth client secret")
        registered += 1

    try:
        names = sorted(os.listdir(paths.GITHUB_TOKENS_DIR))
    except OSError:
        names = []
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(paths.GITHUB_TOKENS_DIR, name),
                      encoding="utf-8") as handle:
                bundle = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(bundle, dict):
            continue
        for field, label in (("refresh_token", "GitHub refresh token"),
                             ("access_token", "GitHub token")):
            value = str(bundle.get(field) or "").strip()
            if value:
                confidential.register_secret(value, label)
                registered += 1
    return registered


# ── Token storage ──────────────────────────────────────────────────────────────
def token_path() -> str:
    """Path of the GitHub token file."""
    return os.path.join(paths.GITHUB_TOKENS_DIR, "github.json")


def load_token() -> dict:
    """Load the stored token bundle."""
    bundle = _read_json(token_path())
    if isinstance(bundle, dict):
        for field, label in (("refresh_token", "GitHub refresh token"),
                             ("access_token", "GitHub token")):
            value = str(bundle.get(field) or "").strip()
            if value:
                confidential.register_secret(value, label)
    return bundle


def save_token(token: dict) -> bool:
    """Store a token bundle, preserving the refresh token when omitted.

    GitHub's refresh response repeats the refresh token, but an explicit
    carry-over keeps a refresh-only save from dropping it.
    """
    existing = load_token()
    refresh = str(token.get("refresh_token") or "").strip()
    if not refresh:
        refresh = str(existing.get("refresh_token") or "").strip()

    expires_in = token.get("expires_in")
    if token.get("expiry") is not None:
        # An explicit absolute expiry wins (mirrors the Google module, and
        # lets tests/futures pass a deadline directly).
        expiry = float(token["expiry"])
    elif expires_in:
        expiry = time.time() + float(expires_in)
    else:
        expiry = 0.0
    payload = {
        "access_token": str(token.get("access_token") or ""),
        "refresh_token": refresh,
        "token_type": str(token.get("token_type") or "bearer"),
        "scope": str(token.get("scope") or existing.get("scope") or ""),
        "expiry": expiry,
        "account": str(token.get("account") or existing.get("account") or ""),
        "kind": str(token.get("kind") or existing.get("kind") or "oauth"),
        "granted_at": time.time(),
    }
    ok = _write_json(token_path(), payload)
    if ok:
        _invalidate_status_cache()
        for field, label in (("refresh_token", "GitHub refresh token"),
                             ("access_token", "GitHub token")):
            value = str(payload.get(field) or "").strip()
            if value:
                confidential.register_secret(value, label)
    return ok


def store_pat(token: str) -> bool:
    """Store a user-pasted Personal Access Token as the connection."""
    return save_token({
        "access_token": (token or "").strip(),
        "refresh_token": "",
        "scope": "",
        "kind": "pat",
    })


def clear_token() -> bool:
    """Delete the stored token."""
    path = token_path()
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        print(f"[GitHub OAuth] Could not remove token file {path}: {exc}")
        return False
    _invalidate_status_cache()
    return True


def is_authorized() -> bool:
    """True when a usable token is stored."""
    token = load_token()
    if token.get("refresh_token"):
        return True
    access = token.get("access_token")
    expiry = float(token.get("expiry") or 0.0)
    return bool(access and (expiry == 0 or expiry > time.time()))


def revoke_token() -> bool:
    """Revoke the stored grant (best effort) and delete the local token.

    For an OAuth app the grant is revoked with
    ``DELETE /applications/{client_id}/token`` using basic auth; for a PAT
    only the local copy is removed and the user revokes it on GitHub.
    """
    token = load_token()
    access = str(token.get("access_token") or "")
    cfg = load_client_config()
    if access and requests is not None and cfg.get("client_id") \
            and cfg.get("client_secret") and token.get("kind") != "pat":
        try:
            requests.delete(
                f"{API_BASE}/applications/{cfg['client_id']}/token",
                auth=(cfg["client_id"], cfg["client_secret"]),
                json={"access_token": access},
                timeout=HTTP_TIMEOUT,
                headers={"Accept": "application/vnd.github+json"},
            )
        except Exception as exc:
            # Revocation is best effort: the local token is removed either
            # way, and the user can always revoke from the GitHub settings.
            print(f"[GitHub OAuth] Server-side revoke failed (ignored): {exc}")
    return clear_token()


# ── Access tokens ──────────────────────────────────────────────────────────────
def _refresh_access_token() -> tuple[bool, dict]:
    """Exchange the refresh token for a fresh access token."""
    token = load_token()
    refresh = str(token.get("refresh_token") or "")
    if not refresh:
        return False, {"error": "no_refresh_token",
                       "error_description": "No refresh token stored."}

    cfg = load_client_config()
    data = {
        "client_id": cfg.get("client_id", ""),
        "grant_type": "refresh_token",
        "refresh_token": refresh,
    }
    # GitHub: the client secret is required unless the token was generated
    # through the device flow.
    if cfg.get("client_secret"):
        data["client_secret"] = cfg["client_secret"]

    status, payload = _post(TOKEN_ENDPOINT, data)
    if status >= 400 or "access_token" not in payload:
        return False, payload

    payload["expiry"] = time.time() + float(payload.get("expires_in", 28800))
    if not payload.get("account"):
        payload["account"] = token.get("account", "")
    save_token(payload)
    return True, payload


def get_access_token() -> tuple[str | None, str]:
    """Return ``(access_token, error)`` for the GitHub connection.

    The access token is refreshed transparently when it is about to expire,
    so callers never have to think about token lifetime.  A PAT is returned
    as stored.
    """
    token = load_token()
    access = str(token.get("access_token") or "")
    expiry = float(token.get("expiry") or 0.0)

    if access and (expiry == 0 or expiry > time.time() + 60):
        return access, ""

    if token.get("refresh_token"):
        ok, payload = _refresh_access_token()
        if ok:
            return str(payload.get("access_token") or ""), ""
        detail = (payload.get("error_description")
                  or payload.get("error") or "token refresh failed")
        return None, f"Could not refresh the GitHub access token: {detail}"

    if access:
        # Expired but no refresh token — try it anyway; the API call will
        # report precisely when the server rejects it.
        return access, ""

    return None, ("GitHub is not connected. Run '/plugin setup github', "
                  "or paste a fine-grained PAT with 'github_store_pat'.")


# ── Account info ───────────────────────────────────────────────────────────────
def fetch_user(access_token: str) -> dict:
    """Look up the signed-in GitHub account for an access token."""
    if not access_token or requests is None:
        return {}
    try:
        resp = requests.get(
            f"{API_BASE}/user",
            headers={"Authorization": f"Bearer {access_token}",
                     "Accept": "application/vnd.github+json"},
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code >= 400:
            return {}
        data = resp.json()
    except Exception as exc:
        print(f"[GitHub OAuth] user lookup failed: {exc}")
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "login": data.get("login", ""),
        "name": data.get("name", ""),
        "email": data.get("email", ""),
    }


def resolve_account() -> str:
    """Best-effort lookup of the signed-in GitHub login."""
    token, _ = get_access_token()
    if not token:
        return ""
    return str(fetch_user(token).get("login") or "")


# ── Status ─────────────────────────────────────────────────────────────────────
# The plugin manager asks for the status on every LLM request to decide
# whether to advertise the tools, so the answer is cached for a few seconds
# and invalidated whenever a token is written or removed.
_STATUS_CACHE: dict[str, tuple[float, dict]] = {}
_STATUS_CACHE_TTL = 5.0


def _invalidate_status_cache() -> None:
    _STATUS_CACHE.clear()


def auth_status(service: str = "github") -> dict:
    """Current connection state — same shape as the Google module's."""
    if service != "github":
        return {"service": service, "label": service,
                "client_configured": False, "authorized": False,
                "account": "", "scopes": [], "required_scopes": [],
                "expiry": 0.0, "expired": False}
    now = time.time()
    cached = _STATUS_CACHE.get(service)
    if cached and (now - cached[0]) < _STATUS_CACHE_TTL:
        return cached[1]

    cfg = load_client_config()
    token = load_token()
    expiry = float(token.get("expiry") or 0.0)
    account = str(token.get("account") or "")
    # Resolve the connected login once when we have a usable token but no
    # account stored yet, so plugin status can show the GitHub username.
    if not account and is_authorized():
        try:
            resolved = resolve_account()
            if resolved:
                account = resolved
                token["account"] = account
                save_token(token)
        except Exception:
            pass

    status = {
        "service": "github",
        "label": SERVICE_LABEL,
        "client_configured": bool(cfg.get("client_id")),
        "authorized": is_authorized(),
        "account": account,
        "kind": str(token.get("kind") or ("oauth" if is_authorized() else "")),
        "scopes": [s for s in str(token.get("scope") or "").split() if s],
        "required_scopes": DEFAULT_SCOPES,
        "expiry": expiry,
        "expired": bool(expiry and expiry < now),
    }
    _STATUS_CACHE[service] = (now, status)
    return status


# ── PKCE ───────────────────────────────────────────────────────────────────────
def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _new_code_verifier() -> str:
    return _b64url(secrets.token_bytes(64))


def _code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return _b64url(digest)


# ── Authorization URL ──────────────────────────────────────────────────────────
def build_auth_url(redirect_uri: str = "",
                   code_challenge: str = "",
                   state: str = "") -> str:
    """Build the GitHub consent URL the user has to open."""
    from urllib.parse import urlencode

    cfg = load_client_config()
    params = {
        "client_id": cfg.get("client_id", ""),
        "response_type": "code",
        "scope": " ".join(DEFAULT_SCOPES),
    }
    if redirect_uri:
        params["redirect_uri"] = redirect_uri
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"
    if state:
        params["state"] = state

    return f"{AUTH_ENDPOINT}?{urlencode(params)}"


# ── Pending authorization state (for pasted codes) ─────────────────────────────
def save_pending_auth(redirect_uri: str, code_verifier: str) -> None:
    """Remember the redirect URI + PKCE verifier of an in-flight consent."""
    _write_json(paths.GITHUB_PENDING_FILE, {
        "service": "github",
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "created_at": time.time(),
    })


def load_pending_auth() -> dict:
    """Load the pending authorization state."""
    return _read_json(paths.GITHUB_PENDING_FILE)


def clear_pending_auth() -> None:
    """Forget the pending authorization state."""
    try:
        if os.path.exists(paths.GITHUB_PENDING_FILE):
            os.remove(paths.GITHUB_PENDING_FILE)
    except OSError as exc:
        print(f"[GitHub OAuth] Could not clear pending auth state: {exc}")


# ── Device flow ────────────────────────────────────────────────────────────────
def start_device_flow() -> tuple[dict | None, str]:
    """Ask GitHub for a device code.

    Returns ``(payload, error)``.  On success the payload carries
    ``device_code``, ``user_code`` and ``verification_uri``.
    """
    cfg = load_client_config()
    if not cfg.get("client_id"):
        return None, ("No GitHub OAuth client configured yet. "
                      "Run the setup again and enter your client id.")

    data = {
        "client_id": cfg["client_id"],
        "scope": " ".join(DEFAULT_SCOPES),
    }

    status, payload = _post(DEVICE_CODE_ENDPOINT, data)
    if status >= 400 or "device_code" not in payload:
        detail = (payload.get("error_description")
                  or payload.get("error")
                  or f"HTTP {status}")
        return None, detail
    return payload, ""


def poll_device_flow(device_code: str) -> tuple[str, dict]:
    """Poll the token endpoint once for a device flow.

    Returns ``(status, payload)`` where status is one of
    ``ok`` / ``pending`` / ``denied`` / ``expired`` / ``error``.
    """
    cfg = load_client_config()
    data = {
        "client_id": cfg.get("client_id", ""),
        "device_code": device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
    }
    if cfg.get("client_secret"):
        data["client_secret"] = cfg["client_secret"]

    status, payload = _post(TOKEN_ENDPOINT, data)
    if status < 400 and "access_token" in payload:
        return "ok", payload

    error = str(payload.get("error") or "")
    if error in ("authorization_pending", "slow_down"):
        return "pending", payload
    if error == "access_denied":
        return "denied", payload
    if error in ("expired_token", "expired_token_error"):
        return "expired", payload
    return "error", payload


# ── Deferred flows (URL first, approval later) ─────────────────────────────────
# ``run_setup`` blocks until the user approves, which is right for the
# interactive ``/plugin setup github`` command.  A tool call cannot block for
# minutes, so the consent flow is also exposed in two halves:
# ``begin_loopback_consent`` hands back the URL to show the user and keeps the
# local callback server running, ``finish_loopback_consent`` collects the
# result once they say they approved.
def save_pending_device(device: dict) -> bool:
    """Remember an in-flight device authorization so it can be finished later."""
    return _write_json(paths.GITHUB_PENDING_FILE, {
        "service": "github",
        "flow": "device",
        "device_code": str(device.get("device_code") or ""),
        "user_code": str(device.get("user_code") or ""),
        "verification_url": str(device.get("verification_uri") or DEVICE_URI),
        "interval": int(device.get("interval", 5) or 5),
        "expires_at": time.time() + int(device.get("expires_in", 900) or 900),
        "created_at": time.time(),
    })


def load_pending_device() -> dict:
    """Return a still-valid pending device authorization, else ``{}``."""
    data = load_pending_auth()
    if data.get("flow") != "device" or not data.get("device_code"):
        return {}
    if float(data.get("expires_at") or 0.0) < time.time():
        return {}
    return data


def begin_device_consent() -> tuple[dict, str]:
    """Start the device flow without waiting for approval.

    Returns ``(info, error)`` where info carries ``url``, ``user_code``,
    ``interval`` and ``expires_in``.
    """
    cfg = load_client_config()
    if not cfg.get("client_id"):
        return {}, ("No GitHub OAuth client is configured yet. Run "
                    "'/plugin setup github' once to enter your client id.")

    device, error = start_device_flow()
    if not device:
        if "device_flow" in str(error).lower():
            error = ("Device flow is not enabled on this GitHub app. Enable "
                     "'Device Flow' in the app's settings at "
                     f"{APP_SETTINGS_URL}, or use the browser flow.")
        return {}, error
    if not save_pending_device(device):
        print("[GitHub OAuth] Warning: could not persist the pending "
              "device authorization.")

    return {
        "url": str(device.get("verification_uri") or DEVICE_URI),
        "user_code": str(device.get("user_code") or ""),
        "interval": max(5, int(device.get("interval", 5) or 5)),
        "expires_in": int(device.get("expires_in", 900) or 900),
    }, ""


def finish_device_consent(timeout: int | None = None) -> dict:
    """Poll a previously started device authorization until it resolves.

    ``timeout`` bounds the whole wait so a tool call cannot hang: when the
    user has not approved yet the result stage is ``pending`` and the caller
    simply asks again.  Uses ``time.monotonic`` because CLOCK_REALTIME jumps
    on Android and would otherwise cut the wait short.
    """
    if timeout is None:
        timeout = DEVICE_FINISH_WAIT

    pending = load_pending_device()
    if not pending:
        return {"ok": False, "stage": "expired", "account": "",
                "message": ("No pending GitHub authorization. Start the "
                            "setup again.")}

    interval = max(5, int(pending.get("interval", 5) or 5))
    deadline = time.monotonic() + max(0, timeout)

    while time.monotonic() < deadline:
        state, payload = poll_device_flow(pending.get("device_code", ""))

        if state == "ok":
            ok, account = _finish_token(payload)
            clear_pending_auth()
            return {"ok": ok, "stage": "connected" if ok else "error",
                    "account": account,
                    "message": ("Authorization granted." if ok
                                else "the token was received but could not be stored")}
        if state == "denied":
            clear_pending_auth()
            return {"ok": False, "stage": "denied", "account": "",
                    "message": "The permission request was declined."}
        if state == "expired":
            clear_pending_auth()
            return {"ok": False, "stage": "expired", "account": "",
                    "message": "The request expired before it was approved."}
        if state == "error":
            detail = (payload.get("error_description")
                      or payload.get("error") or "unknown error")
            clear_pending_auth()
            return {"ok": False, "stage": "error", "account": "",
                    "message": f"GitHub refused the request: {friendly_error(str(detail))}"}
        if payload.get("error") == "slow_down":
            interval += 5

        # Never sleep past the deadline — the caller is waiting.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))

    return {"ok": False, "stage": "pending", "account": "",
            "message": ("Not approved yet. Open the link, enter the user "
                        "code, approve access for the GitHub plugin, then "
                        "ask me to finish the setup.")}


def exchange_code(code: str,
                  redirect_uri: str = "",
                  code_verifier: str = "") -> tuple[bool, dict]:
    """Exchange an authorization code for tokens."""
    cfg = load_client_config()
    data = {
        "client_id": cfg.get("client_id", ""),
        "client_secret": cfg.get("client_secret", ""),
        "code": (code or "").strip(),
        "grant_type": "authorization_code",
    }
    if redirect_uri:
        data["redirect_uri"] = redirect_uri
    if code_verifier:
        data["code_verifier"] = code_verifier

    status, payload = _post(TOKEN_ENDPOINT, data)
    if status >= 400 or "access_token" not in payload:
        return False, payload
    return True, payload


def complete_code_flow(code_or_url: str) -> tuple[bool, str]:
    """Finish a consent flow with a code (or a full redirect URL) from the user.

    The redirect URI and PKCE verifier of the pending request are reused, so
    a code that was obtained on another device still validates.
    """
    pending = load_pending_auth()
    redirect_uri = pending.get("redirect_uri", "")
    verifier = pending.get("code_verifier", "")

    value = (code_or_url or "").strip()
    if not value:
        return False, "No authorization code was given."

    if "code=" in value:
        from urllib.parse import parse_qs, urlparse
        query = urlparse(value).query or value
        code = (parse_qs(query).get("code") or [""])[0]
        if not code:
            return False, "No 'code=' parameter found in that URL."
    else:
        code = value

    ok, payload = exchange_code(code, redirect_uri, verifier)
    if not ok:
        detail = (payload.get("error_description")
                  or payload.get("error")
                  or "the code was rejected")
        return False, friendly_error(str(detail))

    if payload.get("expires_in"):
        payload["expiry"] = time.time() + float(payload["expires_in"])
    info = fetch_user(str(payload.get("access_token") or ""))
    payload["account"] = info.get("login", "")
    if info.get("scope"):
        payload["scope"] = info["scope"]
    save_token(payload)
    clear_pending_auth()
    return True, str(payload.get("account") or "")


# ── Loopback flow ──────────────────────────────────────────────────────────────
# The local callback server has to outlive a single tool call: the model hands
# the user a URL, the user approves it a minute later, and only then does the
# model call "finish".  The running captures therefore live in a module-level
# registry instead of on the stack.
_LOOPBACK_CAPTURES: dict[str, dict] = {}


def _free_port() -> int:
    """Pick a free TCP port on 127.0.0.1."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def start_loopback_capture() -> dict:
    """Start a loopback consent capture.

    Returns a dict with the consent ``url``, the ``redirect_uri``, the PKCE
    ``code_verifier`` and a ``capture`` handle.  The port is random — GitHub
    ignores the port of a loopback redirect, so the one registered callback
    keeps working for every run.
    """
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs, urlparse

    port = _free_port()
    callback_path = load_client_config().get("callback_path") \
        or DEFAULT_CALLBACK_PATH
    redirect_uri = f"http://127.0.0.1:{port}{callback_path}"
    verifier = _new_code_verifier()
    state = secrets.token_urlsafe(16)

    captured: dict[str, str] = {}
    done = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            query = parse_qs(urlparse(self.path).query)
            code = (query.get("code") or [""])[0]
            error = (query.get("error") or [""])[0]
            if error:
                captured["error"] = error
            elif code:
                captured["code"] = code
                captured["state"] = (query.get("state") or [""])[0]
            body = (
                "<html><body style='font-family:sans-serif;padding:40px'>"
                "<h2>Authorization received</h2>"
                "<p>You can close this tab and go back to Termux-AI.</p>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            done.set()

        def log_message(self, *_args):  # silence the default stderr logging
            return

    try:
        server = HTTPServer(("127.0.0.1", port), _Handler)
    except OSError as exc:
        return {"url": "", "redirect_uri": "", "code_verifier": "",
                "capture": None,
                "error": f"Could not start the local callback server: {exc}"}

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    auth_url = build_auth_url(redirect_uri=redirect_uri,
                              code_challenge=_code_challenge(verifier),
                              state=state)
    save_pending_auth(redirect_uri, verifier)

    return {
        "url": auth_url,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
        "capture": {"done": done, "captured": captured, "server": server,
                    "state": state},
        "error": "",
    }


def wait_for_loopback(capture: dict, timeout: int = 300,
                      shutdown: bool = True) -> tuple[str, str]:
    """Wait for GitHub's redirect to arrive.

    Returns ``(code, error)`` — the code is empty when the user did not
    finish the consent in time.  With ``shutdown=False`` the callback server
    keeps running, so a later call can still collect the code.
    """
    if not capture:
        return "", "no callback server was started"
    done = capture["done"]
    captured = capture["captured"]
    try:
        done.wait(timeout)
    finally:
        if shutdown:
            try:
                capture["server"].shutdown()
                capture["server"].server_close()
            except Exception as exc:
                print(f"[GitHub OAuth] Callback server shutdown issue: {exc}")

    code = captured.get("code", "")
    if not code:
        error = captured.get("error") or "no authorization code was received"
        return "", error
    if captured.get("state") and captured["state"] != capture.get("state", ""):
        return "", "state mismatch in the redirect"
    return code, ""


def loopback_capture() -> dict:
    """The live loopback capture ({} when there is none)."""
    capture = _LOOPBACK_CAPTURES.get("github")
    if not capture:
        return {}
    if float(capture.get("expires_at") or 0.0) < time.time():
        clear_loopback_capture()
        return {}
    return capture


def clear_loopback_capture() -> None:
    """Shut down the local callback server."""
    capture = _LOOPBACK_CAPTURES.pop("github", None)
    if not capture:
        return
    server = (capture.get("capture") or {}).get("server")
    if server is None:
        return
    try:
        server.shutdown()
        server.server_close()
    except Exception as exc:
        print(f"[GitHub OAuth] Callback server shutdown issue: {exc}")


def begin_loopback_consent(service: str = "github") -> tuple[dict, str]:
    """Start the browser-redirect flow without waiting for the approval.

    Returns ``(info, error)``.  The local callback server keeps running, so a
    later :func:`finish_loopback_consent` can collect the authorization code.
    """
    cfg = load_client_config()
    if not cfg.get("client_id"):
        return {}, ("No GitHub OAuth app is configured yet. Create one at "
                    f"{APP_NEW_URL} with callback URL "
                    f"{registered_callback_hint()}, then run the setup again.")

    capture = start_loopback_capture()
    if capture.get("error"):
        return {}, capture["error"]

    _LOOPBACK_CAPTURES["github"] = {
        "url": capture.get("url", ""),
        "redirect_uri": capture.get("redirect_uri", ""),
        "code_verifier": capture.get("code_verifier", ""),
        "capture": capture.get("capture"),
        "expires_at": time.time() + LOOPBACK_TTL,
    }
    return {
        "url": capture.get("url", ""),
        "redirect_uri": capture.get("redirect_uri", ""),
        "expires_in": LOOPBACK_TTL,
    }, ""


def finish_loopback_consent(timeout: int | None = None) -> dict:
    """Collect the authorization code of a running loopback flow."""
    if timeout is None:
        timeout = DEVICE_FINISH_WAIT

    capture = loopback_capture()
    if not capture:
        return {"ok": False, "stage": "expired", "account": "",
                "message": ("There is no pending GitHub authorization. "
                            "Start the setup again.")}

    code, error = wait_for_loopback(capture.get("capture"), timeout=timeout,
                                    shutdown=False)
    if not code:
        return {"ok": False, "stage": "pending", "account": "",
                "message": ("The browser has not sent the approval back yet. "
                            "Open the link on this device, or — if you "
                            "approved on another device — paste the copied "
                            "redirect URL with the finish action.")}

    ok, payload = exchange_code(code,
                                redirect_uri=capture.get("redirect_uri", ""),
                                code_verifier=capture.get("code_verifier", ""))
    clear_loopback_capture()
    clear_pending_auth()
    if not ok:
        detail = (payload.get("error_description") or payload.get("error")
                  or "the code was rejected")
        return {"ok": False, "stage": "error", "account": "",
                "message": friendly_error(str(detail))}

    stored, account = _finish_token(payload)
    if not stored:
        return {"ok": False, "stage": "error", "account": "",
                "message": "the token was received but could not be stored"}
    return {"ok": True, "stage": "connected", "account": account,
            "message": "Authorization granted."}


# ── Opening URLs ───────────────────────────────────────────────────────────────
def shutil_which(name: str) -> str | None:
    """``shutil.which`` under a name that does not clash with the module."""
    import shutil
    return shutil.which(name)


def open_url(url: str) -> bool:
    """Try to open a URL in the user's browser.

    On Termux this hands the URL to ``termux-open-url``; on a desktop it
    falls back to ``xdg-open`` / ``open``; on Windows to ``os.startfile``.
    """
    if not url:
        return False

    if sys.platform == "win32":
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        except Exception as exc:
            print(f"[GitHub OAuth] Could not open the browser: {exc}")
            return False

    candidates = [["termux-open-url", url]]
    if shutil_which("termux-open-url") is None:
        # Not on Termux — desktop fallbacks.
        candidates = [["xdg-open", url], ["open", url]]

    for cmd in candidates:
        if shutil_which(cmd[0]) is None:
            continue
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return True
        except Exception as exc:
            print(f"[GitHub OAuth] Could not open the browser: {exc}")
            continue
    return False


# ── Interactive setup ──────────────────────────────────────────────────────────
def _print_consent_header(url: str, timeout: float) -> None:
    from core.renderer import CYAN, GRAY, RESET
    print(f"\n{CYAN}Open this URL and approve access for the GitHub plugin:{RESET}")
    print(f"  {url}")
    print(f"{GRAY}  (waiting up to {int(timeout)} s for the approval…){RESET}")


def _finish_token(payload: dict) -> tuple[bool, str]:
    """Store an exchanged token bundle and resolve the account login."""
    if payload.get("expires_in"):
        payload["expiry"] = time.time() + float(payload["expires_in"])
    info = fetch_user(str(payload.get("access_token") or ""))
    payload["account"] = info.get("login", "")
    ok = save_token(payload)
    return ok, str(payload.get("account") or "")


def run_setup(client_id: str = "", client_secret: str = "",
              open_browser: bool = True, timeout: float = 300) -> dict:
    """Run the interactive consent flow for the GitHub plugin.

    Returns a dict with ``ok``, ``stage`` and ``message``.  Stages:
    ``need_client`` (no OAuth app configured yet), ``connected``, ``no_code``
    (the approval never came back — offer the paste path), ``error``,
    ``cancelled``.  Mirrors :func:`core.google_oauth.run_setup` so the
    interface can drive both with the same code.
    """
    result: dict = {"ok": False, "stage": "", "account": "", "message": ""}

    cfg = load_client_config()
    if not cfg.get("client_id") or (client_id or "").strip():
        given_id = (client_id or "").strip()
        given_secret = (client_secret or "").strip()
        if given_id:
            if not save_client_config(given_id, given_secret):
                result.update({"stage": "error",
                               "message": "could not save the client credentials"})
                return result
            cfg = load_client_config()

    if not cfg.get("client_id"):
        result.update({"stage": "need_client",
                       "message": "No GitHub OAuth app is configured yet."})
        return result

    capture = start_loopback_capture()
    if capture.get("error"):
        result.update({"stage": "error", "message": capture["error"]})
        return result

    _print_consent_header(capture.get("url", ""), timeout)
    if open_browser and capture.get("url"):
        open_url(capture.get("url"))

    try:
        code, wait_error = wait_for_loopback(capture["capture"],
                                             timeout=int(timeout))
    except KeyboardInterrupt:
        result.update({"stage": "cancelled", "message": "Setup cancelled."})
        return result

    if not code:
        result.update({"stage": "no_code",
                       "message": (wait_error
                                   or "no authorization code was received")})
        return result

    ok, payload = exchange_code(code,
                                redirect_uri=capture.get("redirect_uri", ""),
                                code_verifier=capture.get("code_verifier", ""))
    if not ok:
        detail = (payload.get("error_description") or payload.get("error")
                  or "the code was rejected")
        result.update({"stage": "error",
                       "message": friendly_error(str(detail))})
        return result

    stored, account = _finish_token(payload)
    clear_pending_auth()
    result.update({
        "ok": stored,
        "stage": "connected" if stored else "error",
        "message": ("Authorization granted."
                    if stored else "the token was received but could not be stored"),
        "account": account,
    })
    return result


def client_setup_instructions() -> str:
    """How to connect, and how to override the built-in app with your own."""
    return (
        "Termux-AI ships with a GitHub OAuth app already built in — just run "
        "'/plugin setup github' and approve the link; no registration is "
        "needed. To use your own app instead:\n"
        f"  1. Open {APP_NEW_URL}\n"
        "  2. Application name: whatever you like (e.g. 'Orion').\n"
        "  3. Homepage URL: anything you control (e.g. a repo or profile URL).\n"
        f"  4. Authorization callback URL: {registered_callback_hint()}\n"
        "     (the port is ignored for loopback callbacks).\n"
        "  5. Register, copy the Client ID and generate a Client Secret.\n"
        "  6. Put both in config/github_oauth.json (client_id / client_secret) "
        "or export GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET, then run "
        "'/plugin setup github' again."
    )


def friendly_error(detail: str) -> str:
    """Turn GitHub's raw OAuth wording into something the user can act on."""
    text = (detail or "").strip()
    low = text.lower()

    if "bad_verification_code" in low or "verification code" in low:
        return ("GitHub rejected that authorization code — codes are "
                "single-use and expire after about 10 minutes. Run the "
                "setup again and approve the fresh link.")
    if "incorrect_client_credentials" in low or "client_secret" in low \
            or "invalid_client" in low:
        return ("GitHub does not accept this client id/secret pair. Copy "
                f"both again from {APP_SETTINGS_URL} and run the setup "
                "again.")
    if "redirect_uri_mismatch" in low or "callback" in low:
        return ("The callback URL does not match the app registration. The "
                f"app must register exactly {registered_callback_hint()} "
                f"(the port is ignored for loopback callbacks). Check the "
                f"app at {APP_SETTINGS_URL}.")
    if "device_flow_disabled" in low:
        return ("Device flow is not enabled on this GitHub app. Enable "
                "'Device Flow' in the app's settings at "
                f"{APP_SETTINGS_URL}, or use the browser flow.")
    if "access_denied" in low:
        return "The permission request was declined."
    if "not_found" in low:
        return (f"GitHub does not know this client id. Copy it again from "
                f"{APP_SETTINGS_URL}.")
    return text or "unknown GitHub OAuth error"
