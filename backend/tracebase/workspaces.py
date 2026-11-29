"""Workspaces: personal and organization spaces on one Tracebase server.

- Anyone may sign up with Google or GitHub when TRACEBASE_OPEN_SIGNUP is on: they get a private **personal**
  workspace, where they're the admin.
- Anyone can create an **organization** workspace, become its admin and invite developers by email, as admins or as
  members limited to some repos and services ("shop-api", "acme/*").
- A workspace's repos, projects, logs and errors are named "@<slug>/..." and every read goes through the scope
  checks in team.py, so workspaces never see each other's data, nor the server's own (the repos folder and its log
  files, which stay with the server's admins and members as before).

The browser picks the workspace for each request with the X-Tracebase-Workspace header.
"""
from __future__ import annotations

import json
import re
import shutil

from fastapi import HTTPException

from . import team
from .config import settings
from .db import row, rows, tx

SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$")   # no "_" or "%": slugs are used in LIKE patterns
RESERVED = {"server", "admin", "api", "github", "settings", "new", "none", "tracebase", "www", "help", "docs"}
MAX_ORGS_PER_USER = 10
HEADER = "x-tracebase-workspace"
NONE = "@~"   # scope of a signed-in user with no workspace: sees nothing


def _clean_slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", (text or "").lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:40].strip("-")
    return s if len(s) >= 2 else (s + "-ws" if s else "workspace")


def free_slug(text: str) -> str:
    base, n = _clean_slug(text), 1
    slug = base if base not in RESERVED else f"{base}-ws"
    while row("SELECT 1 FROM workspaces WHERE slug=?", (slug,)):
        n += 1
        slug = f"{base}-{n}"
    return slug


def create(name: str, owner: str, kind: str = "org", slug: str | None = None) -> dict:
    name = (name or "").strip()
    if not 2 <= len(name) <= 60:
        raise ValueError("give the workspace a name (2-60 characters)")
    if kind == "org":
        n = row("SELECT COUNT(*) n FROM workspaces WHERE created_by=? AND kind='org'", (owner,))["n"]
        if n >= MAX_ORGS_PER_USER:
            raise ValueError(f"you can create up to {MAX_ORGS_PER_USER} organizations")
    slug = (slug or "").strip().lower() or free_slug(name)
    if not SLUG.match(slug) or slug in RESERVED:
        raise ValueError("the workspace address may use lowercase letters, digits and '-'")
    with tx() as c:
        if c.execute("SELECT 1 FROM workspaces WHERE slug=?", (slug,)).fetchone():
            raise FileExistsError(slug)
        c.execute("INSERT INTO workspaces(slug, name, kind, created_by) VALUES(?,?,?,?)", (slug, name, kind, owner))
        c.execute("INSERT INTO members(workspace, user_name, role, repos) VALUES(?,?,'admin','[\"*\"]')", (slug, owner))
    return get(slug)


def get(slug: str) -> dict | None:
    return row("SELECT slug, name, kind, created_by, created_at FROM workspaces WHERE slug=?", (slug,))


def for_user(user: str) -> list[dict]:
    return rows("SELECT w.slug, w.name, w.kind, m.role FROM members m JOIN workspaces w ON w.slug=m.workspace "
                "WHERE m.user_name=? ORDER BY w.kind='org', w.name", (user,))


def membership(slug: str, user: str) -> dict | None:
    m = row("SELECT role, repos FROM members WHERE workspace=? AND user_name=?", (slug, user))
    if m:
        m["repos"] = json.loads(m["repos"] or '["*"]')
    return m


def has_server_access(u: team.User) -> bool:
    return u.is_admin or bool(u.patterns)


# ------------------------------------------------------------------ which scope a request runs in
def scoped(base: team.User, requested: str) -> team.User:
    """The user as seen in the requested workspace ("@acme", "acme"), or in their default scope: the server for
    server admins and members, otherwise their first workspace (personal first)."""
    requested = (requested or "").strip().lstrip("@").lower()
    if requested in ("", "server"):
        if requested == "server" or has_server_access(base):
            if not has_server_access(base):
                raise HTTPException(403, "you don't have access to this server's own repos and logs")
            return base
        mine = for_user(base.name)
        if not mine:
            return team.User(base.name, "member", (), NONE)
        requested = mine[0]["slug"]
    m = membership(requested, base.name)
    if not m:
        raise HTTPException(403, f"you're not a member of the workspace {requested}")
    return team.User(base.name, m["role"], tuple(m["repos"]), "@" + requested)


# ------------------------------------------------------------------ sign-up and invitations
def _user_name(email: str) -> str:
    base = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in email.split("@")[0].lower())[:40] or "user"
    name, n = base, 1
    while row("SELECT 1 FROM users WHERE name=?", (name,)):
        n += 1
        name = f"{base}{n}"
    return name


def sign_up(email: str, display: str | None = None) -> dict:
    """A new account with no access to the server's data, its personal workspace, and its pending invitations."""
    name = _user_name(email)
    team.add_user(name, [], "member", email)
    with tx() as c:  # signed-up accounts have no server access at all (not even "*")
        c.execute("UPDATE users SET repos='[]' WHERE name=?", (name,))
    if settings.open_signup:
        create(f"{(display or name).strip()[:40]}'s workspace", name, "personal", free_slug(name))
    accept_invites(name, email)
    return {"name": name, "role": "member"}


def accept_invites(user: str, email: str) -> int:
    inv = rows("SELECT workspace, role, repos FROM invites WHERE lower(email)=?", (email.lower(),))
    with tx() as c:
        for i in inv:
            c.execute("INSERT OR IGNORE INTO members(workspace, user_name, role, repos) VALUES(?,?,?,?)",
                      (i["workspace"], user, i["role"], i["repos"]))
        c.execute("DELETE FROM invites WHERE lower(email)=?", (email.lower(),))
    return len(inv)


def invited(email: str) -> bool:
    return bool(row("SELECT 1 FROM invites WHERE lower(email)=?", (email.lower(),)))


# ------------------------------------------------------------------ managing a workspace (its admins)
def _check(role: str, repos: list[str]) -> str:
    if role not in ("admin", "member"):
        raise ValueError("role must be admin or member")
    return json.dumps([r.strip() for r in repos if r.strip()] or ["*"])


def members(slug: str) -> dict:
    ms = rows("SELECT m.user_name name, m.role, m.repos, u.email, m.added_at, u.last_seen FROM members m "
              "JOIN users u ON u.name=m.user_name WHERE m.workspace=? ORDER BY m.role, m.user_name", (slug,))
    for m in ms:
        m["repos"] = json.loads(m["repos"] or '["*"]')
    inv = rows("SELECT email, role, repos, invited_by, created_at FROM invites WHERE workspace=? ORDER BY email",
               (slug,))
    for i in inv:
        i["repos"] = json.loads(i["repos"] or '["*"]')
    return {"members": ms, "invites": inv}


def invite(slug: str, email: str, role: str, repos: list[str], by: str) -> dict:
    email = team._clean_email(email)
    if not email:
        raise ValueError("an email address is needed")
    spec = _check(role, repos)
    u = row("SELECT name FROM users WHERE lower(email)=?", (email,))
    with tx() as c:
        if u:  # already has an account: they're in right away
            if c.execute("SELECT 1 FROM members WHERE workspace=? AND user_name=?", (slug, u["name"])).fetchone():
                raise FileExistsError(f"{email} is already a member")
            c.execute("INSERT INTO members(workspace, user_name, role, repos) VALUES(?,?,?,?)",
                      (slug, u["name"], role, spec))
            return {"added": u["name"]}
        c.execute("INSERT INTO invites(workspace, email, role, repos, invited_by) VALUES(?,?,?,?,?)"
                  " ON CONFLICT(workspace, email) DO UPDATE SET role=excluded.role, repos=excluded.repos",
                  (slug, email, role, spec, by))
    return {"invited": email}


def cancel_invite(slug: str, email: str) -> None:
    with tx() as c:
        if c.execute("DELETE FROM invites WHERE workspace=? AND lower(email)=?", (slug, email.lower())).rowcount == 0:
            raise KeyError(email)


def _admins(c, slug: str) -> int:
    return c.execute("SELECT COUNT(*) FROM members WHERE workspace=? AND role='admin'", (slug,)).fetchone()[0]


def set_member(slug: str, user: str, role: str, repos: list[str]) -> None:
    spec = _check(role, repos)
    with tx() as c:
        cur = c.execute("SELECT role FROM members WHERE workspace=? AND user_name=?", (slug, user)).fetchone()
        if not cur:
            raise KeyError(user)
        if cur[0] == "admin" and role != "admin" and _admins(c, slug) <= 1:
            raise ValueError("a workspace needs at least one admin")
        c.execute("UPDATE members SET role=?, repos=? WHERE workspace=? AND user_name=?", (role, spec, slug, user))


def remove_member(slug: str, user: str) -> None:
    w = get(slug)
    with tx() as c:
        cur = c.execute("SELECT role FROM members WHERE workspace=? AND user_name=?", (slug, user)).fetchone()
        if not cur:
            raise KeyError(user)
        if w and w["kind"] == "personal" and w["created_by"] == user:
            raise ValueError("you can't leave your personal workspace")
        if cur[0] == "admin" and _admins(c, slug) <= 1:
            raise ValueError("a workspace needs at least one admin: make someone else admin first")
        c.execute("DELETE FROM members WHERE workspace=? AND user_name=?", (slug, user))


def rename(slug: str, name: str) -> None:
    name = (name or "").strip()
    if not 2 <= len(name) <= 60:
        raise ValueError("give the workspace a name (2-60 characters)")
    with tx() as c:
        c.execute("UPDATE workspaces SET name=? WHERE slug=?", (name, slug))


def delete(slug: str) -> dict:
    """An organization and everything in it: code index, clones, projects, logs, errors and alerts."""
    from .code import indexer
    from .embeddings import vector_index
    from .privacy import _delete_repo_rows
    w = get(slug)
    if not w:
        raise KeyError(slug)
    if w["kind"] != "org":
        raise ValueError("a personal workspace can't be deleted")
    prefix = f"@{slug}"
    like = prefix + "/%"
    out = {}
    with indexer.lock():
        with tx() as c:
            out["code"] = _delete_repo_rows(c, prefix)
            out["log_events"] = c.execute("DELETE FROM log_events WHERE service LIKE ?", (like,)).rowcount
            out["error_groups"] = c.execute("DELETE FROM error_groups WHERE service LIKE ?", (like,)).rowcount
            out["alerts"] = c.execute("DELETE FROM alerts WHERE service LIKE ?", (like,)).rowcount
            out["projects"] = c.execute("DELETE FROM projects WHERE name LIKE ?", (like,)).rowcount
            c.execute("DELETE FROM github_repos WHERE workspace=?", (prefix,))
            c.execute("DELETE FROM invites WHERE workspace=?", (slug,))
            c.execute("DELETE FROM members WHERE workspace=?", (slug,))
            c.execute("DELETE FROM workspaces WHERE slug=?", (slug,))
    shutil.rmtree(settings.github_dir / prefix, ignore_errors=True)
    vector_index.mark_dirty()
    return out
