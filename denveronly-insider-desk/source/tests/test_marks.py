import json

import pytest
from fastapi.testclient import TestClient

from app import db, marks
from app.bots import add_signal

H = {"X-Desk": "1"}
DAY = 86400


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    from app import main
    monkeypatch.setattr(db, "connect", lambda *a, **k: db.conn())
    with TestClient(main.app) as c:
        yield c


def insider(acc, cik, ticker, price, ts, owner="Jane Doe"):
    facts = {"owner": owner, "owner_cik": cik, "ticker": ticker, "avg_price": price, "usd": 500000, "accession": acc}
    db.run("INSERT INTO insider_buys(accession,filed_ts,ticker,owner_cik,owner_name,avg_price,usd) VALUES(?,?,?,?,?,?,?)",
           (acc, ts, ticker, cik, owner, price, 500000))
    return add_signal("insider_buy", f"form4:{acc}", ticker=ticker, title=f"{owner} bought {ticker}", url="https://sec.gov/x",
                      facts=facts, event_ts=ts)


def whale(ref, wallets, ts, cond="c1", outcome="Yes", price=0.4):
    facts = {"condition_id": cond, "outcome": outcome, "wallets": len(wallets), "avg_price": price,
             "wallet_usd": {w: 1000.0 for w in wallets}}
    return add_signal("whale_cluster", ref, ticker=None, title=f"cluster {ref}", url="https://polymarket.com",
                      facts=facts, event_ts=ts)


def test_actor_keys():
    assert marks.actors("insider_buy", {"owner_cik": "0001234"}) == ["cik:1234"]
    assert marks.actors("congress_buy", {"bioguide": "p000197", "member": "X"}) == ["bioguide:P000197"]
    assert marks.actors("whale_cluster", {"wallet_usd": {"0xAB": 1, "0xcd": 2}}) == ["wallet:0xab", "wallet:0xcd"]


def test_like_then_same_insider_comes_back(client):
    t0 = db.now() - 30 * DAY
    a = insider("a1", "0001234", "SF", 60.0, t0)
    other = insider("b1", "0009999", "SF", 61.0, t0 + DAY, owner="Someone Else")  # different insider: not a repeat
    assert client.put(f"/api/signals/{a}/like", headers=H).json()["liked"] is True
    s = client.get("/api/liked").json()
    assert (s["liked"], s["came_back"], s["hit_rate"], s["followups"]) == (1, 0, 0, 0)

    again = insider("a2", "1234", "SF", 66.0, t0 + 10 * DAY)   # same CIK, zero-padding differs
    s = client.get("/api/liked").json()
    item = s["items"][0]
    assert (s["came_back"], s["hit_rate"], item["n_followups"]) == (1, 100, 1)
    assert item["followups"][0]["id"] == again
    assert item["entry_price"] == 60.0 and item["last_price"] == 66.0 and item["move_pct"] == 10.0
    assert s["avg_move_pct"] == 10.0

    sigs = {i["id"]: i for i in client.get("/api/signals").json()["items"]}
    assert sigs[a]["liked"] and sigs[a]["repeat_of"] == []
    assert sigs[again]["repeat_of"] == [a] and not sigs[again]["liked"]
    assert sigs[other]["repeat_of"] == []
    assert [i["id"] for i in client.get("/api/signals?liked=true").json()["items"]] == [a]


def test_earlier_moves_and_noise_do_not_count(client):
    t0 = db.now() - 30 * DAY
    before = insider("p0", "55", "XYZ", 10.0, t0 - DAY)
    liked = insider("p1", "55", "XYZ", 10.0, t0)
    later = insider("p2", "55", "XYZ", 9.0, t0 + DAY)
    db.run("UPDATE signals SET ai_status='noise' WHERE id=?", (later,))
    client.put(f"/api/signals/{liked}/like", headers=H)
    item = client.get("/api/liked").json()["items"][0]
    assert item["n_followups"] == 0 and before not in [f["id"] for f in item["followups"]]


def test_whale_wallet_follow_up_and_price_is_remembered(client):
    t0 = db.now() - 5 * DAY
    first = whale("w1", ["0xA", "0xB", "0xC"], t0)
    client.put(f"/api/signals/{first}/like", headers=H)
    nxt = whale("w2", ["0xc", "0xD", "0xE"], t0 + DAY, cond="c2")        # one wallet in common
    db.run("INSERT INTO whale_trades(uid,wallet,condition_id,outcome,size,price,usd,ts) VALUES('u','0xa','c1','Yes',1,0.5,1,?)",
           (t0 + 2 * DAY,))
    item = client.get("/api/liked").json()["items"][0]
    assert item["n_followups"] == 1 and item["followups"][0]["id"] == nxt
    assert item["move_pct"] == 25.0
    db.run("DELETE FROM whale_trades")                                    # pruned after 14 days
    assert client.get("/api/liked").json()["items"][0]["move_pct"] == 25.0


def test_growing_cluster_is_reindexed():
    t0 = db.now() - DAY
    whale("g", ["0xA"], t0)
    sid = whale("g", ["0xA", "0xZ"], t0)  # same ref: refresh
    assert sid is None
    assert {r["actor"] for r in db.all("SELECT actor FROM signal_actors")} == {"wallet:0xa", "wallet:0xz"}


def test_unlike_and_unknown_signal(client):
    a = insider("u1", "77", "AAA", 5.0, db.now() - DAY)
    client.put(f"/api/signals/{a}/like", headers=H)
    assert client.delete(f"/api/signals/{a}/like", headers=H).json()["liked"] is False
    assert client.get("/api/liked").json()["liked"] == 0
    assert client.put("/api/signals/9999/like", headers=H).status_code == 404
    assert client.put(f"/api/signals/{a}/like").status_code == 403   # needs the page header


def test_backfill_indexes_old_signals():
    db.run("INSERT INTO signals(kind,ref,title,url,facts,event_ts,created_ts) VALUES('congress_buy','old','t','u',?,1,1)",
           (json.dumps({"member": "Pat Smith", "bioguide": "S000001"}),))
    assert marks.backfill() == 1
    assert db.one("SELECT actor FROM signal_actors")["actor"] == "bioguide:S000001"
