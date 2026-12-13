import json

import pytest
from fastapi.testclient import TestClient

from app import db, deep, llm
from app.bots import add_signal

H = {"X-Desk": "1"}

ANSWER = {
    "question": "Will Team A win on Sunday?", "side": "Yes", "odds_pct": 64, "market_pct": 55,
    "edge": "with", "confidence": "medium",
    "summary": "Team B's  striker is out.\nBookmakers moved toward A.",
    "for": ["Striker injured (club statement)"], "against": ["A lost the last two away games"],
    "sources": [{"title": "Club news", "url": "https://example.com/news", "note": "injury confirmed"},
                {"title": "bad", "url": "javascript:alert(1)", "note": "dropped"}],
}


def _signal() -> int:
    add_signal("whale_cluster", "w-deep", ticker=None, title="3 top wallets bought Yes: Will Team A win?",
               url="https://polymarket.com/event/a",
               facts={"wallets": 3, "usd": 9000, "avg_price": 0.5, "outcome": "Yes", "title": "Will Team A win?",
                      "span_min": 4, "wallet_names": ["a"]}, event_ts=db.now())
    return db.one("SELECT id FROM signals WHERE ref='w-deep'")["id"]


async def test_web_tools_only_on_request(fake_claude):
    fake_claude.reply({"ok": True})
    await llm.ask("x", {"type": "object"}, system="s", web=True)
    argv = fake_claude.calls()[0]["argv"]
    assert argv[argv.index("--tools") + 1] == "WebSearch,WebFetch"
    assert argv[argv.index("--allowedTools") + 1] == "WebSearch,WebFetch"
    assert "--restricted" in argv and argv[argv.index("--permission-prompts") + 1] == "none"
    await llm.ask("x", {"type": "object"}, system="s")
    argv = fake_claude.calls()[1]["argv"]
    assert argv[argv.index("--tools") + 1] == "" and "--allowedTools" not in argv


async def test_deep_analyze_stores_a_tidy_answer(fake_claude):
    sid = _signal()
    fake_claude.reply(ANSWER)
    assert deep.start(sid)["status"] == "running"
    await deep._tasks[sid]
    v = deep.view(sid)
    assert v["status"] == "done"
    a = v["data"]
    assert a["odds_pct"] == 64 and a["market_pct"] == 55 and a["edge"] == "with"
    assert a["summary"] == "Team B's striker is out. Bookmakers moved toward A."
    assert [s["url"] for s in a["sources"]] == ["https://example.com/news"]   # only web links survive
    call = fake_claude.calls()[0]
    assert "the outcome these wallets bought wins" in call["stdin"] and "Will Team A win?" in call["stdin"]
    assert deep.views([sid])[sid]["data"]["odds_pct"] == 64


async def test_a_failure_is_shown_and_the_old_answer_kept(fake_claude):
    sid = _signal()
    fake_claude.reply(ANSWER)
    deep.start(sid)
    await deep._tasks[sid]
    fake_claude.reply(None, is_error=True, result="something odd")
    deep.start(sid)
    await deep._tasks[sid]
    v = deep.view(sid)
    assert v["status"] == "error" and "something odd" in v["error"] and v["data"]["odds_pct"] == 64


def test_a_run_cut_off_by_a_restart_is_not_shown_as_running():
    sid = _signal()
    db.run("INSERT INTO deep(signal_id, status, ts) VALUES(?, 'running', ?)", (sid, db.now()))
    assert deep.view(sid)["status"] == "error"


def test_api(monkeypatch, fake_claude):
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    from app import main
    monkeypatch.setattr(db, "connect", lambda *a, **k: db.conn())
    with TestClient(main.app) as c:
        sid = _signal()
        assert c.get(f"/api/signals/{sid}/deep").json() == {"status": "none"}
        assert c.post("/api/signals/999/deep", headers=H).status_code == 404
        assert c.post(f"/api/signals/{sid}/deep").status_code == 403           # page header required
        assert c.get("/api/signals").json()["items"][0]["deep"] is None
        llm._pause(600, "Subscription limit reached")
        r = c.post(f"/api/signals/{sid}/deep", headers=H)
        assert r.status_code == 409 and "limit" in r.json()["detail"]
        llm.resume()
        db.run("INSERT INTO deep(signal_id, status, ts, data) VALUES(?, 'done', ?, ?)",
               (sid, db.now(), json.dumps(deep._tidy(ANSWER))))
        item = c.get("/api/signals").json()["items"][0]
        assert item["deep"]["status"] == "done" and item["deep"]["data"]["odds_pct"] == 64
