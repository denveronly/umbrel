import pytest
from fastapi.testclient import TestClient

from app import db, lab, predict_ai, quant
from test_lab import book, put, finish, TOK, W, trade, norm
from test_predict_ai import tree


@pytest.fixture(autouse=True)
def tables():
    lab.init()


def feed(i=1, warm=True, **limits):
    b = book()
    b["bids"][0]["size"] = 3000
    now = db.now()
    b["timestamp"] = now * 1000
    row = trade(i)
    row["proxyWallet"] = W
    if warm:
        for t in range(now-4, now):
            quant.tick(TOK, t, .49, .51, b)
    lab.signal(norm(row, W), b, lab.cfg() | limits)


def test_forward():
    db.kv_set("lab_model", tree())
    feed()
    feed()
    d = quant.report()
    assert d["counts"] == {"ready": 1}
    assert d["rows"][0]["micro"] == pytest.approx(.505)
    assert len(db.all("SELECT * FROM quant_trials")) == 5
    assert {s["mode"] for s in d["stats"]} == {"AI", "QUANT", "QUANT + HMM"}
    assert all(s["opened"] == 1 for s in d["stats"])
    finish()
    assert all(s["pnl"] > 0 and s["events"] == 1 for s in quant.report()["stats"])
    assert not db.one("SELECT 1 FROM quant_trials WHERE settled=0")
    assert not db.one("SELECT 1 FROM predict_trades")
    assert predict_ai.selected() == "Hybrid"


def test_waiting():
    put()
    db.kv_set("lab_model", tree())
    put(2)
    feed(3, False)
    assert quant.report()["counts"] == {"model": 1, "quote": 1, "warmup": 1}
    assert not db.one("SELECT 1 FROM quant_trials")


def test_old_event_and_restart():
    put()
    db.run("DELETE FROM quant_samples")
    db.run("DELETE FROM kv WHERE key='quant_start'")
    quant.init()
    db.kv_set("lab_model", tree())
    feed(2)
    assert not quant.report()["rows"]
    start = quant.report()["start"]
    lab.init()
    assert quant.report()["start"] == start and not quant.states


def test_common_signal(monkeypatch):
    monkeypatch.setattr(predict_ai, "consensus", lambda s: (100, 10))
    db.kv_set("lab_model", tree(bias=-1))
    feed()
    row = quant.report()["rows"][0]
    assert row["classic"] == "buy" and row["hybrid"] == row["ai"] == "edge"
    assert row["reason"] == row["hmm"] == "edge"


def test_failure_isolated(monkeypatch):
    def fail(*args):
        raise ValueError("invalid")
    monkeypatch.setattr(quant, "allocate", fail)
    db.kv_set("lab_model", tree())
    feed()
    assert not quant.report()["rows"]
    assert len(predict_ai.summary()["stats"]) == 3


def test_limits():
    db.kv_set("lab_model", tree())
    feed(1, event=5, stake=5)
    feed(2, event=5, stake=5)
    assert quant.report()["rows"][0]["reason"] == "limit"
    finish(0)
    assert all(s["pnl"] == pytest.approx(-5) for s in quant.report()["stats"])


def test_book_and_filters():
    b = book()
    for t in range(13):
        q = quant.tick(TOK, t, .49, .51, b)
    assert q["method"] == "transition" and q["micro"] == .5
    assert quant.tick(TOK, 12, .49, .51, b)["ticks"] == 13
    assert quant.tick(TOK, 11, .49, .51, b) is None
    assert quant.tick(TOK, 13, .51, .49, b) is None
    assert quant.record_tick(TOK, b | {"timestamp": 1000}, .49, .51) is None
    b["bids"] = [dict(price=.39, size=3000)]
    b["asks"] = [dict(price=.41, size=1000)]
    q = quant.tick(TOK, 13, .39, .41, b)
    assert q["fast"] > .6 and q["sigma"] > 0 and .4 < q["smooth"] < .5
    q["edge"] = .2
    assert quant.decision(q, True, .05) == "fast"
    assert quant.decision(q, False, .05) == "buy"
    assert quant.decision(q | {"edge": .06}, False, .05) == "edge"
    assert quant.decision(q | {"smooth": .2}, False, .05) == "jump"
    assert quant.tick(TOK, 150, .39, .41, b)["ticks"] == 1


def test_read_only(monkeypatch):
    from app import main
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    monkeypatch.setattr(db, "connect", lambda: db.conn())
    with TestClient(main.app) as client:
        assert client.get("/api/predict/quant").json()["modes"] == list(quant.MODES)
        for mode in quant.MODES[3:]:
            assert client.post("/api/predict/strategy", json={"mode": mode},
                               headers={"X-Desk": "1"}).status_code == 400
