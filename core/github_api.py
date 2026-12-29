"""
GitHub REST + git CLI plumbing used by the GitHub plugin.

The plugin talks to GitHub's HTTP API directly with ``requests`` (the project
already depends on it) and to local repositories through the ``git`` CLI —
both are available on this device, and the CLI is what makes clone/push
behave exactly like the user's own git.

Every REST call goes through :func:`_request`, which attaches a fresh access
token (``core.github_oauth`` refreshes it when needed) and turns GitHub's
error payloads into readable messages.  Every git operation goes through
:func:`_git`, which injects the token with a throwaway ``credential.helper``
so the token never lands in ``argv``, in ``.git/config`` or on disk.

Commits created by :func:`commit_and_push` always carry the ``Co-authored-by``
trailer configured in ``config/github_oauth.json`` — that is the "Orion"
attribution the plugin exists for.  Exactly once: a trailer already present in
the commit message is replaced by the canonical one instead of duplicated.
"""
import os
import re
import sys
import subprocess

# Path bootstrap (core first, project root second).
_CORE_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT_DIR = os.path.dirname(_CORE_DIR)
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)
if _ROOT_DIR not in sys.path:
    sys.path.insert(1, _ROOT_DIR)

from core import github_oauth

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

HTTP_TIMEOUT = 30

# Methods github_api() may perform.  DELETE is deliberately absent: the tool
# can create and update, but destroying remote branches/repos/issues through
# the API is not a job a mobile assistant should be able to do in passing.
ALLOWED_METHODS = ("GET", "POST", "PATCH", "PUT")

# A GitHub repository reference: "owner/repo", a "*/*/" URL fragment or a
# full clone URL (https, ssh, git protocol) — optionally with trailing path
# segments ("https://github.com/owner/repo/tree/main").
_REPO_RE = re.compile(
    r"^(?:git@|https?://|git://)?(?:www\.)?"
    r"github\.com[/:]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)"
    r"(?:\.git)?(?:/[^\s]*)?/?$"
)


class GithubApiError(Exception):
    """A GitHub API call failed in a way worth showing to the user."""


# ── HTTP plumbing ──────────────────────────────────────────────────────────────
def _request(method: str,
             path: str,
             params: dict | None = None,
             json_body: dict | None = None,
             timeout: int = HTTP_TIMEOUT):
    """Perform an authenticated GitHub API request and return the response."""
    if requests is None:
        raise GithubApiError("The 'requests' package is not installed.")
    method = (method or "GET").upper()
    if method not in ALLOWED_METHODS:
        raise GithubApiError(
            f"Method '{method}' is not allowed for the github_api tool "
            f"(allowed: {', '.join(ALLOWED_METHODS)}).")
    if not path or not path.startswith("/"):
        raise GithubApiError(
            "The API path must start with '/' — e.g. '/repos/owner/repo'.")

    token, error = github_oauth.get_access_token()
    if not token:
        raise GithubApiError(error or "GitHub is not connected.")

    try:
        resp = requests.request(
            method,
            f"{github_oauth.API_BASE}{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            params=params,
            json=json_body,
            timeout=timeout,
        )
    except requests.exceptions.Timeout as exc:
        raise GithubApiError(f"GitHub did not answer in time ({timeout}s).") from exc
    except Exception as exc:
        raise GithubApiError(f"Could not reach GitHub: {exc}") from exc

    if resp.status_code == 401:
        raise GithubApiError(
            "GitHub rejected the access token (401). "
            "Reconnect the plugin with '/plugin setup github'.")
    return resp


def _error_message(resp) -> str:
    """A readable message from GitHub's error payload."""
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    message = str(payload.get("message") or "").strip()
    errors = payload.get("errors")
    detail = ""
    if isinstance(errors, list) and errors:
        first = errors[0]
        if isinstance(first, dict):
            detail = str(first.get("message") or "")
        else:
            detail = str(first)
    parts = [p for p in (f"HTTP {resp.status_code}", message, detail) if p]
    return " — ".join(parts)


def api(method: str, path: str, params: dict | None = None,
        body: dict | None = None) -> dict:
    """Authenticated REST call returning ``(status, payload)``."""
    resp = _request(method, path, params=params, json_body=body)
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if resp.status_code >= 400:
        raise GithubApiError(_error_message(resp))
    if not isinstance(payload, (dict, list)):
        payload = {}
    return {"status": resp.status_code, "body": payload}


# ── High-level REST helpers ────────────────────────────────────────────────────
def rate_limit() -> dict:
    """The authenticated rate-limit budget for the connection."""
    data = api("GET", "/rate_limit")
    return (data.get("body") or {}).get("resources", {}).get("core", {})


def repo_info(full_name: str) -> dict:
    """Metadata of one repository."""
    data = api("GET", f"/repos/{normalize_repo(full_name)}")
    return data.get("body") or {}


def list_repos(page: int = 1, per_page: int = 30,
               sort: str = "updated") -> list[dict]:
    """Repositories the authenticated user has access to, newest first."""
    data = api("GET", "/user/repos", params={
        "page": max(1, int(page or 1)),
        "per_page": max(1, min(100, int(per_page or 30))),
        "sort": sort if sort in ("created", "updated", "pushed",
                                 "full_name") else "updated",
    })
    body = data.get("body")
    return body if isinstance(body, list) else []


def normalize_repo(source: str) -> str:
    """Reduce any GitHub reference to ``owner/repo``.

    Accepts ``owner/repo``, full https/ssh clone URLs and URLs with extra
    path segments (``https://github.com/owner/repo/tree/main``).
    """
    text = (source or "").strip().rstrip("/")
    match = _REPO_RE.match(text)
    if match:
        return f"{match.group(1)}/{match.group(2)}"
    # Bare "owner/repo" (optionally with trailing path segments).  Anything
    # that carries a scheme or an @-host is not a bare reference — a
    # non-GitHub URL must fail here, not become "https:/owner".
    if "://" not in text and "@" not in text:
        parts = [p for p in text.split("/") if p]
        if len(parts) >= 2 and "." not in parts[0]:
            return f"{parts[0]}/{parts[1].removesuffix('.git')}"
    raise GithubApiError(
        f"'{source}' does not look like a GitHub repository. Use "
        f"'owner/repo' or a https://github.com/owner/repo URL.")


# ── Git plumbing ───────────────────────────────────────────────────────────────
# The credential helper is handed to git with ``-c`` and reads the token from
# the environment: the secret stays out of argv, out of .git/config and out
# of any file on disk.  GIT_TERMINAL_PROMPT=0 keeps a git that cannot get
# credentials from hanging the tool call.
_CREDENTIAL_HELPER = (
    "!f() { echo 'username=x-access-token'; echo \"password=$GITHUB_TOKEN\"; }; f"
)
_GIT_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "true",       # never open an interactive prompt
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _which_git() -> str:
    """The git executable path, or '' when git is not installed."""
    import shutil
    return shutil.which("git") or ""


def git_available() -> bool:
    return bool(_which_git())


def _git(repo_dir: str, args: list[str], token: str | None = None,
         timeout: int = 120) -> tuple[int, str]:
    """Run one git command inside *repo_dir*; return ``(rc, combined_output)``.

    With *token* the credential helper is attached so authenticated https
    operations work without persisting any credential.
    """
    executable = _which_git()
    if not executable:
        raise GithubApiError(
            "git is not installed on this device. Install it with "
            "'pkg install git' and try again.")
    if not os.path.isdir(repo_dir):
        raise GithubApiError(f"'{repo_dir}' is not a directory.")
    env = dict(os.environ)
    env.update(_GIT_ENV)
    cmd = [executable]
    if token:
        env["GITHUB_TOKEN"] = token
        cmd += ["-c", f"credential.helper={_CREDENTIAL_HELPER}"]
    cmd += args
    try:
        proc = subprocess.run(
            cmd, cwd=repo_dir, env=env, timeout=timeout,
            capture_output=True, text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise GithubApiError(
            f"git {args[0] if args else ''} timed out after {timeout}s.") from exc
    except OSError as exc:
        raise GithubApiError(f"Could not run git: {exc}") from exc
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, output.strip()


def _git_out(repo_dir: str, args: list[str], token: str | None = None,
             timeout: int = 120) -> str:
    """Run git and return stdout; raise a readable error on failure."""
    rc, output = _git(repo_dir, args, token=token, timeout=timeout)
    if rc != 0:
        raise GithubApiError(f"git {args[0]} failed: {output or 'unknown error'}")
    return output


def git_identity_args(github_login: str = "") -> list[str]:
    """``-c user.name/-c user.email`` flags when the identity is unset.

    A commit needs an author.  When the machine has no git identity, the
    GitHub login and its noreply address are used for this commit only —
    nothing is written to any git config.
    """
    name, email = "", ""
    try:
        rc, name = _git_cwd_free(["config", "user.name"])
        if rc != 0 or not name:
            name, email = "", ""
        else:
            rc, email = _git_cwd_free(["config", "user.email"])
    except GithubApiError:
        pass
    if name and email:
        return []
    login = (github_login or "termux-ai").strip()
    return ["-c", f"user.name={name or login}",
            "-c", f"user.email={email or f'{login}@users.noreply.github.com'}"]


def _git_cwd_free(args: list[str]) -> tuple[int, str]:
    """Run a read-only git query without a repository."""
    executable = _which_git()
    if not executable:
        raise GithubApiError("git is not installed on this device.")
    env = dict(os.environ)
    env.update(_GIT_ENV)
    try:
        proc = subprocess.run([executable] + args, env=env, timeout=30,
                              capture_output=True, text=True)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise GithubApiError(f"Could not run git: {exc}") from exc
    return proc.returncode, (proc.stdout or "").strip()


def clone(source: str, dest: str = "") -> dict:
    """Clone a GitHub repository into *dest* (default: beside this repo).

    The clone URL is stored clean (no token in ``.git/config``); pushes and
    pulls from the clone pick the token up through the credential helper.
    """
    owner_repo = normalize_repo(source)
    url = f"https://github.com/{owner_repo}.git"
    if not dest:
        base = os.path.join(_ROOT_DIR, "workspace", "github")
        os.makedirs(base, exist_ok=True)
        dest = os.path.join(base, owner_repo.split("/")[1])
    dest = os.path.abspath(dest)
    if os.path.exists(dest) and os.listdir(dest):
        raise GithubApiError(
            f"'{dest}' already exists and is not empty — pass a different "
            f"dest or remove it first.")

    token, error = github_oauth.get_access_token()
    if not token:
        raise GithubApiError(error)
    parent = os.path.dirname(dest) or "."
    rc, output = _git(parent, ["clone", url, dest], token=token, timeout=600)
    if rc != 0:
        low = output.lower()
        if "not found" in low or "repository not found" in low:
            raise GithubApiError(
                f"GitHub says the repository '{owner_repo}' does not exist "
                f"or the connected account cannot see it (private repos "
                f"need the 'repo' scope).")
        raise GithubApiError(f"git clone failed: {output or 'unknown error'}")
    branch = _git_out(dest, ["rev-parse", "--abbrev-ref", "HEAD"])
    return {"repo": owner_repo, "path": dest, "branch": branch,
            "message": f"Cloned {owner_repo} into {dest} (branch {branch})."}


def pull(repo_dir: str) -> dict:
    """Pull the latest changes of the current branch."""
    token, error = github_oauth.get_access_token()
    if not token:
        raise GithubApiError(error)
    branch = _git_out(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
    rc, output = _git(repo_dir, ["pull"], token=token, timeout=300)
    if rc != 0:
        raise GithubApiError(f"git pull failed: {output or 'unknown error'}")
    return {"repo_dir": repo_dir, "branch": branch, "output": output,
            "message": f"Pulled the latest changes on '{branch}'."}


def _strip_configured_coauthor(message: str) -> str:
    """Remove ``Co-authored-by`` lines that duplicate the configured trailer.

    A commit message that already carries the configured co-author's line
    would otherwise end up with the same trailer twice once
    :func:`commit_and_push` appends its own.  Only lines carrying the
    configured email are removed — trailers crediting *other* co-authors are
    preserved — and the email comparison is case-insensitive because GitHub
    resolves commit emails case-insensitively.
    """
    _, email = github_oauth.co_author()
    email = (email or "").strip().lower()
    kept = []
    for line in (message or "").splitlines():
        stripped = line.strip()
        if email and stripped.lower().startswith("co-authored-by:"):
            match = re.search(r"<([^<>]*)>\s*$", stripped)
            line_email = match.group(1).strip().lower() if match else ""
            if line_email == email:
                continue
        kept.append(line)
    return "\n".join(kept).rstrip()


def commit_and_push(repo_dir: str, message: str, branch: str = "",
                    add_all: bool = True, push: bool = True,
                    author_name: str = "", author_email: str = "") -> dict:
    """Commit changes and push them with the Co-authored-by trailer.

    By default the author is the machine's git identity (falling back to the
    connected GitHub login) and Orion is credited with the configured
    ``Co-authored-by`` trailer.  Pass ``author_name``/``author_email`` to
    override the commit author instead — e.g. the configured co-author's
    noreply address makes Orion the commit author (the committer stays the
    machine's identity), and the trailer is then skipped because nobody
    co-authors their own commit.  The push uses the token through the
    credential helper only.
    """
    if not (message or "").strip():
        raise GithubApiError("A commit message is required.")

    token, error = github_oauth.get_access_token()
    if not token:
        raise GithubApiError(error)

    # A clean repo has nothing to commit — say so instead of failing at
    # commit with an empty diff.
    rc, status = _git(repo_dir, ["status", "--porcelain"])
    if rc != 0:
        raise GithubApiError(f"git status failed: {status}")
    dirty = bool(status.strip())
    if not dirty and add_all:
        raise GithubApiError(
            "Nothing to commit — the working tree is clean. Edit a file "
            "first or pass add_all=false with changes already staged.")

    if add_all:
        rc, output = _git(repo_dir, ["add", "-A"])
        if rc != 0:
            raise GithubApiError(f"git add failed: {output}")

    commit_args = git_identity_args(
        github_login=github_oauth.load_token().get("account", ""))
    co_author_name, co_author_email = github_oauth.co_author()
    author_override = (author_email or "").strip()
    # A commit authored by the configured co-author themselves must not also
    # carry their Co-authored-by trailer — that would co-author Orion with
    # Orion's own commit.
    self_authored = (author_override.lower()
                     == (co_author_email or "").strip().lower())
    clean_message = _strip_configured_coauthor(message)
    trailer = "" if self_authored else github_oauth.co_author_trailer()
    commit_args += ["commit", "-m", clean_message + trailer]
    if author_override:
        # Override the author only: the committer stays the machine's git
        # identity, so the push keeps crediting the account whose token
        # performed it.
        commit_args += ["--author",
                        f"{(author_name or '').strip() or co_author_name} "
                        f"<{author_override}>"]
    rc, output = _git(repo_dir, commit_args, timeout=120)
    if rc != 0:
        low = output.lower()
        if "nothing to commit" in low:
            raise GithubApiError(
                "Nothing to commit — the working tree is clean.")
        raise GithubApiError(f"git commit failed: {output}")

    commit_hash = _git_out(repo_dir, ["rev-parse", "--short", "HEAD"])
    current = _git_out(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"])

    pushed, push_output = False, ""
    if push:
        target = f"HEAD:refs/heads/{branch}" if branch else "HEAD"
        upstream_rc, _ = _git(repo_dir, ["rev-parse",
                                         "--abbrev-ref", "--symbolic-full-name",
                                         "@{u}"])
        # -u only when the branch has no upstream yet (first push); an
        # already-tracked branch pushes without touching its upstream.
        args = ["push"] + (["-u", "origin", target] if upstream_rc != 0
                           else ["origin", target])
        rc, push_output = _git(repo_dir, args, token=token, timeout=300)
        if rc != 0:
            raise GithubApiError(
                f"git push failed: {push_output or 'unknown error'} "
                f"(the commit {commit_hash} is safe on '{current}')")
        pushed = True

    return {
        "repo_dir": repo_dir,
        "branch": current,
        "commit": commit_hash,
        "pushed": pushed,
        "output": push_output or output,
        "message": (f"Committed {commit_hash} on '{current}'"
                    + (" and pushed it to GitHub." if pushed
                       else " (push skipped).")),
    }


# ── Collaboration: issues, comments, pull requests, notifications ─────────────
def list_issues(full_name: str, state: str = "open", limit: int = 10,
                labels: list | None = None, sort: str = "created",
                direction: str = "desc") -> list[dict]:
    """Issues of one repository, newest first.

    GitHub answers pull requests from the same endpoint (a PR *is* an
    issue there); callers tell them apart by the ``pull_request`` key and
    can filter them out for display.
    """
    state = state if state in ("open", "closed", "all") else "open"
    sort = sort if sort in ("created", "updated", "comments") else "created"
    direction = direction if direction in ("asc", "desc") else "desc"
    params: dict = {
        "state": state,
        "sort": sort,
        "direction": direction,
        "page": 1,
        "per_page": max(1, min(50, int(limit or 10))),
    }
    if labels:
        joined = ",".join(str(l).strip() for l in labels if str(l).strip())
        if joined:
            params["labels"] = joined
    data = api("GET", f"/repos/{normalize_repo(full_name)}/issues",
               params=params)
    body = data.get("body")
    return body if isinstance(body, list) else []


def create_issue(full_name: str, title: str, body: str = "",
                 labels: list | str | None = None) -> dict:
    """Open a new issue in a repository as the connected account."""
    owner_repo = normalize_repo(full_name)
    title = (title or "").strip()
    if not title:
        raise GithubApiError("An issue needs a title.")
    payload: dict = {"title": title}
    if (body or "").strip():
        payload["body"] = body
    if labels:
        if isinstance(labels, str):
            labels = [labels]
        cleaned = [str(l).strip() for l in labels if str(l).strip()]
        if cleaned:
            payload["labels"] = cleaned
    data = api("POST", f"/repos/{owner_repo}/issues", body=payload)
    issue = data.get("body") or {}
    return {
        "repo": owner_repo,
        "number": issue.get("number"),
        "url": issue.get("html_url", ""),
        "title": title,
        "message": f"Issue #{issue.get('number')} opened on {owner_repo}.",
    }


def create_comment(full_name: str, number: int, body: str) -> dict:
    """Comment on an issue or pull request conversation.

    GitHub keeps one conversation thread per number — issues and pull
    requests share the numbering and the comment endpoint, so this is
    the reply tool for both.
    """
    owner_repo = normalize_repo(full_name)
    try:
        number = int(number)
    except (TypeError, ValueError):
        raise GithubApiError(f"'{number}' is not an issue/PR number.")
    if number < 1:
        raise GithubApiError("The issue/PR number must be 1 or higher.")
    text = (body or "").strip()
    if not text:
        raise GithubApiError("A comment needs a body — say something.")
    data = api("POST", f"/repos/{owner_repo}/issues/{number}/comments",
               body={"body": text})
    comment = data.get("body") or {}
    return {
        "repo": owner_repo,
        "number": number,
        "url": comment.get("html_url", ""),
        "message": f"Comment posted on {owner_repo}#{number}.",
    }


def create_pull_request(full_name: str, title: str, head: str, base: str,
                        body: str = "", draft: bool = False) -> dict:
    """Open a pull request from branch *head* into branch *base*."""
    owner_repo = normalize_repo(full_name)
    title = (title or "").strip()
    head = (head or "").strip()
    base = (base or "").strip()
    if not title:
        raise GithubApiError("A pull request needs a title.")
    if not head or not base:
        raise GithubApiError(
            "A pull request needs 'head' (the branch with the changes) "
            "and 'base' (the branch to merge into). Push the branch first "
            "— commit_and_push can do that.")
    payload: dict = {"title": title, "head": head, "base": base}
    if (body or "").strip():
        payload["body"] = body
    if draft:
        payload["draft"] = True
    data = api("POST", f"/repos/{owner_repo}/pulls", body=payload)
    pr = data.get("body") or {}
    return {
        "repo": owner_repo,
        "number": pr.get("number"),
        "url": pr.get("html_url", ""),
        "title": title,
        "head": head,
        "base": base,
        "message": (f"Pull request #{pr.get('number')} opened on "
                    f"{owner_repo}: {head} → {base}."),
    }


def list_notifications(limit: int = 10, all_: bool = False,
                       participating: bool = False) -> list[dict]:
    """The connected account's notifications, newest first."""
    params: dict = {
        "all": bool(all_),
        "participating": bool(participating),
        "page": 1,
        "per_page": max(1, min(50, int(limit or 10))),
    }
    data = api("GET", "/notifications", params=params)
    body = data.get("body")
    return body if isinstance(body, list) else []


def mark_notification_read(thread_id) -> bool:
    """Mark one notification thread as read (HTTP 204 on success)."""
    try:
        thread_id = int(thread_id)
    except (TypeError, ValueError):
        raise GithubApiError(f"'{thread_id}' is not a notification thread id.")
    data = api("PATCH", f"/notifications/threads/{thread_id}")
    return data.get("status") in (200, 202, 204)


# ── GraphQL: discussions and everything the REST tools do not cover ───────────
# The REST API can only *read* discussions; starting one (and the category
# list that needs) is a GraphQL mutation.  Same token, different endpoint.
GRAPHQL_URL = f"{github_oauth.API_BASE}/graphql"

_DISCUSSION_CATEGORIES_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    id
    discussionCategories(first: 25) { nodes { id name } }
  }
}
"""

_CREATE_DISCUSSION_MUTATION = """
mutation($input: CreateDiscussionInput!) {
  createDiscussion(input: $input) {
    discussion { number url title }
  }
}
"""


def graphql(query: str, variables: dict | None = None) -> dict:
    """POST a GraphQL document to api.github.com/graphql.

    Returns ``{"data": ..., "errors": [...]}``; raises GithubApiError when
    the request fails outright or GraphQL reports errors without data.
    """
    if requests is None:
        raise GithubApiError("The 'requests' package is not installed.")
    document = (query or "").strip()
    if not document:
        raise GithubApiError("A GraphQL query is required.")
    token, error = github_oauth.get_access_token()
    if not token:
        raise GithubApiError(error or "GitHub is not connected.")
    try:
        resp = requests.post(
            GRAPHQL_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"query": document, "variables": variables or {}},
            timeout=HTTP_TIMEOUT,
        )
    except requests.exceptions.Timeout as exc:
        raise GithubApiError(
            f"GitHub did not answer in time ({HTTP_TIMEOUT}s).") from exc
    except Exception as exc:
        raise GithubApiError(f"Could not reach GitHub: {exc}") from exc
    if resp.status_code == 401:
        raise GithubApiError(
            "GitHub rejected the access token (401). "
            "Reconnect the plugin with '/plugin setup github'.")
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if resp.status_code >= 400:
        raise GithubApiError(_error_message(resp) or f"HTTP {resp.status_code}")
    if not isinstance(payload, dict):
        payload = {}
    errors = payload.get("errors") or []
    data = payload.get("data")
    if not data and errors:
        first = errors[0] if errors else {}
        message = (first.get("message", "") if isinstance(first, dict)
                   else str(first))
        raise GithubApiError(
            f"GitHub GraphQL error: {message or 'unknown error'}")
    return {"data": data or {}, "errors": errors}


def create_discussion(full_name: str, title: str, body: str,
                      category: str = "") -> dict:
    """Start a discussion in a repository category.

    Resolves the category name (case-insensitive) through GraphQL; an
    empty *category* picks the repository's first one — usually
    ``General``.  Discussions must be enabled in the repository.
    """
    owner_repo = normalize_repo(full_name)
    title = (title or "").strip()
    if not title:
        raise GithubApiError("A discussion needs a title.")
    owner, name = owner_repo.split("/", 1)
    result = graphql(_DISCUSSION_CATEGORIES_QUERY,
                     {"owner": owner, "name": name})
    repo_node = (result.get("data") or {}).get("repository") or {}
    repo_id = repo_node.get("id")
    if not repo_id:
        raise GithubApiError(
            f"Repository '{owner_repo}' is not visible to the connected "
            f"account (private repos need the 'repo' scope).")
    categories = ((repo_node.get("discussionCategories") or {})
                  .get("nodes") or [])
    if not categories:
        raise GithubApiError(
            f"'{owner_repo}' exposes no discussion categories — enable "
            f"Discussions in the repository settings first.")
    wanted = (category or "").strip().lower()
    chosen = None
    if wanted:
        for node in categories:
            if str(node.get("name", "")).strip().lower() == wanted:
                chosen = node
                break
        if chosen is None:
            available = ", ".join(sorted(str(n.get("name", ""))
                                         for n in categories))
            raise GithubApiError(
                f"No discussion category named '{category}' on "
                f"{owner_repo}. Available: {available}.")
    else:
        chosen = categories[0]
    created = graphql(_CREATE_DISCUSSION_MUTATION, {"input": {
        "repositoryId": repo_id,
        "categoryId": chosen.get("id"),
        "title": title,
        "body": body or "",
    }})
    discussion = (((created.get("data") or {}).get("createDiscussion") or {})
                  .get("discussion") or {})
    number = discussion.get("number")
    return {
        "repo": owner_repo,
        "number": number,
        "url": discussion.get("url", ""),
        "title": title,
        "category": chosen.get("name", ""),
        "message": (f"Discussion #{number} started in "
                    f"'{chosen.get('name', '')}' on {owner_repo}."),
    }
