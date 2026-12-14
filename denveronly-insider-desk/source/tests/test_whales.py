import json

from app.bots import whales

W = ["0x" + c * 40 for c in "abcd"]


def t(wallet, ts, usd=5000, price=0.4, cond="0xc1", outcome="Yes"):
    return {"wallet": wallet, "condition_id": cond, "outcome": outcome, "usd": usd, "size": usd / price,
            "price": price, "ts": ts, "title": "Will the bill pass?", "slug": "bill", "event_slug": "bill-event"}


def clusters(trades, **kw):
    kw = {"window_s": 900, "min_wallets": 3, "min_usd": 1000, **kw}
    return whales.find_clusters(trades, **kw)


def test_three_wallets_inside_the_window_fire():
    c = clusters([t(W[0], 1000), t(W[1], 1300), t(W[2], 1800)])
    assert len(c) == 1
    assert c[0]["wallets"] == 3 and c[0]["usd"] == 15000 and c[0]["avg_price"] == 0.4 and c[0]["span_min"] == 13.3


def test_no_cluster_cases():
    assert clusters([t(W[0], 1000), t(W[1], 1300)]) == []                                   # only two
    assert clusters([t(W[0], 1000), t(W[1], 1300), t(W[2], 1000 + 901)]) == []              # third is too late
    assert clusters([t(W[0], 1000), t(W[0], 1100), t(W[0], 1200)]) == []                    # one wallet three times
    assert clusters([t(W[0], 1000), t(W[1], 1100), t(W[2], 1200, usd=200)]) == []           # third is dust
    assert clusters([t(W[0], 1000), t(W[1], 1100), t(W[2], 1200, outcome="No")]) == []      # opposite sides


def test_small_buys_add_up_per_wallet_and_best_window_wins():
    trades = [t(W[0], 1000), t(W[1], 1100), t(W[2], 1200, usd=600), t(W[2], 1250, usd=600), t(W[3], 1500, usd=9000)]
    c = clusters(trades)[0]
    assert c["wallets"] == 4 and c["usd"] == 5000 + 5000 + 1200 + 9000
    assert list(c["wallet_usd"])[0] == W[3]  # biggest buyer first


def test_both_api_generations_normalise_the_same():
    v1 = {"proxyWallet": W[0].upper().replace("0X", "0x"), "side": "BUY", "conditionId": "0xc1", "outcome": "Yes",
          "size": 1000, "price": 0.41, "timestamp": 1765400000, "title": "Will the bill pass?", "slug": "bill",
          "eventSlug": "bill-event", "transactionHash": "0xdead"}
    v2 = {"proxy_wallet": W[0], "side": "buy", "condition_id": "0xc1", "outcome": "Yes", "size": "1000", "price": "0.41",
          "timestamp": 1765400000000, "title": "Will the bill pass?", "slug": "bill", "event_slug": "bill-event",
          "transaction_hash": "0xdead"}
    a, b = whales.norm_trade(v1), whales.norm_trade(v2)
    assert a == b
    assert a["usd"] == 410 and a["ts"] == 1765400000 and a["side"] == "BUY"
    assert whales.unwrap({"data": [v2], "pagination": {"has_more": False}}) == [v2]
    assert whales.unwrap([v1]) == [v1]
    assert whales.unwrap({"error": "gone"}) == []
    assert whales.norm_trade({"side": "BUY"}) is None


def test_leaderboard_rows():
    assert whales.norm_leader({"rank": "1", "proxyWallet": W[1], "userName": "alpha", "pnl": 1.5e6, "vol": 9e6}) == {
        "wallet": W[1], "name": "alpha", "pnl": 1.5e6, "vol": 9e6, "rank": 1}
    assert whales.norm_leader({"rank": 2, "user_id": W[2], "user_name": "beta", "pnl": 10, "volume": 20})["vol"] == 20
    assert whales.norm_leader({"user_name": "no wallet"}) is None


async def test_run_once_filters_and_clusters(monkeypatch):
    from app import db
    now = db.now()

    def row(wallet, age, side="BUY", price=0.4, title="Will the bill pass?", cond="0xc1"):
        return {"proxy_wallet": wallet, "side": side, "condition_id": cond, "outcome": "Yes", "size": 10000, "price": price,
                "timestamp": now - age, "title": title, "slug": "bill", "event_slug": "bill-event",
                "transaction_hash": f"0x{wallet[2:6]}{age}{side}{cond}"}

    book = {
        W[0]: [row(W[0], 600), row(W[0], 500, side="SELL"), row(W[0], 30000)],      # one stale trade ignored entirely
        W[1]: [row(W[1], 400), row(W[1], 300, price=0.97, cond="0xc2")],            # a near-certain buy is killed
        W[2]: [row(W[2], 200), row(W[2], 100, title="Bitcoin Up or Down - 5m", cond="0xc3")],
    }

    async def fake_api(v2, v1, params, v1_params=None):
        if "leaderboard" in v2:
            return [{"rank": i + 1, "proxy_wallet": w, "user_name": f"whale{i}", "pnl": 1e6 - i, "volume": 5e6}
                    for i, w in enumerate(W[:3])]
        return book[params["user"]]

    class Gamma:
        def json(self):
            return [{"conditionId": "0xc1", "eventStartTime": "2026-12-13T19:00:00Z"}]

    async def fake_get(url, **kw):
        assert url == "https://gamma-api.polymarket.com/markets"
        return Gamma()
    from app import net
    monkeypatch.setattr(whales, "_api", fake_api)
    monkeypatch.setattr(net, "get", fake_get)
    note = await whales.run_once()
    assert note == "3 wallets, 3 qualifying buys, 1 new clusters"
    sig = db.one("SELECT * FROM signals")
    assert json.loads(sig["facts"])["starts_ts"] == 1797188400 and json.loads(sig["facts"])["start_kind"] == "event"
    assert sig["kind"] == "whale_cluster" and sig["url"] == "https://polymarket.com/event/bill-event"
    counts = {r["metric"]: r["n"] for r in db.all("SELECT metric, SUM(n) AS n FROM funnel WHERE bot=\'whales\' GROUP BY metric")}
    assert counts == {"scanned": 6, "survivors": 1, "killed:sell": 1, "killed:near_certain_price": 1, "killed:excluded_market": 1}
    assert (await whales.run_once()).endswith("0 qualifying buys, 0 new clusters")  # nothing counted twice
    assert db.one("SELECT COUNT(*) AS n FROM signals")["n"] == 1


def test_market_start_times_from_gamma():
    from app.bots.whales import market_times
    game = {"gameStartTime": "2026-12-13 00:30:00+00", "startDate": "2026-12-10T12:00:00Z", "endDate": "2026-12-20T00:00:00Z"}
    t = market_times(game)
    assert t == {"start_ts": 1797121800, "start_kind": "game", "end_ts": 1797724800}
    ev = market_times({"events": [{"startTime": "2026-12-13T19:00:00Z", "endDate": "2026-12-14T00:00:00Z"}]})
    assert ev["start_kind"] == "event" and ev["start_ts"] == 1797188400 and ev["end_ts"] == 1797206400
    assert market_times({"startDate": "2026-11-01T00:00:00Z"})["start_kind"] == "market"
    assert market_times({}) == {"start_ts": None, "start_kind": None, "end_ts": None}
    assert market_times({"gameStartTime": "soon"})["start_ts"] is None


async def test_older_clusters_get_their_start_time_once(monkeypatch):
    import json
    from app import db, net
    from app.bots import add_signal
    sid = add_signal("whale_cluster", "whale:0xC1:Yes:1", ticker=None, title="3 top wallets bought Celtics",
                     url="https://polymarket.com/event/x", facts={"condition_id": "0xC1", "wallets": 3}, event_ts=db.now())
    calls = []

    class R:
        def json(self):
            return [{"conditionId": "0xc1", "gameStartTime": "2026-12-13 00:30:00+00", "endDate": "2026-12-20T00:00:00Z"}]

    async def fake_get(url, **kw):
        calls.append((url, kw["params"]))
        return R()
    monkeypatch.setattr(net, "get", fake_get)
    await whales._backfill_times()
    await whales._backfill_times()
    f = json.loads(db.one("SELECT facts FROM signals WHERE id=?", (sid,))["facts"])
    assert f["starts_ts"] == 1797121800 and f["start_kind"] == "game" and f["ends_ts"] == 1797724800
    assert calls == [("https://gamma-api.polymarket.com/markets", [("condition_ids", "0xC1")])]
