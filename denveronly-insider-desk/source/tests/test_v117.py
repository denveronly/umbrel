from test_copytrade import setup, trade, W, TOK, run
from app import copytrade as c, config, db
import asyncio


def t(i, **kw):
    return c.norm(trade(i, **kw), W)


def test_cap(setup):
    f, x, _ = setup
    config.set_many(dict(copy_sizing="fixed", copy_max_days=0))
    asyncio.run(c.handle(t(1, price=0.95), x, "a"))
    assert x.calls[0][-1] == 0.95


def test_merge():
    a = [t(1, ts=10), t(2, side="SELL", ts=11), t(3, ts=12)]
    assert [v["side"] for v in c.merge(a)] == ["BUY", "SELL", "BUY"]


def test_pnl():
    for i, (side, p) in enumerate([("BUY", 0.2), ("SELL", 0.6), ("BUY", 0.8)]):
        c._record(
            t(i, side=side, price=p), "dry", fill=dict(usd=p * 10, price=p, shares=10)
        )
    db.run(
        "insert into copy_prices(token_id,price,ts,closed) values(?,?,?,0)",
        (TOK, 0.8, db.now()),
    )
    d = c.portfolio()
    assert (
        d["realized"] == 4 and d["unrealized"] == 0 and d["held"][0]["avg_price"] == 0.8
    )


def test_double(setup):
    config.set_many(dict(copy_max_bet_usd=10, copy_max_days=0))
    for i in [1, 2]:
        a = t(i)
        a["wallet"] = "0x" + str(i) * 40
        asyncio.run(c.handle(a, setup[1], "w"))
    assert c.portfolio()["bought"] == 10


def test_race(setup, monkeypatch):
    f, x, _ = setup
    config.set_many(dict(copy_mode="live", copy_sizing="fixed", copy_max_days=0))
    run()
    f.trades = [trade(1), trade(2, tok="222")]
    orig = x.buy

    async def switched(*args):
        res = await orig(*args)
        c.go_dry()
        config.set_many(dict(copy_enabled=False))
        return res

    monkeypatch.setattr(x, "buy", switched)
    run()
    assert len(x.calls) == 1 and [
        tuple(r) for r in db.all("select mode,status from copy_trades")
    ] == [("live", "filled"), ("live", "skipped")]


def test_old_new(setup):
    f, x, _ = setup
    run()
    f.trades = [
        trade(1, usd=990000, price=0.9, ts=db.now() - 900),
        trade(2, usd=10000, price=0.4),
    ]
    run()
    assert x.calls[0][2] == 1 and abs(x.calls[0][3] - 0.43) < 1e-8


def test_partial(setup, monkeypatch):
    f, x, _ = setup
    run()
    f.trades = [trade(1)]
    run()
    f.left = 170000
    f.trades.append(trade(2, side="SELL", usd=85000, ts=db.now()))
    orig = x.sell

    async def partial(tok, shares, *a):
        x.calls.append(("SELL", shares))
        return dict(ok=True, usd=1, shares=2, price=0.5, order_id="partial")

    monkeypatch.setattr(x, "sell", partial)
    run()
    monkeypatch.setattr(x, "sell", orig)
    run()
    run()
    assert len(x.calls) == 3 and x.calls[-1][2] == 15 and c.held_shares(TOK) == 17


def test_book():
    from app.paper import sweep

    a = [dict(price=".52", size="10"), dict(price=".5", size="4")]
    buy = sweep(a, True, 10, 0.51, 0.05, 1)
    assert buy["shares"] == 4 and buy["usd"] == 2.05 and "partial" in buy["reason"]
    assert not sweep(a, True, 10, 0.49, 0.05, 1)["ok"]
    assert sweep(a, False, 12, 0.5, 0, 1)["usd"] == 6.2


def test_public_book(setup, monkeypatch):
    from app import paper

    class R:
        def __init__(self, value):
            self.value = value

        def json(self):
            return self.value

    async def data(url, **kw):
        if url.endswith("/book"):
            return R(
                dict(
                    asset_id=TOK,
                    market="0x" + "d" * 64,
                    timestamp=db.now() * 1000,
                    asks=[dict(price="0.50", size=30)],
                )
            )
        return R(dict(fd=dict(r=0.05, e=1)))

    monkeypatch.setattr(paper.net, "get", data)
    tr = paper.BookTrader()
    res = asyncio.run(tr.buy(TOK, 5, 0.52, 0.49))
    assert res["price"] == 0.5 and res["usd"] == 5 and 9 < res["shares"] < 10


def test_unconfirmed():
    from types import SimpleNamespace

    r = SimpleNamespace(
        ok=True, status="delayed", order_id="o", making_amount=0, taking_amount=0
    )
    assert c.LiveTrader._result(r, "BUY")["uncertain"]


def test_login_bootstrap(desk, monkeypatch):
    """The install-time login is kept: no random first-login password replaces it (Denis's Umbrel never changed it)."""
    from app import auth
    monkeypatch.setenv("DESK_LOGIN", "on")
    before = auth.credentials()
    auth.bootstrap(desk)
    assert not (desk / "first-login.txt").exists() and auth.credentials() == before


def test_event_cap(setup):
    f, x, _ = setup
    config.set_many(dict(copy_event_cap=8, copy_sizing="fixed", copy_max_days=0))
    run()
    f.trades = [trade(1), trade(2, tok="222")]
    run()
    assert [q[2] for q in x.calls] == [5, 3]


def test_accumulate(setup):
    f, x, _ = setup
    config.set_many(dict(copy_accumulate=True))
    run()
    f.trades = [trade(1, usd=5000)]
    run()
    assert not x.calls
    f.trades.append(trade(2, usd=5000))
    run()
    assert x.calls[0][2] == 1


def test_stop_before_submit(setup, monkeypatch):
    f, x, _ = setup
    run()

    async def interrupt(t, l):
        config.set_many(dict(copy_enabled=False))
        config.set_many(dict(copy_enabled=True))
        return 100000.0

    monkeypatch.setattr(c, "whale_stake", interrupt)
    f.trades = [trade(1)]
    try:
        run()
    except c.Stopped:
        pass
    assert not x.calls


def test_report_excludes_secret_fields(setup):
    from app.main import copy_audit
    import json

    c._record(
        t(1),
        "dry",
        "test-private-details",
        dict(usd=10, shares=20, price=0.5, order_id="secret-id"),
    )
    c._record(t(2, tok="other-ledger") | {"_mode": "live"}, "filled")
    data = asyncio.run(copy_audit(1)).body.decode()
    assert json.loads(data)["copy_trades"][0]["wallet"] == "W1"
    assert all(
        x not in data
        for x in (W, "test-private-details", "secret-id", "other-ledger", "0xtx1")
    )


def test_wallet_reentry():
    for i, (side, p) in enumerate([("BUY", 0.2), ("SELL", 0.6), ("BUY", 0.8)]):
        c._record(
            t(i, side=side, price=p), "dry", fill=dict(usd=p * 10, price=p, shares=10)
        )
    assert c.by_wallet()[W]["realized"] == 4


def test_failed_live_check_keeps_dry(setup, monkeypatch):
    config.set_many({"polymarket_private_key": "11" * 32})

    async def fail(fresh):
        assert not c.is_live()
        return None

    monkeypatch.setattr(c, "read_live_cash", fail)
    import pytest

    with pytest.raises(RuntimeError, match="balance"):
        asyncio.run(c.go_live())
    assert not c.is_live()


def test_no_blind_retry_on_timeout(setup):
    class Client:
        async def place_market_order(self, **kw):
            raise TimeoutError

    tr = c.Guarded(c.LiveTrader(Client()), config.epochs[c.bot()])
    result = asyncio.run(tr.sell(TOK, 5, 0.3, 0.31))
    assert not result["ok"] and result["uncertain"]
