"""Team mode: one shared Tracebase for an agency or team, with per-person tokens, repo access and an audit log.

Off by default (one developer on their own machine). Set TRACEBASE_ADMIN_TOKEN to turn it on: every /api call
then needs `Authorization: Bearer <token>`, either the admin token or a member token created with
`tracebase team add`. A member only sees the repos their patterns allow ("freelance/*", "clinic-app"): search,
ask, read, copy and the dashboard are all filtered. The same patterns cover log services (Log Detective):
"shop-api" = the shop-api repo and its logs, errors and alerts. Tokens are stored as SHA-256 hashes, never in clear."""
from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import secrets
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta

from fastapi import HTTPException, Request

from . import projects
from .config import settings
from .db import row, rows, tx
from .timeutil import iso, now


@dataclass(frozen=True)
class User:
    name: str
    role: str                      # admin | member (of the scope below)
    patterns: tuple[str, ...] = ("*",)
    # what this request works on: None = the server's own repos and logs (the repos folder, its log files, server
    # members); "@slug" = one workspace (see workspaces.py), whose repos and services are all named "@slug/..."
    scope: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_server_admin(self) -> bool:
        return self.scope is None and self.role == "admin"


LOCAL = User("local", "admin")
ANONYMOUS = User("anonymous", "member", ())  # no token, on the few open paths (health, the UI's files)
_current: ContextVar[User] = ContextVar("tracebase_user", default=LOCAL)


def enabled() -> bool:
    return bool(settings.admin_token)


def current() -> User:
    return _current.get()


def set_current(user: User):
    return _current.set(user)


# ------------------------------------------------------------------ repo access
def _matches(repo: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(repo, p) or repo.endswith("/" + p) or fnmatch.fnmatchcase(repo.split("/")[-1], p)
               for p in patterns)


def _in_scope(name: str | None, u: User) -> str | None:
    """The name relative to the user's scope, or None when it belongs to another scope. Workspaces never see the
    server's data or each other's, and the server's views never include a workspace ("@..." names)."""
    if not name:
        return None
    if u.scope:
        return name[len(u.scope) + 1:] if name.startswith(u.scope + "/") else None
    return None if name.startswith("@") else name


def _unrestricted(u: User) -> bool:
    return u.is_admin or "*" in u.patterns


def _visible(name: str | None, u: User) -> bool:
    rel = _in_scope(name, u)
    return rel is not None and (_unrestricted(u) or _matches(rel, u.patterns))


def can(repo: str) -> bool:
    return _visible(repo, current())


def allowed_repos() -> list[str] | None:
    """Repo names the current user may see, or None for all of the server's (never a workspace's)."""
    u = current()
    if u.scope is None and _unrestricted(u):
        return None
    return [r["name"] for r in rows("SELECT name FROM repos") if _visible(r["name"], u)]


def _not_workspace(column: str) -> str:
    return f" AND ({column} IS NULL OR substr({column}, 1, 1) <> '@')"


def sql_filter(column: str = "repo") -> tuple[str, list]:
    """(' AND column IN (...)', params) restricting a query to the current user's repos."""
    names = allowed_repos()
    if names is None:
        return _not_workspace(column), []
    if not names:
        return " AND 1=0", []
    return f" AND {column} IN ({','.join('?' * len(names))})", list(names)


# Log Detective: a member's patterns cover log services too ("shop-api" = the shop-api repo AND its logs)
def can_service(service: str | None) -> bool:
    return _visible(service, current())


def allowed_services() -> list[str] | None:
    u = current()
    if u.scope is None and _unrestricted(u):
        return None
    names = {r["service"] for r in rows("SELECT DISTINCT service FROM log_events")} | \
            {r["service"] for r in rows("SELECT DISTINCT service FROM error_groups")}
    return sorted(s for s in names if _visible(s, u))


def service_filter(column: str = "service") -> tuple[str, list]:
    names = allowed_services()
    if names is None:
        return _not_workspace(column), []
    if not names:
        return " AND 1=0", []
    return f" AND {column} IN ({','.join('?' * len(names))})", list(names)


def require_service(service: str | None) -> None:
    if not can_service(service):
        raise HTTPException(404, "not found")


# ------------------------------------------------------------------ members and tokens
def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _new_token() -> str:
    return "tb_" + secrets.token_urlsafe(24)


def _clean_email(email: str | None) -> str | None:
    email = (email or "").strip().lower()
    if not email:
        return None
    if "@" not in email or " " in email or len(email) > 254:
        raise ValueError("that email address doesn't look right")
    return email


def add_user(name: str, patterns: list[str], role: str = "member", email: str | None = None) -> str:
    """A member signs in with the token returned here, or with Google when an email is given."""
    if role not in ("member", "admin"):
        raise ValueError("role must be member or admin")
    if not name or not all(c.isalnum() or c in "-_.@" for c in name):
        raise ValueError("name may contain letters, digits and - _ . @")
    email = _clean_email(email)
    if email and row("SELECT 1 FROM users WHERE lower(email)=?", (email,)):
        raise ValueError(f"{email} is already a member")
    token = _new_token()
    with tx() as c:
        c.execute("INSERT INTO users(name, token_hash, role, repos, email) VALUES(?,?,?,?,?)",
                  (name, _hash(token), role, json.dumps(patterns or ["*"]), email))
    return token


def set_email(name: str, email: str | None) -> None:
    email = _clean_email(email)
    if email:
        other = row("SELECT name FROM users WHERE lower(email)=?", (email,))
        if other and other["name"] != name:
            raise ValueError(f"{email} is already used by {other['name']}")
    with tx() as c:
        if c.execute("UPDATE users SET email=? WHERE name=?", (email, name)).rowcount == 0:
            raise KeyError(name)


def rotate(name: str) -> str:
    token = _new_token()
    with tx() as c:
        if c.execute("UPDATE users SET token_hash=? WHERE name=?", (_hash(token), name)).rowcount == 0:
            raise KeyError(name)
    return token


def update_repos(name: str, patterns: list[str]) -> None:
    with tx() as c:
        if c.execute("UPDATE users SET repos=? WHERE name=?", (json.dumps(patterns or ["*"]), name)).rowcount == 0:
            raise KeyError(name)


def remove_user(name: str) -> None:
    with tx() as c:
        if c.execute("DELETE FROM users WHERE name=?", (name,)).rowcount == 0:
            raise KeyError(name)
        c.execute("DELETE FROM github_accounts WHERE user_name=?", (name,))  # their GitHub access goes with them


def list_users() -> list[dict]:
    out = rows("SELECT name, role, repos, email, created_at, last_seen FROM users ORDER BY name")
    for u in out:
        u["repos"] = json.loads(u["repos"] or '["*"]')
    return out


def from_token(token: str) -> User | None:
    if settings.admin_token and hmac.compare_digest(token, settings.admin_token):
        return User("admin", "admin")
    h = _hash(token)
    r = row("SELECT name, role, repos FROM users WHERE token_hash=?", (h,))
    if not r and token.startswith(SESSION_PREFIX):
        r = row("SELECT u.name, u.role, u.repos FROM sessions s JOIN users u ON u.name=s.user_name "
                "WHERE s.token_hash=? AND s.expires_at>?", (h, iso(now())))
    if not r:
        return None
    with tx() as c:
        c.execute("UPDATE users SET last_seen=CURRENT_TIMESTAMP WHERE name=?", (r["name"],))
    return User(r["name"], r["role"], tuple(json.loads(r["repos"] or '["*"]')))


def from_token_user(name: str) -> User | None:
    """A user's own (server-level) identity, whatever workspace the request is for."""
    if name == "admin" and settings.admin_token:
        return User("admin", "admin")
    r = row("SELECT name, role, repos FROM users WHERE name=?", (name,))
    return User(r["name"], r["role"], tuple(json.loads(r["repos"] or '["*"]'))) if r else None


# ------------------------------------------------------------------ sign-in sessions (Continue with Google)
SESSION_PREFIX = "tbs_"
SESSION_DAYS = 30


def google_enabled() -> bool:
    return enabled() and bool(settings.google_client_id)


def _admin_emails() -> set[str]:
    return {e.strip().lower() for e in settings.admin_emails.split(",") if e.strip()}


def start_session(name: str, via: str = "google") -> str:
    token = SESSION_PREFIX + secrets.token_urlsafe(32)
    with tx() as c:
        c.execute("DELETE FROM sessions WHERE expires_at<=?", (iso(now()),))
        c.execute("INSERT INTO sessions(token_hash, user_name, via, expires_at) VALUES(?,?,?,?)",
                  (_hash(token), name, via, iso(now() + timedelta(days=SESSION_DAYS))))
    return token


def end_session(token: str) -> None:
    with tx() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (_hash(token),))


def user_for_email(email: str, display: str | None = None) -> dict | None:
    """The account with this (verified) email. An address in TRACEBASE_ADMIN_EMAILS becomes a server admin on first
    sign-in. Anyone else gets an account when a workspace invited them, or, with TRACEBASE_OPEN_SIGNUP, when they
    sign up (their own personal workspace, and no access to the server's data). Otherwise None."""
    from . import workspaces
    email = email.strip().lower()
    u = row("SELECT name, role FROM users WHERE lower(email)=?", (email,))
    if u:
        workspaces.accept_invites(u["name"], email)
        return u
    if email not in _admin_emails():
        if settings.open_signup or workspaces.invited(email):
            return workspaces.sign_up(email, display)
        return None
    base = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in email.split("@")[0])[:40] or "admin"
    name, n = base, 1
    while row("SELECT 1 FROM users WHERE name=?", (name,)):
        n += 1
        name = f"{base}{n}"
    add_user(name, ["*"], "admin", email)
    return {"name": name, "role": "admin"}


# ------------------------------------------------------------------ audit log
def log(action: str, repo: str | None = None, **detail) -> None:
    """Record who did what (only in team mode: a single developer doesn't need an audit trail)."""
    if not enabled():
        return
    with tx() as c:
        c.execute("INSERT INTO audit(user, action, repo, detail) VALUES(?,?,?,?)",
                  (current().name, action, repo, json.dumps(detail, ensure_ascii=False)[:4000]))


def audit(user: str | None = None, action: str | None = None, limit: int = 100) -> list[dict]:
    q, p = "SELECT at, user, action, repo, detail FROM audit WHERE 1=1", []
    if user:
        q, p = q + " AND user=?", p + [user]
    if action:
        q, p = q + " AND action=?", p + [action]
    out = rows(q + " ORDER BY id DESC LIMIT ?", tuple(p + [limit]))
    for e in out:
        e["detail"] = json.loads(e["detail"] or "{}")
    return out


# ------------------------------------------------------------------ FastAPI dependency
OPEN = ("/api/health", "/api/flags/webhook",  # the webhook checks its own signature
        "/api/auth/config", "/api/auth/google",  # sign-in itself
        "/api/auth/github/start", "/api/auth/github/callback", "/api/auth/github/exchange")
INGEST = "/api/logs/ingest"
ANY_SCOPE = ("/api/team/me", "/api/workspaces")  # answer even when the browser asks for a workspace it lost
PROJECT_HEADER = "x-tracebase-key"  # same as a Bearer project key (handy for log shippers)


async def authenticate(request: Request) -> None:
    """Runs before every route (async, so the user set here is visible to sync endpoints in the threadpool)."""
    path = request.url.path
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""  # never in the URL: it would end up in logs
    token = token or request.headers.get(PROJECT_HEADER, "").strip()
    if projects.is_key(token):
        # a project's write-only key: it may send its own logs, and nothing else (even with team mode off)
        p = projects.from_key(token) if path == INGEST else None
        if not p:
            raise HTTPException(401 if path == INGEST else 403,
                                "unknown project key" if path == INGEST else "a project key can only send logs")
        request.state.project = p["name"]
        scope = p["name"].split("/")[0] if p["name"].startswith("@") else None
        rel = p["name"][len(scope) + 1:] if scope else p["name"]
        set_current(User(f"project:{p['name']}", "member", (rel,), scope))
        return
    if not enabled():
        set_current(LOCAL)
        return
    if not path.startswith("/api/") or path in OPEN:
        set_current((from_token(token) if token else None) or ANONYMOUS)
        return
    user = from_token(token) if token else None
    if not user:
        raise HTTPException(401, "Tracebase is in team mode: send `Authorization: Bearer <token>` "
                                 "(run `tracebase login <token>`)")
    from . import workspaces
    wanted = request.headers.get(workspaces.HEADER, "")
    try:
        set_current(workspaces.scoped(user, wanted))
    except HTTPException:
        if path not in ANY_SCOPE:
            raise
        set_current(workspaces.scoped(user, ""))  # e.g. removed from that workspace: say who they are, and where


def require_admin() -> None:
    """An admin of the current scope (the server, or the workspace the request is for)."""
    if not current().is_admin:
        raise HTTPException(403, "admin only")


def require_server_admin() -> None:
    """Server-wide settings and data (members of the server, Flagsmith, privacy tools, log files)."""
    if not current().is_server_admin:
        raise HTTPException(403, "server admins only")


def qualify(name: str) -> str:
    """A short name typed in a workspace ("shop-api") as stored ("@acme/shop-api")."""
    u = current()
    if not u.scope or name.startswith("@"):  # another workspace's name stays as is (and is then refused)
        return name
    return f"{u.scope}/{name}"


def short(name: str) -> str:
    u = current()
    return name[len(u.scope) + 1:] if u.scope and name.startswith(u.scope + "/") else name


def require_repo(repo: str | None) -> None:
    if repo and not can(repo):
        raise HTTPException(404, f"unknown repository: {repo}")
