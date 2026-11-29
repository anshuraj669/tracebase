"""Continue with GitHub, and connecting GitHub repositories.

Sign-in: the OAuth web flow of a GitHub OAuth App. GitHub sends the browser back to /api/auth/github/callback with a
code; the server swaps it for an access token (with the client secret, which never leaves the server), reads the
account's verified emails, and signs in the member invited with one of them (same rule as Google: invite-only, plus
TRACEBASE_ADMIN_EMAILS). The sign-in token reaches the page through a one-time code in the URL fragment.

Repositories: an admin connects their GitHub account (scope `repo`, so private repos work too), picks repos, and
Tracebase clones each one into DATA_DIR/github/<owner>/<repo>. They're indexed like any repo, named
"github/<owner>/<repo>" (member access patterns like "github/acme/*" work), and pulled again every 15 minutes.
The token is only used by git through an HTTP header in the environment: it is never written into .git/config.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from . import team
from .config import settings
from .db import row, rows, tx
from .timeutil import iso, now

log = logging.getLogger(__name__)

WEB = "https://github.com"
API = "https://api.github.com"
GIT_BASE = "https://github.com"       # where repos are cloned from (tests point it at local repos)
PREFIX = "github/"                    # connected repos are named github/<owner>/<repo>
FULL_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
SIGNIN_SCOPE = "read:user user:email"
REPO_SCOPE = "read:user user:email repo"
STATE_TTL = 600     # seconds to finish signing in on github.com
CODE_TTL = 120      # seconds for the page to redeem its one-time code
SYNC_MINUTES = 15
# a fine-grained token, pre-filled: read-only access to code (Contents) and metadata, nothing else
TOKEN_URL = ("https://github.com/settings/personal-access-tokens/new?name=Tracebase&description="
             "Read-only+access+for+Tracebase+to+index+code&contents=read&metadata=read")
TOKEN = re.compile(r"^(github_pat_[A-Za-z0-9_]{20,255}|gh[pousr]_[A-Za-z0-9]{20,255})$")


class GitHubError(Exception):
    pass


def enabled() -> bool:
    return team.enabled() and bool(settings.github_client_id and settings.github_client_secret
                                   and settings.public_url)


def callback_url() -> str:
    return settings.public_url.rstrip("/") + "/api/auth/github/callback"


# ------------------------------------------------------------------ OAuth
_states: dict[str, dict] = {}
_codes: dict[str, dict] = {}
_lock = threading.Lock()


def _put(store: dict, value: dict, ttl: int) -> str:
    key = secrets.token_urlsafe(24)
    t = time.time()
    with _lock:
        for k in [k for k, v in store.items() if v["exp"] < t]:
            del store[k]
        store[key] = {**value, "exp": t + ttl}
    return key


def _take(store: dict, key: str) -> dict | None:
    with _lock:
        v = store.pop(key or "", None)
    return v if v and v["exp"] >= time.time() else None


def authorize_url(purpose: str, user: str | None = None) -> str:
    """purpose "signin" (who you are) or "connect" (read your repos too)."""
    state = _put(_states, {"purpose": purpose, "user": user}, STATE_TTL)
    q = {"client_id": settings.github_client_id, "redirect_uri": callback_url(), "state": state,
         "scope": REPO_SCOPE if purpose == "connect" else SIGNIN_SCOPE, "allow_signup": "false"}
    return f"{WEB}/login/oauth/authorize?{urlencode(q)}"


def take_state(state: str) -> dict | None:
    return _take(_states, state)


def issue_code(payload: dict) -> str:
    return _put(_codes, payload, CODE_TTL)


def redeem_code(code: str) -> dict | None:
    return _take(_codes, code)


def _http(method: str, url: str, token: str | None = None, **kw) -> httpx.Response:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Tracebase",
               "X-GitHub-Api-Version": "2022-11-28", **kw.pop("headers", {})}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with httpx.Client(timeout=20) as c:
            return c.request(method, url, headers=headers, **kw)
    except httpx.HTTPError as e:
        raise GitHubError(f"couldn't reach GitHub: {e.__class__.__name__}") from e


def exchange_code(code: str) -> dict:
    """The access token for a callback's code: {"access_token", "scope"}."""
    r = _http("POST", f"{WEB}/login/oauth/access_token", headers={"Accept": "application/json"},
              data={"client_id": settings.github_client_id, "client_secret": settings.github_client_secret,
                    "code": code, "redirect_uri": callback_url()})
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not data.get("access_token"):
        raise GitHubError(data.get("error_description") or "GitHub didn't accept the sign-in. Try again.")
    return {"access_token": data["access_token"], "scope": data.get("scope", "")}


def api(path: str, token: str | None, params: dict | None = None):
    r = _http("GET", API + path, token, params=params)
    if r.status_code == 401:
        raise GitHubError("GitHub no longer accepts this access: connect GitHub again")
    if r.status_code == 403 and r.headers.get("x-ratelimit-remaining") == "0":
        raise GitHubError("GitHub's limit for requests without an account was reached: connect GitHub and try again")
    if r.status_code in (403, 404):
        raise GitHubError("not found on GitHub, or this GitHub account can't see it")
    if r.status_code >= 400:
        raise GitHubError(f"GitHub answered {r.status_code}")
    return r.json()


def profile(token: str) -> dict:
    """login, id and the verified emails (primary first)."""
    u = api("/user", token)
    emails = api("/user/emails", token)
    verified = sorted((e for e in emails if e.get("verified")), key=lambda e: not e.get("primary"))
    return {"login": u["login"], "id": u["id"], "name": u.get("name") or u["login"],
            "emails": [e["email"].lower() for e in verified]}


def member_for(prof: dict) -> dict | None:
    for email in prof["emails"]:
        if email.endswith("@users.noreply.github.com"):
            continue
        u = team.user_for_email(email, prof.get("name"))
        if u:
            return {**u, "email": email}
    return None


# ------------------------------------------------------------------ the admin's GitHub account
def save_account(user: str, prof: dict, token: str, scope: str) -> None:
    with tx() as c:
        c.execute("INSERT INTO github_accounts(user_name, login, gh_id, token, scope, connected_at)"
                  " VALUES(?,?,?,?,?,?) ON CONFLICT(user_name) DO UPDATE SET login=excluded.login,"
                  " gh_id=excluded.gh_id, token=excluded.token, scope=excluded.scope,"
                  " connected_at=excluded.connected_at", (user, prof["login"], prof["id"], token, scope, iso(now())))


def account(user: str) -> dict | None:
    return row("SELECT login, scope, connected_at FROM github_accounts WHERE user_name=?", (user,))


def token_for(user: str) -> str | None:
    a = row("SELECT token FROM github_accounts WHERE user_name=?", (user,))
    return a["token"] if a else None


def _token(user: str) -> str:
    t = token_for(user)
    if not t:
        raise GitHubError("connect your GitHub account first")
    return t


def connect_token(user: str, token: str) -> dict:
    """Use a token the developer made on GitHub (no OAuth App needed): checked against GitHub, then stored."""
    token = (token or "").strip()
    if not TOKEN.match(token):
        raise ValueError("that doesn't look like a GitHub token (they start with github_pat_ or ghp_)")
    u = api("/user", token)
    save_account(user, {"login": u["login"], "id": u["id"]}, token, "token")
    return account(user)


def forget_account(user: str) -> None:
    """Forget the token here, and ask GitHub to revoke it (best effort, for Connect GitHub's own tokens)."""
    a = row("SELECT token, scope FROM github_accounts WHERE user_name=?", (user,))
    with tx() as c:
        c.execute("DELETE FROM github_accounts WHERE user_name=?", (user,))
    if a and a["scope"] != "token" and enabled():
        try:
            _http("DELETE", f"{API}/applications/{settings.github_client_id}/token",
                  auth=(settings.github_client_id, settings.github_client_secret),
                  json={"access_token": a["token"]})
        except GitHubError:
            pass


# ------------------------------------------------------------------ repositories
def _ws() -> str:
    """'' for the server, '@slug' for the workspace this request is in."""
    return team.current().scope or ""


def indexed_name(full_name: str, ws: str) -> str:
    return f"{ws}/{full_name}" if ws else PREFIX + full_name


def repo_dir(name: str) -> Path:
    """github/owner/repo -> <github_dir>/owner/repo ; @slug/owner/repo -> <github_dir>/@slug/owner/repo"""
    return settings.github_dir / (name[len(PREFIX):] if name.startswith(PREFIX) else name)


def available(user: str, q: str = "") -> list[dict]:
    """The repos this GitHub account can read (most recently pushed first)."""
    token = _token(user)
    have = {r["full_name"] for r in rows("SELECT full_name FROM github_repos WHERE workspace=?", (_ws(),))}
    out: list[dict] = []
    for page in (1, 2, 3):
        batch = api("/user/repos", token, {"per_page": 100, "page": page, "sort": "pushed",
                                          "affiliation": "owner,collaborator,organization_member"})
        out += [{"full_name": r["full_name"], "private": r["private"], "description": r.get("description") or "",
                 "language": r.get("language"), "pushed_at": r.get("pushed_at"), "html_url": r["html_url"],
                 "connected": r["full_name"] in have} for r in batch]
        if len(batch) < 100:
            break
    q = q.strip().lower()
    return [r for r in out if q in r["full_name"].lower()] if q else out


def connected() -> list[dict]:
    """This scope's connected repos that the current user may see."""
    out = rows("SELECT name, full_name, default_branch, private, html_url, added_by, added_at, status, last_sync_at,"
               " last_error, head FROM github_repos WHERE workspace=? ORDER BY full_name", (_ws(),))
    for r in out:
        r["private"] = bool(r["private"])
    return [r for r in out if team.can(r["name"])]


def _find(full_name: str) -> dict | None:
    return row("SELECT name, full_name FROM github_repos WHERE workspace=? AND lower(full_name)=lower(?)",
               (_ws(), full_name.strip().strip("/")))


def add(full_name: str, user: str) -> dict:
    full_name = full_name.strip().strip("/")
    if full_name.startswith(WEB + "/"):
        full_name = full_name[len(WEB) + 1:].removesuffix(".git")
    if not FULL_NAME.match(full_name):
        raise ValueError("use the owner/repo form, e.g. acme/shop-api")
    token = token_for(user)  # public repos need none
    try:
        info = api(f"/repos/{full_name}", token)
    except GitHubError as e:
        if token or "limit" in str(e):
            raise
        raise GitHubError(f"{full_name} wasn't found. If it's a private repository, connect your GitHub account "
                          "first (or check the name).") from e
    full_name, ws = info["full_name"], _ws()
    if _find(full_name):
        raise FileExistsError(f"{full_name} is already connected")
    name = indexed_name(full_name, ws)
    with tx() as c:
        c.execute("INSERT INTO github_repos(name, workspace, full_name, default_branch, private, html_url, added_by,"
                  " added_at, status) VALUES(?,?,?,?,?,?,?,?,'cloning')",
                  (name, ws, full_name, info.get("default_branch") or "main", int(bool(info.get("private"))),
                   info.get("html_url"), user, iso(now())))
    try:  # connecting it again after "Forget this repo" on the Data page
        from .privacy import restore_repo
        restore_repo(name)
    except KeyError:
        pass
    background(sync, name)
    return next((r for r in connected() if r["name"] == name), {"name": name, "full_name": full_name})


def _git_env(token: str | None) -> dict:
    """git authenticates with this header; nothing about the token is stored in the clone."""
    if not token:
        return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{GIT_BASE}/.extraheader", "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"}


def _git(args: list[str], token: str | None, cwd: Path | None = None, timeout: int = 900) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, env=_git_env(token), capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        msg = (r.stderr.strip().splitlines() or [f"git {args[0]} failed"])[-1]
        raise GitHubError((msg.replace(token, "***") if token else msg)[:300])
    return r.stdout


_syncing: set[str] = set()


def background(fn, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True, name=f"github:{fn.__name__}").start()


def sync(name: str) -> dict:
    """Clone (first time) or pull the default branch, then index it. `name` as indexed (see indexed_name)."""
    r = row("SELECT name, full_name, default_branch, added_by FROM github_repos WHERE name=?", (name,))
    if not r:
        return {"error": "not connected"}
    with _lock:
        if name in _syncing:
            return {"status": "already syncing"}
        _syncing.add(name)
    dest = repo_dir(name)
    try:
        token = token_for(r["added_by"])  # None: a public repo, cloned without an account
        branch = r["default_branch"]
        if (dest / ".git").exists():
            _git(["fetch", "--prune", "origin", branch], token, dest)
            _git(["reset", "--hard", "FETCH_HEAD"], token, dest)
            _git(["clean", "-fdq"], token, dest)
        else:
            tmp = dest.parent / f".{dest.name}.cloning"
            shutil.rmtree(tmp, ignore_errors=True)
            tmp.parent.mkdir(parents=True, exist_ok=True)
            _git(["clone", "--quiet", "--single-branch", "--branch", branch, "--",
                  f"{GIT_BASE}/{r['full_name']}.git", str(tmp)], token)
            shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
        head = _git(["rev-parse", "--short", "HEAD"], token, dest).strip()
        _index(name)
        _set(name, status="ready", last_error=None, last_sync_at=iso(now()), head=head)
        return {"status": "ready", "head": head}
    except (GitHubError, OSError, subprocess.TimeoutExpired) as e:
        log.warning("github sync %s failed: %s", name, e)
        _set(name, status="error", last_error=str(e)[:300])
        return {"status": "error", "error": str(e)}
    finally:
        with _lock:
            _syncing.discard(name)


def _index(name: str) -> None:
    from .code import indexer
    from .code.sources import DirSource
    with indexer.lock():
        indexer.index_repo(name, DirSource(name, repo_dir(name)))


def _set(name: str, **cols) -> None:
    with tx() as c:
        c.execute(f"UPDATE github_repos SET {', '.join(f'{k}=?' for k in cols)} WHERE name=?",
                  (*cols.values(), name))


def sync_all() -> None:
    for r in rows("SELECT name FROM github_repos"):
        sync(r["name"])


def find(full_name: str) -> str | None:
    """The indexed name of a repo connected in the current scope."""
    r = _find(full_name)
    return r["name"] if r else None


def remove(full_name: str) -> dict:
    """Disconnect: delete the clone and its index (errors and logs stay)."""
    from .code import indexer
    from .embeddings import vector_index
    from .privacy import _delete_repo_rows
    name = find(full_name)
    if not name:
        raise KeyError(full_name)
    with tx() as c:
        c.execute("DELETE FROM github_repos WHERE name=?", (name,))
    dest = repo_dir(name)
    shutil.rmtree(dest, ignore_errors=True)
    for d in (dest.parent, dest.parent.parent):  # the owner folder, then the workspace's, once empty
        if d != settings.github_dir:
            try:
                d.rmdir()
            except OSError:
                break
    with indexer.lock():
        with tx() as c:
            n = _delete_repo_rows(c, name)
    vector_index.mark_dirty()
    return {"repo": name, "deleted": n}
