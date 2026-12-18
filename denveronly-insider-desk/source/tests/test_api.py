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
    assert [d["name"] for d in o["desks"]] == ["form4", "congress", "whales", "hyper", "chain", "rank", "copy", "predict", "convergence", "brief", "results"]
    assert o["claude"]["state"] == "setup" and [s["done"] for s in o["setup"]] == [False, False, False]
    assert o["funnel_24h"]["scanned"] == 0 and len(o["days"]) == 14
    assert client.get("/").status_code == 200 and "Insider Desk" in client.get("/").text
    assert client.get("/healthz").json()["ok"] is True


def test_settings_roundtrip_never_returns_secrets(client):
    r = client.put("/api/settings", headers=H, json={"claude_code_oauth_token": "sk-ant-oat01-SECRETSECRETSECRETSECRET9876",
                                                    "telegram_bot_token": "bot123456789:AAEtokentoken" + "Q" * 30,
                                                    "telegram_chat_id": " 424242 ",
                                                    "min_score": "70", "sec_contact": "ops@example.org"})
    assert r.status_code == 200
    body = client.get("/api/settings").text
    assert "SECRETSECRET" not in body and "tokentoken" not in body
    assert config.get("telegram_bot_token").startswith("123456789:AAE") and config.get("telegram_chat_id") == "424242"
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


def test_signals_endpoint(client):
    from app.bots import add_signal
    add_signal("whale_cluster", "w1", ticker=None, title="3 top wallets bought Yes: Q?", url="https://polymarket.com/event/q",
               facts={"wallets": 3, "usd": 9000, "avg_price": 0.5, "outcome": "Yes", "title": "Q?", "span_min": 4, "wallet_names": ["a"]},
               event_ts=db.now())
    data = client.get("/api/signals").json()
    assert data["total"] == 1 and data["items"][0]["brief"][0].startswith("🐋")
    assert data["items"][0]["max"]["wallets"] == 40 and data["items"][0]["max"]["liked"] == 5
    assert data["items"][0]["result"] == "pending" and data["items"][0]["liked_before"] == []
    assert client.get("/api/signals?kind=insider_buy").json()["total"] == 0


@pytest.mark.parametrize("pasted", ["not-a-token", "12345:short", "https://discord.com/api/webhooks/1/x"])
def test_bad_telegram_tokens_are_refused(client, pasted):
    r = client.put("/api/settings", headers=H, json={"telegram_bot_token": pasted})
    assert r.status_code == 400 and "Telegram bot token" in r.json()["detail"]
    assert client.put("/api/settings", headers=H, json={"telegram_chat_id": "my chat"}).status_code == 400


TG_TOKEN = "123456789:AAE" + "z" * 32


def test_test_telegram_finds_the_chat_saves_it_and_sends(client, monkeypatch):
    from app import net
    calls = []

    class R:
        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    async def fake_request(method, url, **kw):
        calls.append((url, kw.get("json")))
        if url.endswith("/getMe"):
            return R({"ok": True, "result": {"id": 9, "is_bot": True, "username": "desk_bot"}})
        if url.endswith("/getWebhookInfo"):
            return R({"ok": True, "result": {"url": ""}})
        if url.endswith("/getUpdates"):
            return R({"ok": True, "result": [
                {"update_id": 1, "message": {"chat": {"id": 111, "type": "private", "first_name": "Old"}}},
                {"update_id": 2, "message": {"chat": {"id": 222, "type": "private", "first_name": "Denis"}}}]})
        return R({"ok": True, "result": {"message_id": 5}})

    monkeypatch.setattr(net, "request", fake_request)
    config.set_many({"telegram_bot_token": TG_TOKEN})
    r = client.post("/api/test/telegram", headers=H)
    assert r.status_code == 200 and r.json()["chat"] == {"id": "222", "name": "Denis", "type": "private", "bot": "@desk_bot"}
    assert config.get("telegram_chat_id") == "222"
    url, payload = calls[-1]
    assert url == f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    assert payload["chat_id"] == "222" and payload["parse_mode"] == "HTML" and "<b>Insider Desk</b>" in payload["text"]
    # with the chat saved, the next test just sends
    calls.clear()
    assert client.post("/api/test/telegram", headers=H).json()["chat"] is None and len(calls) == 1


def test_telegram_errors_never_show_the_token(client, monkeypatch):
    from app import net

    async def refused(method, url, **kw):
        raise net.Blocked(401, url, '{"ok":false,"error_code":401,"description":"Unauthorized"}')

    monkeypatch.setattr(net, "request", refused)
    config.set_many({"telegram_bot_token": TG_TOKEN, "telegram_chat_id": "222"})
    r = client.post("/api/test/telegram", headers=H)
    assert r.status_code == 502 and "rejected the bot token" in r.json()["detail"]
    assert TG_TOKEN.split(":")[1] not in r.text and "123456789" not in r.text
    config.set_many({"telegram_bot_token": None})
    r = client.post("/api/test/telegram", headers=H)
    assert r.status_code == 502 and "no Telegram bot token" in r.json()["detail"]


def test_brief_html_escapes_third_party_text():
    from app.bots import brief
    out = brief.to_html("**WHO** <b>Evil</b> & co **x** <https://www.sec.gov/a?b=1&c=2>")
    assert out.startswith("<b>WHO</b> &lt;b&gt;Evil&lt;/b&gt; &amp; co <b>x</b> ")
    assert out.endswith('<a href="https://www.sec.gov/a?b=1&amp;c=2">open the source</a>')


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


def _fake_bot(monkeypatch, updates, webhook=""):
    from app import net
    seen = []

    class R:
        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    async def fake_request(method, url, **kw):
        seen.append((url.rsplit("/", 1)[1], kw))
        name = url.rsplit("/", 1)[1]
        if name == "getMe":
            return R({"ok": True, "result": {"username": "desk_bot"}})
        if name == "getWebhookInfo":
            return R({"ok": True, "result": {"url": webhook}})
        if name == "getUpdates":
            return R({"ok": True, "result": updates})
        return R({"ok": True, "result": {}})

    monkeypatch.setattr(net, "request", fake_request)
    config.set_many({"telegram_bot_token": TG_TOKEN})
    return seen


def test_find_chat_listens_and_names_the_bot_when_nothing_came(client, monkeypatch):
    seen = _fake_bot(monkeypatch, [])
    r = client.post("/api/test/telegram", headers=H)
    assert r.status_code == 502 and "@desk_bot got no message" in r.json()["detail"] and "@userinfobot" in r.json()["detail"]
    name, kw = seen[2]
    assert name == "getUpdates" and kw["json"]["timeout"] == 25 and kw["timeout"] > 25
    assert "allowed_updates" not in kw["json"] and config.get("telegram_chat_id") == ""


def test_find_chat_reads_any_kind_of_update(client, monkeypatch):
    _fake_bot(monkeypatch, [{"update_id": 1, "edited_message": {"chat": {"id": -1001234, "type": "supergroup", "title": "Desk"}}}])
    assert client.post("/api/test/telegram", headers=H).json()["chat"]["id"] == "-1001234"
    config.set_many({"telegram_chat_id": None})
    _fake_bot(monkeypatch, [{"update_id": 2, "callback_query": {"from": {"id": 777, "first_name": "D", "is_bot": False}}}])
    assert client.post("/api/test/telegram", headers=H).json()["chat"]["id"] == "777"


def test_find_chat_explains_a_webhook_and_a_second_reader(client, monkeypatch):
    _fake_bot(monkeypatch, [], webhook="https://n8n.example/hook")
    r = client.post("/api/test/telegram", headers=H)
    assert r.status_code == 502 and "webhook" in r.json()["detail"] and "n8n" not in r.json()["detail"]
    from app import net

    async def conflict(method, url, **kw):
        if url.endswith("/getMe") or url.endswith("/getWebhookInfo"):
            class R:
                def json(self):
                    return {"ok": True, "result": {}}
            return R()
        raise net.HttpError(409, url, '{"ok":false,"description":"Conflict: terminated by other getUpdates request"}')

    monkeypatch.setattr(net, "request", conflict)
    r = client.post("/api/test/telegram", headers=H)
    assert r.status_code == 502 and "Another app is reading" in r.json()["detail"] and TG_TOKEN not in r.text


def test_dashboard_design_can_be_switched_back_to_classic(client):
    assert 'id="view-signals"' in client.get("/").text                    # the new signal desk by default
    items = {s["key"]: s for s in client.get("/api/settings").json()}
    assert items["ui"]["value"] == "new" and items["ui"]["choices"] == ["new", "classic", "midnight"]
    assert client.put("/api/settings", headers=H, json={"ui": "classic"}).status_code == 200
    page = client.get("/").text
    assert 'id="view-signals"' not in page and 'id="kpis"' in page and "Insider Desk" in page
    assert client.put("/api/settings", headers=H, json={"ui":"midnight"}).status_code==200
    page = client.get("/").text
    assert "mn-plot" in page
    assert "MIDNIGHT / " + client.get("/healthz").json()["version"] in page
    assert client.put("/api/settings", headers=H, json={"ui": "retro"}).status_code == 400
    client.put("/api/settings", headers=H, json={"ui": "new"})
    assert 'id="view-signals"' in client.get("/").text
