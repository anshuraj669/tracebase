"""Workspaces: open sign-up into a personal workspace, organizations with admins and invited members, and isolation:
no workspace sees another's data, nor the server's, and the server's views never include a workspace's."""
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from tracebase.config import settings

ADMIN = "admin-secret-for-tests"
CLIENT_ID = "123-test.apps.googleusercontent.com"
KEYPAIR = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _h(token, ws=None):
    h = {"Authorization": f"Bearer {token}"}
    if ws:
        h["X-Tracebase-Workspace"] = ws
    return h


@pytest.fixture()
def api(indexed, monkeypatch):
    from tracebase import google_auth, projects
    from tracebase.db import tx
    monkeypatch.setattr(settings, "admin_token", ADMIN)
    monkeypatch.setattr(settings, "enable_scheduler", False)
    monkeypatch.setattr(settings, "google_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "open_signup", True)
    monkeypatch.setattr(google_auth, "_keys",
                        lambda: SimpleNamespace(get_signing_key_from_jwt=lambda t: SimpleNamespace(key=KEYPAIR.public_key())))
    with tx() as c:
        for t in ("sessions", "invites", "members", "workspaces", "users", "projects", "github_repos", "audit"):
            c.execute(f"DELETE FROM {t}")
        for t in ("log_events", "error_groups", "alerts"):
            c.execute(f"DELETE FROM {t} WHERE service LIKE '@%'")
    projects._window.clear()
    from tracebase.main import app
    return TestClient(app)


def sign_in(api, email, name="Someone"):
    t = int(time.time())
    cred = jwt.encode({"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": email, "email": email,
                       "email_verified": True, "iat": t, "exp": t + 600, "name": name}, KEYPAIR, algorithm="RS256",
                      headers={"kid": "k"})
    return api.post("/api/auth/google", json={"credential": cred})


def account(api, email):
    r = sign_in(api, email)
    assert r.status_code == 200, r.text
    tok = r.json()["token"]
    me = api.get("/api/team/me", headers=_h(tok)).json()
    return tok, me


def send_error(api, key, message):
    r = api.post("/api/logs/ingest", json={"events": [{"level": "error", "message": message}]},
                 headers={"X-Tracebase-Key": key})
    assert r.status_code == 200, r.text


# ------------------------------------------------------------------ sign-up
def test_sign_up_gives_a_private_personal_workspace_and_nothing_of_the_server(api):
    assert api.get("/api/auth/config").json()["open_signup"] is True
    tok, me = account(api, "dev@example.com")
    assert me["server"] is False and me["scope"] == "@dev"
    assert me["workspace"]["kind"] == "personal" and [w["role"] for w in me["workspaces"]] == ["admin"]
    # the server's demo repos and logs exist, but not for this account
    assert api.get("/api/code/repos", headers=_h(ADMIN)).json()
    assert api.get("/api/code/repos", headers=_h(tok)).json() == []
    assert api.get("/api/code/search", params={"q": "invoice"}, headers=_h(tok)).json()["results"] == []
    assert api.get("/api/code/grep", params={"pattern": "def"}, headers=_h(tok)).json()["results"] == []
    assert api.get("/api/code/file", params={"repo": "shop-api", "path": "app/Http/Controllers/CheckoutController.php"},
                   headers=_h(tok)).status_code == 404
    assert api.get("/api/logs/groups", headers=_h(tok)).json() == []
    stats = api.get("/api/stats", headers=_h(tok)).json()
    assert stats["repos"] == 0 and stats["open_errors"] == 0
    # server tools stay with the server's admins
    for path in ("/api/team/users", "/api/data/summary", "/api/team/audit"):
        assert api.get(path, headers=_h(tok)).status_code == 403
    assert api.get("/api/team/me", headers=_h(tok, "server")).json()["scope"] == "@dev"  # falls back, no access
    assert api.get("/api/code/repos", headers=_h(tok, "server")).status_code == 403


def test_without_open_sign_up_only_invited_people_get_in(api, monkeypatch):
    monkeypatch.setattr(settings, "open_signup", False)
    assert sign_in(api, "stranger@example.com").status_code == 403
    # an organization admin (who signed up while sign-up was open) invites them: now they can
    monkeypatch.setattr(settings, "open_signup", True)
    alice, _ = account(api, "alice@example.com")
    acme = api.post("/api/workspaces", json={"name": "Acme Inc"}, headers=_h(alice)).json()["slug"]
    monkeypatch.setattr(settings, "open_signup", False)
    assert api.post("/api/workspace/invites", json={"email": "Stranger@Example.com"},
                    headers=_h(alice, acme)).json() == {"invited": "stranger@example.com"}
    tok, me = account(api, "stranger@example.com")
    assert [w["slug"] for w in me["workspaces"]] == [acme]  # no personal workspace without open sign-up
    assert me["scope"] == "@" + acme


# ------------------------------------------------------------------ isolation between workspaces
def test_workspaces_never_see_each_others_projects_logs_or_errors(api):
    a, me_a = account(api, "ana@example.com")
    b, me_b = account(api, "ben@example.com")
    ka = api.post("/api/projects", json={"name": "web", "platform": "browser"}, headers=_h(a)).json()
    kb = api.post("/api/projects", json={"name": "web", "platform": "browser"}, headers=_h(b)).json()  # same name: fine
    assert ka["name"] == "web" and ka["service"] == "@ana/web" and kb["service"] == "@ben/web"
    send_error(api, ka["key"], "TypeError: ana's bug")
    send_error(api, kb["key"], "RangeError: ben's bug")

    def titles(tok, ws=None):
        return [g["title"] for g in api.get("/api/logs/groups", headers=_h(tok, ws)).json()]
    assert titles(a) == ["TypeError: ana's bug"] and titles(b) == ["RangeError: ben's bug"]
    assert [p["name"] for p in api.get("/api/projects", headers=_h(a)).json()] == ["web"]
    # ben can't open ana's error, project or workspace
    gid = api.get("/api/logs/groups", headers=_h(a)).json()[0]["id"]
    assert api.get(f"/api/logs/groups/{gid}", headers=_h(b)).status_code == 404
    assert api.get("/api/logs/events", params={"service": "@ana/web"}, headers=_h(b)).json() == []
    assert api.get("/api/team/me", headers=_h(b, "ana")).json()["scope"] == "@ben"
    assert api.get("/api/logs/groups", headers=_h(b, "ana")).status_code == 403
    # sending logs into someone else's workspace by naming its service is refused
    r = api.post("/api/logs/ingest", params={"service": "@ana/web"}, content=b"2026-11-30 10:00:00 [ERROR] spoof",
                 headers={**_h(b), "content-type": "text/plain"})
    assert r.status_code == 403
    # ...and a plain name lands in ben's own workspace
    r = api.post("/api/logs/ingest", params={"service": "api"}, content=b"2026-11-30 10:00:00 [ERROR] worker died",
                 headers={**_h(b), "content-type": "text/plain"})
    assert r.status_code == 200 and "worker died" in str(titles(b))
    # the server's admin works on the server's data: no workspace's errors or projects in its views
    assert not [g for g in api.get("/api/logs/groups", headers=_h(ADMIN)).json() if g["service"].startswith("@")]
    assert not [p for p in api.get("/api/projects", headers=_h(ADMIN)).json() if p["service"].startswith("@")]
    assert not [s for s in api.get("/api/logs/services", headers=_h(ADMIN)).json() if s["service"].startswith("@")]


# ------------------------------------------------------------------ organizations
def test_an_organization_admin_invites_developers_with_limited_access(api):
    alice, _ = account(api, "alice@example.com")
    bob, _ = account(api, "bob@example.com")
    acme = api.post("/api/workspaces", json={"name": "Acme Inc", "slug": "acme"}, headers=_h(alice)).json()["slug"]
    assert acme == "acme"
    assert api.post("/api/workspaces", json={"name": "Taken", "slug": "acme"}, headers=_h(bob)).status_code == 409
    ws = lambda tok: _h(tok, acme)  # noqa: E731
    keys = {n: api.post("/api/projects", json={"name": n}, headers=ws(alice)).json()["key"] for n in ("web", "billing")}
    send_error(api, keys["web"], "TypeError: cart is undefined")
    send_error(api, keys["billing"], "PaymentError: card declined")

    # bob already has an account: added at once, as a member who only sees "web"
    assert api.post("/api/workspace/invites", json={"email": "bob@example.com", "repos": ["web"]},
                    headers=ws(alice)).json() == {"added": "bob"}
    # carol hasn't signed up: invited as an admin, she joins when she does
    api.post("/api/workspace/invites", json={"email": "carol@example.com", "role": "admin"}, headers=ws(alice))
    info = api.get("/api/workspace", headers=ws(alice)).json()
    assert {m["name"] for m in info["members"]} == {"alice", "bob"} and info["invites"][0]["email"] == "carol@example.com"
    carol, me = account(api, "carol@example.com")
    assert {w["slug"]: w["role"] for w in me["workspaces"]}[acme] == "admin"

    titles = [g["title"] for g in api.get("/api/logs/groups", headers=ws(bob)).json()]
    assert titles == ["TypeError: cart is undefined"]  # not billing
    assert [p["name"] for p in api.get("/api/projects", headers=ws(bob)).json()] == ["web"]
    # members can't change the workspace
    assert api.post("/api/projects", json={"name": "x-app"}, headers=ws(bob)).status_code == 403
    assert api.post("/api/workspace/invites", json={"email": "eve@example.com"}, headers=ws(bob)).status_code == 403
    assert api.post("/api/projects/billing/rotate", headers=ws(bob)).status_code == 403
    assert "members" not in api.get("/api/workspace", headers=ws(bob)).json()
    # carol (admin) gives bob billing too
    assert api.put("/api/workspace/members/bob", json={"role": "member", "repos": ["web", "billing"]},
                   headers=ws(carol)).status_code == 200
    assert len(api.get("/api/logs/groups", headers=ws(bob)).json()) == 2
    # a workspace keeps an admin; people can leave; admins remove
    api.delete("/api/workspace/members/carol", headers=ws(carol))
    assert api.put("/api/workspace/members/alice", json={"role": "member"}, headers=ws(alice)).status_code == 400
    assert api.delete("/api/workspace/members/bob", headers=ws(alice)).status_code == 200
    assert api.get("/api/logs/groups", headers=ws(bob)).status_code == 403
    # personal workspaces can't be left or deleted
    assert api.delete("/api/workspace/members/bob", headers=_h(bob, "bob")).status_code == 400
    assert api.delete("/api/workspace", params={"confirm": "bob"}, headers=_h(bob, "bob")).status_code == 400

    # deleting the organization deletes its data
    assert api.delete("/api/workspace", headers=ws(alice)).status_code == 400  # needs confirm
    assert api.delete("/api/workspace", params={"confirm": acme}, headers=ws(alice)).status_code == 200
    from tracebase.db import row
    assert row("SELECT COUNT(*) n FROM error_groups WHERE service LIKE '@acme/%'")["n"] == 0
    assert row("SELECT COUNT(*) n FROM projects WHERE name LIKE '@acme/%'")["n"] == 0
    assert api.post("/api/logs/ingest", json={"events": [{"message": "x"}]},
                    headers={"X-Tracebase-Key": keys["web"]}).status_code == 401


def test_workspace_admins_cannot_touch_server_settings(api):
    alice, _ = account(api, "alice@example.com")
    for method, path in (("post", "/api/data/wipe"), ("post", "/api/data/prune"), ("post", "/api/logs/collect"),
                         ("delete", "/api/data/repos/shop-api"), ("delete", "/api/data/services/shop-api"),
                         ("post", "/api/team/users")):
        assert getattr(api, method)(path, headers=_h(alice)).status_code in (403, 422), path
    assert api.get("/api/data/export", headers=_h(alice)).status_code == 403


# ------------------------------------------------------------------ GitHub repos inside a workspace
def test_github_repos_connected_in_a_workspace_stay_in_it(api, monkeypatch, tmp_path):
    from test_github import FakeGitHub, _git
    from tracebase import github
    work = tmp_path / "work"
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    (work / "checkout.py").write_text("def apply_coupon(cart, code):\n    return cart.total\n")
    _git("add", ".", cwd=work)
    _git("-c", "user.name=t", "-c", "user.email=t@x", "commit", "-qm", "first", cwd=work)
    (tmp_path / "gh" / "acme").mkdir(parents=True)
    _git("clone", "-q", "--bare", str(work), str(tmp_path / "gh" / "acme" / "shop-api.git"))
    monkeypatch.setattr(settings, "github_client_id", "Iv1.test")
    monkeypatch.setattr(settings, "github_client_secret", "shh")
    monkeypatch.setattr(settings, "public_url", "https://tb.example.com")
    monkeypatch.setattr(type(settings), "github_dir", property(lambda self: tmp_path / "clones"))
    monkeypatch.setattr(github, "GIT_BASE", f"file://{tmp_path / 'gh'}")
    monkeypatch.setattr(github, "_http", FakeGitHub())
    monkeypatch.setattr(github, "background", lambda fn, *args: fn(*args))

    ana, _ = account(api, "ana@example.com")
    ben, _ = account(api, "ben@example.com")
    from urllib.parse import parse_qs, urlparse
    state = parse_qs(urlparse(api.post("/api/github/connect", headers=_h(ana)).json()["url"]).query)["state"][0]
    api.get("/api/auth/github/callback", params={"code": "good-code", "state": state}, follow_redirects=False)
    r = api.post("/api/github/repos", json={"full_name": "acme/shop-api"}, headers=_h(ana))
    assert r.status_code == 200 and r.json()["name"] == "@ana/acme/shop-api" and r.json()["status"] == "ready"
    assert (tmp_path / "clones" / "@ana" / "acme" / "shop-api" / "checkout.py").exists()

    def repos(tok, ws=None):
        return {x["name"] for x in api.get("/api/code/repos", headers=_h(tok, ws)).json()}
    assert "@ana/acme/shop-api" in repos(ana)
    hit = api.get("/api/code/search", params={"q": "apply coupon"}, headers=_h(ana)).json()["results"]
    assert hit and hit[0]["repo"] == "@ana/acme/shop-api"
    # nobody else sees it: not ben, not the server's admin
    assert repos(ben) == set() and not [r for r in repos(ADMIN) if r.startswith("@")]
    assert api.get("/api/code/search", params={"q": "apply coupon"}, headers=_h(ben)).json()["results"] == []
    for tok in (ben, ADMIN):
        assert api.get("/api/code/file", params={"repo": "@ana/acme/shop-api", "path": "checkout.py"},
                       headers=_h(tok)).status_code == 404
    assert api.get("/api/github", headers=_h(ben)).json()["repos"] == []
    assert api.delete("/api/github/repos/acme/shop-api", headers=_h(ben)).status_code == 404
    assert api.delete("/api/github/repos/acme/shop-api", headers=_h(ana)).status_code == 200
    assert not (tmp_path / "clones" / "@ana").exists()  # no empty folders left behind
