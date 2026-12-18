import asyncio
import json
import pytest
from fastapi.testclient import TestClient
from app import db, config, lab, lab_model, predict, predict_ai as ai
from test_lab import put, finish
from test_predict import A, B, C, good, rank, buy, gamma, run


@pytest.fixture(autouse=True)
def tables():
    lab.init()


def tree(bias=2):
    return dict(features=lab_model.FEATURES, train=160, test=50, cutoff=10,
                end=20, brier=.1, market=.2, baseline=.25, scale=1,
                bias=bias, trees=[[[], [0]]])


def test_decision():
    assert ai.selected() == "Hybrid"
    assert ai.decide("Hybrid", True, None, .4)
    assert not ai.decide("AI", True, None, .4)
    assert not ai.decide("Hybrid", True, .43, .4)
    assert ai.decide("AI", False, .7, .4)
    assert not ai.decide("Hybrid", False, .7, .4)
    assert ai.decide("Classic", True, .1, .4)


def test_parallel_and_settlement():
    put(1)
    assert not ai.summary()["stats"]
    assert len(ai.summary(False)["stats"]) == 3
    db.kv_set("lab_model", tree())
    put(2)
    put(2)
    table = {s["mode"]: s for s in ai.summary()["stats"]}
    assert len(table) == 3 and all(s["signals"] == 1 for s in table.values())
    assert table["AI"]["opened"] == 1
    assert table["Classic"]["opened"] == 0
    assert table["Hybrid"]["opened"] == 0
    finish()
    table = {s["mode"]: s for s in ai.summary()["stats"]}
    assert table["AI"]["pnl"] > 0 and table["AI"]["closed"] == 1
    assert not db.one("SELECT 1 FROM predict_trades")


def test_wallet_pool(monkeypatch):
    async def board(*args, **kwargs):
        return [dict(proxyWallet=A,pnl=10),dict(proxyWallet=B,pnl=-3),dict(proxyWallet=C,pnl=50)]
    monkeypatch.setattr(lab.whales, "_api", board)
    c = lab.cfg() | dict(enabled=True, addresses=A, profit_extra=2)
    assert run(lab.fetch_sources(c)) == [A, C]
    assert run(lab.fetch_sources(c | dict(profit_extra=0))) == [A]
    assert ai.summary()["extra"] == 0
    assert lab.profit_pool([[A,B], [C]]) == [A,C,B]


def test_modes_and_models(monkeypatch):
    from app import main
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    monkeypatch.setattr(db, "connect", lambda: db.conn())
    h = {"X-Desk":"1"}
    with TestClient(main.app) as client:
        assert client.get("/api/predict/ai").json()["mode"] == "Hybrid"
        url = "/api/predict/strategy"
        assert client.post(url, json={"mode":"live"}, headers=h).status_code == 400
        assert client.post(url, json={"mode":"AI"}, headers=h).status_code == 200
        assert ai.selected() == "AI" and predict.kind() == "dry"
        assert client.get("/api/lab/data").json()["category_protocol"] == 1
        post = lambda **kw: client.post("/api/lab/result",json=kw,headers=h)
        assert post(training={"global":[369,120,60,45,15,2]}).status_code == 200
        assert ai.summary()["report"]["stats"]["global"][0] == 369
        assert post(training={"global":["unsafe"]}).status_code == 400
        assert post(model=tree()).status_code == 200
        assert post(model=tree(),category="bad").status_code == 400
        assert post(model=tree(),category="cs2",reference_brier=.08).status_code == 400
        assert post(model=tree(-2),category="cs2",reference_brier=.18).status_code == 200
        assert ai.estimate([0]*12)[0] < .5
        assert ai.estimate([0]*11+[1])[0] > .5
        assert set(ai.summary()["models"]) == {"cs2","global"}
        assert client.post("/api/lab/remove", json={}, headers=h).status_code == 200
        assert not ai.summary()["models"]


def test_hybrid_filter(gamma):
    config.set_many({"predict_enabled":True})
    rank(**{w:(w,good()) for w in (A,B,C)})
    for w in (A,B,C):
        buy(w)
    db.kv_set("lab_model", tree(-2))
    db.run("INSERT INTO lab_s(ts,tok,x) VALUES(?,?,?)",
           (db.now(),"111",json.dumps([.4,.4]+[0]*10)))
    run(predict.run_once())
    assert not db.one("SELECT 1 FROM predict_trades")
    assert "Hybrid" in db.one("SELECT why FROM predict_picks")["why"]
    db.kv_set("predict_paper_strategy","Classic")
    run(predict.run_once())
    assert db.one("SELECT mode FROM predict_trades")["mode"] == "dry"


def test_stale():
    db.kv_set("lab_model", tree())
    db.run("INSERT INTO lab_s(ts,tok,x) VALUES(?,?,?)",
           (db.now()-121,"111",json.dumps([.4,.4]+[0]*10)))
    assert ai.recent("111",.42)[0] is None
