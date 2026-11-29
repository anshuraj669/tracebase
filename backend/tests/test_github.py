"""Continue with GitHub, and connecting GitHub repositories (a fake GitHub API, real git against local repos)."""
import subprocess
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from tracebase.config import settings

ADMIN = "admin-secret-for-tests"


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _git(*args, cwd=None):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture()
def remote(tmp_path):
    """A bare repo standing in for github.com/acme/shop-api."""
    work = tmp_path / "work"
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    (work / "checkout.py").write_text("def apply_coupon(cart, code):\n    return cart.total - lookup(code)\n")
    _git("add", ".", cwd=work)
    _git("-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "first", cwd=work)
    (tmp_path / "gh" / "acme").mkdir(parents=True)
    _git("clone", "-q", "--bare", str(work), str(tmp_path / "gh" / "acme" / "shop-api.git"))
    _git("remote", "add", "origin", str(tmp_path / "gh" / "acme" / "shop-api.git"), cwd=work)
    return work


class FakeGitHub:
    """Answers the few GitHub calls Tracebase makes."""

    def __init__(self):
        self.emails = [{"email": "Priya@Example.com", "verified": True, "primary": True}]
        self.scope = "read:user,user:email,repo"
        self.calls = []

    def __call__(self, method, url, token=None, **kw):
        self.calls.append((method, url, token))
        req = httpx.Request(method, url)
        if url.endswith("/login/oauth/access_token"):
            if kw["data"]["code"] != "good-code":
                return httpx.Response(200, json={"error_description": "The code passed is incorrect or expired."},
                                      request=req)
            return httpx.Response(200, json={"access_token": "gho_secret", "scope": self.scope}, request=req)
        path = urlparse(url).path
        if token is None and method == "GET":  # no account: only public repos can be read
            if path == "/repos/octo/public-lib":
                return httpx.Response(200, json={"full_name": "octo/public-lib", "default_branch": "main",
                                                 "private": False, "html_url": "https://github.com/octo/public-lib"},
                                      request=req)
            return httpx.Response(404, json={}, request=req)
        if token == "github_pat_" + "a" * 30:  # a read-only token the developer made on GitHub
            token = "gho_secret"
        assert token == "gho_secret" or method == "DELETE"
        if path == "/user":
            return httpx.Response(200, json={"login": "priya-gh", "id": 7, "name": "Priya"}, request=req)
        if path == "/user/emails":
            return httpx.Response(200, json=self.emails, request=req)
        if path == "/user/repos":
            return httpx.Response(200, json=[{"full_name": "acme/shop-api", "private": True, "html_url": "https://github.com/acme/shop-api",
                                              "description": "shop", "language": "Python", "pushed_at": "2026-11-29T10:00:00Z"}],
                                  request=req)
        if path == "/repos/acme/shop-api":
            return httpx.Response(200, json={"full_name": "acme/shop-api", "default_branch": "main", "private": True,
                                             "html_url": "https://github.com/acme/shop-api"}, request=req)
        if path.startswith("/applications/"):
            return httpx.Response(204, request=req)
        return httpx.Response(404, json={}, request=req)


@pytest.fixture()
def gh(indexed, monkeypatch, tmp_path, remote):
    from tracebase import github, projects
    from tracebase.db import tx
    monkeypatch.setattr(settings, "admin_token", ADMIN)
    monkeypatch.setattr(settings, "enable_scheduler", False)
    monkeypatch.setattr(settings, "github_client_id", "Iv1.test")
    monkeypatch.setattr(settings, "github_client_secret", "shh")
    monkeypatch.setattr(settings, "public_url", "https://tb.example.com")
    monkeypatch.setattr(type(settings), "github_dir", property(lambda self: tmp_path / "clones"))
    monkeypatch.setattr(github, "GIT_BASE", f"file://{tmp_path / 'gh'}")
    fake = FakeGitHub()
    monkeypatch.setattr(github, "_http", fake)
    # sync in the request, so the test sees the result (normally a background thread)
    monkeypatch.setattr(github, "background", lambda fn, *args: fn(*args))
    with tx() as c:
        for t in ("sessions", "users", "github_accounts", "github_repos", "audit"):
            c.execute(f"DELETE FROM {t}")
    projects._window.clear()
    from tracebase.main import app
    return TestClient(app), fake


def _start(client, url, headers=None):
    """Begin the OAuth flow and return the state GitHub would hand back."""
    r = client.get(url, headers=headers) if url.endswith("start") else client.post(url, headers=headers)
    assert r.status_code == 200, r.text
    q = parse_qs(urlparse(r.json()["url"]).query)
    assert q["redirect_uri"] == ["https://tb.example.com/api/auth/github/callback"] and q["client_id"] == ["Iv1.test"]
    return q["state"][0], q["scope"][0]


def _fragment(r):
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("/#")
    path, _, query = loc[2:].partition("?")
    return path, {k: v[0] for k, v in parse_qs(query).items()}


# ------------------------------------------------------------------ sign-in
def test_github_sign_in_for_invited_members_only(gh):
    client, fake = gh
    assert client.get("/api/auth/config").json()["github"] is True
    # not invited yet
    state, scope = _start(client, "/api/auth/github/start")
    assert "repo" not in scope.split()  # signing in never asks for code access
    path, q = _fragment(client.get("/api/auth/github/callback", params={"code": "good-code", "state": state},
                                   follow_redirects=False))
    assert path == "signin" and "invited" in q["error"] and "code" not in q
    # invited by the email GitHub has verified
    client.post("/api/team/users", json={"name": "priya", "repos": ["github/acme/*"], "email": "priya@example.com"},
                headers=_h(ADMIN))
    state, _ = _start(client, "/api/auth/github/start")
    path, q = _fragment(client.get("/api/auth/github/callback", params={"code": "good-code", "state": state},
                                   follow_redirects=False))
    assert path == "signin" and q["code"]
    got = client.post("/api/auth/github/exchange", json={"code": q["code"]}).json()
    assert got["name"] == "priya" and got["token"].startswith("tbs_")
    assert client.get("/api/team/me", headers=_h(got["token"])).json()["repos"] == ["github/acme/*"]
    # the one-time code and the state can't be used twice
    assert client.post("/api/auth/github/exchange", json={"code": q["code"]}).status_code == 401
    path, q = _fragment(client.get("/api/auth/github/callback", params={"code": "good-code", "state": state},
                                   follow_redirects=False))
    assert "expired" in q["error"]


def test_unverified_emails_and_bad_codes_are_refused(gh):
    client, fake = gh
    client.post("/api/team/users", json={"name": "priya", "email": "priya@example.com"}, headers=_h(ADMIN))
    fake.emails = [{"email": "priya@example.com", "verified": False, "primary": True}]
    state, _ = _start(client, "/api/auth/github/start")
    _, q = _fragment(client.get("/api/auth/github/callback", params={"code": "good-code", "state": state},
                                follow_redirects=False))
    assert "error" in q
    state, _ = _start(client, "/api/auth/github/start")
    _, q = _fragment(client.get("/api/auth/github/callback", params={"code": "stolen", "state": state},
                                follow_redirects=False))
    assert "incorrect" in q["error"]
    _, q = _fragment(client.get("/api/auth/github/callback", params={"code": "good-code", "state": "forged"},
                                follow_redirects=False))
    assert "expired" in q["error"]


def test_github_is_off_without_settings(gh, monkeypatch):
    client, _ = gh
    monkeypatch.setattr(settings, "github_client_secret", "")
    assert client.get("/api/auth/config").json()["github"] is False
    assert client.get("/api/auth/github/start").status_code == 404


# ------------------------------------------------------------------ connecting repositories
def _connect_admin(client):
    state, scope = _start(client, "/api/github/connect", _h(ADMIN))
    assert "repo" in scope.split()
    path, q = _fragment(client.get("/api/auth/github/callback", params={"code": "good-code", "state": state},
                                   follow_redirects=False))
    assert path == "repos" and q == {"github": "connected"}


def test_connect_github_clone_index_sync_and_remove(gh, remote):
    client, fake = gh
    _connect_admin(client)
    st = client.get("/api/github", headers=_h(ADMIN)).json()
    assert st["account"]["login"] == "priya-gh" and "token" not in st["account"]
    assert client.get("/api/github/available", headers=_h(ADMIN)).json()[0]["full_name"] == "acme/shop-api"

    r = client.post("/api/github/repos", json={"full_name": "https://github.com/acme/shop-api"}, headers=_h(ADMIN))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ready" and r.json()["name"] == "github/acme/shop-api"
    clone = settings.github_dir / "acme" / "shop-api"
    assert (clone / "checkout.py").exists()
    assert "gho_secret" not in (clone / ".git" / "config").read_text()  # the token is never stored in the clone
    # indexed and searchable like any repo
    repos = {x["name"] for x in client.get("/api/code/repos", headers=_h(ADMIN)).json()}
    assert "github/acme/shop-api" in repos
    f = client.get("/api/code/file", params={"repo": "github/acme/shop-api", "path": "checkout.py"}, headers=_h(ADMIN))
    assert f.status_code == 200 and "apply_coupon" in f.text
    assert client.post("/api/github/repos", json={"full_name": "acme/shop-api"}, headers=_h(ADMIN)).status_code == 409

    # a new commit on GitHub arrives with the next sync
    (remote / "refund.py").write_text("def refund(order):\n    return order.total\n")
    _git("add", ".", cwd=remote)
    _git("-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "refunds", cwd=remote)
    _git("push", "-q", "origin", "main", cwd=remote)
    assert client.post("/api/github/repos/acme/shop-api/sync", headers=_h(ADMIN)).status_code == 200
    tree = {x["path"] for x in client.get("/api/code/tree", params={"repo": "github/acme/shop-api"}, headers=_h(ADMIN)).json()}
    assert tree == {"checkout.py", "refund.py"}
    hist = client.get("/api/code/history", params={"repo": "github/acme/shop-api", "path": "refund.py"}, headers=_h(ADMIN))
    assert hist.status_code == 200 and "refunds" in hist.text

    # disconnect: the clone and its index go
    assert client.delete("/api/github/repos/acme/shop-api", headers=_h(ADMIN)).status_code == 200
    assert not clone.exists()
    assert "github/acme/shop-api" not in {x["name"] for x in client.get("/api/code/repos", headers=_h(ADMIN)).json()}


def test_members_cant_connect_and_only_see_allowed_github_repos(gh):
    client, fake = gh
    _connect_admin(client)
    client.post("/api/github/repos", json={"full_name": "acme/shop-api"}, headers=_h(ADMIN))
    ravi = client.post("/api/team/users", json={"name": "ravi", "repos": ["other/*"]}, headers=_h(ADMIN)).json()["token"]
    priya = client.post("/api/team/users", json={"name": "priya", "repos": ["github/acme/*"]}, headers=_h(ADMIN)).json()["token"]
    for method, url in (("post", "/api/github/connect"), ("get", "/api/github/available"),
                        ("post", "/api/github/repos/acme/shop-api/sync"), ("delete", "/api/github/repos/acme/shop-api")):
        assert getattr(client, method)(url, headers=_h(ravi)).status_code == 403
    assert client.get("/api/github", headers=_h(ravi)).json()["repos"] == []
    assert [r["name"] for r in client.get("/api/github", headers=_h(priya)).json()["repos"]] == ["github/acme/shop-api"]
    assert client.get("/api/code/file", params={"repo": "github/acme/shop-api", "path": "checkout.py"},
                      headers=_h(ravi)).status_code == 404


def test_a_bad_name_or_missing_grant_is_refused(gh):
    client, fake = gh
    assert client.post("/api/github/repos", json={"full_name": "acme/shop-api"}, headers=_h(ADMIN)).status_code == 400
    fake.scope = "read:user,user:email"  # the admin unticked repo access on GitHub
    state, _ = _start(client, "/api/github/connect", _h(ADMIN))
    _, q = _fragment(client.get("/api/auth/github/callback", params={"code": "good-code", "state": state},
                                follow_redirects=False))
    assert "repositories" in q["error"]
    fake.scope = "read:user,user:email,repo"
    _connect_admin(client)
    for bad in ("../../etc", "acme", "acme/shop api", "-x/y"):
        assert client.post("/api/github/repos", json={"full_name": bad}, headers=_h(ADMIN)).status_code == 400
    client.delete("/api/github/account", headers=_h(ADMIN))
    assert client.get("/api/github", headers=_h(ADMIN)).json()["account"] is None
    assert any(m == "DELETE" for m, *_ in fake.calls)  # asked GitHub to revoke the token


# ------------------------------------------------------------------ no OAuth App needed to connect repos
def test_public_repos_need_no_account_and_tokens_work_without_an_oauth_app(gh, monkeypatch, tmp_path):
    client, fake = gh
    monkeypatch.setattr(settings, "github_client_secret", "")  # the server has no GitHub OAuth App
    st = client.get("/api/github", headers=_h(ADMIN)).json()
    assert st["oauth"] is False and st["admin"] is True and "personal-access-tokens/new" in st["token_url"]
    assert client.post("/api/github/connect", headers=_h(ADMIN)).status_code == 404
    # a public repo: just its URL
    work = tmp_path / "pub"
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    (work / "lib.py").write_text("def slugify(text):\n    return text.lower()\n")
    _git("add", ".", cwd=work)
    _git("-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "first", cwd=work)
    (tmp_path / "gh" / "octo").mkdir(parents=True)
    _git("clone", "-q", "--bare", str(work), str(tmp_path / "gh" / "octo" / "public-lib.git"))
    r = client.post("/api/github/repos", json={"full_name": "https://github.com/octo/public-lib"}, headers=_h(ADMIN))
    assert r.status_code == 200 and r.json()["status"] == "ready", r.text
    # a private one without an account explains what to do
    r = client.post("/api/github/repos", json={"full_name": "acme/shop-api"}, headers=_h(ADMIN))
    assert r.status_code == 400 and "private" in r.json()["detail"] and "connect" in r.json()["detail"]
    # a token made on GitHub: checked, stored, and then private repos work
    assert client.post("/api/github/token", json={"token": "hunter2"}, headers=_h(ADMIN)).status_code == 400
    acct = client.post("/api/github/token", json={"token": "github_pat_" + "a" * 30}, headers=_h(ADMIN)).json()
    assert acct["login"] == "priya-gh" and acct["scope"] == "token" and "token" not in acct
    r = client.post("/api/github/repos", json={"full_name": "acme/shop-api"}, headers=_h(ADMIN))
    assert r.status_code == 200 and r.json()["status"] == "ready"
    assert [x["full_name"] for x in client.get("/api/github/available", headers=_h(ADMIN)).json()] == ["acme/shop-api"]
    # forgetting a pasted token doesn't call GitHub's OAuth revoke endpoint (there is no app)
    n = len(fake.calls)
    client.delete("/api/github/account", headers=_h(ADMIN))
    assert len(fake.calls) == n
