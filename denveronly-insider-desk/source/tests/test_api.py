import base64
import json

import pytest
from fastapi.testclient import TestClient

from app import config, db

H = {"X-Desk": "1"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    from app import main
    monkeypatch.setattr(db, "connect", lambda *a, **k: db.conn())   # keep the per-test in-memory DB
    with TestClient(main.app) as c:
        yield c


def test_overview_on_a_fresh_install(client):
    o = client.get("/api/overview").json()
    assert [d["name"] for d in o["desks"]] == ["form4", "congress", "whales", "convergence", "brief"]
    assert o["claude"]["state"] == "setup" and [s["done"] for s in o["setup"]] == [False, False, False]
    assert o["funnel_24h"]["scanned"] == 0 and len(o["days"]) == 14
    assert client.get("/").status_code == 200 and "Insider Desk" in client.get("/").text
    assert client.get("/healthz").json()["ok"] is True


def test_settings_roundtrip_never_returns_secrets(client):
    r = client.put("/api/settings", headers=H, json={"claude_code_oauth_token": "sk-ant-oat01-SECRETSECRETSECRETSECRET9876",
                                                    "discord_webhook_url": "https://discord.com/api/webhooks/1/tokentoken",
                                                    "min_score": "70", "sec_contact": "ops@example.org"})
    assert r.status_code == 200
    body = client.get("/api/settings").text
    assert "SECRETSECRET" not in body and "tokentoken" not in body
    items = {s["key"]: s for s in client.get("/api/settings").json()}
    assert items["claude_code_oauth_token"] == {**items["claude_code_oauth_token"], "is_set": True, "hint": "…9876, 41 characters"}
    assert "value" not in items["claude_code_oauth_token"]
    assert items["min_score"]["value"] == 70 and items["min_score"]["source"] == "dashboard"
    # a blank secret keeps the saved one
    client.put("/api/settings", headers=H, json={"claude_code_oauth_token": ""})
    assert config.get("claude_code_oauth_token").endswith("9876")
    assert [s["done"] for s in client.get("/api/overview").json()["setup"]] == [True, True, True]


def test_bad_values_are_rejected_whole(client):
    r = client.put("/api/settings", headers=H, json={"min_score": 70, "ai_mode": "yolo"})
    assert r.status_code == 400 and "ai_mode" in r.json()["detail"]
    assert config.get("min_score") == 80                      # nothing half-applied
    assert client.put("/api/settings", headers=H, json={"min_score": 500}).status_code == 400
    assert client.put("/api/settings", headers=H, json={"nope": 1}).status_code == 400


def test_changes_need_the_page_header(client):
    assert client.put("/api/settings", json={"min_score": 10}).status_code == 403    # e.g. a form on another site
    assert client.post("/api/desks/form4/run").status_code == 403
    assert client.post("/api/desks/form4/run", headers=H).json() == {"ok": True}
    assert client.post("/api/desks/nope/run", headers=H).status_code == 404


def test_optional_password(client, monkeypatch):
    monkeypatch.setenv("DASH_PASSWORD", "hunter2")
    assert client.get("/api/overview").status_code == 401
    assert client.get("/healthz").status_code == 200
    good = {"Authorization": "Basic " + base64.b64encode(b"me:hunter2").decode()}
    bad = {"Authorization": "Basic " + base64.b64encode(b"me:wrong").decode()}
    assert client.get("/api/overview", headers=good).status_code == 200
    assert client.get("/api/overview", headers=bad).status_code == 401


def test_signals_endpoint_and_discord_url_check(client):
    from app.bots import add_signal
    add_signal("whale_cluster", "w1", ticker=None, title="3 top wallets bought Yes: Q?", url="https://polymarket.com/event/q",
               facts={"wallets": 3, "usd": 9000, "avg_price": 0.5, "outcome": "Yes", "title": "Q?", "span_min": 4, "wallet_names": ["a"]},
               event_ts=db.now())
    data = client.get("/api/signals").json()
    assert data["total"] == 1 and data["items"][0]["brief"][0].startswith("🐋")
    assert data["items"][0]["max"]["wallets"] == 40
    assert client.get("/api/signals?kind=insider_buy").json()["total"] == 0
    config.set_many({"discord_webhook_url": "https://example.com/not-discord"})
    r = client.post("/api/test/discord", headers=H)
    assert r.status_code == 502 and "doesn't look like" in r.json()["detail"] and "example.com" not in r.json()["detail"]


def test_version_file_matches_the_app_version():
    """The image tag comes from VERSION; the dashboard shows app.__version__. Keep them equal."""
    import pathlib
    import app
    version = (pathlib.Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()
    assert version == app.__version__


GOOD = "sk-ant-oat01-" + "Ab3_dEf-9hIj" * 7 + "wAA"


def test_token_pasted_from_a_wrapped_terminal_is_repaired(client):
    """Copying from a phone terminal puts line breaks or spaces inside the token."""
    wrapped = GOOD[:40] + "\n  " + GOOD[40:80] + " \r\n" + GOOD[80:] + "\n"
    assert config.clean_token(wrapped) == GOOD
    assert config.clean_token(f"export CLAUDE_CODE_OAUTH_TOKEN='{GOOD}'") == GOOD
    r = client.put("/api/settings", headers=H, json={"claude_code_oauth_token": wrapped})
    assert r.status_code == 200 and config.get("claude_code_oauth_token") == GOOD
    # a broken token saved by version 1.0.0 is repaired when it is read
    db.run("UPDATE settings SET value=? WHERE key='claude_code_oauth_token'", (json.dumps(GOOD[:50] + " " + GOOD[50:]),))
    assert config.get("claude_code_oauth_token") == GOOD


@pytest.mark.parametrize("pasted,says", [
    ("sk-ant-api03-" + "x" * 90, "API key"),
    ("Xy12AbCdEfGh#StAtE99", "not a subscription token"),
    (GOOD + " Store this token securely. You will not see it again.", "extra text"),
    ("sk-ant-oat01-short", "cut short"),
])
def test_wrong_pastes_are_refused_with_a_reason(client, pasted, says):
    r = client.put("/api/settings", headers=H, json={"claude_code_oauth_token": pasted})
    assert r.status_code == 400 and says in r.json()["detail"]
    assert pasted[:20] not in r.json()["detail"]          # never echo what was pasted
    assert config.get("claude_code_oauth_token") == ""


def test_test_claude_without_a_token_says_so(client):
    r = client.post("/api/test/claude", headers=H)
    assert r.status_code == 502 and "No subscription token is saved yet" in r.json()["detail"]


def test_work_that_failed_for_setup_reasons_is_requeued_once_after_the_update():
    from app import main
    now = db.now()
    db.run("INSERT INTO congress_filings(chamber,doc_id,member,url,status,attempts,created_ts) "
           "VALUES('house','20037940','Member','https://example.org/x.pdf','failed',3,?)", (now,))
    main._retry_after_setup_fix()
    row = db.one("SELECT status, attempts FROM congress_filings WHERE doc_id='20037940'")
    assert (row["status"], row["attempts"]) == ("pending", 0)
    db.run("UPDATE congress_filings SET status='failed', attempts=3")
    main._retry_after_setup_fix()                               # only once per install
    assert db.one("SELECT status FROM congress_filings WHERE doc_id='20037940'")["status"] == "failed"
