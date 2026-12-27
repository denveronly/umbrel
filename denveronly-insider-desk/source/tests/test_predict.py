import json

import pytest
from fastapi.testclient import TestClient

from app import config, db, net, predict, wallets

H = {"X-Desk": "1"}
COND = "0xc0ffee"
A, B, C, D = ("0x" + c * 40 for c in "abcd")


def good(n=80, roi=20.0, win=62.0, avg=2000.0, pnl30=500.0):
    return {"resolved": {"n": n, "won": int(n * win / 100), "lost": n - int(n * win / 100), "win_rate": win, "roi": roi,
                         "pnl": 1000.0, "cost": n * avg, "avg_bet": avg},
            "last_30d": {"n": 10, "pnl": pnl30, "roi": 5.0}}


def rank(**wallets_):
    db.kv_set("wallet_rank", {"ts": db.now(), "wallets": {w: {"wallet": w, "name": name, **rec} for w, (name, rec) in wallets_.items()}})


def buy(w, usd=3000.0, price=0.40, outcome="Yes", ago=600, cond=COND):
    db.run("INSERT INTO whale_trades(uid,wallet,condition_id,outcome,outcome_index,size,price,usd,ts,title,slug,event_slug) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (f"{w}{cond}{outcome}{ago}", w, cond, outcome, 0 if outcome == "Yes" else 1,
                                               usd / price, price, usd, db.now() - ago, "Will it rain?", "rain", "rain-event"))


class Resp:
    def __init__(self, data):
        self.data = data

    def json(self):
        return self.data


@pytest.fixture
def gamma(monkeypatch):
    state = {"price": 0.41, "closed": False, "asked": []}

    async def get(url, params=None, **kw):
        state["asked"].append((url, params))
        conds = [v for k, v in (params or []) if k == "condition_ids"] or [COND]
        return Resp([{"conditionId": c, "outcomes": '["Yes","No"]',
                      "clobTokenIds": '["111","222"]' if c == COND else json.dumps([c + "-1", c + "-2"]),
                      "outcomePrices": json.dumps([str(state["price"]), str(round(1 - state["price"], 3))]),
                      "closed": state["closed"], "active": True} for c in conds])
    monkeypatch.setattr(net, "get", get)
    return state


def run(coro):
    import asyncio
    return asyncio.run(coro)


def test_quality_needs_a_long_green_record():
    assert predict.quality(good()["resolved"], good()["last_30d"]) > 0.5
    assert predict.quality(good(n=10)["resolved"]) is None                       # too few bets
    assert predict.quality(good(roi=1)["resolved"]) is None                      # ROI under the floor
    assert predict.quality(good()["resolved"], {"n": 8, "pnl": -50}) is None     # red this month


def test_score_parts_add_up_and_the_other_side_costs_points():
    w = [{"name": n, "q": 0.8, "usd": 4000, "avg_bet": 2000} for n in "xyz"]
    sc, parts, why = predict.score(w, [], fresh=1, move=0.0, timing="pre")
    assert sc == sum(parts.values()) <= 100 and parts["agree"] == 26 and parts["fresh"] == 5 and parts["price"] == 10
    assert sc > predict.score(w, [w[0]], move=0.0, timing="pre")[0]
    assert predict.score(w, [], move=0.05)[1]["price"] == 0   # ran up the whole limit: nothing left for price
    assert any("3 proven wallets" in x for x in why)


def test_three_proven_wallets_on_one_side_make_a_dry_bet(gamma):
    config.set_many({"predict_enabled": True})
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good()), D: ("lucky", good(n=8))})
    for w in (A, B, C, D):
        buy(w)
    note = run(predict.run_once())
    assert "1 new bet this look" in note
    t = db.one("SELECT * FROM predict_trades")
    assert t["side"] == "BUY" and t["token_id"] == "111" and abs(t["price"] - 0.42) < 1e-9   # 1¢ over the price shown
    assert 2.0 <= t["usd"] <= 4.0   # 2% of $100, up to twice that with a high score
    pick = db.one("SELECT * FROM predict_picks")
    assert pick["decision"] == "bet" and len(json.loads(pick["wallets"])) == 3   # the unproven wallet does not count
    # the next look does not bet the same market again
    run(predict.run_once())
    assert db.one("SELECT COUNT(*) AS n FROM predict_trades")["n"] == 1
    # the market ends with Yes winning: the bet pays out and the balance grows
    gamma["price"], gamma["closed"] = 1.0, True
    run(predict.run_once())
    r = db.one("SELECT * FROM predict_trades WHERE side='REDEEM'")
    assert r and r["usd"] == pytest.approx(t["shares"], abs=0.01)
    p = predict.portfolio()
    assert p["equity"] > 100 and p["win_rate"] == 100 and not p["held"]


def test_skips_when_the_price_ran_away_or_too_few_agree(gamma):
    config.set_many({"predict_enabled": True})
    rank(**{A: ("alpha", good()), B: ("beta", good())})
    buy(A)
    run(predict.run_once())
    assert not db.one("SELECT 1 AS x FROM predict_picks")   # one wallet is not agreement
    buy(B)
    gamma["price"] = 0.50   # 10¢ above what they paid
    run(predict.run_once())
    pick = db.one("SELECT * FROM predict_picks")
    assert pick["decision"] == "skip" and ("ran up" in pick["why"] or "under" in pick["why"])
    assert not db.one("SELECT 1 AS x FROM predict_trades")


def test_daily_loss_stop(gamma):
    config.set_many({"predict_enabled": True, "predict_min_score": 0})
    rank(**{A: ("alpha", good()), B: ("beta", good())})
    db.kv_set("predict_day", {"day": db.today(), "equity": 200.0})   # the day began at $200, now $100
    buy(A), buy(B)
    run(predict.run_once())
    assert "daily loss stop" in db.one("SELECT why FROM predict_picks")["why"]
    assert not db.one("SELECT 1 AS x FROM predict_trades")


def _hist(w, cond, outcome, ts, cost=2000.0, avg=0.5, won=True):
    pnl = cost * (1 / avg - 1) if won else -cost
    return {"condition_id": cond, "outcome": outcome, "cost": cost, "pnl": pnl, "avg_price": avg,
            "exit_price": 1.0 if won else 0.0, "ts": ts, "state": "won" if won else "lost", "title": f"m {cond}", "slug": cond,
            "event_slug": cond, "category": "sports", "value": 0.0, "price": 0.5, "how": "held", "name": ""}


def test_backtest_replays_agreement_without_looking_ahead():
    now = db.now()
    for w in (A, B, C):
        # a long green record well before the test window
        predict.remember(w, [_hist(w, f"0xold{i}", "Yes", now - 50 * 86400 - i * 3600, won=i % 3 != 0) for i in range(40)])
    for k in range(12):   # 12 markets in the last month that all three bought; 9 won
        t = now - (20 - k) * 86400
        for w in (A, B, C):
            predict.remember(w, [_hist(w, f"0xnew{k}", "Yes", t, avg=0.5, won=k % 4 != 0)])
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    config.set_many({"predict_min_wallets": 3, "predict_min_score": 40})
    res = predict.backtest()
    assert res["span"]["wallets"] == 3
    cur = res["current"]
    assert cur["bets"] == 12 and cur["won"] == 9 and cur["profit"] > 0 and len(cur["curve"]) == 13
    # each bet came in 2¢ over the wallets' price: a win pays 1/0.52 - 1
    first_win = next(b for b in reversed(cur["list"]) if b["pnl"] > 0)
    assert first_win["entry"] == pytest.approx(0.52)
    four = next(g for g in res["grid"] if g["min_wallets"] == 4 and g["min_score"] == 40)
    assert four["bets"] == 0   # only three wallets ever agreed


def test_ranker_hands_history_to_predictbot(monkeypatch):
    async def fetch(w, light=False):
        return [_hist(w, "0x1", "Yes", db.now() - 86400), {**_hist(w, "0x2", "No", db.now()), "state": "open"}], False, "v2"
    monkeypatch.setattr(wallets, "fetch_positions", fetch)
    db.run("INSERT INTO whale_wallets(wallet,name,pnl,vol,rank,refreshed_ts) VALUES(?,?,?,?,?,?)", (A, "alpha", 1, 1, 1, db.now()))
    run(wallets.rank_run_once())
    rows = db.all("SELECT * FROM predict_history")
    assert [(r["wallet"], r["condition_id"]) for r in rows] == [(A, "0x1")]   # open bets are not kept


def test_api(monkeypatch, gamma):
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    from app import main
    monkeypatch.setattr(db, "connect", lambda *a, **k: db.conn())
    with TestClient(main.app) as c:
        d = c.get("/api/predict").json()
        assert d["enabled"] is False and d["portfolio"]["equity"] == 100 and d["backtest"] is None
        assert c.post("/api/predict/backtest", headers=H).status_code == 409   # no history yet
        predict.remember(A, [_hist(A, "0x1", "Yes", db.now() - 86400)])
        assert c.post("/api/predict/backtest", headers=H).json()["backtest"]["span"]["wallets"] == 1
        assert c.post("/api/predict/reset-dry", headers=H).json()["ok"]
        assert "PredictBOT" in c.get("/").text


def test_old_holds_never_count_as_new_buyers(gamma):
    config.set_many({"predict_enabled": True, "predict_min_score": 0})
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    buy(A)                                    # only one proven wallet bought lately...
    predict.remember(B, [{**_hist(B, COND, "Yes", db.now()), "state": "open", "cost": 5000.0, "avg_price": 0.35}])
    predict.remember(C, [{**_hist(C, COND, "No", db.now()), "state": "open", "cost": 800.0, "avg_price": 0.6}])
    run(predict.run_once())                   # ...but another holds the same side, a third the other side
    assert not db.one("SELECT 1 FROM predict_picks")
    assert not db.one("SELECT 1 FROM predict_trades")
    buy(B)
    run(predict.run_once())
    pick = db.one("SELECT * FROM predict_picks")
    ws = json.loads(pick["wallets"])
    assert sorted((w["name"], w["holds"]) for w in ws) == [("alpha", False), ("beta", False)]
    assert pick["against"] == 1 and "2 proven wallets bought it" in pick["reasons"]
    assert pick["whale_price"] == pytest.approx(0.40)   # the price they paid comes from the fresh buys only
    # holding alone, with nobody buying lately, is not a reason to bet
    db.run("DELETE FROM whale_trades"), db.run("DELETE FROM predict_picks"), db.run("DELETE FROM predict_trades")
    run(predict.run_once())
    assert not db.one("SELECT 1 AS x FROM predict_picks")


def test_wider_pool_and_its_buys(monkeypatch, gamma):
    config.set_many({"predict_enabled": True})
    asked = []

    async def api(v2, v1, params, v1_params=None):
        asked.append((v2, params.get("category"), params.get("timePeriod"), params.get("user")))
        if "leaderboard" in v2:
            if params["category"] == "CRYPTO":
                raise net.HttpError("400 unknown category")
            return [{"proxyWallet": B if params["category"] == "SPORTS" else C, "userName": "x", "pnl": 1}]
        return [{"proxyWallet": params["user"], "side": "BUY", "conditionId": COND, "outcome": "Yes", "size": 5000, "price": 0.4,
                 "usdcSize": 2000, "timestamp": db.now() - 60, "transactionHash": "0xt" + params["user"][-4:], "title": "Will it rain?"}]
    monkeypatch.setattr(predict.whales, "_api", api)
    assert run(predict.refresh_pool()) == 2 and sorted(w for w, _ in predict.pool()) == [B, C]
    assert A not in [w for w, _ in wallets.rank_wallets()] and B in [w for w, _ in wallets.rank_wallets()]
    db.run("INSERT INTO whale_wallets(wallet,name,pnl,vol,rank,refreshed_ts) VALUES(?,?,?,?,?,?)", (A, "alpha", 1, 1, 1, db.now()))
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    buy(A)
    run(predict.run_once())
    users = {u for v2, _, _, u in asked if "trades" in v2}
    assert users == {B, C}   # the Whale Tracker already reads A
    assert db.one("SELECT COUNT(*) AS n FROM predict_buys")["n"] == 2
    assert len(json.loads(db.one("SELECT wallets FROM predict_picks")["wallets"])) == 3
    config.set_many({"predict_more_wallets": False})
    assert predict.pool() == []


def test_old_whale_trades_table_and_busy_bots(gamma):
    # an Umbrel installed before outcome_index existed has it as the LAST column of whale_trades
    db.run("DROP TABLE whale_trades")
    db.run("CREATE TABLE whale_trades (id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, wallet TEXT NOT NULL, condition_id TEXT NOT NULL, "
           "outcome TEXT, size REAL, price REAL, usd REAL, ts INTEGER NOT NULL, title TEXT, slug TEXT, event_slug TEXT, outcome_index INTEGER)")
    config.set_many({"predict_enabled": True, "predict_min_score": 0, "predict_min_wallets": 3})
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good()), D: ("botty", good())})
    buy(A)
    for w in (B, C):   # the wider pool's buys sit in predict_buys
        db.run("INSERT INTO predict_buys(uid,wallet,condition_id,outcome,outcome_index,size,price,usd,ts,title,slug,event_slug) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (f"pb{w}", w, COND, "Yes", 0, 7500, 0.4, 3000.0, db.now() - 300, "Will it rain?", "rain", "rain-event"))
    for i in range(400):   # D buys all day long: a bot, ignored
        buy(D, usd=600, ago=60 + i)
    run(predict.run_once())
    pick = db.one("SELECT * FROM predict_picks")
    assert pick["title"] == "Will it rain?"
    assert sorted(w["name"] for w in json.loads(pick["wallets"])) == ["alpha", "beta", "gamma"]
    assert db.one("SELECT COUNT(*) AS n FROM predict_trades")["n"] == 1


def test_one_event_and_a_falling_price_are_limited(gamma):
    config.set_many({"predict_enabled": True, "predict_min_score": 0, "predict_max_per_event": 1})
    rank(**{A: ("alpha", good()), B: ("beta", good())})
    for w in (A, B):
        buy(w)
    run(predict.run_once())
    assert db.one("SELECT COUNT(*) AS n FROM predict_trades")["n"] == 1
    for w in (A, B):   # another market of the same event (buy() puts every market in "rain-event")
        buy(w, cond="0xbeef")
    run(predict.run_once())
    assert "on this event" in db.one("SELECT why FROM predict_picks WHERE condition_id='0xbeef'")["why"]
    config.set_many({"predict_max_per_event": 0})
    gamma["price"] = 0.20   # 20¢ under what they paid
    run(predict.run_once())
    assert "price fell" in db.one("SELECT why FROM predict_picks WHERE condition_id='0xbeef'")["why"]


class FakeTrader:
    orders: list = []
    fail = False

    def __init__(self, client):
        pass

    async def buy(self, token_id, usd, max_price, ref_price):
        FakeTrader.orders.append((token_id, usd, max_price))
        if FakeTrader.fail:
            return {"ok": False, "error": "no liquidity"}
        return {"ok": True, "usd": usd, "shares": round(usd / 0.42, 4), "price": 0.42, "order_id": "ord-1"}

    async def sell(self, token_id, shares, min_price, ref_price):
        FakeTrader.orders.append(("sell", token_id, shares, min_price))
        return {"ok": True, "usd": round(shares * 0.40, 4), "shares": shares, "price": 0.40, "order_id": "ord-2"}


@pytest.fixture
def poly(monkeypatch):
    from app import copytrade
    state = {"cash": 57.5}

    class Client:
        async def get_balance_allowance(self, asset_type=None):
            if state["cash"] is None:
                raise RuntimeError("bad key")
            return type("B", (), {"balance": str(int(state["cash"] * 1e6))})()

    async def live_client():
        return Client()
    monkeypatch.setattr(copytrade, "live_client", live_client)
    monkeypatch.setattr(copytrade, "LiveTrader", FakeTrader)
    FakeTrader.orders, FakeTrader.fail = [], False
    config.set_many({"polymarket_private_key": "0x" + "1" * 64})
    return state


def test_going_live_reads_the_real_balance_and_bets_real_money(gamma, poly):
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    config.set_many({"predict_enabled": True})
    poly["cash"] = None
    with pytest.raises(RuntimeError):
        run(predict.go_live())
    assert config.get("predict_mode") == "dry_run"          # an unreadable balance keeps it in dry run
    poly["cash"] = 57.5
    run(predict.go_live())
    p = predict.portfolio()
    assert p["mode"] == "live" and p["cash"] == 57.5 and p["start"] is None
    assert [h["equity"] for h in predict.history()] == [57.5]   # the graph starts afresh at the real balance
    for w in (A, B, C):
        buy(w)
    run(predict.run_once())
    t = db.one("SELECT * FROM predict_trades")
    assert t["mode"] == "live" and t["order_id"] == "ord-1" and t["usd"] == int(t["usd"]) >= 1
    assert FakeTrader.orders and FakeTrader.orders[0][2] <= 0.46     # never above price + the run-up limit
    assert predict.portfolio("dry")["bets"] == 0                     # the dry ledger is untouched
    predict.go_dry()
    assert predict.portfolio()["mode"] == "dry" and predict.portfolio()["bets"] == 0


def test_three_failed_live_orders_switch_predictbot_off(gamma, poly):
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    config.set_many({"predict_enabled": True})
    run(predict.go_live())
    FakeTrader.fail = True
    for i, cond in enumerate(("0xa1", "0xa2", "0xa3")):
        for w in (A, B, C):
            buy(w, cond=cond, ago=600 + i)
        run(predict.run_once())
    assert len(FakeTrader.orders) == 3 and config.get("predict_enabled") is False
    assert "no liquidity" in predict.view()["stopped"]["why"]   # the tab says why, the log may have rolled over
    assert not db.one("SELECT 1 AS x FROM predict_trades")


def test_mode_buttons_over_the_api(monkeypatch, gamma, poly):
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    from app import main, copytrade
    monkeypatch.setattr(db, "connect", lambda *a, **k: db.conn())
    with TestClient(main.app) as c:
        d = c.post("/api/predict/mode", json={"mode": "live"}, headers=H).json()
        assert d["mode"] == "live" and d["portfolio"]["cash"] == 57.5 and d["enabled"] is False
        assert c.post("/api/predict/enable", json={"enabled": True}, headers=H).json()["enabled"] is True
        assert c.post("/api/predict/mode", json={"mode": "dry_run"}, headers=H).json()["mode"] == "dry"
        assert c.post("/api/predict/mode", json={"mode": "x"}, headers=H).status_code == 400
        # CopyBot: going live reads the balance and starts its graph afresh
        db.run("INSERT INTO copy_equity(ts,mode,equity,cash,positions,pnl) VALUES(?,?,?,?,?,?)", (db.now() - 999, "live", 13, 13, 0, 0))
        v = c.post("/api/copy/mode", json={"mode": "live"}, headers=H).json()
        assert v["mode"] == "live" and v["portfolio"]["cash"] == 57.5 and [h["equity"] for h in v["history"]] == [57.5]
        assert c.post("/api/copy/enable", json={"enabled": True}, headers=H).json()["enabled"] is True
        assert c.post("/api/copy/mode", json={"mode": "dry_run"}, headers=H).json()["mode"] == "dry"
        poly["cash"] = None
        r = c.post("/api/copy/mode", json={"mode": "live"}, headers=H)
        assert r.status_code == 400 and copytrade.cfg("copy_mode") == "dry_run"


def test_price_limits_are_whole_cents():
    """Polymarket refused "max_price must conform to tick size 0.01" for 0.301 (price + run-up limit)."""
    from app import copytrade
    sent = {}

    class Client:
        async def place_market_order(self, **kw):
            sent.update(kw)
            return type("R", (), {"ok": True, "making_amount": "3", "taking_amount": "10", "order_id": "x"})()
    t = copytrade.LiveTrader(Client())
    run(t.buy("1", 3, 0.211 + 0.09, 0.211))
    assert sent["max_price"] == "0.30"
    run(t.sell("1", 10, 0.553, 0.6))
    assert sent["min_price"] == "0.56"
    assert copytrade.LiveTrader.cents_down(0.3) == 0.3 and copytrade.LiveTrader.cents_down(0.999) == 0.99


def test_sells_when_most_of_the_wallets_got_out(gamma, monkeypatch):
    from app import copytrade
    config.set_many({"predict_enabled": True})
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    for w in (A, B, C):
        buy(w)
    run(predict.run_once())
    t = db.one("SELECT * FROM predict_trades WHERE side='BUY'")
    holds = {A: 1000.0, B: 800.0, C: 500.0}

    async def open_positions(wallet, cond, check=False):
        return ({"111": (holds[wallet], 0.4)} if holds[wallet] else {}), True
    monkeypatch.setattr(copytrade, "open_positions", open_positions)

    def look(ago):   # the next check, as if the bet and the last check were `ago` seconds older
        db.run("UPDATE predict_trades SET ts=ts-?", (ago,))
        st = db.kv_get("predict_exit") or {}
        for v in st.values():
            v["checked"] -= ago
            v["out_since"] = v["out_since"] and v["out_since"] - ago
        db.kv_set("predict_exit", st)
        db.run("UPDATE predict_prices SET ts=?", (db.now(),))
        return run(predict.follow_exits())

    assert look(900) == []                  # all three still in
    holds[A] = 0.0
    assert look(400) == []                  # one of three out: not a majority
    holds[B] = 100.0                        # under a quarter of the 800 it held
    assert look(400) == []                  # two of three out: checked again before selling
    sold = look(60)
    assert len(sold) == 1 and sold[0]["side"] == "SELL" and "2 of 3" in sold[0]["reason"]
    assert sold[0]["shares"] == pytest.approx(t["shares"]) and sold[0]["price"] == pytest.approx(0.41)
    assert not predict.portfolio()["held"]
    assert look(400) == []                  # nothing left to sell
    gamma["price"], gamma["closed"] = 1.0, True
    run(predict.upkeep())
    assert not db.one("SELECT 1 AS x FROM predict_trades WHERE side='REDEEM'")   # sold before the end: no payout


def test_an_unreadable_wallet_sells_nothing(gamma, monkeypatch):
    from app import copytrade
    config.set_many({"predict_enabled": True})
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    for w in (A, B, C):
        buy(w)
    run(predict.run_once())
    db.run("UPDATE predict_trades SET ts=ts-3600")

    async def open_positions(wallet, cond, check=False):
        if wallet == C:
            raise ValueError("the market filter was not applied")
        return {}, True
    monkeypatch.setattr(copytrade, "open_positions", open_positions)
    for _ in range(3):
        st = db.kv_get("predict_exit") or {}
        for v in st.values():
            v["checked"], v["out_since"] = 0, v["out_since"] and v["out_since"] - 100
        db.kv_set("predict_exit", st)
        assert run(predict.follow_exits()) == []


def test_live_bet_is_sold_for_real_when_the_wallets_leave(gamma, poly, monkeypatch):
    from app import copytrade
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    config.set_many({"predict_enabled": True})
    run(predict.go_live())
    for w in (A, B, C):
        buy(w)
    run(predict.run_once())
    t = db.one("SELECT * FROM predict_trades WHERE side='BUY'")
    db.run("UPDATE predict_trades SET ts=ts-3600")

    async def open_positions(wallet, cond, check=False):
        return {}, True
    monkeypatch.setattr(copytrade, "open_positions", open_positions)
    db.run("UPDATE predict_prices SET ts=?", (db.now(),))
    assert run(predict.follow_exits()) == []
    st = db.kv_get("predict_exit")
    for v in st.values():
        v["out_since"] -= 60
    db.kv_set("predict_exit", st)
    sold = run(predict.follow_exits())
    assert sold and sold[0]["mode"] == "live" and sold[0]["order_id"] == "ord-2"
    s = FakeTrader.orders[-1]
    assert s[0] == "sell" and s[2] == pytest.approx(t["shares"]) and s[3] == pytest.approx(0.41 - 0.05)


def test_manual_bet_is_followed_out_with_its_wallets(monkeypatch, gamma):
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    from app import main, copytrade
    monkeypatch.setattr(db, "connect", lambda *a, **k: db.conn())
    config.set_many({"predict_enabled": True, "predict_min_score": 99})   # PredictBOT itself skips everything
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    for w in (A, B, C):
        buy(w)
    run(predict.run_once())
    pick = db.one("SELECT * FROM predict_picks")
    assert pick["decision"] == "skip" and not db.one("SELECT 1 AS x FROM predict_trades")
    with TestClient(main.app) as c:
        assert c.post("/api/predict/bet", json={"pick_id": pick["id"], "usd": 0.5}, headers=H).status_code == 409
        d = c.post("/api/predict/bet", json={"pick_id": pick["id"], "usd": 7}, headers=H).json()
        assert d["portfolio"]["bought"] == 7 and d["held"][0]["condition_id"] == COND
        assert c.post("/api/predict/bet", json={"pick_id": pick["id"], "usd": 7}, headers=H).status_code == 409   # one bet a market
        assert c.post("/api/predict/bet", json={"pick_id": 999, "usd": 7}, headers=H).status_code == 404
    t = db.one("SELECT * FROM predict_trades")
    assert t["pick_id"] == pick["id"] and "your own bet" in t["reason"]
    assert db.one("SELECT decision, why FROM predict_picks WHERE id=?", (pick["id"],))["why"] == "your own bet"
    # the wallets leave: the manual bet is sold like PredictBOT's own

    async def open_positions(wallet, cond, check=False):
        return {}, True
    monkeypatch.setattr(copytrade, "open_positions", open_positions)
    db.run("UPDATE predict_trades SET ts=ts-3600")
    db.run("UPDATE predict_prices SET ts=?", (db.now(),))
    assert run(predict.follow_exits()) == []
    st = db.kv_get("predict_exit")
    for v in st.values():
        v["out_since"] -= 60
    db.kv_set("predict_exit", st)
    assert run(predict.follow_exits())[0]["side"] == "SELL"


def test_manual_live_bet_places_a_real_order(gamma, poly):
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    config.set_many({"predict_enabled": True, "predict_min_score": 99})
    run(predict.go_live())
    for w in (A, B, C):
        buy(w)
    run(predict.run_once())
    pick = db.one("SELECT * FROM predict_picks")
    row = run(predict.manual_bet(pick["id"], 5.7))
    assert row["mode"] == "live" and row["order_id"] == "ord-1" and FakeTrader.orders[-1][1] == 5   # whole dollars
    FakeTrader.fail = True
    db.run("DELETE FROM predict_trades")
    with pytest.raises(RuntimeError):
        run(predict.manual_bet(pick["id"], 5))
    assert config.get("predict_enabled") is True and not db.kv_get("predict_fails")   # a failed manual bet doesn't count toward stopping


def test_a_deposit_is_not_profit(gamma, poly):
    rank(**{A: ("alpha", good()), B: ("beta", good()), C: ("gamma", good())})
    config.set_many({"predict_enabled": True, "predict_daily_loss_pct": 5})
    run(predict.go_live())                       # $57.50
    for w in (A, B, C):
        buy(w)
    run(predict.run_once())
    bet = db.one("SELECT usd FROM predict_trades")["usd"]
    poly["cash"] = 57.5 - bet + 100              # you add $100 to the account
    db.kv_set("predict_live_cash", {"usd": 0, "ts": 0})
    run(predict.upkeep())
    predict.snapshot(force=True)
    v = predict.view()
    assert v["portfolio"]["cash"] == pytest.approx(157.5 - bet)   # sizing sees the new money
    assert abs(v["result"]["pnl"]) < 0.5 and abs(v["history"][-1]["equity"] - 57.5) < 0.5   # the graph does not jump
    poly["cash"] = 1.0                           # and taking it out again is no loss: no daily stop
    db.kv_set("predict_live_cash", {"usd": 0, "ts": 0})
    run(predict.upkeep())
    assert predict.view()["day_stop"] is False


def test_replay_periods_share_cutoff_and_reset_balance(monkeypatch):
    now = db.now()
    monkeypatch.setattr(db, "now", lambda: now)
    config.set_many({"predict_min_wallets": 3, "predict_min_score": 40})
    for w in (A, B, C):
        predict.remember(w, [_hist(w, f"old{i}", "Yes", now - 90 * 86400 - i, won=i % 3 != 0)
                             for i in range(40)])
        for age in (61, 60, 31, 30, 11, 10, 1, -1):
            predict.remember(w, [_hist(w, f"age{age}", "Yes", now - age * 86400)])
    bt = predict.backtest()
    assert [(p["days"], p["bets"]) for p in bt["periods"]] == [(10, 2), (30, 4), (60, 6)]
    for p in bt["periods"]:
        assert p["profit"] == predict.backtest(p["days"])["current"]["profit"]
        assert "list" not in p
    assert not predict.stale_replay(bt)
    assert predict.stale_replay({"ts": now})
    config.set_many({"predict_min_wallets": 4})
    assert predict.stale_replay(bt)
    assert predict.view()["backtest"] is None
    assert all(p["bets"] == 0 and p["roi"] is None for p in predict.backtest()["periods"])


def test_forward_tracks_only_automatic_entries_and_complete_exits(gamma):
    rank(**{w: (w, good()) for w in (A, B, C)})
    for w in (A, B, C):
        buy(w)
    run(predict.run_once())
    t = db.one("SELECT * FROM predict_trades WHERE side='BUY'")
    assert t["rule_run"] == predict.rule_run()["id"]
    db.run("INSERT INTO predict_trades(ts,side,token_id,shares,usd) VALUES(1,'BUY','manual',2,1)")
    db.run("INSERT INTO predict_trades(ts,side,token_id,shares,usd) VALUES(2,'SELL',?,?,?)",
           (t["token_id"], t["shares"]/2, t["usd"]))
    f = predict.forward_results()
    assert f["opened"] == 1 and f["closed"] == 0 and f["roi"] is None
    db.run("INSERT INTO predict_trades(ts,side,token_id,shares,usd) VALUES(3,'REDEEM',?,?,?)",
           (t["token_id"], t["shares"]/2, t["usd"]))
    f = predict.forward_results()
    assert f["opened"] == 0 and f["won"] == f["closed"] == 1
    assert f["roi"] == 100 and f["profit"] == t["usd"]
    predict.backtest()
    assert predict.forward_results() == f
    predict.reset_dry()
    assert predict.forward_results()["closed"] == 0


def test_forward_rule_changes_isolate_old_positions_even_in_same_second(monkeypatch):
    now = db.now()
    monkeypatch.setattr(db, "now", lambda: now)
    first = predict.rule_run()
    db.run("INSERT INTO predict_trades(ts,side,token_id,shares,usd,rule_run) VALUES(?, 'BUY','old',2,1,?)",
           (now, first["id"]))
    config.set_many({"predict_min_wallets": 4})
    assert predict.forward_results()["opened"] == 0
    config.set_many({"predict_min_wallets": first["config"]["min_wallets"]})
    db.run("INSERT INTO predict_trades(ts,side,token_id,shares,usd) VALUES(?, 'REDEEM','old',2,2)", (now,))
    assert predict.forward_results()["closed"] == 0
    second = predict.rule_run()
    assert second["id"] != first["id"]
    db.kv_set("predict_paper_strategy", "Classic")
    assert predict.rule_run()["id"] != second["id"]
    assert predict.portfolio()["pnl"] == 1


def signal_setup():
    rank(**{w: (w, good()) for w in (A, B, C)})
    config.set_many({"predict_enabled": True, "predict_min_score": 0})
    for w in (A, B, C):
        buy(w)


def test_declining_price_and_correlated_exposure(gamma):
    assert predict.score([], [], move=-.069)[1]["price"] == 0
    assert predict.score([], [], move=-.02)[1]["price"] == 6
    signal_setup()
    db.run("UPDATE whale_trades SET title='Will Bitcoin fall?'")
    run(predict.run_once())
    for w in (A, B, C):
        buy(w, cond="other")
    db.run("UPDATE whale_trades SET title='BTC below 30000?', event_slug='different' WHERE condition_id='other'")
    run(predict.run_once())
    assert db.one("SELECT count(*) n FROM predict_trades")["n"] == 1
    assert "asset" in db.one("SELECT why FROM predict_picks WHERE condition_id='other'")["why"]
    assert not predict._asset_conflict(dict(title="Ethereum"))


def test_game_started_after_buys(gamma, monkeypatch):
    signal_setup()
    db.run("UPDATE whale_trades SET title='NBA game'")
    run(predict.run_once())
    assert "sport" in db.one("SELECT why FROM predict_picks")["why"]
    monkeypatch.setattr(predict, "market_times", lambda m: dict(start_kind="game", start_ts=db.now()-1))
    run(predict.run_once())
    assert not db.one("SELECT 1 FROM predict_trades")
    monkeypatch.setattr(predict, "market_times", lambda m: dict(start_kind="game", start_ts=db.now()+60))
    run(predict.run_once())
    assert db.one("SELECT 1 FROM predict_trades")


def test_pause_preserves_run_and_settlement(gamma):
    signal_setup()
    run(predict.run_once())
    series = predict.rule_run()
    config.set_many({"predict_pause_entries": True})
    gamma.update(closed=True, price=1)
    assert "paused" in run(predict.run_once())
    assert db.one("SELECT 1 FROM predict_trades WHERE side='REDEEM'")
    assert predict.rule_run() == series
    with pytest.raises(ValueError, match="stopped"):
        run(predict.manual_bet(1, 2))


def test_delayed_single_fill(gamma, poly, monkeypatch):
    from app import copytrade, predict_review
    from test_review_auto import OID, Poly, order, fill
    signal_setup()
    run(predict.go_live())

    async def delayed(self, *args):
        FakeTrader.orders.append(args)
        return dict(ok=False, uncertain=True, order_id=OID)

    monkeypatch.setattr(FakeTrader, "buy", delayed)
    run(predict.run_once())
    job = predict_review.pending()["111"]
    assert not db.one("SELECT 1 FROM predict_trades")
    run(predict.run_once())
    assert len(FakeTrader.orders) == 1
    with pytest.raises(ValueError):
        predict_review.resolve("111", job["ref"], True, 100, 50, manual=True)
    exchange = Poly(order("MATCHED", 1), [fill(size=1)])

    async def client():
        return exchange

    monkeypatch.setattr(copytrade, "live_client", client)
    run(predict_review.check())
    run(predict_review.check())
    assert not predict_review.pending()
    t = db.one("SELECT * FROM predict_trades")
    assert t["order_id"] == OID and t["shares"] == 1 and t["rule_run"] == predict.rule_run()["id"]
    assert db.one("SELECT count(*) n FROM predict_trades")["n"] == 1
    assert db.one("SELECT decision FROM predict_picks")["decision"] == "bet"
    with pytest.raises(ValueError):
        predict_review.resolve("111", job["ref"], False)


def test_timeout_no_repost_and_manual_review(gamma, poly, monkeypatch):
    from app import predict_review
    signal_setup()
    run(predict.go_live())

    async def timeout(self, *args):
        FakeTrader.orders.append(args)
        raise TimeoutError()

    monkeypatch.setattr(FakeTrader, "buy", timeout)
    run(predict.run_once())
    run(predict.run_once())
    job = predict_review.pending()["111"]
    assert len(FakeTrader.orders) == 1 and not job["order_id"]
    predict_review.resolve("111", job["ref"], False, manual=True)
    assert not predict_review.pending() and not db.one("SELECT 1 FROM predict_trades")


def test_dry_run_with_entries_paused_can_finish_live_sale(gamma, poly, monkeypatch):
    from app import predict_review
    signal_setup()
    run(predict.go_live())
    run(predict.run_once())
    b = predict._open_bets()[0]
    predict.go_dry()
    config.set_many({"predict_pause_entries": True})

    async def lost(self, *args):
        FakeTrader.orders.append(args)
        raise TimeoutError()

    monkeypatch.setattr(FakeTrader, "sell", lost)
    assert run(predict._exit_sale(b, .45, "sold")) is None
    job = predict_review.pending()["111"]
    assert job["side"] == "SELL"
    assert run(predict._exit_sale(b, .45, "sold")) is None
    assert len(FakeTrader.orders) == 2
    db.run("UPDATE predict_prices SET closed=1, price=1")
    assert not predict.settle()
    predict_review.resolve("111", job["ref"], True, b["left_sh"], b["left_sh"]*.45, manual=True)
    assert not predict.settle()
    assert not predict._open_bets()
    assert db.one("SELECT count(*) n FROM predict_trades WHERE side='SELL' AND mode='live'")["n"] == 1


def test_stop_while_signing(gamma, poly, monkeypatch):
    signal_setup()
    run(predict.go_live())

    async def interrupted(self, *args):
        config.set_many({"predict_pause_entries": True})
        self.before_post()
        pytest.fail("Placed after pause")

    monkeypatch.setattr(FakeTrader, "buy", interrupted)
    run(predict.run_once())
    assert not predict.predict_review.pending()
    assert not db.one("SELECT 1 FROM predict_trades")
