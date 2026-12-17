import asyncio
from types import SimpleNamespace
import pytest
from polymarket.errors import UserInputError, RateLimitError, RequestRejectedError
from app import config, copytrade as c, db, auth
from test_copytrade import setup, trade, run, TOK, W


def test_fixed_four(setup):
    f, x, _ = setup
    config.set_many(
        {"copy_sizing": "fixed", "copy_fixed_usd": 5, "copy_min_whale_usd": 150000}
    )
    run()
    f.trades = [trade(i, usd=50000, ts=db.now() - 5 + i // 2) for i in range(4)]
    run()
    run()
    assert len(x.calls) == 1 and x.calls[0][2] == 5


def test_percent_four(setup):
    f, x, _ = setup
    run()
    f.trades = [trade(i, usd=50000, ts=db.now() - 4) for i in range(4)]
    run()
    assert len(x.calls) == 1 and x.calls[0][2] == 20


def test_age_and_side_barriers():
    def t(i, ts, side="BUY"):
        return c.norm(trade(i, ts=ts, side=side), W)

    assert len(c.merge([t(1, 99), t(2, 100)], 2, 100)) == 2
    assert len(c.merge([t(1, 101), t(2, 101, "SELL"), t(3, 102)], 2, 100)) == 3
    assert len(c.merge([t(1, 100), t(2, 102), t(3, 104)], 2, 100)) == 2


def test_queued_settings(setup, monkeypatch):
    f, x, _ = setup
    config.set_many({"copy_sizing": "fixed", "copy_bots": 2})
    run()
    original = x.buy

    async def change(*args):
        if not x.calls:
            config.set_many({"copy_fixed_usd": 3, "copy2_enabled": True})
        return await original(*args)

    monkeypatch.setattr(x, "buy", change)
    f.trades = [trade(i, tok=str(i)) for i in (1, 2, 3)]
    run()
    assert [a[2] for a in x.calls] == [5, 3, 3]
    assert len(db.all("select * from copy_trades")) == 3


def test_restore(desk, monkeypatch):
    """The install-time login is kept: no random first-login password replaces it (Denis's Umbrel never changed it)."""
    from app import auth
    monkeypatch.setenv("DESK_LOGIN", "on")
    before = auth.credentials()
    auth.bootstrap(desk)
    assert not (desk / "first-login.txt").exists() and auth.credentials() == before


class Client:
    def __init__(self, pre=None, post=None):
        self.pre = pre
        self.post = post
        self.sent = []

    async def create_market_order(self, **kw):
        if self.pre:
            raise self.pre
        return kw

    async def post_order(self, kw):
        self.sent.append(kw)
        if isinstance(self.post, Exception):
            raise self.post
        if self.post == "delayed":
            return SimpleNamespace(
                ok=True,
                order_id="o",
                making_amount="0",
                taking_amount="0",
                status="delayed",
            )
        return SimpleNamespace(
            ok=True,
            order_id="o",
            making_amount="5",
            taking_amount="10",
            status="matched",
        )

    async def get_balance_allowance(self, **kw):
        return SimpleNamespace(balance="100000000")


def live(setup, monkeypatch, client):
    f = setup[0]
    config.set_many(dict(copy_mode="live", copy_sizing="fixed"))
    db.kv_set("copy_live_cash", dict(usd=100, ts=db.now()))

    async def trader():
        return c.LiveTrader(client)

    monkeypatch.setattr(c, "trader", trader)
    run()
    f.trades = [trade(1)]
    return f


@pytest.mark.parametrize(
    "pre,post",
    [
        (TimeoutError(), None),
        (UserInputError("tick"), None),
        (None, RateLimitError("limit")),
        (None, RequestRejectedError("invalid", status=400)),
    ],
)
def test_definite(setup, monkeypatch, pre, post):
    cl = Client(pre, post)
    live(setup, monkeypatch, cl)
    run()
    assert db.one("select status from copy_trades")["status"] == "failed"
    assert c.cfg("copy_enabled") and not c.reviews()
    assert len(cl.sent) == (0 if pre else 1)


@pytest.mark.parametrize("outcome", [TimeoutError(), "delayed"])
def test_review_and_no_duplicate(setup, monkeypatch, outcome):
    cl = Client(post=outcome)
    f = live(setup, monkeypatch, cl)
    run()
    run()
    job = c.reviews()[TOK]
    assert c.cfg("copy_enabled") and len(cl.sent) == 1 and job["side"] == "BUY"
    f.trades.append(trade(2, tok="new"))
    run()
    assert len(cl.sent) == 1
    cl.post = None
    guard = c.Guarded(c.LiveTrader(cl), config.epochs[1])
    assert asyncio.run(guard.sell("different", 5, 0.1, 0.2))["ok"]
    assert asyncio.run(guard.sell(TOK, 5, 0.1, 0.2))["blocked"]
    c.reconcile(TOK, job["ref"], True, 10, 5)
    assert c.held_shares(TOK) == 10 and not c.reviews()
    with pytest.raises(ValueError):
        c.reconcile(TOK, job["ref"], True, 10, 5)


def test_retry_only_before_post(setup, monkeypatch):
    cl = Client()
    f = live(setup, monkeypatch, cl)
    run()
    cl.pre = TimeoutError()
    f.left = 0
    f.trades.append(trade(2, side="SELL", ts=db.now()))
    run()
    assert len(cl.sent) == 1 and not c.reviews()
    cl.pre = None
    cl.post = TimeoutError()
    run()
    run()
    assert len(cl.sent) == 2 and c.reviews()[TOK]["side"] == "SELL"
