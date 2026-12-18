import asyncio, json, pytest
from app import lab as l, lab_model, db, config
from fastapi.testclient import TestClient
from test_copytrade import trade, W, TOK
from app.copytrade import norm


@pytest.fixture(autouse=True)
def tables():
    l.init()


def book():
    return dict(
        ask=0.51,
        bid=0.49,
        rate=0.05,
        exp=1,
        asks=[dict(price=0.51, size=1000)],
        bids=[dict(price=0.49, size=1000)],
    )


def put(i=1, w=W, **kw):
    row = trade(i)
    row["proxyWallet"] = w
    l.signal(norm(row, w), book(), l.cfg() | kw)


def finish(y=1):
    l.resolve(
        {
            "0xc1": {
                "closed": True,
                "outcomes": ["Yes", "No"],
                "clobTokenIds": [TOK, "2"],
                "outcomePrices": [str(y), str(1 - y)],
            }
        }
    )


def test_lab():
    assert not l.cfg()["enabled"]
    put()
    put()
    assert db.one("select count(*) n from lab_s")["n"] == 1
    assert {r["r"] for r in l.active()} == set("AEJKLM")
    assert db.one("select count(*) n from copy_trades")["n"] == 0
    finish()
    assert not l.active()
    d = asyncio.run(l.view(7))
    assert d["counts"] == dict(total=1, quotes=1, labels=1)
    assert 4 < d["stats"]["whales"][0]["profit"] < 5
    assert W not in json.dumps(asyncio.run(l.dataset()))


def test_risk():
    put(1, event=5)
    put(2, event=5)
    assert db.one("select count(*) n from lab_p where r='A'")["n"] == 1
    finish(0)
    assert not l.risk("A", dict(event="x", w=W), l.cfg() | dict(dayloss=4), 5)


def test_voters_and_repeat():
    put(1)
    put(2)
    assert "F" in {r["r"] for r in l.active()} and "G" not in {
        r["r"] for r in l.active()
    }
    put(3, "0x" + "ac" * 20)
    put(4, "0x" + "af" * 20)
    assert set("GH") <= {r["r"] for r in l.active()}


def test_missing_quote():
    l.signal(norm(trade(1), W), {}, l.cfg())
    assert not l.active()
    finish()
    assert not asyncio.run(l.dataset())["rows"]


def test_exit_bid():
    put()
    r = next(i for i in l.active() if i["r"] == "K")
    asyncio.run(l.exit_book([r], book(), "sell"))
    assert db.one("select net from lab_p where r='K'")["net"] < 0
    finish()
    assert db.one("select net from lab_p where r='K'")["net"] < 0


def test_rejected_settings():
    for v in (
        {"stake": 0},
        {"stake": True},
        {"mode": "live"},
        {"addresses": "private"},
    ):
        with pytest.raises(l.HTTPException):
            asyncio.run(l.settings(v))


def test_token(monkeypatch):
    from app import main

    monkeypatch.setenv("DESK_NO_BOTS", "1")
    monkeypatch.setenv("DESK_LOGIN", "on")
    monkeypatch.setattr(db, "connect", lambda: db.conn())
    token = asyncio.run(l.key({"issue": True}))["key"]
    h = {"X-Desk": "1", "X-Lab-Key": token}
    with TestClient(main.app) as client:
        assert client.get("/api/lab/data", headers=h).status_code == 200
        assert client.get("/api/settings", headers=h).status_code == 401
        assert (
            client.post(
                "/api/copy/enable", json={"enabled": True}, headers=h
            ).status_code
            == 401
        )
        assert (
            client.post("/api/lab/result", json={"news": "OK"}, headers=h).status_code
            == 200
        )
        assert (
            client.post("/api/lab/result", json={"model": {}}, headers=h).status_code
            == 400
        )
        asyncio.run(l.key({}))
        assert client.get("/api/lab/data", headers=h).status_code == 401


def test_model():
    tree = dict(
        features=lab_model.FEATURES,
        train=200,
        test=50,
        cutoff=10,
        end=20,
        brier=0.1,
        market=0.2,
        baseline=0.25,
        scale=1,
        bias=0,
        trees=[[[[0, 0.4]], [-1, 1]]],
    )
    db.kv_set("lab_model", lab_model.validate(tree))
    put()
    assert "P" in {r["r"] for r in l.active()}
    tree["trees"][0][0][0][0] = 77
    with pytest.raises(ValueError):
        lab_model.validate(tree)


def test_source():
    assert asyncio.run(l.fetch_sources(l.cfg() | dict(addresses=W + " " + W))) == [W]


def test_different_history():
    b = "0x" + "dc" * 20
    for i in range(12):
        for w in (W, b):
            db.run(
                "insert into lab_s(w,tok,ts) values(?,?,?)",
                (w, str(i), db.now() - 1000),
            )
    assert not l.diverse_pair({W, b}, TOK, db.now())
    db.run("update lab_s set tok='different'||tok where w=?", (b,))
    assert l.diverse_pair({W, b}, TOK, db.now())


def test_dynamic():
    q = book() | dict(bid=0.505)
    l.signal(norm(trade(1), W), q, l.cfg())
    assert "Q" in {r["r"] for r in l.active()}
    finish()
    row = db.one("select * from lab_s")
    assert not l.enter(row, "I", q, l.cfg(), 5, 0.55)


def test_window_wait(monkeypatch):
    put()
    assert not db.one("select * from lab_p where r='I'")

    async def quote(*args):
        return book() | dict(ask=0.47, asks=[dict(price=0.47, size=100)])

    monkeypatch.setattr(l, "quote", quote)
    db.kv_set("lab_cfg", dict(enabled=True))

    async def go():
        task = asyncio.create_task(l.delayed())
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert set("IN") <= {r["r"] for r in l.active()}


def test_track(monkeypatch):
    put()
    now = db.now()
    db.run("update lab_s set ts=?", (now - 5,))
    db.kv_set("lab_cfg", dict(enabled=True))
    monkeypatch.setattr(l, "top", {TOK: (now, 0.55, 0.56)})

    async def go():
        task = asyncio.create_task(l.track())
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert json.loads(db.one("select marks from lab_s")["marks"])["5"][1:] == [
        0.55,
        0.56,
    ]


def test_pages():
    def page(start, ts=100):
        return [dict(wallet=W, uid=str(i), ts=ts) for i in range(start, start + 100)]

    assert not l.read_page(W, page(0), 100, 30)
    assert not l.read_page(W, page(0), 100, 30)
    info = l.diagnostics[W]
    assert (info["full"], info["gaps"]) == (1, 0)
    assert len(l.read_page(W, page(1), 100, 30)) == 1
    assert not l.read_page(W, TimeoutError(), 100, 30)
    assert info["offline"] and info["errors"] == 1
    assert len(l.read_page(W, page(200), 100, 30)) == 100
    assert not info["offline"] and info["gaps"] == 1
    assert not l.read_page(W, page(200), 100, 30)
    assert not l.read_page(W, page(400, 10), 100, 30)
    assert info["gaps"] == 1


def test_settlement_twins(monkeypatch):
    monkeypatch.setattr(l.ct, "phase", lambda *args: "before")
    b = book() | dict(ask=.5, asks=[dict(price=.5, size=100)])
    l.signal(norm(trade(1), W), b, l.cfg())
    assert set("STUZ") <= {r["r"] for r in l.active()}
    monkeypatch.setattr(l.ct, "phase", lambda *args: "live")
    put(2)
    put(3, "0x" + "ac" * 20)
    assert set("VXY") <= {r["r"] for r in l.active()}
    assert "W" in l.choices(dict(phase="live", w=W, category="cs2", ts=db.now(), p=None),
                            [0, .5, 0, 0, 3, 1, 0, 0, 0, 0, 0, 0])
    finish()
    assert not l.active()


def test_sell_independent_depth(monkeypatch):
    b = book() | dict(ask=.5, asks=[dict(price=.5, size=100)],
                      bids=[dict(price=.49, size=10)])
    l.signal(norm(trade(1), W), b, l.cfg())

    async def quote(*args):
        return b

    monkeypatch.setattr(l, "quote", quote)
    asyncio.run(l.on_sale(W, TOK, "0xc1", db.now()))
    assert {r["r"] for r in l.active()}.isdisjoint("KT")
    assert set("JS") <= {r["r"] for r in l.active()}
    assert sum(r["sales"] for r in l.stats(0)["rules"]) == 2


def test_valuation():
    put(1)
    put(2)

    def result(days=0):
        return next(r for r in l.stats(days)["rules"] if r["k"] == "A")

    assert result()["total"] is None
    l.books[TOK] = (db.now() - 31, book())
    assert result()["marked"] == 0
    l.books[TOK] = (db.now(), book() | dict(bids=[dict(price=.49, size=10)]))
    assert result()["floating"] is None
    l.books[TOK] = (db.now(), book())
    r = result()
    assert r["marked"] == 2 and r["floating"] < 0
    assert r["equity"] == pytest.approx(1000 + r["total"])
    assert result(7)["equity"] is None
    finish()
    assert result()["total"] == result()["profit"]
