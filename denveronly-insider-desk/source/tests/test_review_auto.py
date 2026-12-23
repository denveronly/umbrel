"""Unconfirmed real orders are looked up on Polymarket and settled only when the answer is certain."""
import asyncio
from types import SimpleNamespace as NS

import pytest
from polymarket.errors import RequestRejectedError

from app import copytrade as c, config, db
from test_copytrade import TOK, setup  # noqa: F401

OID = "0x" + "ab" * 32


class Poly:
    def __init__(self, order=None, trades=()):
        self.order, self.trades, self.asked = order, list(trades), 0

    async def get_order(self, *, order_id):
        self.asked += 1
        if self.order is None:
            raise RequestRejectedError("not found", status=404)
        return self.order

    def list_account_trades(self, *, token_id, after):
        async def pages():
            yield NS(items=self.trades)
        return pages()


def order(status, matched=0):
    return NS(status=status, size_matched=matched)


def fill(status="CONFIRMED", size=10, makers=None, oid=OID, id="t1"):
    return NS(id=id, taker_order_id=oid, status=status, size=size, price=0.5,
              maker_orders=makers if makers is not None else [NS(matched_amount=size, price=0.48, asset_id=TOK)])


@pytest.fixture
def pending(setup, monkeypatch):  # noqa: F811
    def make(poly, side="BUY", age=0, oid=OID, bot=1, mode="dry_run"):
        async def client():
            return poly
        monkeypatch.setattr(c, "live_client", client)
        monkeypatch.setattr(c, "REVIEW_SOON", ())
        config.set_many({c.numbered("copy_mode", bot): mode, "copy_bots": bot})
        with c.use(bot):
            async def go():
                c.hold_review(TOK, side, {"order_id": oid, "error": "Unconfirmed"}, 5)
            asyncio.run(go())
            c._record({"_mode": c.book("live"), "wallet": "0x" + "1" * 40, "uid": "u1", "side": side, "token_id": TOK, "condition_id": "0xc",
                       "outcome": "Yes", "title": "Game", "usd": 100, "price": 0.5, "ts": db.now()}, "failed", "x", {"uncertain": True, "order_id": oid})
            if age:
                jobs = c.reviews()
                jobs[TOK]["ts"] -= age
                db.kv_set(c.K("copy_review"), jobs)
    return make


def check(bot=1, **kw):
    with c.use(bot):
        return asyncio.run(c.check_reviews(**kw)), c.reviews().get(TOK)


@pytest.mark.parametrize("bot", [1, 2])
def test_filled_is_written_even_in_dry_run(pending, bot):
    pending(Poly(order("ORDER_STATUS_MATCHED", 10), [fill()]), bot=bot)
    done, job = check(bot)
    assert done == 1 and job is None
    with c.use(bot):
        assert c.held_shares(TOK, c.book("live")) == 10
        assert c.held_shares(TOK, c.book("dry")) == 0
    row = db.one("SELECT * FROM copy_trades")
    assert row["status"] == "filled" and row["usd"] == pytest.approx(4.8) and row["reason"].startswith("Checked with Polymarket")


def test_maker_on_the_other_outcome(pending):
    pending(Poly(order("MATCHED", 10), [fill(makers=[NS(matched_amount=10, price=0.6, asset_id="other")])]))
    assert check()[0] == 1
    assert db.one("SELECT usd FROM copy_trades")["usd"] == pytest.approx(4.0)


def test_nothing_filled(pending):
    pending(Poly(order("ORDER_STATUS_CANCELED")))
    assert check() == (1, None)
    row = db.one("SELECT * FROM copy_trades")
    assert row["status"] == "failed" and row["shares"] == 0


@pytest.mark.parametrize("poly,age", [
    (Poly(), 86400),                                             # unknown order, no trades: proves nothing
    (Poly(order("DELAYED")), 0),
    (Poly(order("LIVE")), 0),
    (Poly(order("UNMATCHED")), 0),                               # may still be matched right after the delay
    (Poly(order("MATCHED", 10)), 0),                             # matched, trades not listed yet
    (Poly(order("MATCHED", 10), [fill("MINED")]), 0),            # not settled yet
    (Poly(order("MATCHED", 20), [fill()]), 0),                   # half of the trades missing
    (Poly(order("MATCHED", 10), [fill(oid="0x" + "cd" * 32)]), 0),   # another bot's trade on the shared account
    (Poly(None, [fill()]), 0),
])
def test_uncertain_stays_open(pending, poly, age):
    pending(poly, age=age)
    done, job = check()
    assert done == 0 and job["note"] and job["checked"]
    assert db.one("SELECT status FROM copy_trades")["status"] == "failed"


def test_trades_alone_are_enough_later(pending):
    pending(Poly(None, [fill(), fill("FAILED", id="t2")]), age=86400)
    assert check()[0] == 1
    assert c.held_shares(TOK, c.book("live")) == 10


def test_no_number_and_errors(pending):
    poly = Poly(order("CANCELED"))
    pending(poly, oid="")
    done, job = check()
    assert done == 0 and poly.asked == 0 and "by hand" in job["note"]


def test_old_order_is_asked_rarely(pending):
    poly = Poly(order("LIVE"))
    pending(poly, age=86400)
    check(), check()
    assert poly.asked == 1
    check(force=True)
    assert poly.asked == 2


def test_numbers_that_do_not_fit_are_not_written(pending):
    pending(Poly(order("MATCHED", 100), [fill(size=100)]))   # $48 for a $5 order
    done, job = check()
    assert done == 0 and "not written" in job["note"]
