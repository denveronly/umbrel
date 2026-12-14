import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app import config, copystream, copytrade, db, net

W = "0x" + "ab" * 20
TOK = "1234567890"


def trade(i, side="BUY", usd=170000.0, price=0.5, ts=None, tok=TOK, title="Counter-Strike: NAVI vs FURIA"):
    # every outcome is its own market here, unless a test says otherwise (two outcomes of one market are opposite sides)
    return {"proxyWallet": W, "side": side, "asset": tok, "conditionId": "0xc1" if tok == TOK else f"0xc{tok}", "outcome": "NAVI",
            "size": usd / price, "price": price, "usdcSize": usd, "timestamp": ts or db.now() - 5,
            "transactionHash": f"0xtx{i}", "title": title, "slug": "navi", "eventSlug": "navi-furia"}


class Feed:
    def __init__(self):
        self.trades, self.left, self.pos, self.asked, self.down = [], None, None, [], set()

    async def __call__(self, v2, v1, params, v1_params=None):
        if "trades" in v2:
            who = str(params.get("user", "")).lower()
            self.asked.append(who)
            if who in self.down:
                raise RuntimeError("feed down")
            return [t for t in self.trades if not who or t["proxyWallet"].lower() == who]
        if self.pos is not None:   # what Polymarket lists as the wallet's positions (shares and average price)
            return [{"asset": k, "size": sh, "avgPrice": avg} for k, (sh, avg) in self.pos.items()]
        return [] if self.left is None else [{"asset": TOK, "size": self.left, "outcome": "NAVI"}]


class Fake:
    def __init__(self, ok=True, error="not_enough_balance: no money"):
        self.calls, self.ok, self.error, self.real = [], ok, error, None

    async def buy(self, token_id, usd, max_price, ref_price):
        self.calls.append(("BUY", token_id, usd, max_price))
        return {"ok": True, "usd": usd, "shares": usd / ref_price, "price": ref_price, "order_id": "o1"} if self.ok \
            else {"ok": False, "error": self.error}

    async def sell(self, token_id, shares, min_price, ref_price):
        self.calls.append(("SELL", token_id, shares, min_price))
        return {"ok": True, "usd": shares * ref_price, "shares": shares, "price": ref_price, "order_id": "o2"}

    async def shares(self, token_id):
        return self.real


@pytest.fixture
def setup(monkeypatch):
    feed, fake, sent = Feed(), Fake(), []
    monkeypatch.setattr(copytrade, "_api", feed)
    copytrade._looked.clear()
    copystream._heard.clear(), copystream.state.update(messages=0, heard=0, last_heard=0), copystream.pending()
    copystream._wanted = (0.0, frozenset())

    async def trader():
        return fake

    async def send_html(text, button=None):
        sent.append(text)

    monkeypatch.setattr(copytrade, "trader", trader)

    async def no_extra(path, params):
        return []

    monkeypatch.setattr(copytrade, "_v2_rows", no_extra)

    async def no_lookup(conds):
        return None

    monkeypatch.setattr(copytrade.whales, "_lookup_times", no_lookup)

    async def no_prices():
        return 0

    monkeypatch.setitem(copytrade.__dict__, "refresh_prices_real", copytrade.refresh_prices)
    monkeypatch.setattr(copytrade, "refresh_prices", no_prices)
    config.set_many({"copy_dry_balance": 100000})
    monkeypatch.setattr(copytrade.brief, "send_html", send_html)
    config.set_many({"copy_enabled": True, "copy_wallets": f"Navi=0x{'AB' * 20}", "telegram_bot_token":
                     "123456789:AAEabcdefghijklmnopqrstuvwxyz1234567", "telegram_chat_id": "42"})
    return feed, fake, sent


def run():
    async def look():
        note = await copytrade.run_once()
        await copytrade.drain()   # Telegram alerts, prices and exits are done beside the look: wait for them here
        return note
    return asyncio.run(look())


def test_sizing_follows_denis_examples():
    assert copytrade.size_usd(1_700_000) == 170
    assert copytrade.size_usd(170_000) == 17
    assert copytrade.size_usd(17_000) == 2       # $1.70 rounded up
    assert copytrade.size_usd(500) == 1          # never under Polymarket's $1 minimum
    config.set_many({"copy_pct": 0.1})
    assert copytrade.size_usd(17_000) == 17
    config.set_many({"copy_sizing": "fixed", "copy_fixed_usd": 5})
    assert copytrade.size_usd(1_700_000) == 5


def test_safe_defaults():
    assert config.get("copy_enabled") is False and copytrade.mode() == "dry"
    with pytest.raises(ValueError):
        config.set_many({"polymarket_private_key": "word " * 12})
    with pytest.raises(ValueError, match="Relayer API key"):
        config.set_many({"polymarket_private_key": "01a2706b-4c80-7c0a-b67a-8d0000016194"})
    with pytest.raises(ValueError, match="wallet address"):
        config.set_many({"polymarket_private_key": "0x" + "86" * 20})
    config.set_many({"polymarket_relayer_key": "01A2706B-4c80-7c0a-b67a-8d0000016194",
                     "polymarket_relayer_address": "0x" + "86" * 20})
    assert config.get("polymarket_relayer_key") == "01a2706b-4c80-7c0a-b67a-8d0000016194"
    config.set_many({"polymarket_private_key": "AB" * 32})
    assert config.get("polymarket_private_key") == "0x" + "AB" * 32
    assert all(s.get("is_set") is not None for s in config.public() if s["key"] == "polymarket_private_key")
    assert not any("value" in s for s in config.public() if s["key"] == "polymarket_private_key")


def test_history_is_never_copied_then_new_buys_are(setup):
    feed, fake, sent = setup
    feed.trades = [trade(1)]
    run()
    assert fake.calls == [] and db.one("SELECT COUNT(*) AS n FROM copy_trades")["n"] == 0
    feed.trades = [trade(1), trade(2, usd=1_700_000)]
    note = run()
    assert fake.calls == [("BUY", TOK, 170, 0.53)]
    row = db.one("SELECT * FROM copy_trades")
    assert row["status"] == "dry" and row["usd"] == 170 and row["mode"] == "dry"
    assert "dry run" in sent[0] and "$170" in sent[0] and "1 new trade" in note


def test_split_fills_are_one_copy_and_caps_hold(setup):
    feed, fake, _ = setup
    run()
    config.set_many({"copy_max_bet_usd": 100, "copy_daily_usd": 120})
    feed.trades = [trade(i, usd=170_000, price=0.5 + i / 1000) for i in range(10)]  # $1.7M in 10 fills
    run()
    assert len(fake.calls) == 1 and fake.calls[0][2] == 100      # one order, clipped to the per-bet cap
    feed.trades.append(trade(99, usd=500_000, tok="999"))
    run()
    assert fake.calls[1][2] == 20                                 # only what is left of the daily $120
    feed.trades.append(trade(100, usd=500_000, tok="888"))
    run()
    assert len(fake.calls) == 2
    assert db.one("SELECT reason FROM copy_trades ORDER BY id DESC")["reason"] == "daily limit reached"


def test_filters_old_expensive_and_small(setup):
    feed, fake, _ = setup
    run()
    feed.trades = [trade(1, ts=db.now() - 600), trade(2, price=0.97, tok="2"), trade(3, usd=50, tok="3")]
    run()
    assert fake.calls == []
    reasons = [r["reason"] for r in db.all("SELECT reason FROM copy_trades ORDER BY id")]
    assert len(reasons) == 3 and "too late" in reasons[0] and "cap" in reasons[1] and "minimum" in reasons[2]


def test_mid_game_sell_sells_the_same_share(setup):
    feed, fake, sent = setup
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5)]          # we buy $20 = 40 shares
    run()
    feed.trades.append(trade(2, side="SELL", usd=100_000, price=0.6))  # whale sells 166,667 of 400,000 shares
    feed.left = 400_000 - 100_000 / 0.6
    run()
    side, tok, shares, min_price = fake.calls[-1]
    assert side == "SELL" and shares == pytest.approx(16.67, abs=0.01) and min_price == pytest.approx(0.57)
    assert copytrade.held_shares(TOK) == pytest.approx(23.33, abs=0.01)
    feed.trades.append(trade(3, side="SELL", usd=140_000, price=0.6))
    feed.left = 0
    run()
    assert fake.calls[-1][2] == pytest.approx(23.33, abs=0.01) and copytrade.held_shares(TOK) == 0
    assert "whale sold 100%" in sent[-1]


def test_never_sells_what_the_bot_did_not_buy(setup):
    feed, fake, _ = setup
    run()
    feed.trades = [trade(1, side="SELL")]
    run()
    assert fake.calls == [] and "none of this" in db.one("SELECT reason FROM copy_trades")["reason"]


def test_stops_itself_after_repeated_failures(setup, monkeypatch):
    feed, fake, sent = setup
    fake.ok = False
    run()
    for i in range(1, 3):
        feed.trades.append(trade(i, tok=str(i)))
        run()
    feed.trades.append(trade(3, tok="3"))
    with pytest.raises(copytrade.Stopped):
        run()
    assert config.get("copy_enabled") is False and "CopyBot stopped" in sent[-1]


def test_fill_or_kill_misses_dont_count_as_failures(setup):
    feed, fake, _ = setup
    fake.ok, fake.error = False, "fak_not_filled: nothing at that price"
    run()
    for i in range(1, 6):
        feed.trades.append(trade(i, tok=str(i)))
        run()
    assert config.get("copy_enabled") is True


def test_api_kill_switch_and_follow(setup, monkeypatch):
    from app import main
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    with TestClient(main.app) as c:
        h = {"X-Desk": "1"}
        c.put("/api/settings", json={"copy_enabled": True, "copy_wallets": f"Navi={W}"}, headers=h)
        r = c.post("/api/copy/wallets", json={"wallet": "0x" + "cd" * 20, "name": "Fan"}, headers=h).json()
        assert [w["name"] for w in r["wallets"]] == ["Navi", "Fan"]
        v = c.get("/api/copy").json()
        assert v["enabled"] and v["mode"] == "dry" and v["pct"] == 0.01 and not v["key_set"]
        c.post("/api/copy/stop", headers=h)
        assert c.get("/api/copy").json()["enabled"] is False
        r = c.delete("/api/copy/wallets/" + W, headers=h).json()
        assert [w["name"] for w in r["wallets"]] == ["Fan"]


EOA, PROXY, SAFE = "0x" + "86" * 20, "0x" + "aa" * 20, "0x" + "bb" * 20


def cands(proxy=13.0, safe_exists=False):
    return [{"type": "POLY_PROXY", "wallet": PROXY, "exists": True, "balance_usd": proxy},
            {"type": "GNOSIS_SAFE", "wallet": SAFE, "exists": safe_exists, "balance_usd": 0.0 if safe_exists else None},
            {"type": "DEPOSIT_WALLET", "wallet": "0x" + "dd" * 20, "exists": False, "balance_usd": None},
            {"type": "EOA", "wallet": EOA, "exists": True, "balance_usd": 0.0}]


def test_the_wallet_with_the_cash_is_picked_not_the_keys_own_address():
    # Denis's case: the Relayer key's address (the signer) was typed as the wallet -> "EOA, cash $0" while $13 sat in the proxy
    w, note = copytrade.pick_wallet(cands(), EOA)
    assert w["wallet"] == PROXY and "key's own address" in note and "saved" in note
    w, note = copytrade.pick_wallet(cands(), "")
    assert w["wallet"] == PROXY and "Found your" in note
    w, note = copytrade.pick_wallet(cands(), "0x" + "99" * 20)
    assert w["wallet"] == PROXY and "does not belong" in note
    assert copytrade.pick_wallet(cands(), PROXY) == (cands()[0], "")
    # nothing funded anywhere: still never trade from the bare key address when a Polymarket wallet exists
    w, note = copytrade.pick_wallet(cands(proxy=0.0), EOA)
    assert w["wallet"] == PROXY
    assert copytrade.pick_wallet(cands(proxy=0.0), PROXY)[1] == ""


def test_test_connection_saves_the_right_wallet(monkeypatch):
    async def fake_cands(key):
        return cands()

    async def no_geo(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr(copytrade, "candidates", fake_cands)
    monkeypatch.setattr(copytrade.net, "get", no_geo)
    assert asyncio.run(copytrade.self_test())["ok"] is False          # no key yet
    config.set_many({"polymarket_private_key": "11" * 32, "polymarket_wallet": EOA})
    r = asyncio.run(copytrade.self_test())
    assert r["ok"] and r["balance_usd"] == 13.0 and r["wallet"] == PROXY and "Switched" in r["note"]
    assert config.get("polymarket_wallet") == PROXY
    assert "note" not in asyncio.run(copytrade.self_test())


def test_wallet_derivation_runs_offline_and_a_dead_network_blames_nothing(monkeypatch):
    async def no_net(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr(copytrade.net, "get", no_net)
    monkeypatch.setattr(copytrade, "live_client", no_net)
    import polymarket._internal.actions.relayer.deployed as dep
    monkeypatch.setattr(dep, "fetch_deployed", no_net)
    import polymarket
    monkeypatch.setattr(polymarket.AsyncSecureClient, "create", no_net)
    config.set_many({"polymarket_private_key": "11" * 32, "polymarket_wallet": EOA})
    got = asyncio.run(copytrade.candidates("0x" + "11" * 32))
    assert [c["type"] for c in got] == ["POLY_PROXY", "GNOSIS_SAFE", "DEPOSIT_WALLET", "DEPOSIT_WALLET", "EOA"]
    assert len({c["wallet"] for c in got}) == 5 and got[-1]["wallet"] == "0x19e7e376e7c213b7e7e7e46cc70a5dd086daff2a"
    r = asyncio.run(copytrade.self_test())
    assert r["ok"] is False and "note" not in r and config.get("polymarket_wallet") == EOA


def test_far_off_markets_are_not_bought_but_their_sells_still_copy(setup):
    feed, fake, _ = setup
    run()

    def ends(cond, days):
        db.run("INSERT OR REPLACE INTO market_times(condition_id,end_ts,checked_ts) VALUES(?,?,?)",
               (cond, db.now() + days * 86400 + 3600, db.now()))

    far, near, unknown = trade(1, tok="1"), trade(2, tok="2"), trade(3, tok="3")
    far["conditionId"], near["conditionId"], unknown["conditionId"] = "0xFAR", "0xnear", "0xunknown"
    ends("0xfar", 200)
    ends("0xnear", 3)
    feed.trades = [far, near, unknown]
    run()
    assert [c[1] for c in fake.calls] == ["2", "3"]                      # the 200-day market is skipped, unknown end is copied
    assert "ends in 200 days" in db.one("SELECT reason FROM copy_trades WHERE token_id='1'")["reason"]
    config.set_many({"copy_max_days": 0})                                 # 0 = no limit
    again = trade(4, tok="1")
    again["conditionId"] = "0xfar"
    feed.trades.append(again)
    run()
    assert fake.calls[-1][:2] == ("BUY", "1")
    sell = trade(5, side="SELL", tok="1")
    sell["conditionId"] = "0xfar"
    config.set_many({"copy_max_days": 30})
    feed.trades.append(sell)
    run()
    assert fake.calls[-1][0] == "SELL"


def price(tok, px, closed=0):
    db.run("INSERT OR REPLACE INTO copy_prices(token_id,condition_id,price,closed,ts) VALUES(?,?,?,?,?)", (tok, "0xc1", px, closed, db.now()))


def test_dry_balance_profit_and_roi(setup):
    feed, fake, _ = setup
    config.set_many({"copy_dry_balance": 100})
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5)]                    # $20 buys 40 shares at 50¢
    run()
    p = copytrade.portfolio()
    assert (p["start"], p["cash"], p["positions"], p["equity"], p["pnl"], p["roi"]) == (100, 80, 20, 100, 0, 0)
    price(TOK, 0.6)                                                      # the market moves to 60¢
    p = copytrade.portfolio()
    assert (p["positions"], p["equity"], p["unrealized"], p["pnl"], p["roi"], p["growth"]) == (24, 104, 4, 4, 20.0, 4.0)
    feed.trades.append(trade(2, side="SELL", usd=100_000, price=0.7))   # whale sells half at 70¢
    feed.left = 200_000 / 0.5 - 100_000 / 0.7
    run()
    p = copytrade.portfolio()
    sold = fake.calls[-1][2]
    assert p["realized"] == pytest.approx(sold * 0.2, abs=0.02) and p["cash"] == pytest.approx(80 + sold * 0.7, abs=0.02)
    assert p["equity"] == pytest.approx(p["cash"] + (40 - sold) * 0.6, abs=0.02)
    v = copytrade.view()
    assert v["portfolio"]["equity"] == p["equity"] and v["held"][0]["price"] == 0.6 and len(v["history"]) >= 2


def test_dry_buys_stop_when_the_pretend_money_runs_out(setup):
    feed, fake, _ = setup
    config.set_many({"copy_dry_balance": 25, "copy_max_bet_usd": 20})
    run()
    feed.trades = [trade(1, usd=200_000, tok="1")]
    run()
    feed.trades.append(trade(2, usd=200_000, tok="2"))
    run()
    assert [c[2] for c in fake.calls] == [20, 5]                         # the second buy only gets what is left
    feed.trades.append(trade(3, usd=200_000, tok="3"))
    run()
    assert len(fake.calls) == 2 and "not enough dry-run balance" in db.one("SELECT reason FROM copy_trades ORDER BY id DESC")["reason"]


def test_ended_markets_pay_out_and_close_the_position(setup):
    feed, fake, sent = setup
    config.set_many({"copy_dry_balance": 100})
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5, tok="win"), trade(2, usd=100_000, price=0.5, tok="lose")]
    run()
    price("win", 1.0, closed=1)
    price("lose", 0.0, closed=1)
    asyncio.run(copytrade.upkeep(force=True))
    p = copytrade.portfolio()
    assert p["held"] == [] and p["cash"] == 110 and p["equity"] == 110 and p["pnl"] == 10 and p["roi"] == pytest.approx(33.3)
    reasons = [r["reason"] for r in db.all("SELECT reason FROM copy_trades WHERE side='REDEEM' ORDER BY usd DESC")]
    assert "this side won, +$20" in reasons[0] and "this side lost, −$10" in reasons[1]
    assert any("🏁" in m for m in sent)
    asyncio.run(copytrade.upkeep(force=True))                            # settling twice changes nothing
    assert db.one("SELECT COUNT(*) AS n FROM copy_trades WHERE side='REDEEM'")["n"] == 2
    assert copytrade.reset_dry() == 4 and copytrade.portfolio()["equity"] == 100


def test_gamma_prices_are_read_for_held_outcomes(setup, monkeypatch):
    feed, fake, _ = setup
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5)]
    run()
    asked = []

    class Resp:
        def __init__(self, rows):
            self.rows = rows

        def json(self):
            return self.rows

    async def gamma(url, params=None, **kw):
        asked.append(params)
        if ("closed", "true") not in params:
            return Resp([])                                              # ended markets only come when asked for
        return Resp([{"conditionId": "0xC1", "clobTokenIds": json.dumps([TOK, "other"]), "outcomePrices": '["1", "0"]', "closed": True}])

    monkeypatch.setattr(copytrade.net, "get", gamma)
    assert asyncio.run(copytrade.__dict__["refresh_prices_real"]()) == 1 and len(asked) == 2
    row = db.one("SELECT * FROM copy_prices WHERE token_id=?", (TOK,))
    assert row["price"] == 1.0 and row["closed"] == 1


def test_live_balance_uses_polymarket_cash(setup, monkeypatch):
    config.set_many({"copy_mode": "live"})
    assert copytrade.portfolio()["cash"] is None and copytrade.portfolio()["equity"] is None
    db.kv_set("copy_live_cash", {"usd": 13.0, "ts": db.now()})
    feed, fake, _ = setup
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5)]                    # wants $20, the account has $13
    run()
    assert fake.calls[-1][2] == 13 and copytrade.live_cash() == 0
    p = copytrade.portfolio()
    assert p["cash"] == 0 and p["positions"] == 13 and p["equity"] == 13 and p["start"] is None


def test_trade_detail_says_who_what_when_and_marks_mid_game_sells(setup):
    feed, fake, _ = setup
    run()
    start = db.now() - 1800                                              # the game began half an hour ago
    db.run("INSERT INTO market_times(condition_id,start_ts,start_kind,end_ts,checked_ts) VALUES('0xc1',?,?,?,?)",
           (start, "game", start + 7200, db.now()))
    early = [trade(i, usd=100_000, price=0.5, ts=start - 3600) for i in (1, 2)]            # two fills of one order, an hour before the start
    late_sell = trade(3, side="SELL", usd=60_000, price=0.6, ts=db.now() - 5)              # sold during the game
    other = {**trade(4, ts=db.now() - 5), "conditionId": "0xother"}
    feed.trades = early + [late_sell, other]
    run()
    row = db.one("SELECT id FROM copy_trades WHERE side='SELL'")
    d = asyncio.run(copytrade.detail(row["id"]))
    assert d["name"] == "Navi" and d["source"] == "polymarket" and d["market"]["start_kind"] == "game"
    assert [(m["side"], m["phase"], m["fills"]) for m in d["moves"]] == [("BUY", "before", 2), ("SELL", "live", 1)]
    assert d["moves"][0]["usd"] == 200_000 and d["moves"][1]["this"] is True and d["moves"][0]["this"] is False
    sm = d["summary"]
    assert sm["sold_mid_game"] and not sm["bought_mid_game"] and sm["sold_pct"] == 25 and sm["avg_buy"] == 0.5 and sm["avg_sell"] == 0.6
    v = copytrade.view()
    sell = next(t for t in v["trades"] if t["side"] == "SELL")
    assert sell["phase"] == "live" and sell["whale_name"] == "Navi" and "start_ts" not in sell
    assert asyncio.run(copytrade.detail(999999)) is None


def test_trade_detail_falls_back_to_what_the_bot_saw(setup, monkeypatch):
    feed, fake, _ = setup
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5)]
    run()

    async def down(*a, **k):
        raise RuntimeError("offline")

    monkeypatch.setattr(copytrade, "_api", down)
    d = asyncio.run(copytrade.detail(db.one("SELECT id FROM copy_trades")["id"]))
    assert d["source"] == "desk" and len(d["moves"]) == 1 and d["moves"][0]["usd"] == 200_000 and d["moves"][0]["phase"] == ""


def test_prices_are_reread_on_their_own_clock_and_the_chart_is_not_flooded(setup, monkeypatch):
    feed, fake, _ = setup
    calls = []

    async def count():
        calls.append(1)
        return 0

    monkeypatch.setattr(copytrade, "refresh_prices", count)
    clock = [db.now()]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    run()
    run()
    assert len(calls) == 1                                                # same second: not asked twice
    clock[0] += 10
    run()
    assert len(calls) == 2                                                # default: every 10 seconds
    feed.trades = [trade(1, usd=200_000, price=0.5, ts=clock[0] - 5)]
    clock[0] += 10
    run()
    n = db.one("SELECT COUNT(*) AS n FROM copy_equity")["n"]
    for i, px in enumerate((0.52, 0.55, 0.51)):                           # three price moves inside one minute
        price(TOK, px)
        clock[0] += 10
        run()
    assert db.one("SELECT COUNT(*) AS n FROM copy_equity")["n"] == n
    clock[0] += 60
    run()
    assert db.one("SELECT COUNT(*) AS n FROM copy_equity")["n"] == n + 1


def test_manual_sell_sells_everything_and_blocks_the_market(setup):
    feed, fake, sent = setup
    config.set_many({"copy_dry_balance": 100})
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5)]                    # $20 buys 40 shares at 50¢
    run()
    price(TOK, 0.6)
    row = asyncio.run(copytrade.manual_sell(TOK))
    assert fake.calls[-1] == ("SELL", TOK, 40.0, pytest.approx(0.57)) and row["status"] == "dry" and row["usd"] == 24
    assert "sold by you, +$4" in row["reason"] and copytrade.held_shares(TOK) == 0
    p = copytrade.portfolio()
    assert p["cash"] == 104 and p["held"] == [] and p["realized"] == 4
    assert "sold by you" in sent[-1]
    feed.trades.append(trade(2, usd=500_000, price=0.5))                 # the whale buys more of the same market
    run()
    assert fake.calls[-1][0] == "SELL" and "does not buy it again" in db.one("SELECT reason FROM copy_trades ORDER BY id DESC")["reason"]
    with pytest.raises(LookupError):
        asyncio.run(copytrade.manual_sell(TOK))
    v = copytrade.view()
    assert [(b["key"], b["condition_id"], b["outcome"]) for b in v["blocked"]] == [(TOK, "0xc1", "NAVI")]
    copytrade.unblock(TOK)
    feed.trades.append(trade(3, usd=500_000, price=0.5))
    run()
    assert fake.calls[-1][0] == "BUY"


def test_manual_sell_api(setup, monkeypatch):
    from app import main
    feed, fake, _ = setup
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    with TestClient(main.app) as c:               # starting the app opens its own empty database
        h = {"X-Desk": "1"}
        c.put("/api/settings", json={"copy_enabled": True, "copy_wallets": f"Navi={W}", "copy_dry_balance": 100000}, headers=h)
        run()
        feed.trades = [trade(1, usd=200_000, price=0.5)]
        run()
        price(TOK, 1.0, closed=1)
        assert c.post("/api/copy/sell", json={"token_id": "nope"}, headers=h).status_code == 404
        assert c.post("/api/copy/sell", json={"token_id": TOK}, headers=h).status_code == 409    # already ended
        price(TOK, 0.4)
        r = c.post("/api/copy/sell", json={"token_id": TOK}, headers=h)
        assert r.status_code == 200 and r.json()["trade"]["usd"] == 16
        assert copytrade.is_blocked(TOK)
        assert c.delete("/api/copy/blocked/" + TOK, headers=h).json()["ok"] and not copytrade.is_blocked(TOK, "0xc1")


def test_refresh_now_reads_prices_and_says_when_polymarket_is_silent(setup, monkeypatch):
    from app import main
    feed, fake, _ = setup
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    with TestClient(main.app) as c:
        h = {"X-Desk": "1"}
        c.put("/api/settings", json={"copy_enabled": True, "copy_wallets": f"Navi={W}", "copy_dry_balance": 100000}, headers=h)
        run()
        feed.trades = [trade(1, usd=200_000, price=0.5)]
        run()

        async def fresh():
            price(TOK, 0.6)
            return 1
        monkeypatch.setattr(copytrade, "refresh_prices", fresh)
        d = c.post("/api/copy/refresh", headers=h).json()
        assert d["refresh_error"] is None and d["held"][0]["price"] == 0.6
        assert d["portfolio"]["checked_ts"] == d["held"][0]["price_ts"]

        async def dead():
            raise OSError("no route")
        monkeypatch.setattr(copytrade, "refresh_prices", dead)
        d = c.post("/api/copy/refresh", headers=h).json()
        assert "no route" in d["refresh_error"] and d["held"][0]["price"] == 0.6      # the last known price stays


def test_selling_a_winner_moves_profit_from_open_to_closed_and_keeps_the_total(setup):
    feed, fake, _ = setup
    config.set_many({"copy_dry_balance": 100})
    run()
    feed.trades = [trade(1, usd=20_000, price=0.5), trade(2, usd=20_000, price=0.5, tok="222"), trade(3, usd=10_000, price=0.4, tok="333")]
    run()
    price(TOK, 0.675), price("222", 0.3), price("333", 0.56)             # two winners and a loser
    before = copytrade.portfolio()
    assert (before["realized"], before["unrealized"], before["pnl"]) == (0, 0.3, 0.3)
    for tok in (TOK, "333"):
        seen = next(x for x in before["held"] if x["token_id"] == tok)
        row = asyncio.run(copytrade.manual_sell(tok, seen["price"]))
        assert row["usd"] == seen["value"] and row["profit"] == seen["pnl"]    # sold for exactly what the list showed
    after = copytrade.portfolio()
    assert (after["realized"], after["unrealized"], after["pnl"]) == (1.1, -0.8, 0.3)
    assert after["equity"] == before["equity"] == 100.3


def test_manual_sell_refuses_when_the_price_fell_since_it_was_shown(setup, monkeypatch):
    feed, fake, _ = setup
    config.set_many({"copy_dry_balance": 100})
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5)]
    run()
    price(TOK, 0.7)

    async def fell():                                                    # the fresh read just before the sale
        price(TOK, 0.55)
        return 1
    monkeypatch.setattr(copytrade, "refresh_prices", fell)
    n = len(fake.calls)
    with pytest.raises(ValueError, match="price moved. It was 70.0¢ .* is 55.0¢ now"):
        asyncio.run(copytrade.manual_sell(TOK, 0.7))
    assert len(fake.calls) == n and copytrade.held_shares(TOK) == 40 and not copytrade.is_blocked(TOK, "0xc1")   # nothing sold, nothing blocked
    row = asyncio.run(copytrade.manual_sell(TOK, 0.57))                  # within the 3¢ slippage of what was confirmed
    assert row["usd"] == 22 and row["profit"] == 2 and fake.calls[-1] == ("SELL", TOK, 40.0, pytest.approx(0.54))


def test_results_per_wallet_add_up_to_the_total(setup):
    feed, fake, _ = setup
    other = "0x" + "cd" * 20
    config.set_many({"copy_dry_balance": 100, "copy_wallets": f"Navi={W}, Other={other}"})
    run()
    mine = [trade(1, usd=20_000, price=0.5), trade(2, usd=20_000, price=0.5, tok="222"), trade(3, usd=10_000, price=0.4, tok="333"),
            trade(4, usd=50, price=0.5, tok="444")]                      # the last one is under the minimum: skipped
    theirs = [dict(trade(5, usd=30_000, price=0.6, tok="555"), proxyWallet=other), dict(trade(6, usd=10_000, price=0.25, tok=TOK), proxyWallet=other)]
    feed.trades = mine + theirs
    run()
    price(TOK, 0.675), price("222", 0.3), price("333", 0.56), price("555", 0.9)
    asyncio.run(copytrade.manual_sell("333"))                            # a win closed by hand
    asyncio.run(copytrade.manual_sell("222"))                            # a loss closed by hand
    made, total = copytrade.by_wallet(), copytrade.portfolio()
    a, b = made[W], made[other]
    assert (a["bets"], a["open"], a["closed"], a["wins"], a["win_rate"]) == (3, 1, 2, 1, 50)
    assert (a["buys"], a["sells"], a["skipped"], a["failed"]) == (3, 0, 1, 0)
    assert (a["bought"], a["realized"], a["unrealized"], a["pnl"], a["roi"]) == (5, -0.4, 0.7, 0.3, 6.0)
    assert (b["bets"], b["open"], b["closed"], b["bought"], b["pnl"], b["roi"]) == (2, 2, 0, 4, 3.2, 80.0)
    assert round(a["pnl"] + b["pnl"], 2) == total["pnl"] and round(a["value"] + b["value"], 2) == total["positions"]
    assert [x["title"] for x in a["positions"]] and all(k in a["positions"][0] for k in ("outcome", "cost", "pnl", "open"))
    v = copytrade.view()
    assert [w["name"] for w in v["wallets"]] == ["Navi", "Other"] and v["wallets"][1]["stats"]["roi"] == 80.0
    config.set_many({"copy_wallets": f"Navi={W}, New=0x{'ef' * 20}"})
    assert copytrade.view()["wallets"][1]["stats"] is None               # nothing copied from it yet


def test_position_detail_names_the_whale_its_entry_and_its_result(setup, monkeypatch):
    feed, fake, _ = setup
    config.set_many({"copy_dry_balance": 100})
    run()
    t0 = db.now() - 5
    feed.trades = [trade(1, usd=20_000, price=0.4, ts=t0), trade(2, usd=30_000, price=0.6, ts=t0)]      # one order in two fills: 100,000 shares at 50¢
    run()
    feed.trades.append(trade(3, side="SELL", usd=14_000, price=0.7))     # the whale sells 20,000 shares
    run()
    price(TOK, 0.65)
    feed.left = 80_000                                                   # what Polymarket lists for the whale now
    d = asyncio.run(copytrade.position_detail(TOK))
    assert d["price"] == 0.65 and len(d["whales"]) == 1
    w = d["whales"][0]
    assert (w["holds_now"], w["off_book"]) == (80_000, False)
    assert (w["name"], w["copied"], w["source"], w["partial"]) == ("Navi", True, "polymarket", False)
    assert (w["bought_usd"], w["bought_shares"], w["avg_buy"], w["first_ts"]) == (50_000, 100_000, 0.5, t0)
    assert (w["sold_usd"], w["sold_shares"], w["sold_pct"], w["left_shares"]) == (14_000, 20_000, 20, 80_000)
    assert (w["pnl"], w["pnl_pct"]) == (16_000, 32.0)                    # 14,000 back + 80,000 x 65¢ - 50,000 paid
    assert (w["you_usd"], w["you_price"]) == (5, 0.5) and [m["side"] for m in w["moves"]] == ["BUY", "SELL"]

    feed.left = None                                                     # Polymarket lists nothing: out, but only 20% was sold
    w = asyncio.run(copytrade.position_detail(TOK))["whales"][0]
    assert (w["holds_now"], w["left_shares"], w["off_book"], w["pnl"]) == (0, 0, True, None)

    async def dead(v2, v1, params, v1_params=None):
        raise OSError("no route")
    monkeypatch.setattr(copytrade, "_api", dead)                         # Polymarket silent: what the bot itself saw
    w = asyncio.run(copytrade.position_detail(TOK))["whales"][0]
    assert w["source"] == "desk" and (w["bought_usd"], w["avg_buy"], w["pnl"], w["holds_now"]) == (50_000, 0.5, 16_000, None)
    assert asyncio.run(copytrade.position_detail("nope")) is None


def test_position_detail_of_a_wallet_with_too_many_trades_counts_what_it_still_holds(setup, monkeypatch):
    feed, fake, _ = setup
    config.set_many({"copy_dry_balance": 100})
    run()
    feed.trades = [trade(1, usd=20_000, price=0.5)]
    run()
    price(TOK, 0.6)

    async def busy(v2, v1, params, v1_params=None):
        if "trades" in v2:
            return [trade(i, usd=100, price=0.55) for i in range(500)]   # a full page: older buys are cut off
        return [{"asset": TOK, "size": 300_000, "avgPrice": 0.45}]
    monkeypatch.setattr(copytrade, "_api", busy)
    w = asyncio.run(copytrade.position_detail(TOK))["whales"][0]
    assert w["partial"] and (w["avg_buy"], w["left_shares"], w["pnl"], w["pnl_pct"]) == (0.45, 300_000, 45_000, 33.3)


def test_a_sell_seen_late_is_still_copied_at_the_current_price(setup):
    feed, fake, _ = setup
    config.set_many({"copy_dry_balance": 100})
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5)]                     # $20 buys 40 shares
    run()
    price(TOK, 0.4)
    db.run("UPDATE copy_trades SET whale_ts=?", (db.now() - 3600,))      # the position is an hour old
    feed.trades += [trade(2, side="SELL", usd=100_000, price=0.6, ts=db.now() - 900),       # the feed delivered it 15 minutes late
                    trade(3, usd=300_000, price=0.5, ts=db.now() - 900, tok="222")]          # a late buy is still not chased
    run()
    rows = db.all("SELECT side, token_id, status, usd, reason FROM copy_trades ORDER BY id")
    assert [(r["side"], r["token_id"], r["status"]) for r in rows] == [("BUY", TOK, "dry"), ("SELL", TOK, "dry"), ("BUY", "222", "skipped")]
    assert rows[2]["reason"].startswith("too late")
    rows = rows[:2]
    assert fake.calls[-1] == ("SELL", TOK, 40.0, pytest.approx(0.37)) and rows[-1]["usd"] == 16       # at 40¢ now, not the whale's 60¢
    assert "seen 15 min late" in rows[-1]["reason"] and copytrade.held_shares(TOK) == 0


def test_positions_say_whether_the_whale_is_still_in(setup, monkeypatch):
    feed, fake, _ = setup
    config.set_many({"copy_dry_balance": 100})
    run()
    feed.trades = [trade(1, usd=200_000, price=0.5)]
    run()
    price(TOK, 0.4)
    feed.left = 123_456                                                  # Polymarket lists the whale's shares
    asyncio.run(copytrade.upkeep(force=True))
    x = copytrade.portfolio()["held"][0]
    assert x["whale_out"] is False and [(w["name"], w["state"], w["shares"]) for w in x["whales"]] == [("Navi", "in", 123_456)]
    feed.left = None                                                     # a complete list without it: the whale is out
    asyncio.run(copytrade.upkeep(force=True))
    x = copytrade.portfolio()["held"][0]
    assert x["whale_out"] is True and x["whales"][0]["state"] == "out"
    price(TOK, 0.995)                                                    # a decided market is not flagged
    assert copytrade.portfolio()["held"][0]["whale_out"] is False
    price(TOK, 0.4)
    db.run("DELETE FROM kv WHERE key LIKE 'copy_whale_pos:%'")

    async def dead(v2, v1, params, v1_params=None):
        raise OSError("no route")
    monkeypatch.setattr(copytrade, "_api", dead)
    asyncio.run(copytrade.upkeep(force=True))                            # Polymarket silent: not known, so not flagged
    x = copytrade.portfolio()["held"][0]
    assert x["whale_out"] is False and x["whales"][0]["state"] == "unknown"


def test_market_filter_is_named_for_each_api_generation(setup, monkeypatch):
    asked = []

    async def spy(v2, v1, params, v1_params=None):
        asked.append((v2, params, v1_params))
        return []
    monkeypatch.setattr(copytrade, "_api", spy)
    pos, complete = asyncio.run(copytrade.open_positions(W, "0xc1"))
    assert pos == {} and complete
    v2, p2, p1 = asked[-1]
    assert v2 == "/v2/positions" and p2["condition"] == "0xc1" and "market" not in p2 and p1["market"] == "0xc1" and "condition" not in p1


# --- the audit: every way a stake could stay after the whale got out ------------------------------

def bought(feed, usd=200_000, price=0.5, **kw):
    """Start copying and copy one buy: $20 = 40 shares at the defaults."""
    run()
    feed.trades = [trade(1, usd=usd, price=price, **kw)]
    run()


def last_row():
    return db.one("SELECT * FROM copy_trades ORDER BY id DESC")


def test_a_sell_that_breaks_is_tried_again_and_a_buy_is_never_bought_twice(setup, monkeypatch):
    feed, fake, _ = setup
    bought(feed)
    feed.left = 0
    real_sell, real_buy, broken = fake.sell, fake.buy, [True]

    async def flaky_sell(*a):
        if broken[0]:
            raise TimeoutError("Polymarket did not answer")
        return await real_sell(*a)

    async def flaky_buy(*a):
        if broken[0]:
            raise TimeoutError("Polymarket did not answer")
        return await real_buy(*a)
    monkeypatch.setattr(fake, "sell", flaky_sell)
    monkeypatch.setattr(fake, "buy", flaky_buy)
    feed.trades += [trade(2, side="SELL", usd=240_000, price=0.6), trade(3, usd=200_000, tok="777")]
    run()
    assert copytrade.held_shares(TOK) == 40                              # the sell broke: nothing sold yet, and not forgotten
    rows = db.all("SELECT side, token_id, status FROM copy_trades ORDER BY id")
    assert [(r["side"], r["token_id"], r["status"]) for r in rows] == [("BUY", TOK, "dry"), ("BUY", "777", "failed")]
    broken[0] = False
    run()
    assert copytrade.held_shares(TOK) == 0 and last_row()["side"] == "SELL"            # the sell went through at the next look
    assert copytrade.held_shares("777") == 0 and len([c for c in fake.calls if c[0] == "BUY"]) == 1   # the broken buy was not repeated
    run()
    assert len([c for c in fake.calls if c[0] == "SELL"]) == 1                          # and the sell is not made twice


def test_one_wallets_feed_failing_does_not_stop_the_others(setup, monkeypatch):
    feed, fake, _ = setup
    other = "0x" + "cd" * 20
    config.set_many({"copy_wallets": f"Broken={other}, Navi={W}"})
    run()
    real = feed.__call__

    async def half_dead(v2, v1, params, v1_params=None):
        if "trades" in v2 and params.get("user") == other:
            raise OSError("no answer")
        return await real(v2, v1, params, v1_params)
    monkeypatch.setattr(copytrade, "_api", half_dead)
    feed.trades = [trade(1, usd=200_000)]
    assert "1 wallet feed(s) not read" in run()
    assert fake.calls and fake.calls[-1][0] == "BUY"                     # the second wallet was still copied
    config.set_many({"copy_wallets": f"Broken={other}"})
    db.run("DELETE FROM copy_trades")
    with pytest.raises(RuntimeError, match="trade feed could not be read"):
        run()                                                            # nothing could be read at all: the desk shows it


def test_small_partial_sells_add_up_instead_of_being_dropped(setup):
    feed, fake, _ = setup
    bought(feed, usd=20_000, price=0.5)                                  # $2 = 4 shares; the whale has 40,000
    steps = []
    for i, left in enumerate([36_000, 32_000, 28_000, 24_000, 20_000], 2):      # the whale sells 10% of its stake five times
        feed.trades.append(trade(i, side="SELL", usd=2_000, price=0.5))
        feed.left = left
        run()
        steps.append((last_row()["status"], round(copytrade.held_shares(TOK), 2)))
    # 10% of $2 is too small to sell ($0.20), and so are 20%, 30% and 40%; at 50% the sale is worth $1 and goes out as one.
    # Before, every step was judged alone (10-17% each), so none was ever sold.
    assert steps[:4] == [("skipped", 4.0)] * 4 and "next sale" in db.one("SELECT reason FROM copy_trades WHERE status='skipped'")["reason"]
    assert steps[4] == ("dry", 2.0) and fake.calls[-1] == ("SELL", TOK, 2.0, pytest.approx(0.47))


def test_a_failed_sell_is_made_up_for_by_the_whales_next_sell(setup):
    feed, fake, _ = setup
    bought(feed)                                                         # 40 shares; the whale has 400,000
    fake.ok, fake.error = False, "fak_not_filled: nothing at that price"
    real_buy = fake.buy
    feed.trades.append(trade(2, side="SELL", usd=100_000, price=0.5))    # whale sells half
    feed.left = 200_000
    ok_sell = copytrade.DryTrader().sell

    async def refused(*a):
        fake.calls.append(("SELL",) + a[:3])
        return {"ok": False, "error": fake.error}
    fake.sell = refused
    run()
    assert last_row()["status"] == "failed" and copytrade.held_shares(TOK) == 40
    fake.sell = ok_sell
    feed.trades.append(trade(3, side="SELL", usd=50_000, price=0.5))     # then another quarter of what it had
    feed.left = 100_000
    run()
    assert copytrade.held_shares(TOK) == 10                              # down to the whale's 25%, not just the last step


def test_old_sells_and_sells_of_other_wallets_do_not_touch_the_position(setup):
    feed, fake, _ = setup
    other = "0x" + "cd" * 20
    config.set_many({"copy_wallets": f"Navi={W}, Other={other}"})
    bought(feed)
    feed.trades.append(dict(trade(2, side="SELL", usd=100_000, price=0.5), proxyWallet=other))   # another copied wallet sells the same outcome
    run()
    assert copytrade.held_shares(TOK) == 40 and "copied from another wallet" in last_row()["reason"]
    db.run("DELETE FROM seen WHERE source='copy' AND id LIKE '0xtx7%'")
    feed.trades.append(trade(7, side="SELL", usd=100_000, price=0.5, ts=db.now() - 86400))       # a sale from before the position
    run()
    assert copytrade.held_shares(TOK) == 40 and "before your position was opened" in last_row()["reason"]


def test_whale_buying_the_other_side_sells_yours_instead_of_holding_both(setup):
    feed, fake, _ = setup
    bought(feed)                                                         # 40 shares of NAVI; the whale has 400,000
    price(TOK, 0.08)
    feed.left = 400_000
    cover = dict(trade(2, usd=188_000, price=0.94, tok="OTHER"), conditionId="0xc1", outcome="FURIA")   # 200,000 shares of the other side
    feed.trades.append(cover)
    config.set_many({"copy_max_price": 0.9})                             # as a buy it would be refused as too expensive
    run()
    row = last_row()
    assert (row["side"], row["token_id"], row["status"]) == ("SELL", TOK, "dry") and "bought the other side" in row["reason"]
    assert copytrade.held_shares(TOK) == 20 and copytrade.held_shares("OTHER") == 0                # half covered, half sold; nothing bought
    assert fake.calls[-1] == ("SELL", TOK, 20.0, pytest.approx(0.03))                               # at 6¢: the two sides add up to $1
    feed.left = None                                                     # Polymarket silent about the whale's position
    feed.trades.append(dict(trade(3, usd=50_000, price=0.5, tok="OTHER"), conditionId="0xc1", outcome="FURIA"))
    run()
    assert copytrade.held_shares(TOK) == 0                               # the whale holds none of your side any more: all of it goes


def test_position_is_sold_when_the_whale_left_without_a_sale_being_seen(setup, monkeypatch):
    feed, fake, sent = setup
    clock = [db.now()]
    monkeypatch.setattr(db, "now", lambda: clock[0])
    bought(feed)
    price(TOK, 0.4)
    feed.trades.append(trade(2, usd=200_000, price=0.5, tok="222"))      # a second position copied from the same wallet
    run()
    holds = {"222": 400_000.0, TOK: 400_000.0}
    now_px = [0.4]

    async def api(v2, v1, params, v1_params=None):
        if "trades" in v2:
            return [t for t in feed.trades if t["proxyWallet"].lower() == params["user"]]
        cond = params.get("condition")
        conds = {TOK: "0xc1", "222": "0xc222"}
        return [{"token_id": k, "current_size": v, "condition_id": conds[k]} for k, v in holds.items() if not cond or conds[k] == cond]
    monkeypatch.setattr(copytrade, "_api", api)

    def look(minutes=0):
        clock[0] += minutes * 60
        price(TOK, now_px[0]), price("222", 0.5)                         # prices stay fresh
        asyncio.run(copytrade.upkeep(force=True))
        return copytrade.held_shares(TOK)

    assert look(10) == 40                                                # the whale holds it: nothing happens
    del holds[TOK]                                                       # merged, moved or sold without the feed showing it
    assert look(1) == 40                                                 # first sighting only
    assert look(1) == 0 and "no longer holds this" in last_row()["reason"] and last_row()["usd"] == 16
    assert "no longer holds this" in sent[-1]

    feed.trades.append(trade(5, usd=200_000, price=0.5, ts=clock[0] - 5))      # bought again a moment ago: the list may lag
    run()
    assert look(1) == 40 and look(1) == 40                               # inside the 5 minutes after a buy: left alone
    del holds["222"]                                                     # an empty list proves nothing
    copytrade._proven.clear()
    assert look(10) == 40 and look(1) == 40
    holds["222"] = 400_000.0
    now_px[0] = 0.995                                                    # a decided market settles by itself
    assert look(1) == 40 and look(1) == 40
    now_px[0] = 0.4
    config.set_many({"copy_follow_exit": False})
    assert look(1) == 40 and look(1) == 40
    config.set_many({"copy_follow_exit": True})
    assert look(1) == 40 and look(1) == 0


def test_sells_of_a_removed_wallet_are_still_followed(setup):
    feed, fake, _ = setup
    bought(feed)
    assert asyncio.run(copytrade._copy([], copytrade.unwinding())) is not None
    copytrade.remove_wallet(W)
    assert copytrade.follow_list() == [] and copytrade.unwinding() == [("Navi", W)]
    assert copytrade.view()["unwinding"] == [{"name": "Navi", "wallet": W, "open": 1}]
    feed.left = 0
    feed.trades += [trade(2, usd=300_000, tok="555"), trade(3, side="SELL", usd=240_000, price=0.6)]
    run()
    assert copytrade.held_shares(TOK) == 0 and copytrade.held_shares("555") == 0        # its sell is followed, its new buy is not
    assert copytrade.unwinding() == [] and "waiting" in run()


def test_the_ignore_pattern_stops_buys_but_never_a_sell(setup):
    feed, fake, _ = setup
    bought(feed)
    config.set_many({"copy_exclude_regex": "Counter-Strike"})
    feed.left = 0
    feed.trades += [trade(2, usd=300_000, tok="555"), trade(3, side="SELL", usd=240_000, price=0.6)]
    run()
    assert copytrade.held_shares(TOK) == 0 and copytrade.held_shares("555") == 0
    assert "ignore pattern" in db.one("SELECT reason FROM copy_trades WHERE token_id='555'")["reason"]


def test_when_polymarket_is_silent_about_the_whale_the_sell_follows_what_the_bot_saw(setup, monkeypatch):
    feed, fake, _ = setup
    bought(feed)                                                         # the bot saw the whale buy 400,000 shares
    real = feed.__call__

    async def no_positions(v2, v1, params, v1_params=None):
        if "positions" in v2:
            raise OSError("no answer")
        return await real(v2, v1, params, v1_params)
    monkeypatch.setattr(copytrade, "_api", no_positions)
    feed.trades.append(trade(2, side="SELL", usd=50_000, price=0.5))     # it sells 100,000 = a quarter
    run()
    assert copytrade.held_shares(TOK) == 30                              # a quarter of yours, not everything
    feed.trades.append(trade(3, side="SELL", usd=150_000, price=0.5))    # and the rest
    run()
    assert copytrade.held_shares(TOK) == 0


def test_live_sell_never_asks_for_more_shares_than_held():
    asked = []

    class Client:
        async def place_market_order(self, **kw):
            asked.append(kw)

            class R:
                ok, making_amount, taking_amount, order_id = True, kw["shares"], "1.5", "o"
            return R()
    t = copytrade.LiveTrader(Client())
    r = asyncio.run(t.sell("tok", 2.857142, 0.5, 0.55))
    assert asked[0]["shares"] == "2.85" and r["ok"]                      # 2.86 would be more than the account holds
    assert asyncio.run(t.sell("tok", 0.004, 0.5, 0.55))["ok"] is False and len(asked) == 1


# --- 1.11.4: the bet is a percent of the whale's whole position, built up fill by fill ------------------------

def spent():
    return db.one("SELECT COALESCE(SUM(usd),0) AS s FROM copy_trades WHERE side='BUY' AND status='dry'")["s"]


def test_bet_is_sized_from_the_whales_whole_position_not_one_fill(setup):
    # Denis, 13 Dec: the whale had $74.5K in Bengals, the bot had copied one $168 fill and bought $1.
    feed, fake, _ = setup
    run()
    feed.pos = {TOK: (100_837, 0.49)}                                    # $49.4K, most of it from before the wallet was added
    feed.trades = [trade(1, usd=168, price=0.61)]
    run()
    assert fake.calls[-1][:3] == ("BUY", TOK, 5) and spent() == 5       # 0.01% of $49.4K, rounded up
    assert "0.01% of the whale's $49K in this outcome is $5" in last_row()["reason"]
    feed.pos = {TOK: (138_150, 0.5387)}
    feed.trades.append(trade(2, usd=25_000, price=0.67))
    run()
    assert fake.calls[-1][:3] == ("BUY", TOK, 3) and spent() == 8       # topped up to 0.01% of $74.4K
    assert last_row()["reason"].endswith("is $8, you had $5")
    feed.pos = {TOK: (138_337, 0.539)}
    feed.trades.append(trade(3, usd=93, price=0.50))
    run()
    assert len(fake.calls) == 2 and last_row()["status"] == "skipped" and last_row()["reason"].startswith("nothing to add")


def test_fills_add_up_when_polymarket_does_not_list_the_position(setup):
    feed, fake, _ = setup
    config.set_many({"copy_min_whale_usd": 100})
    run()
    feed.trades = [trade(1, usd=60)]
    run()
    assert fake.calls == [] and "the whale has $60 in this outcome, under the minimum" in last_row()["reason"]
    feed.trades.append(trade(2, usd=6_000))
    run()
    assert fake.calls[-1][:3] == ("BUY", TOK, 1)                         # 0.01% of $6,060 is 61 cents: the $1 minimum
    feed.trades.append(trade(3, usd=9_000))
    run()
    assert fake.calls[-1][:3] == ("BUY", TOK, 1) and spent() == 2       # $15,060 in all: $2, one more dollar
    feed.trades.append(trade(4, usd=500))
    run()
    assert len(fake.calls) == 2 and last_row()["reason"].startswith("nothing to add")


def test_position_sizing_keeps_the_cap_and_fixed_sizing_is_per_buy(setup):
    feed, fake, _ = setup
    config.set_many({"copy_max_bet_usd": 50})
    run()
    feed.trades = [trade(1, usd=400_000)]
    run()
    assert fake.calls[-1][2] == 40
    feed.trades.append(trade(2, usd=400_000))
    run()
    assert fake.calls[-1][2] == 10 and "capped at $50 a bet" in last_row()["reason"]   # $80 wanted, $50 allowed
    feed.trades.append(trade(3, usd=400_000))
    run()
    assert len(fake.calls) == 2 and spent() == 50
    config.set_many({"copy_sizing": "fixed", "copy_fixed_usd": 5})
    feed.trades.append(trade(4, usd=400_000))
    run()
    assert fake.calls[-1][2] == 5 and spent() == 55


def test_after_a_whale_sale_the_size_comes_from_what_it_still_holds(setup):
    feed, fake, _ = setup
    run()
    feed.pos = {TOK: (400_000, 0.5)}
    feed.trades = [trade(1, usd=200_000)]
    run()
    assert spent() == 20
    feed.pos = {TOK: (200_000, 0.5)}
    feed.trades.append(trade(2, side="SELL", usd=100_000))               # the whale sells half, so does the bot
    run()
    assert round(copytrade.held_shares(TOK), 2) == 20
    feed.pos = {TOK: (300_000, 0.5)}
    feed.trades.append(trade(3, usd=50_000))                             # and buys some back: $150K now
    run()
    assert fake.calls[-1][:3] == ("BUY", TOK, 5)                         # $15 wanted, $10 still in it


def test_selling_by_hand_blocks_that_outcome_not_the_other_side(setup):
    feed, fake, _ = setup
    other = "777"
    run()
    feed.trades = [trade(1, usd=200_000)]
    run()
    price(TOK, 0.6)
    asyncio.run(copytrade.manual_sell(TOK))
    opposite = {**trade(2, usd=250_000, tok=other), "conditionId": "0xc1", "outcome": "FURIA"}
    feed.trades += [trade(3, usd=250_000), opposite]
    run()
    rows = {r["token_id"]: r for r in db.all("SELECT * FROM copy_trades WHERE side='BUY' ORDER BY id DESC LIMIT 2")}
    assert rows[TOK]["status"] == "skipped" and "you sold this by hand" in rows[TOK]["reason"]
    assert rows[other]["status"] == "dry" and rows[other]["usd"] == 25


def test_old_market_blocks_move_to_the_outcome_that_was_sold(setup):
    feed, fake, _ = setup
    run()
    feed.trades = [trade(1, usd=200_000)]
    run()
    price(TOK, 0.6)
    asyncio.run(copytrade.manual_sell(TOK))
    db.run("DELETE FROM copy_blocks")                                     # as 1.11.3 left it: the market is blocked
    db.run("INSERT INTO copy_blocked(condition_id,title,ts) VALUES('0xc1','NAVI vs FURIA',1)")
    db.run("INSERT INTO copy_blocked(condition_id,title,ts) VALUES('0xother','No sale on record',2)")
    db._migrate(db.conn())
    assert [(b["key"], b["outcome"]) for b in copytrade.blocked()] == [("0xother", ""), (TOK, "NAVI")]
    assert copytrade.is_blocked(TOK, "0xc1") and not copytrade.is_blocked("777", "0xc1") and copytrade.is_blocked("5", "0xOTHER")
    copytrade.unblock("0xother")
    assert not copytrade.is_blocked("5", "0xother")


def test_a_buy_seen_too_late_is_listed_with_its_reason(setup):
    feed, fake, _ = setup
    run()
    feed.trades = [trade(1, usd=250_000, ts=db.now() - 400), trade(2, usd=250_000, ts=db.now() - 7200, tok="888")]
    run()
    rows = db.all("SELECT * FROM copy_trades")
    assert fake.calls == [] and len(rows) == 1                           # the two-hour-old one is just history
    assert rows[0]["status"] == "skipped" and rows[0]["reason"].startswith("too late: the whale traded 6 min")


def test_a_position_list_one_fill_behind_does_not_shrink_the_bet(setup):
    feed, fake, _ = setup
    run()
    feed.pos = {}
    feed.trades = [trade(1, usd=30_000)]
    run()
    assert spent() == 3
    feed.pos = {TOK: (60_000, 0.5)}                                      # still the first fill only
    feed.trades.append(trade(2, usd=30_000))
    run()
    assert spent() == 6                                                  # both fills were seen: $60K
    feed.pos = {TOK: (10_000, 0.5)}                                      # the whale got most of it out unseen, then adds $1K
    feed.trades.append(trade(3, usd=1_000))
    run()
    assert spent() == 6 and "the whale's $6,000 in this outcome" in last_row()["reason"]   # the list wins, plus at most this fill


# --- 1.11.6: Denis's "double dollar rule" -------------------------------------------------------------------

def test_double_dollar_rule_adds_a_dollar_past_4_6_and_8_in_game_buys(setup):
    feed, fake, _ = setup
    minute = db.now() // 60 * 60 - 720          # every buy sits in a minute of its own, whatever second the test runs at
    start = minute - 3600
    db.run("INSERT INTO market_times(condition_id,start_ts,start_kind,end_ts,checked_ts) VALUES('0xc1',?,?,?,?)",
           (start, "game", db.now() + 7200, db.now()))
    config.set_many({"copy_ingame_bonus": True, "copy_max_age_s": 3600})
    run()
    feed.pos = {TOK: (100_000, 0.5)}                                     # the whale has $50K in it all along: $5 at 0.01%
    feed.trades = [trade(0, usd=20_000, ts=start - 600)]                 # bought before the game: does not count
    feed.trades += [trade(i, usd=300, ts=start + 60 * i) for i in (1, 2, 3)]   # three in-game buys before the wallet was added
    for t in feed.trades:
        db.mark_seen("copy", copytrade.norm(t, W)["uid"])
    expect = {4: 5, 5: 6, 6: 6, 7: 7, 8: 7, 9: 8, 10: 8}                 # in-game buys so far -> dollars in the bet
    for n in range(4, 11):
        feed.trades.append(trade(n, usd=300, ts=minute + 60 * n + 5))
        feed.trades.append(trade(100 + n, usd=200, ts=minute + 60 * n + 8))   # a second fill of the same order is not another buy
        run()
        assert spent() == expect[n], (n, spent(), last_row()["reason"])
    assert "plus $3 for its 9 in-game buys" in db.one("SELECT reason FROM copy_trades WHERE status='dry' ORDER BY id DESC")["reason"]


def test_double_dollar_rule_is_off_unless_ticked_and_needs_a_game(setup):
    feed, fake, _ = setup
    assert config.get("copy_ingame_bonus") is False
    run()
    feed.pos = {TOK: (100_000, 0.5)}
    feed.trades = [trade(i, usd=300, ts=db.now() - 5 - 60 * (10 - i)) for i in range(1, 10)]
    for t in feed.trades[:-1]:
        db.mark_seen("copy", copytrade.norm(t, W)["uid"])
    run()
    assert spent() == 5                                                  # nine buys, rule not ticked
    config.set_many({"copy_ingame_bonus": True, "copy_max_bet_usd": 6})
    feed.trades.append(trade(10, usd=300))
    run()
    assert spent() == 5 and last_row()["reason"].startswith("nothing to add")   # no game start known: no extra dollars
    db.run("INSERT INTO market_times(condition_id,start_ts,start_kind,end_ts,checked_ts) VALUES('0xc1',?,?,?,?)",
           (db.now() - 3600, "game", db.now() + 7200, db.now()))
    feed.trades.append(trade(11, usd=300, ts=db.now() - 2))
    run()
    assert spent() == 6 and "plus $3 for its 1" in last_row()["reason"] and "in-game buys, capped at $6 a bet" in last_row()["reason"]   # the per-bet cap holds


# --- 1.12.0: more than one CopyBot ----------------------------------------------------------------------------

W2 = "0x" + "cd" * 20


def second_bot(**more):
    config.set_many({"copy_bots": 2, "copy2_enabled": True, "copy2_wallets": f"Furia={W2}", "copy2_dry_balance": 500, **more})


def test_a_new_copybot_is_off_in_dry_run_and_has_every_setting_again():
    assert copytrade.bots() == [1] and config.get("copy2_enabled") is False and config.get("copy3_mode") == "dry_run"
    groups = {f["group"] for f in config.public()}
    assert {"CopyBot", "CopyBot 2", "CopyBot 3"} <= groups
    ours = {f["key"] for f in config.public() if f["group"] == "CopyBot"} - set(copytrade.SHARED)
    twos = {f["key"] for f in config.public() if f["group"] == "CopyBot 2"}
    assert twos == {copytrade.numbered(k, 2) for k in ours} and "copy2_pct" in twos and "polymarket2_private_key" in twos
    with pytest.raises(ValueError, match="Relayer API key"):
        config.set_many({"polymarket3_private_key": "01a2706b-4c80-7c0a-b67a-8d0000016194"})
    with pytest.raises(ValueError):
        config.set_many({"copy_bots": 4})


def test_each_copybot_keeps_its_own_wallets_sizes_and_books(setup):
    feed, fake, sent = setup
    second_bot(copy2_pct=0.1)
    run()
    feed.trades = [trade(1, usd=170_000), {**trade(2, usd=50_000, tok="555"), "proxyWallet": W2}]
    note = run()
    assert note.startswith("CopyBot: dry · 1 wallet(s) · 1 new trade(s)") and " | CopyBot 2: dry · 1 wallet(s) · 1 new trade(s)" in note
    one = copytrade.view()
    with copytrade.use(2):
        two = copytrade.view()
        assert copytrade.mode() == "dry:2" and copytrade.held_shares("555") == 100 and copytrade.held_shares(TOK) == 0
    assert (one["label"], [t["token_id"] for t in one["trades"]], one["portfolio"]["cash"]) == ("CopyBot", [TOK], 100000 - 17)
    assert (two["label"], [t["token_id"] for t in two["trades"]], two["portfolio"]["cash"]) == ("CopyBot 2", ["555"], 450)   # 0.1% of $50K
    assert two["mode"] == "dry" and two["trades"][0]["mode"] == "dry" and len(two["history"]) >= 1
    assert copytrade.held_shares(TOK) == 34 and copytrade.held_shares("555") == 0
    assert any("CopyBot 2 dry run: would copy" in x for x in sent) and any("🧪 CopyBot dry run: would copy" in x for x in sent)
    assert [b["label"] for b in one["bots"]] == ["CopyBot", "CopyBot 2"] and one["bots"][1]["wallets"][0]["wallet"] == W2


def test_two_copybots_on_one_wallet_both_copy_and_ask_polymarket_once(setup):
    feed, fake, _ = setup
    second_bot(copy2_wallets=f"Navi={W}", copy2_sizing="fixed", copy2_fixed_usd=3)
    run()
    feed.asked.clear()
    feed.trades = [trade(1, usd=170_000)]
    run()
    assert sorted(c[2] for c in fake.calls) == [3, 17] and feed.asked.count(W) == 1   # side by side: either may be first
    feed.trades.append(trade(2, side="SELL", usd=85_000))                # the wallet sells: each bot sells its own shares
    run()
    with copytrade.use(2):
        assert copytrade.held_shares(TOK) == 0 and copytrade.portfolio()["bets"] == 1
    assert copytrade.held_shares(TOK) == 0 and [c[0] for c in fake.calls] == ["BUY", "BUY", "SELL", "SELL"]


def test_a_copybot_that_is_off_or_not_counted_does_not_trade(setup):
    feed, fake, _ = setup
    second_bot(copy2_enabled=False)
    run()
    feed.trades = [{**trade(1, tok="555"), "proxyWallet": W2}]
    assert "CopyBot 2" not in run() and fake.calls == []
    config.set_many({"copy2_enabled": True, "copy_bots": 1})             # switched on, but the number of CopyBots says one
    assert "CopyBot 2" not in run() and fake.calls == [] and not copytrade.any_enabled() is False
    config.set_many({"copy_enabled": False})
    assert copytrade.any_enabled() is False
    config.set_many({"copy_bots": 2})
    assert copytrade.any_enabled() is True and run().startswith("CopyBot 2: ")


def test_one_copybot_failing_does_not_stop_the_other(setup):
    feed, fake, _ = setup
    second_bot()
    run()
    feed.down = {W}                                                      # CopyBot 1's only wallet cannot be read
    feed.trades = [{**trade(1, tok="555"), "proxyWallet": W2}]
    note = run()
    assert "CopyBot: RuntimeError" in note and "CopyBot 2: dry · 1 wallet(s) · 1 new trade(s)" in note and len(fake.calls) == 1
    feed.down = {W, W2}
    with pytest.raises(RuntimeError):                                    # nothing worked: the desk shows the error as before
        run()


def test_sell_by_hand_and_start_over_touch_one_copybot_only(setup):
    feed, fake, _ = setup
    second_bot(copy2_wallets=f"Navi={W}")
    run()
    feed.trades = [trade(1, usd=200_000)]
    run()
    price(TOK, 0.6)
    with copytrade.use(2):
        asyncio.run(copytrade.manual_sell(TOK))
        assert copytrade.is_blocked(TOK) and [b["key"] for b in copytrade.blocked()] == [TOK] and copytrade.held_shares(TOK) == 0
    assert not copytrade.is_blocked(TOK) and copytrade.blocked() == [] and copytrade.held_shares(TOK) == 40
    feed.trades.append(trade(2, usd=200_000))
    run()
    assert copytrade.held_shares(TOK) == 80                              # CopyBot 1 tops up, CopyBot 2 stays out
    with copytrade.use(2):
        mine = db.one("SELECT * FROM copy_trades WHERE mode=? ORDER BY id DESC", (copytrade.mode(),))
        assert copytrade.held_shares(TOK) == 0 and "you sold this by hand" in mine["reason"]
        assert copytrade.reset_dry() == 3 and copytrade.view()["trades"] == []
    assert copytrade.held_shares(TOK) == 80 and len(copytrade.view()["trades"]) == 2


def test_a_copybot_trades_from_copybot_1s_account_until_it_has_a_key_of_its_own(setup):
    config.set_many({"copy_bots": 2, "polymarket_private_key": "11" * 32, "polymarket_wallet": "0x" + "aa" * 20})
    first = copytrade._account_id()
    with copytrade.use(2):
        assert not copytrade.own_account() and copytrade.ckey("polymarket_wallet") == "polymarket_wallet"
        assert copytrade._account_id() == first and copytrade.ckey("copy_pct") == "copy2_pct"
        assert copytrade.ckey("copy_interval_s") == "copy_interval_s"    # how often to look is shared
        config.set_many({"polymarket2_private_key": "22" * 32})
        assert copytrade.own_account() and copytrade.ckey("polymarket_wallet") == "polymarket2_wallet"
        assert copytrade._account_id() != first and copytrade._account_id()[0] == "0x" + "22" * 32
        config.set_many({"copy2_mode": "live"})
        assert copytrade.mode() == "live:2" and copytrade.is_live()
        db.kv_set(copytrade.K("copy_live_cash"), {"usd": 7.0, "ts": db.now()})
        assert copytrade.portfolio()["cash"] == 7.0
    assert copytrade.mode() == "dry" and copytrade.live_cash() is None


def test_copybot_api_is_per_bot(setup, monkeypatch):
    from app import main
    feed, fake, _ = setup
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    with TestClient(main.app) as c:               # starting the app opens its own empty database
        h = {"X-Desk": "1"}
        assert c.get("/api/copy?bot=2", headers=h).status_code == 404
        assert c.put("/api/settings", json={"copy_bots": 2, "copy_enabled": True, "copy2_enabled": True}, headers=h).status_code == 200
        assert c.post("/api/copy/wallets?bot=2", json={"wallet": W2, "name": "Furia"}, headers=h).json()["wallets"] == [{"name": "Furia", "wallet": W2}]
        assert c.post("/api/copy/wallets", json={"wallet": W, "name": "Navi"}, headers=h).status_code == 200
        bots = c.get("/api/copy/bots", headers=h).json()
        assert bots["max"] == 3 and [(b["label"], [w["wallet"] for w in b["wallets"]]) for b in bots["bots"]] == [("CopyBot", [W]), ("CopyBot 2", [W2])]
        run()
        feed.trades = [trade(1, usd=200_000), {**trade(2, usd=200_000, tok="555"), "proxyWallet": W2}]
        run()
        one, two = c.get("/api/copy", headers=h).json(), c.get("/api/copy?bot=2", headers=h).json()
        assert [t["token_id"] for t in one["held"]] == [TOK] and [t["token_id"] for t in two["held"]] == ["555"] and two["bot"] == 2
        price("555", 0.5)
        assert c.post("/api/copy/sell", json={"token_id": "555"}, headers=h).status_code == 404          # CopyBot 1 holds none of it
        assert c.post("/api/copy/sell?bot=2", json={"token_id": "555"}, headers=h).status_code == 200
        assert c.post("/api/copy/stop?bot=2", headers=h).json()["ok"]
        assert config.get("copy2_enabled") is False and config.get("copy_enabled") is True
        assert c.delete(f"/api/copy/wallets/{W2}?bot=2", headers=h).json()["bots"][1]["wallets"] == []
        assert c.get("/api/copy?bot=9", headers=h).status_code == 404


# --- 1.12.1: nothing may make a look late -----------------------------------------------------

def test_copybot_2_does_not_wait_for_copybot_1s_prices_exits_or_telegram(setup, monkeypatch):
    feed, fake, sent = setup
    second_bot()
    run()
    feed.trades = [trade(1, usd=200_000), {**trade(2, usd=200_000, tok="555"), "proxyWallet": W2}]
    stuck = []

    async def go():
        gate = asyncio.Event()

        async def slow(*a, **k):
            stuck.append(1)
            await gate.wait()
        monkeypatch.setattr(copytrade, "refresh_prices", slow)           # CopyBot 1's prices never answer
        monkeypatch.setattr(copytrade.brief, "send_html", slow)          # and neither does Telegram
        db.kv_set("copy_upkeep_ts", 0), db.kv_set("copy_prices_ts", 0)
        await asyncio.wait_for(copytrade.run_once(), 2)                  # the look is over although both are stuck
        await asyncio.sleep(0.01)
        first = copytrade._upkeeps[1]
        assert sorted(c[1] for c in fake.calls) == [TOK, "555"] and len(stuck) == 3 and not first.done()
        feed.trades.append({**trade(3, usd=400_000, tok="555"), "proxyWallet": W2})
        await asyncio.wait_for(copytrade.run_once(), 2)                  # and so is the next one, with the first upkeep still out
        assert [c[1] for c in fake.calls][-1] == "555" and len(fake.calls) == 3
        await asyncio.sleep(0.01)
        assert copytrade._upkeeps[1] is first and copytrade._upkeeps[2].done()   # CopyBot 2's own upkeep went through                               # no second upkeep is piled on top of the stuck one
        gate.set()
        await copytrade.drain()
        assert first.done() and not copytrade._bg
    asyncio.run(go())


def test_every_wallets_feed_is_asked_for_before_any_trade_is_handled(setup, monkeypatch):
    feed, fake, _ = setup
    config.set_many({"copy_wallets": f"Navi={W}, Furia={W2}"})
    run()
    feed.trades = [trade(1, usd=200_000), {**trade(2, usd=200_000, tok="555"), "proxyWallet": W2}]
    order = []
    api = copytrade._api

    async def spy(v2, v1, params, v1_params=None):
        if "trades" in v2 and "condition" not in params:
            order.append(("feed", params["user"]))
            assert params["taker_only"] == "false" and v1_params["takerOnly"] == "false"   # each API generation's own name
            await asyncio.sleep(0.01)
        return await api(v2, v1, params, v1_params)
    monkeypatch.setattr(copytrade, "_api", spy)
    buy = fake.buy

    async def spy_buy(*a):
        order.append(("buy", a[0]))
        return await buy(*a)
    fake.buy = spy_buy
    run()
    assert order == [("feed", W), ("feed", W2), ("buy", TOK), ("buy", "555")]


def test_one_wallets_feed_hanging_costs_no_more_than_its_time_limit(setup, monkeypatch):
    feed, fake, _ = setup
    config.set_many({"copy_wallets": f"Navi={W}, Furia={W2}"})
    run()
    feed.trades = [trade(1, usd=200_000)]
    api = copytrade._api

    async def hang(v2, v1, params, v1_params=None):
        if "trades" in v2 and params.get("user") == W2:
            await asyncio.sleep(30)
        return await api(v2, v1, params, v1_params)
    monkeypatch.setattr(copytrade, "_api", hang)
    monkeypatch.setattr(copytrade, "FEED_WAIT", 0.05)
    note = asyncio.run(asyncio.wait_for(copytrade.run_once(), 2))
    assert len(fake.calls) == 1 and "1 wallet feed(s) not read" in note


def late_reason(feed, ts_ago=400):
    feed.trades = [trade(9, usd=250_000, ts=db.now() - ts_ago, tok="999")]
    run()
    return db.one("SELECT * FROM copy_trades WHERE token_id='999' ORDER BY id DESC")


def test_a_late_line_says_whether_polymarket_or_the_bot_was_late(setup):
    feed, fake, _ = setup
    run()
    row = late_reason(feed)                                               # the bot looked a moment ago and it was not there
    assert row["status"] == "skipped" and "Polymarket's feed listed it late: the bot looked 0 s earlier, 6 min 4" in row["reason"]
    copytrade._looked[(1, W)] = db.now() - 500                           # no look since before the trade: the bot's doing
    feed.trades = [trade(10, usd=250_000, ts=db.now() - 400, tok="998")]
    run()
    row = db.one("SELECT * FROM copy_trades WHERE token_id='998'")
    assert "The bot's own look came late: the one before it was 8 min 2" in row["reason"]
    assert fake.calls == []


def test_a_trade_seen_in_time_is_not_late_because_it_waited_its_turn(setup):
    feed, fake, _ = setup
    run()
    t = copytrade.norm(trade(1, usd=200_000, ts=db.now() - 150), W)
    asyncio.run(copytrade.handle({**t, "seen_ts": db.now() - 50}, fake, "Navi"))     # seen at 100 s, its turn came at 150 s
    assert len(fake.calls) == 1
    t = copytrade.norm(trade(2, usd=200_000, ts=db.now() - 200, tok="555"), W)
    row = asyncio.run(copytrade.handle({**t, "seen_ts": db.now() - 90}, fake, "Navi"))   # but not without end
    assert len(fake.calls) == 1 and row["reason"].startswith("too late")


def test_late_buys_are_made_only_when_ticked_and_the_price_held(setup, monkeypatch):
    feed, fake, _ = setup
    now_px = [0.52]

    async def price_now(t):
        return now_px[0]
    monkeypatch.setattr(copytrade, "price_now", price_now)
    run()
    assert late_reason(feed)["status"] == "skipped" and fake.calls == []            # not ticked: never chased
    config.set_many({"copy_late_ok": True})

    def again(i, ts_ago=400):
        feed.trades = [trade(i, usd=250_000, ts=db.now() - ts_ago, tok="999")]
        run()
        return db.one("SELECT * FROM copy_trades ORDER BY id DESC")
    row = again(11)                                                       # whale paid 50¢, it is 52¢ now, worst price is 53¢
    assert row["status"] == "dry" and row["price"] == 0.52 and "late, bought because the price is still 52.0¢" in row["reason"]
    assert fake.calls[-1][3] == pytest.approx(0.53)                       # the order is still bounded by the whale's price
    now_px[0] = 0.6
    row = again(12)
    assert row["status"] == "skipped" and "The price has moved from 50.0¢ to 60.0¢" in row["reason"]
    now_px[0] = None
    assert "could not be read" in again(13)["reason"]
    now_px[0] = 0.5
    assert again(14, ts_ago=900)["status"] == "skipped" and len(fake.calls) == 1    # over 10 minutes: never
    assert config.get("copy2_late_ok") is False                           # every CopyBot has the tick, off


def test_copying_and_selling_never_work_on_one_copybots_books_at_once(setup):
    feed, fake, _ = setup
    run()
    t = copytrade.norm(trade(1, usd=200_000), W)

    async def go():
        lock = copytrade._busy()
        await lock.acquire()                                             # an exit sale or the Sell button is at work
        task = asyncio.create_task(copytrade.handle(t, fake, "Navi"))
        await asyncio.sleep(0.02)
        assert fake.calls == []                                          # the copy waits for it
        lock.release()
        await task
        assert len(fake.calls) == 1
        with copytrade.use(2):
            assert copytrade._busy() is not lock                         # another CopyBot's books are its own
    asyncio.run(go())


def test_an_exit_sale_gives_way_to_a_buy_copied_meanwhile(setup):
    feed, fake, _ = setup
    bought(feed)
    price(TOK, 0.4)
    x = copytrade.portfolio()["held"][0]
    row = {"cond": "0xc1"}
    sold = asyncio.run(copytrade._exit(x, fake, "dry", row, {"ts": db.now() - 60}, 0))
    assert sold is None and copytrade.held_shares(TOK) == 40             # bought seconds ago: the whale is in again
    db.run("UPDATE copy_trades SET ts=ts-600")
    sold = asyncio.run(copytrade._exit(x, fake, "dry", row, {"ts": db.now() - 60}, 0))
    assert sold["status"] == "dry" and copytrade.held_shares(TOK) == 0


def test_one_bad_answer_does_not_pause_the_looking_for_minutes():
    from app import main
    d = main.BY_NAME["copy"]
    assert d.retry_floor <= 10 and d.retry_cap <= 60 and main.BY_NAME["whales"].retry_floor == 60


def test_what_the_whale_holds_is_asked_once_a_look_and_ahead_of_the_buys(setup, monkeypatch):
    feed, fake, _ = setup
    second_bot(copy2_wallets=f"Navi={W}")
    run()
    feed.trades = [trade(1, usd=200_000), trade(2, usd=200_000, tok="555")]
    order = []
    api = copytrade._api

    async def spy(v2, v1, params, v1_params=None):
        if "positions" in v2:
            order.append("holds " + params["condition"])
            await asyncio.sleep(0.01)
        return await api(v2, v1, params, v1_params)
    monkeypatch.setattr(copytrade, "_api", spy)
    buy = fake.buy

    async def spy_buy(*a):
        order.append("buy")
        return await buy(*a)
    fake.buy = spy_buy
    run()
    assert order == ["holds 0xc1", "holds 0xc555", "buy", "buy", "buy", "buy"]   # two CopyBots, two markets: two questions, asked first
    assert copytrade._pos is None and copytrade._feed is None


# --- 1.12.2: the live stream, and the clock ---------------------------------------------------

def said(i, wallet=W, side="BUY", usd=200_000.0, price=0.5, tok=TOK, ago=1, kind="trades"):
    """One message of Polymarket's live stream, spelled as the stream spells it."""
    return json.dumps({"topic": "activity", "type": kind, "timestamp": db.now() * 1000, "payload": {
        "proxyWallet": "0x" + wallet[2:].upper(), "side": side, "asset": tok, "conditionId": "0xc1" if tok == TOK else f"0xc{tok}",
        "outcome": "NAVI", "outcomeIndex": 0, "size": usd / price, "price": price, "timestamp": db.now() - ago,
        "transactionHash": f"0xTX{i}", "title": "Counter-Strike: NAVI vs FURIA", "slug": "navi", "eventSlug": "navi-furia", "name": "navi"}})


def listed(i, **kw):
    """The same fill as the Data API v2 lists it later: other field names, another spelling of the hash."""
    t = trade(i, **kw)
    return {"proxy_wallet": W, "side": t["side"], "token_id": t["asset"], "condition_id": t["conditionId"], "outcome": "NAVI",
            "size": t["size"], "price": t["price"], "timestamp": t["timestamp"], "transaction_hash": f"0xtx{i}", "title": t["title"],
            "slug": "navi", "event_slug": "navi-furia"}


def test_a_buy_heard_on_the_live_stream_is_copied_at_once_and_never_twice(setup):
    feed, fake, _ = setup
    run()
    woke = []
    copystream.on_trade = lambda: woke.append(1)
    try:
        assert copystream.take("PONG") == 0 and copystream.take(said(1, wallet=W2)) == 0     # somebody else's trade
        assert copystream.take(said(1)) == 1 and woke == [1]              # ours: CopyBot is woken
        assert copystream.take(said(1, kind="orders_matched")) == 0       # the same fill said a second way
    finally:
        copystream.on_trade = None
    run()                                                                 # Polymarket's feed does not list it yet
    row = last_row()
    assert len(fake.calls) == 1 and row["status"] == "dry" and "heard live 1 s after the trade" in row["reason"]
    feed.trades = [dict(listed(1), proxyWallet=W)]                        # minutes later the feed lists it, spelled its own way
    run(), run()
    assert len(fake.calls) == 1 and db.one("SELECT COUNT(*) AS n FROM copy_trades")["n"] == 1
    assert copystream.heard(W) == []                                      # and the heard copy is done with
    st = copytrade.view()["stream"]
    assert st["heard"] == 1 and st["on"] is True


def test_two_copybots_each_copy_a_buy_heard_live(setup):
    feed, fake, _ = setup
    second_bot(copy2_wallets=f"Navi={W}", copy2_sizing="fixed", copy2_fixed_usd=3)
    run()
    copystream.take(said(1))
    run()
    assert sorted(c[2] for c in fake.calls) == [3, 20]
    feed.trades = [dict(listed(1), proxyWallet=W)]
    run()
    assert len(fake.calls) == 2


def test_sales_are_not_taken_from_the_live_stream(setup):
    feed, fake, _ = setup
    bought(feed)
    assert copystream.take(said(2, side="SELL", usd=100_000)) == 1
    run()
    assert copytrade.held_shares(TOK) == 40                               # what the whale still holds may not be listed yet
    feed.trades.append(trade(2, side="SELL", usd=100_000))
    feed.left = 200_000.0
    run()
    assert copytrade.held_shares(TOK) == 20                               # the feed lists the sale: sold as before


def test_a_look_woken_by_the_stream_does_not_wait_for_a_slow_feed(setup, monkeypatch):
    feed, fake, _ = setup
    run()
    api = copytrade._api

    async def slow(v2, v1, params, v1_params=None):
        if "trades" in v2 and "condition" not in params:
            await asyncio.sleep(5)
        return await api(v2, v1, params, v1_params)
    monkeypatch.setattr(copytrade, "_api", slow)
    monkeypatch.setattr(copytrade, "HEARD_WAIT", 0.05)
    copystream.take(said(1))

    async def go():
        note = await asyncio.wait_for(copytrade.run_once(), 2)
        await copytrade.drain()
        return note
    note = asyncio.run(go())
    assert len(fake.calls) == 1 and "not read" not in note                # acted on what was heard, nothing reported as broken


def test_the_stream_is_ignored_when_switched_off_or_before_the_wallets_first_look(setup):
    feed, fake, _ = setup
    copystream.take(said(1))
    run()                                                                 # the first look at a wallet copies nothing
    feed.trades = [dict(listed(1), proxyWallet=W)]
    run()
    assert fake.calls == []
    config.set_many({"copy_stream": False})
    copystream.take(said(2, tok="555"))
    run()
    assert fake.calls == []


class FakeSocket:
    def __init__(self, lines, then_hang=True):
        self.lines, self.sent, self.closed, self.then_hang = list(lines), [], False, then_hang

    async def send(self, text):
        self.sent.append(text)

    async def recv(self):
        if self.lines:
            return self.lines.pop(0)
        if self.then_hang:
            await asyncio.sleep(60)
        raise ConnectionError("closed")

    async def close(self):
        self.closed = True


def test_the_listener_subscribes_reconnects_when_the_stream_goes_quiet_and_stops_when_copying_stops(setup, monkeypatch):
    feed, fake, _ = setup
    run()
    filler = json.dumps({"topic": "activity", "type": "trades", "payload": {"proxyWallet": W2, "asset": "1"}})
    sockets = []

    async def connect():
        if len(sockets) == 1:
            sockets.append(None)
            raise OSError("no route")                                     # one failed attempt in between
        sockets.append(FakeSocket([filler] * 150 + [said(len(sockets) + 1, tok=str(700 + len(sockets)))]))
        return sockets[-1]
    monkeypatch.setattr(copystream, "connect", connect)
    monkeypatch.setattr(copystream, "SILENCE", 0.15)
    monkeypatch.setattr(copystream, "PING_EVERY", 0.05)
    monkeypatch.setattr(copystream, "RETRY", (0.01, 0.01, 0.01, 0.01))
    monkeypatch.setattr(copystream, "AGAIN", 0.01)

    async def go():
        task = asyncio.create_task(copystream.run())
        await asyncio.sleep(0.9)
        real = [s for s in sockets if s]
        assert len(real) >= 2 and all(json.loads(s.sent[0]) == copystream.SUBSCRIBE for s in real)   # quiet: connected again
        assert real[0].closed and copystream.state["state"] == "connected" and copystream.state["heard"] >= 2
        assert all("PING" not in s.sent for s in real[:2])                # no PINGs until connections keep dying young
        config.set_many({"copy_enabled": False})
        await asyncio.sleep(0.4)
        n = len(sockets)
        assert copystream.state["state"] == "off"
        await asyncio.sleep(0.3)
        assert len(sockets) == n                                          # nothing to copy: not connected
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(go())
    assert len({t["token_id"] for t in copystream.heard(W)}) >= 2      # each connection said one of our trades


def test_a_clock_that_runs_fast_does_not_make_every_trade_late(setup, monkeypatch):
    feed, fake, _ = setup
    run()
    monkeypatch.setitem(net._ahead, "data-api.polymarket.com", 190.0)     # this machine is 3 min 10 s ahead of Polymarket
    assert copytrade.clock_ahead() == 190.0 and copytrade.view()["clock_ahead"] == 190
    feed.trades = [trade(1, usd=200_000, ts=db.now() - 195)]              # made 5 s ago by Polymarket's clock
    run()
    assert len(fake.calls) == 1 and last_row()["status"] == "dry"
    monkeypatch.setitem(net._ahead, "data-api.polymarket.com", 2.0)       # a couple of seconds is how exact the measure is
    assert copytrade.clock_ahead() == 0.0


def test_the_clock_difference_is_read_from_polymarkets_answers():
    import httpx
    import time as clock
    from email.utils import formatdate
    net._ahead.pop("x.test", None)
    r = httpx.Response(200, headers={"date": formatdate(clock.time() - 200, usegmt=True)})
    net._clock("x.test", r, clock.time())
    assert 198 < net.ahead("x.test") < 201
    net._clock("x.test", httpx.Response(200), clock.time())               # no Date header: nothing learnt, nothing broken
    assert 198 < net.ahead("x.test") < 201


def test_the_listener_talks_to_a_real_websocket_server(setup, monkeypatch):
    from websockets.asyncio.server import serve
    feed, fake, _ = setup
    run()
    got = []

    async def stream(ws):
        got.append(json.loads(await ws.recv()))                           # the subscription comes first
        await ws.send(said(1))
        for _ in range(120):
            await ws.send(json.dumps({"topic": "activity", "type": "trades", "payload": {"proxyWallet": W2, "asset": "1", "size": 1}}))
        await asyncio.sleep(30)

    async def go():
        async with serve(stream, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(copystream, "URL", f"ws://127.0.0.1:{port}")
            task = asyncio.create_task(copystream.run())
            for _ in range(100):
                await asyncio.sleep(0.02)
                if copystream.state["heard"]:
                    break
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(go())
    assert got == [copystream.SUBSCRIBE] and copystream.state["state"] == "connected" and [t["token_id"] for t in copystream.heard(W)] == [TOK]
    run()
    assert len(fake.calls) == 1
