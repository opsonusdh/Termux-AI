"""Tests for the GitHub plugin (clone / push / issues over OAuth or PAT).

The github plugin follows the account-plugin pattern of the Google plugins:
enabling is only half the job — the account has to grant access (OAuth app)
or supply a fine-grained PAT before its tools are advertised and callable.

These tests pin down:

  * the plugin registration and its tool mapping,
  * the OAuth layer: consent URL, PKCE, token storage, transparent refresh,
  * the co-author trailer the whole plugin exists for,
  * git plumbing: repo-reference normalisation, credential-helper isolation,
  * the dispatch path: tools blocked until connected, working when mocked,
  * and the redaction of every credential shape GitHub issues.
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import paths  # noqa: E402
from core import github_oauth  # noqa: E402
from core import github_api  # noqa: E402
from core import plugin_manager as pm_module  # noqa: E402
from core import confidential  # noqa: E402


# ── Fixtures ───────────────────────────────────────────────────────────────────
@pytest.fixture
def github_env(tmp_path, monkeypatch):
    """Point every GitHub path at a throwaway directory.

    The real ``config/github_oauth.json`` and ``data/github_tokens/`` must
    never be touched by a test run.
    """
    cfg_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    tokens = data_dir / "github_tokens"
    cfg_dir.mkdir(parents=True)
    tokens.mkdir(parents=True)

    monkeypatch.setattr("paths.GITHUB_OAUTH_FILE",
                        str(cfg_dir / "github_oauth.json"))
    monkeypatch.setattr("paths.GITHUB_TOKENS_DIR", str(tokens))
    monkeypatch.setattr("paths.GITHUB_PENDING_FILE",
                        str(data_dir / "pending.json"))

    # A stray environment variable would silently override the file.
    monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_CLIENT_SECRET", raising=False)

    github_oauth._invalidate_status_cache()
    yield {"config_dir": cfg_dir, "tokens": tokens, "root": tmp_path}
    github_oauth._invalidate_status_cache()


@pytest.fixture(autouse=True)
def _tmp_cfg(tmp_path_factory, monkeypatch):
    """The plugin manager reads config.json — give it a throwaway."""
    cfg = tmp_path_factory.mktemp("cfg") / "config.json"
    monkeypatch.setenv("GITHUB_TEST_CFG", str(cfg))
    monkeypatch.setattr("paths.CONFIG_FILE", str(cfg))
    yield


@pytest.fixture
def manager():
    """Build a PluginManager with a chosen enable state."""
    def _make(enabled=None):
        cfg = os.environ["GITHUB_TEST_CFG"]
        with open(cfg, "w", encoding="utf-8") as fh:
            json.dump({"plugins": enabled or {}}, fh)
        return pm_module.PluginManager()
    return _make


def _configure_client(client_id="Iv1.testclient", client_secret="testsecret123"):
    assert github_oauth.save_client_config(client_id, client_secret)


def _connect(account="octocat", **overrides):
    """Store a usable token so the plugin counts as connected."""
    payload = {
        "access_token": "gho_testtokenvalue123456",
        "refresh_token": "",
        "scope": " ".join(github_oauth.DEFAULT_SCOPES),
        "account": account,
        "kind": "oauth",
    }
    payload.update(overrides)
    assert github_oauth.save_token(payload)
    github_oauth._invalidate_status_cache()
    return account


# ── Plugin registration ────────────────────────────────────────────────────────
def test_github_plugin_is_declared():
    entry = pm_module.DEFAULT_PLUGINS["github"]
    assert entry["service"] == "github"
    assert entry["enabled"] is False
    assert "PAT" in entry["setup_hint"] or "OAuth" in entry["setup_hint"]


def test_every_mapped_github_tool_exists_in_both_registries():
    """The map must not promise a tool that no layer implements."""
    import tools as tools_module

    schema_names = {t["function"]["name"] for t in tools_module.TOOLS_DESCRIPTION}
    sub_names = set(tools_module._SUB_TOOL_FUNCS)

    github_tools = [t for t, p in pm_module.TOOL_PLUGIN_MAP.items() if p == "github"]
    assert set(github_tools) == {
        "github_status", "github_list_repos", "github_clone", "github_pull",
        "github_push", "github_api", "github_store_pat",
        "github_issue_create", "github_issue_list", "github_comment",
        "github_pr_create", "github_notifications", "github_discussion_create",
        "github_graphql",
    }
    for tool in github_tools:
        assert tool in schema_names, f"{tool} has no schema"
        assert tool in sub_names, f"{tool} is not executable by a sub-AI"
        assert callable(getattr(tools_module, tool, None)), \
            f"{tool} has no implementation"


def test_github_tools_are_hidden_until_enabled(manager, github_env):
    """An account plugin's tools only appear when enabled AND connected."""
    mgr = manager(enabled={})
    names = {t["function"]["name"] for t in
             mgr.filter_tools_description(
                 [{"type": "function", "function": {"name": "github_push",
                                                    "parameters": {}}}])}
    assert "github_push" not in names


def test_github_tools_need_more_than_enable(manager, github_env):
    """Enabled but not connected is still not enough — for repo tools."""
    mgr = manager(enabled={"github": {"enabled": True}})
    assert not mgr.is_tool_allowed("github_push")
    names = {t["function"]["name"] for t in
             mgr.filter_tools_description(
                 [{"type": "function", "function": {"name": "github_push",
                                                    "parameters": {}}}])}
    assert "github_push" not in names


def test_status_and_pat_tools_work_before_the_connection(manager, github_env):
    """github_status and github_store_pat only need the plugin enabled.

    They are how the connection gets diagnosed or established — gating
    them behind the connection would make them unreachable exactly when
    the error messages point at them.
    """
    mgr = manager(enabled={"github": {"enabled": True}})
    assert mgr.is_tool_allowed("github_status")
    assert mgr.is_tool_allowed("github_store_pat")
    assert not mgr.is_tool_allowed("github_push")


def test_github_tools_unlock_when_connected(manager, github_env):
    mgr = manager(enabled={"github": {"enabled": True}})
    _configure_client()
    _connect()
    assert mgr.is_tool_allowed("github_push")
    names = {t["function"]["name"] for t in
             mgr.filter_tools_description(
                 [{"type": "function", "function": {"name": "github_push",
                                                    "parameters": {}}}])}
    assert "github_push" in names


def test_plugin_state_describes_the_setup_situation(manager, github_env):
    mgr = manager(enabled={"github": {"enabled": True}})
    state = mgr.plugin_state("github")
    assert state["requires_setup"] is True
    assert state["client_configured"] is True   # the built-in app ships in
    assert state["authorized"] is False

    _connect()
    state = mgr.plugin_state("github")
    assert state["authorized"] is True
    assert state["account"] == "octocat"


def test_no_runtime_is_needed():
    """github follows the Google pattern: no local runtime, no pairing."""
    from core import plugin_runtime
    assert not plugin_runtime.has_runtime("github")
    result = plugin_runtime.setup("github")
    assert result["ok"] is True


# ── Client configuration ───────────────────────────────────────────────────────
def test_fresh_install_falls_back_to_the_builtin_client(github_env):
    """No file, no env — the app Termux-AI ships with is already usable."""
    cfg = github_oauth.load_client_config()
    assert cfg["client_id"] == github_oauth.BUILTIN_CLIENT_ID
    assert cfg["client_secret"] == github_oauth.BUILTIN_CLIENT_SECRET
    assert github_oauth.client_configured()


def test_client_config_round_trip(github_env):
    # A saved file overrides the built-in app.
    _configure_client()
    assert github_oauth.client_configured()
    cfg = github_oauth.load_client_config()
    assert cfg["client_id"] == "Iv1.testclient"
    assert cfg["callback_path"] == github_oauth.DEFAULT_CALLBACK_PATH
    # Defaults survive a save that does not mention them.
    assert cfg["co_author_name"] == "Orion"
    assert cfg["co_author_email"] == github_oauth.DEFAULT_CO_AUTHOR_EMAIL


def test_client_file_is_not_world_readable(github_env):
    _configure_client()
    mode = os.stat(paths.GITHUB_OAUTH_FILE).st_mode & 0o777
    assert mode == 0o600, f"client file mode {oct(mode)}, want 0600"


def test_env_vars_win_over_the_file(github_env, monkeypatch):
    _configure_client("Iv1.fromfile")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "Iv1.fromenv")
    assert github_oauth.load_client_config()["client_id"] == "Iv1.fromenv"


def test_custom_client_id_does_not_inherit_the_builtin_secret(github_env):
    """A self-registered app must not be paired with the built-in secret."""
    assert github_oauth.save_client_config("Iv1.custom", "")
    cfg = github_oauth.load_client_config()
    assert cfg["client_id"] == "Iv1.custom"
    assert cfg["client_secret"] == ""


# ── Consent URL ────────────────────────────────────────────────────────────────
def test_auth_url_carries_scopes_pkce_and_state(github_env):
    _configure_client()
    url = github_oauth.build_auth_url(
        redirect_uri="http://127.0.0.1:9377/oauth/callback",
        code_challenge="challenge-value",
        state="st4te")
    parsed = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert url.startswith(github_oauth.AUTH_ENDPOINT)
    assert parsed["client_id"] == ["Iv1.testclient"]
    assert parsed["response_type"] == ["code"]
    assert parsed["scope"] == ["repo workflow read:user"]
    assert parsed["redirect_uri"] == ["http://127.0.0.1:9377/oauth/callback"]
    assert parsed["code_challenge"] == ["challenge-value"]
    assert parsed["code_challenge_method"] == ["S256"]
    assert parsed["state"] == ["st4te"]


def test_code_challenge_is_sha256_of_verifier():
    verifier = github_oauth._new_code_verifier()
    expected = github_oauth._b64url(
        hashlib.sha256(verifier.encode("ascii")).digest())
    assert github_oauth._code_challenge(verifier) == expected


# ── Token storage ──────────────────────────────────────────────────────────────
def test_token_file_is_not_world_readable(github_env):
    _connect()
    mode = os.stat(github_oauth.token_path()).st_mode & 0o777
    assert mode == 0o600, f"token file mode {oct(mode)}, want 0600"


def test_refresh_save_does_not_drop_the_refresh_token(github_env, monkeypatch):
    _connect(refresh_token="refresh-1", expiry=time.time() + 1)
    monkeypatch.setattr(github_oauth, "_refresh_access_token",
                        lambda: (True, {"access_token": "gho_new",
                                        "expires_in": 28800}))
    token, error = github_oauth.get_access_token()
    assert error == ""
    assert token == "gho_new"
    stored = github_oauth.load_token()
    assert stored["refresh_token"] == "refresh-1"


def test_get_access_token_uses_the_cached_token_while_valid(github_env):
    _connect()
    token, error = github_oauth.get_access_token()
    assert error == ""
    assert token == "gho_testtokenvalue123456"


def test_get_access_token_explains_the_fix_when_unconnected(github_env):
    token, error = github_oauth.get_access_token()
    assert token is None
    assert "/plugin setup github" in error
    assert "github_store_pat" in error


def test_pat_counts_as_authorized(github_env):
    assert github_oauth.store_pat("github_pat_testvalue1234567890")
    github_oauth._invalidate_status_cache()
    token, error = github_oauth.get_access_token()
    assert error == ""
    assert github_oauth.load_token()["kind"] == "pat"


def test_revoke_removes_the_local_token(github_env, monkeypatch):
    _configure_client()
    _connect(kind="oauth")

    class _FakeRequests:
        def delete(self, *a, **kw):
            return type("R", (), {"status_code": 204})()

    monkeypatch.setattr(github_oauth, "requests", _FakeRequests())
    assert github_oauth.revoke_token() is True
    assert github_oauth.load_token() == {}
    assert github_oauth.is_authorized() is False


# ── Co-author trailer ──────────────────────────────────────────────────────────
def test_co_author_trailer_is_appended_after_a_blank_line(github_env):
    trailer = github_oauth.co_author_trailer()
    assert trailer.startswith("\n\n")
    assert re.fullmatch(r"\n\nCo-authored-by: Orion <[^>]+>", trailer)


def test_empty_co_author_email_disables_the_trailer(github_env, monkeypatch):
    _configure_client()
    cfg = github_oauth.load_client_config()
    monkeypatch.setattr(github_oauth, "load_client_config",
                        lambda: {**cfg, "co_author_email": ""})
    assert github_oauth.co_author_trailer() == ""


class _ScriptedGit:
    """Callable fake for github_api._git driven by (matcher, answer) pairs."""

    def __init__(self, rules):
        self.rules = list(rules)
        self.calls = []

    def __call__(self, cwd, args, token=None, timeout=120):
        self.calls.append((cwd, list(args), token))
        for matcher, value in self.rules:
            if matcher(args):
                return value
        return 0, ""


def _commit_rules(recording):
    """Rules for the add/commit/push sequence of commit_and_push."""
    return [
        (lambda a: a[:2] == ["status", "--porcelain"], (0, " M f.py\n")),
        (lambda a: a[0] == "rev-parse" and "@{u}" in a, (128, "no upstream")),
        (lambda a: a[0] == "commit",
         recording.setdefault("commit", None) or (0, "")),
        (lambda a: a[0] == "push", (0, "pushed")),
    ]


def test_commit_message_carries_the_trailer(github_env, monkeypatch, tmp_path):
    """commit_and_push builds a commit message with the trailer attached."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _connect()
    recording = {}
    fake = _ScriptedGit(_commit_rules(recording))
    monkeypatch.setattr(github_api, "_git", fake)
    monkeypatch.setattr(github_api, "_git_out",
                        lambda cwd, args, token=None, timeout=120: "main")
    monkeypatch.setattr(github_api, "git_identity_args", lambda github_login="": [])

    github_api.commit_and_push(str(repo), "Fix the login bug")
    commit_call = next(c for c in fake.calls if c[1][0] == "commit")
    args = commit_call[1]
    message = args[args.index("-m") + 1]
    assert message.startswith("Fix the login bug")
    assert "\n\nCo-authored-by: Orion <" in message


def test_commit_message_with_existing_trailer_is_not_duplicated(
        github_env, monkeypatch, tmp_path):
    """A message that already carries the trailer ends up with exactly one."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _connect()
    fake = _ScriptedGit(_commit_rules({}))
    monkeypatch.setattr(github_api, "_git", fake)
    monkeypatch.setattr(github_api, "_git_out",
                        lambda cwd, args, token=None, timeout=120: "main")
    monkeypatch.setattr(github_api, "git_identity_args", lambda github_login="": [])

    message = "docs: note" + github_oauth.co_author_trailer()
    github_api.commit_and_push(str(repo), message)
    commit_call = next(c for c in fake.calls if c[1][0] == "commit")
    final = commit_call[1][commit_call[1].index("-m") + 1]
    assert final.startswith("docs: note")
    assert final.count("Co-authored-by:") == 1


def test_commit_message_keeps_trailers_for_other_coauthors(
        github_env, monkeypatch, tmp_path):
    """Only the configured co-author's duplicate line is stripped."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _connect()
    fake = _ScriptedGit(_commit_rules({}))
    monkeypatch.setattr(github_api, "_git", fake)
    monkeypatch.setattr(github_api, "_git_out",
                        lambda cwd, args, token=None, timeout=120: "main")
    monkeypatch.setattr(github_api, "git_identity_args", lambda github_login="": [])

    github_api.commit_and_push(
        str(repo),
        "feat: thing\n\nCo-authored-by: Ada <ada@example.com>")
    commit_call = next(c for c in fake.calls if c[1][0] == "commit")
    final = commit_call[1][commit_call[1].index("-m") + 1]
    assert "Co-authored-by: Ada <ada@example.com>" in final
    assert final.count("Co-authored-by:") == 2


def test_strip_configured_coauthor_matches_the_email_case_insensitively(
        github_env):
    """The same address in another case still counts as a duplicate."""
    email = github_oauth.co_author()[1]
    message = (f"msg\n\nCo-authored-by: someone <{email.lower()}>\n"
               "Co-authored-by: Ada <ada@example.com>")
    out = github_api._strip_configured_coauthor(message)
    assert f"<{email.lower()}>" not in out
    assert "<ada@example.com>" in out


def test_commit_author_override_becomes_the_author_flag(
        github_env, monkeypatch, tmp_path):
    """author_email overrides the author and drops Orion's own trailer."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _connect()
    fake = _ScriptedGit(_commit_rules({}))
    monkeypatch.setattr(github_api, "_git", fake)
    monkeypatch.setattr(github_api, "_git_out",
                        lambda cwd, args, token=None, timeout=120: "main")
    monkeypatch.setattr(github_api, "git_identity_args", lambda github_login="": [])

    name, email = github_oauth.co_author()
    github_api.commit_and_push(str(repo), "feat: build the thing",
                               author_name=name, author_email=email.upper())
    commit_call = next(c for c in fake.calls if c[1][0] == "commit")
    args = commit_call[1]
    message = args[args.index("-m") + 1]
    assert message == "feat: build the thing"  # no self-co-authoring trailer
    assert args[args.index("--author") + 1] == f"{name} <{email.upper()}>"


def test_commit_author_override_keeps_the_trailer_for_other_authors(
        github_env, monkeypatch, tmp_path):
    """A non-Orion author override still carries the co-author trailer."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _connect()
    fake = _ScriptedGit(_commit_rules({}))
    monkeypatch.setattr(github_api, "_git", fake)
    monkeypatch.setattr(github_api, "_git_out",
                        lambda cwd, args, token=None, timeout=120: "main")
    monkeypatch.setattr(github_api, "git_identity_args", lambda github_login="": [])

    github_api.commit_and_push(str(repo), "fix: thing",
                               author_name="Ada",
                               author_email="ada@example.com")
    commit_call = next(c for c in fake.calls if c[1][0] == "commit")
    args = commit_call[1]
    message = args[args.index("-m") + 1]
    assert message.startswith("fix: thing\n\nCo-authored-by:")
    assert args[args.index("--author") + 1] == "Ada <ada@example.com>"


def test_dispatch_github_push_passes_the_author_through(monkeypatch,
                                                        github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    seen = {}

    def fake_push(**kwargs):
        seen.update(kwargs)
        return "ok"

    monkeypatch.setattr(lc, "github_push", fake_push)
    out = lc._dispatch_tool({
        "function": {"name": "github_push",
                     "arguments": json.dumps({"repo_dir": "/tmp/r",
                                              "message": "m",
                                              "author_name": "Orion",
                                              "author_email": "x@y.z"})}
    })
    assert out == "ok"
    assert seen["author_name"] == "Orion"
    assert seen["author_email"] == "x@y.z"


def test_push_is_upstream_aware(github_env, monkeypatch, tmp_path):
    """-u is only passed when the branch has no upstream yet."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _connect()
    push_cmds = []

    def fake_git(cwd, args, token=None, timeout=120):
        if args[:2] == ["status", "--porcelain"]:
            return 0, " M f.py\n"
        if args[0] == "rev-parse" and "@{u}" in args:
            return 0, "origin/main"  # upstream exists
        if args[0] == "push":
            push_cmds.append(args)
            return 0, "pushed"
        return 0, ""

    monkeypatch.setattr(github_api, "_git", fake_git)
    monkeypatch.setattr(github_api, "_git_out",
                        lambda cwd, args, token=None, timeout=120: "main")
    monkeypatch.setattr(github_api, "git_identity_args", lambda github_login="": [])

    result = github_api.commit_and_push(str(repo), "msg", push=True)
    assert result["pushed"] is True
    assert push_cmds == [["push", "origin", "HEAD"]]


def test_first_push_sets_the_upstream(github_env, monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _connect()
    push_cmds = []

    def fake_git(cwd, args, token=None, timeout=120):
        if args[:2] == ["status", "--porcelain"]:
            return 0, " M f.py\n"
        if args[0] == "rev-parse" and "@{u}" in args:
            return 128, "no upstream configured for this branch"
        if args[0] == "push":
            push_cmds.append(args)
            return 0, "pushed"
        return 0, ""

    monkeypatch.setattr(github_api, "_git", fake_git)
    monkeypatch.setattr(github_api, "_git_out",
                        lambda cwd, args, token=None, timeout=120: "main")
    monkeypatch.setattr(github_api, "git_identity_args", lambda github_login="": [])

    github_api.commit_and_push(str(repo), "msg", push=True)
    assert push_cmds == [["push", "-u", "origin", "HEAD"]]


def test_clean_repo_is_reported_not_committed(github_env, monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _connect()
    monkeypatch.setattr(github_api, "_git", _ScriptedGit(
        [(lambda a: a[:2] == ["status", "--porcelain"], (0, ""))]))
    with pytest.raises(github_api.GithubApiError) as excinfo:
        github_api.commit_and_push(str(repo), "msg")
    assert "Nothing to commit" in str(excinfo.value)


# ── Repo reference handling ────────────────────────────────────────────────────
def test_normalize_repo_accepts_the_common_shapes():
    assert github_api.normalize_repo("owner/repo") == "owner/repo"
    assert github_api.normalize_repo("https://github.com/owner/repo") == "owner/repo"
    assert github_api.normalize_repo("https://github.com/owner/repo.git") == \
        "owner/repo"
    assert github_api.normalize_repo("https://github.com/owner/repo/tree/main") == \
        "owner/repo"
    assert github_api.normalize_repo("git@github.com:owner/repo.git") == "owner/repo"


def test_normalize_repo_rejects_non_github():
    with pytest.raises(github_api.GithubApiError):
        github_api.normalize_repo("https://gitlab.com/owner/repo")


def test_credential_helper_keeps_the_token_out_of_argv(github_env, monkeypatch):
    """The token travels through the env, never as a command-line argument."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["env_token"] = kw["env"].get("GITHUB_TOKEN")
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(github_api.subprocess, "run", fake_run)
    monkeypatch.setattr(github_api, "_which_git", lambda: "/usr/bin/git")
    github_api._git("/tmp", ["push"], token="gho_secretvalue123")
    assert "gho_secretvalue123" not in " ".join(seen["cmd"])
    assert seen["env_token"] == "gho_secretvalue123"
    assert any("credential.helper" in str(part) for part in seen["cmd"])


def test_clone_stores_a_clean_url(github_env, monkeypatch, tmp_path):
    """The clone URL must not carry the token (it would land in .git/config)."""
    _connect()
    urls = []

    def fake_git(cwd, args, token=None, timeout=120):
        if args[0] == "clone":
            urls.append(args[1])
            return 0, "Cloning..."
        return 0, ""

    dest = tmp_path / "repo"
    monkeypatch.setattr(github_api, "_git", fake_git)
    monkeypatch.setattr(github_api, "_git_out",
                        lambda cwd, args, token=None, timeout=120: "main")
    result = github_api.clone("owner/repo", dest=str(dest))
    assert urls == ["https://github.com/owner/repo.git"]
    assert result["repo"] == "owner/repo"


def test_clone_refuses_an_existing_directory(github_env, monkeypatch, tmp_path):
    dest = tmp_path / "repo"
    dest.mkdir()
    (dest / "file.txt").write_text("occupied")
    with pytest.raises(github_api.GithubApiError) as excinfo:
        github_api.clone("owner/repo", dest=str(dest))
    assert "already exists" in str(excinfo.value)


# ── REST layer ─────────────────────────────────────────────────────────────────
def test_api_rejects_delete():
    with pytest.raises(github_api.GithubApiError) as excinfo:
        github_api.api("DELETE", "/repos/owner/repo")
    assert "not allowed" in str(excinfo.value)


def test_api_requires_a_path_starting_with_slash(github_env):
    _connect()
    with pytest.raises(github_api.GithubApiError):
        github_api.api("GET", "repos/owner/repo")


def test_api_needs_a_connection(github_env):
    with pytest.raises(github_api.GithubApiError) as excinfo:
        github_api.api("GET", "/repos/owner/repo")
    assert "not connected" in str(excinfo.value).lower()


# ── Dispatch path ──────────────────────────────────────────────────────────────
def _enabled_plugins(monkeypatch):
    from core import plugin_manager as pm
    monkeypatch.setattr(pm.plugin_manager, "_plugins", {
        "github": {"enabled": True, "description": "", "service": "github",
                   "setup_hint": ""},
    })


def test_dispatch_blocked_until_connected(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    out = lc._dispatch_tool({
        "function": {"name": "github_push",
                     "arguments": json.dumps({"repo_dir": "/tmp/r",
                                              "message": "m"})}
    })
    assert out.startswith("[ERROR]")
    assert "/plugin setup github" in out
    # The refusal names GitHub, not Google.
    assert "GitHub permission request" in out


def test_dispatch_github_status_reports_offline_state(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _configure_client()
    out = lc._dispatch_tool({
        "function": {"name": "github_status", "arguments": "{}"}
    })
    assert "Connected: no" in out
    assert "/plugin setup github" in out


def test_dispatch_github_push_reports_the_error(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    monkeypatch.setattr(github_api, "commit_and_push",
                        lambda **kw: (_ for _ in ()).throw(
                            github_api.GithubApiError("git push failed: denied")))
    out = lc._dispatch_tool({
        "function": {"name": "github_push",
                     "arguments": json.dumps({"repo_dir": "/tmp/r",
                                              "message": "m"})}
    })
    assert out.startswith("[ERROR]")
    assert "git push failed" in out


def test_dispatch_github_push_skips_push_when_asked(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    seen = {}
    monkeypatch.setattr(github_api, "commit_and_push",
                        lambda **kw: seen.update(kw) or {
                            "repo_dir": kw["repo_dir"], "branch": "main",
                            "commit": "abc1234", "pushed": False,
                            "output": "", "message": "Committed abc1234."})
    out = lc._dispatch_tool({
        "function": {"name": "github_push",
                     "arguments": json.dumps({"repo_dir": "/tmp/r",
                                              "message": "m", "push": False})}
    })
    assert seen["push"] is False
    assert "abc1234" in out


def test_dispatch_github_api_passes_through_the_body(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    monkeypatch.setattr(github_api, "api",
                        lambda method, path, params=None, body=None:
                        {"status": 201, "body": {"number": 7, "title": "Bug"}})
    out = lc._dispatch_tool({
        "function": {"name": "github_api",
                     "arguments": json.dumps({
                         "method": "POST",
                         "path": "/repos/owner/repo/issues",
                         "body": {"title": "Bug"}})}
    })
    assert '"number": 7' in out
    assert '"title": "Bug"' in out


def test_dispatch_github_clone_reports_the_result(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    monkeypatch.setattr(github_api, "clone",
                        lambda source, dest="": {
                            "repo": "owner/repo", "path": "/tmp/repo",
                            "branch": "main",
                            "message": "Cloned owner/repo into /tmp/repo."})
    out = lc._dispatch_tool({
        "function": {"name": "github_clone",
                     "arguments": json.dumps({"source": "owner/repo"})}
    })
    assert "Cloned owner/repo" in out


def test_dispatch_github_store_pat_stores(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    monkeypatch.setattr(github_oauth, "resolve_account", lambda: "octocat")
    token_value = "github_pat_storetest1234567890"
    out = lc._dispatch_tool({
        "function": {"name": "github_store_pat",
                     "arguments": json.dumps({"token": token_value})}
    })
    assert "octocat" in out
    assert github_oauth.load_token()["access_token"] == token_value


def test_dispatch_github_store_pat_rejects_garbage(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    out = lc._dispatch_tool({
        "function": {"name": "github_store_pat", "arguments": '{"token": ""}'}
    })
    assert out.startswith("[ERROR]")
    assert "personal-access-tokens" in out

    out = lc._dispatch_tool({
        "function": {"name": "github_store_pat",
                     "arguments": json.dumps({"token": "short"})}
    })
    assert out.startswith("[ERROR]")


# ── Collaboration tools (issues / PRs / comments / notifications) ──────────────
def test_collaboration_tools_are_gated_until_connected(manager, github_env):
    """The new write tools follow the same rule as github_push."""
    write_tools = ("github_issue_create", "github_comment", "github_pr_create",
                   "github_notifications", "github_discussion_create",
                   "github_graphql")
    mgr = manager(enabled={"github": {"enabled": True}})
    for tool in write_tools:
        assert not mgr.is_tool_allowed(tool)
    _configure_client()
    _connect()
    for tool in write_tools:
        assert mgr.is_tool_allowed(tool)


def test_create_comment_validates_number_and_body(github_env):
    _connect()
    with pytest.raises(github_api.GithubApiError):
        github_api.create_comment("owner/repo", 0, "hi")
    with pytest.raises(github_api.GithubApiError):
        github_api.create_comment("owner/repo", "not-a-number", "hi")
    with pytest.raises(github_api.GithubApiError):
        github_api.create_comment("owner/repo", 1, "   ")


def test_create_issue_requires_a_title(github_env):
    _connect()
    with pytest.raises(github_api.GithubApiError):
        github_api.create_issue("owner/repo", "   ")


def test_create_pull_request_requires_head_and_base(github_env):
    _connect()
    with pytest.raises(github_api.GithubApiError) as excinfo:
        github_api.create_pull_request("owner/repo", "T", "", "main")
    assert "head" in str(excinfo.value)


def test_issue_list_hides_pull_requests(monkeypatch, github_env):
    """PRs ride the issues endpoint; the tool hides them unless asked."""
    _connect()
    issue_item = {"number": 1, "title": "Real issue", "state": "open"}
    pr_item = {"number": 2, "title": "A PR", "state": "open",
               "pull_request": {"url": "https://api.github.com/repos/o/r/pulls/2"}}
    import tools as tools_module

    monkeypatch.setattr(github_api, "api",
                        lambda method, path, params=None, body=None:
                        {"status": 200, "body": [issue_item, pr_item]})
    plain = tools_module.github_issue_list("owner/repo")
    assert "#1 [issue] Real issue" in plain
    assert "A PR" not in plain

    monkeypatch.setattr(github_api, "api",
                        lambda method, path, params=None, body=None:
                        {"status": 200, "body": [pr_item]})
    pr_only = tools_module.github_issue_list("owner/repo")
    assert "No open issues" in pr_only
    assert "include_prs=true" in pr_only

    with_prs = tools_module.github_issue_list("owner/repo", include_prs=True)
    assert "#2 [PR] A PR" in with_prs


def test_notifications_mark_read_patches_each_listed_thread(monkeypatch, github_env):
    _connect()
    items = [
        {"id": 11, "unread": True, "reason": "mention",
         "updated_at": "2026-12-30T10:00:00Z",
         "subject": {"title": "Bug report", "type": "Issue"},
         "repository": {"full_name": "o/r"}},
        {"id": 12, "unread": False, "reason": "ci_activity",
         "updated_at": "2026-12-29T10:00:00Z",
         "subject": {"title": "Build passed", "type": "CheckSuite"},
         "repository": {"full_name": "o/r"}},
    ]
    monkeypatch.setattr(github_api, "list_notifications",
                        lambda limit=10, all_=False, participating=False: items)
    patched = []
    monkeypatch.setattr(github_api, "mark_notification_read",
                        lambda thread_id: patched.append(int(thread_id)) or True)
    import tools as tools_module
    out = tools_module.github_notifications(mark_read=True)
    assert patched == [11, 12]
    assert "Marked 2 of 2" in out
    assert "●" in out and "○" in out
    assert "[Issue] Bug report — o/r" in out


def test_discussion_category_resolution(monkeypatch, github_env):
    """The category name resolves to its GraphQL id before the mutation."""
    _connect()
    calls = []

    def fake_graphql(query, variables=None):
        calls.append((query.strip(), variables))
        if "discussionCategories" in query:
            return {"data": {"repository": {
                "id": "R_1",
                "discussionCategories": {"nodes": [
                    {"id": "C_1", "name": "Announcements"},
                    {"id": "C_2", "name": "Ideas"}]}}}, "errors": []}
        return {"data": {"createDiscussion": {"discussion": {
            "number": 3, "url": "https://github.com/o/r/discussions/3",
            "title": "Hello"}}}, "errors": []}

    monkeypatch.setattr(github_api, "graphql", fake_graphql)
    result = github_api.create_discussion("o/r", "Hello", "Body",
                                          category="ideas")
    assert result["number"] == 3
    assert result["category"] == "Ideas"
    mutation_vars = calls[1][1]
    assert mutation_vars["input"]["categoryId"] == "C_2"
    assert mutation_vars["input"]["repositoryId"] == "R_1"


def test_discussion_unknown_category_lists_available(monkeypatch, github_env):
    _connect()

    def fake_graphql(query, variables=None):
        return {"data": {"repository": {
            "id": "R_1",
            "discussionCategories": {"nodes": [{"id": "C_1",
                                                "name": "General"}]}}},
            "errors": []}

    monkeypatch.setattr(github_api, "graphql", fake_graphql)
    with pytest.raises(github_api.GithubApiError) as excinfo:
        github_api.create_discussion("o/r", "Hello", "Body", category="Nope")
    assert "General" in str(excinfo.value)


def test_discussion_empty_category_picks_the_first(monkeypatch, github_env):
    _connect()
    seen = {}

    def fake_graphql(query, variables=None):
        if "discussionCategories" in query:
            return {"data": {"repository": {
                "id": "R_1",
                "discussionCategories": {"nodes": [{"id": "C_9",
                                                    "name": "General"}]}}},
                "errors": []}
        seen.update(variables)
        return {"data": {"createDiscussion": {"discussion": {
            "number": 1, "url": "", "title": "T"}}}, "errors": []}

    monkeypatch.setattr(github_api, "graphql", fake_graphql)
    result = github_api.create_discussion("o/r", "T", "B")
    assert seen["input"]["categoryId"] == "C_9"
    assert result["category"] == "General"


def test_graphql_requires_a_document(github_env):
    _connect()
    with pytest.raises(github_api.GithubApiError):
        github_api.graphql("   ")


def test_dispatch_github_issue_create(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    seen = {}

    def fake_create_issue(owner_repo, title, body="", labels=None):
        seen.update(owner_repo=owner_repo, title=title, labels=labels)
        return {"repo": owner_repo, "number": 5,
                "url": "https://github.com/o/r/issues/5", "title": title,
                "message": f"Issue #5 opened on {owner_repo}."}

    monkeypatch.setattr(github_api, "create_issue", fake_create_issue)
    out = lc._dispatch_tool({
        "function": {"name": "github_issue_create",
                     "arguments": json.dumps({"owner_repo": "o/r",
                                              "title": "Crash on start",
                                              "body": "Steps...",
                                              "labels": ["bug"]})}
    })
    assert "Issue #5" in out
    assert seen["owner_repo"] == "o/r"
    assert seen["labels"] == ["bug"]


def test_dispatch_github_comment(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    seen = {}

    def fake_create_comment(owner_repo, number, body):
        seen["number"] = int(number)
        return {"repo": owner_repo, "number": int(number),
                "url": "https://github.com/o/r/issues/1#issuecomment-9",
                "message": f"Comment posted on {owner_repo}#{int(number)}."}

    monkeypatch.setattr(github_api, "create_comment", fake_create_comment)
    out = lc._dispatch_tool({
        "function": {"name": "github_comment",
                     "arguments": json.dumps({"owner_repo": "o/r",
                                              "number": 1,
                                              "body": "Looking into it."})}
    })
    assert "Comment posted on o/r#1" in out
    assert "issues/1#issuecomment-9" in out
    assert seen["number"] == 1


def test_dispatch_github_pr_create(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    monkeypatch.setattr(
        github_api, "create_pull_request",
        lambda owner_repo, title, head, base, body="", draft=False:
        {"repo": owner_repo, "number": 9,
         "url": "https://github.com/o/r/pull/9", "title": title,
         "head": head, "base": base,
         "message": (f"Pull request #9 opened on {owner_repo}: "
                     f"{head} → {base}.")})
    out = lc._dispatch_tool({
        "function": {"name": "github_pr_create",
                     "arguments": json.dumps({"owner_repo": "o/r",
                                              "title": "Add tooling",
                                              "head": "feature/x",
                                              "base": "main",
                                              "draft": True})}
    })
    assert "Pull request #9" in out
    assert "feature/x → main" in out


def test_dispatch_github_notifications(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    monkeypatch.setattr(github_api, "list_notifications",
                        lambda limit=10, all_=False, participating=False: [])
    out = lc._dispatch_tool({
        "function": {"name": "github_notifications", "arguments": "{}"}
    })
    assert "inbox is clear" in out


def test_dispatch_github_discussion_create(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    monkeypatch.setattr(
        github_api, "create_discussion",
        lambda owner_repo, title, body, category="":
        {"repo": owner_repo, "number": 2,
         "url": "https://github.com/o/r/discussions/2", "title": title,
         "category": "Ideas",
         "message": f"Discussion #2 started in 'Ideas' on {owner_repo}."})
    out = lc._dispatch_tool({
        "function": {"name": "github_discussion_create",
                     "arguments": json.dumps({"owner_repo": "o/r",
                                              "title": "Roadmap",
                                              "category": "Ideas"})}
    })
    assert "Discussion #2" in out
    assert "Ideas" in out


def test_dispatch_github_graphql(monkeypatch, github_env):
    import core.llm_client as lc

    _enabled_plugins(monkeypatch)
    _connect()
    monkeypatch.setattr(github_api, "graphql",
                        lambda query, variables=None:
                        {"data": {"viewer": {"login": "octocat"}},
                         "errors": []})
    out = lc._dispatch_tool({
        "function": {"name": "github_graphql",
                     "arguments": json.dumps(
                         {"query": "query { viewer { login } }"})}
    })
    assert '"login": "octocat"' in out


# ── Redaction ──────────────────────────────────────────────────────────────────
def test_github_token_shapes_are_redacted():
    samples = [
        "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
        "gho_" + "z9Y8x7W6v5U4t3S2r1Q0p9O8i7U6y5T4r3E2",
        "github_pat_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0",
    ]
    text = ("the token is " + samples[0] + " and " + samples[1]
            + " plus " + samples[2] + " — plain text stays")
    redacted = confidential.redact_credentials(text)
    for sample in samples:
        assert sample not in redacted
    assert "[REDACTED:GitHub token]" in redacted
    assert "plain text stays" in redacted


def test_known_github_secrets_are_scrubbed_by_value(github_env):
    _configure_client()
    _connect(refresh_token="ghr_refreshvalue123456")
    registered = github_oauth.register_stored_secrets()
    assert registered >= 3  # client secret + access + refresh token

    secret = "gho_testtokenvalue123456"
    redacted = confidential.redact_credentials(f"leaked {secret} in output")
    assert secret not in redacted


def test_builtin_client_secret_is_registered_for_redaction(github_env):
    """The embedded secret is scrubbed from tool results by value too."""
    github_oauth.register_stored_secrets()
    leaked = f"creds {github_oauth.BUILTIN_CLIENT_SECRET} end"
    redacted = confidential.redact_credentials(leaked)
    assert github_oauth.BUILTIN_CLIENT_SECRET not in redacted


def test_token_paths_resolve_through_paths():
    assert paths.GITHUB_OAUTH_FILE.startswith(str(paths.CONFIG_DIR))
    assert paths.GITHUB_TOKENS_DIR.startswith(str(paths.DATA_DIR))
    assert "github" in paths.GITHUB_OAUTH_FILE
