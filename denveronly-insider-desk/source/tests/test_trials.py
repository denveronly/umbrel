import pytest
from app import db, lab, trials
from test_lab import book, norm, trade, W, finish
from test_predict_ai import tree

OTHER = "0x" + "b" * 40


@pytest.fixture(autouse=True)
def setup():
    lab.init()


def send(i, wallet=W, lag=5, age=0, depth=1000, price=.5, tok=None):
    row = trade(i, ts=db.now()-lag, price=price, title="Bitcoin above $40k",
                **({"tok": tok} if tok else {}))
    row.update(proxyWallet=wallet, eventSlug="bitcoin-" + str(tok))
    b = book()
    b["timestamp"] = (db.now()-age)*1000
    b["asks"][0]["size"] = depth
    lab.signal(norm(row, wallet), b, lab.cfg() | dict(maxage=180))


def modes():
    return [r["r"] for r in trials.summary(True)["rows"]]


def test_pair():
    send(1)
    send(2)
    assert not modes()
    send(3, OTHER)
    assert modes() == ["Conservative"]
    send(4, tok="123")
    send(5, OTHER, tok="123")
    assert trials.summary(True)["rows"][0]["active"] == 1
    finish(0)
    row = trials.summary(True)["rows"][0]
    assert row["done"] == 1 and row["profit"] == -5
    assert not db.one("SELECT 1 FROM copy_trades")
    assert not any(r["k"] in trials.MODES for r in lab.stats(0)["rules"])


@pytest.mark.parametrize("opts", [dict(lag=130), dict(age=40), dict(age=15),
                                  dict(depth=1), dict(price=.58)])
def test_reject(opts):
    send(1)
    send(2, OTHER, **opts)
    assert not modes()


def test_history():
    now = db.now()
    for i in range(20):
        sid = db.run("INSERT INTO lab_s(w,ts,event,category,usd) VALUES(?,?,?,?,100)",
                     (W, now-100, str(i), "crypto"))
        db.run("""INSERT INTO lab_p(sid,r,cost,net,closed,why)
                  VALUES(?,'J',5,1,?,'settled')""", (sid, now-10 if i<19 else now+100))
    db.kv_set("lab_model", tree())
    send(1)
    assert not modes()
    db.run("UPDATE lab_p SET closed=? WHERE sid=?", (now-5, sid))
    send(2)
    assert set(modes()) == {"Smart Hybrid", "Specialist"}
    finish()
    for row in trials.summary(True)["rows"]:
        assert row["wins"] == 1 and 4 < row["profit"] < 5


def test_sports_started():
    db.run("INSERT INTO market_times(condition_id,start_ts,start_kind,checked_ts) VALUES('0xc1',?,'game',1)",
           (db.now()-2,))
    for i, w in enumerate((W, OTHER)):
        lab.signal(norm(trade(i) | dict(proxyWallet=w), w),
                   book() | dict(timestamp=db.now()*1000), lab.cfg())
    assert not modes()
