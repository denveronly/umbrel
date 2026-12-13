import pytest
from fastapi.testclient import TestClient

from app import auth, db

H = {"X-Desk": "1"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    monkeypatch.setenv("DESK_LOGIN", "on")
    # A cheap hash of a test password stands in for the real one chosen at install.
    monkeypatch.setattr(auth, "DEFAULT_HASH", auth.hash_password("first-pass-123", log_n=10))
    auth._fails.clear()
    from app import main
    monkeypatch.setattr(db, "connect", lambda *a, **k: db.conn())
    with TestClient(main.app) as c:
        yield c


def login(c, user="admin", password="first-pass-123"):
    return c.post("/api/login", headers=H, json={"username": user, "password": password})


def test_everything_but_the_login_page_needs_a_session(client):
    assert client.get("/api/overview").status_code == 401
    assert client.get("/api/settings").status_code == 401
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = client.get("/wallet?w=0xabc", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Fwallet%3Fw%3D0xabc"
    assert client.put("/api/settings", headers=H, json={"min_score": 1}).status_code == 401
    assert client.get("/healthz").status_code == 200
    page = client.get("/login")
    assert page.status_code == 200 and "Sign in" in page.text


def test_sign_in_and_out(client):
    assert login(client, password="nope-nope").status_code == 401
    assert login(client, user="root").status_code == 401
    assert "desk_session" not in client.cookies
    r = login(client, user=" Admin ")
    assert r.status_code == 200 and "httponly" in r.headers["set-cookie"].lower()
    assert client.get("/api/overview").status_code == 200
    assert client.get("/").status_code == 200
    assert client.get("/login", follow_redirects=False).status_code == 303   # already signed in
    token = client.cookies["desk_session"]
    assert db.one("SELECT COUNT(*) AS n FROM auth_sessions WHERE token_hash=?", (token,))["n"] == 0  # only a hash is kept
    client.post("/api/logout", headers=H)
    assert client.get("/api/overview").status_code == 401


def test_login_needs_the_page_header(client):
    assert client.post("/api/login", json={"username": "admin", "password": "first-pass-123"}).status_code == 403


def test_too_many_wrong_passwords_lock_out(client):
    for _ in range(auth.MAX_FAILS):
        assert login(client, password="guess").status_code == 401
    r = login(client)
    assert r.status_code == 429 and "Too many" in r.json()["detail"]


def test_old_sessions_run_out(client):
    login(client)
    db.run("UPDATE auth_sessions SET seen_ts = seen_ts - ?", (auth.SESSION_DAYS * 86400 + 5,))
    assert client.get("/api/overview").status_code == 401


def test_change_login_in_settings(client):
    login(client)
    acc = client.get("/api/account").json()
    assert acc == {"enabled": True, "username": "admin", "initial_password": True, "min_password": auth.MIN_PASSWORD}
    other = TestClient(client.app)
    assert login(other).status_code == 200

    bad = client.post("/api/account", headers=H, json={"current": "wrong", "password": "brand-new-pass"})
    assert bad.status_code == 400 and "current password" in bad.json()["detail"]
    short = client.post("/api/account", headers=H, json={"current": "first-pass-123", "password": "short"})
    assert short.status_code == 400
    ok = client.post("/api/account", headers=H, json={"current": "first-pass-123", "username": "denis", "password": "brand-new-pass"})
    assert ok.json() == {"ok": True, "username": "denis"}

    saved = db.kv_get("login")
    assert "brand-new-pass" not in str(saved) and saved["hash"].startswith("scrypt$")
    assert client.get("/api/overview").status_code == 200        # this browser stays signed in
    assert other.get("/api/overview").status_code == 401         # the other one is signed out
    assert client.get("/api/account").json()["initial_password"] is False

    client.post("/api/logout", headers=H)
    assert login(client).status_code == 401
    assert login(client, user="denis", password="brand-new-pass").status_code == 200


def test_the_shipped_hash_is_scrypt_and_not_the_password():
    algo, log_n, salt, digest = auth.DEFAULT_HASH.split("$")
    assert algo == "scrypt" and int(log_n) >= 15 and len(salt) == 32 and len(digest) == 64
