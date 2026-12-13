import asyncio

import pytest
from fastapi.testclient import TestClient

from app import config, copytrade, db

W = "0x" + "ab" * 20
TOK = "1234567890"


def trade(i, side="BUY", usd=170000.0, price=0.5, ts=None, tok=TOK, title="Counter-Strike: NAVI vs FURIA"):
    return {"proxyWallet": W, "side": side, "asset": tok, "conditionId": "0xc1", "outcome": "NAVI",
            "size": usd / price, "price": price, "usdcSize": usd, "timestamp": ts or db.now() - 5,
            "transactionHash": f"0xtx{i}", "title": title, "slug": "navi", "eventSlug": "navi-furia"}


class Feed:
    def __init__(self):
        self.trades, self.left = [], None

    async def __call__(self, v2, v1, params):
        if "trades" in v2:
            return list(self.trades)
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

    async def trader():
        return fake

    async def send_html(text, button=None):
        sent.append(text)

    monkeypatch.setattr(copytrade, "trader", trader)

    async def no_lookup(conds):
        return None

    monkeypatch.setattr(copytrade.whales, "_lookup_times", no_lookup)
    monkeypatch.setattr(copytrade.brief, "send_html", send_html)
    config.set_many({"copy_enabled": True, "copy_wallets": f"Navi=0x{'AB' * 20}", "telegram_bot_token":
                     "123456789:AAEabcdefghijklmnopqrstuvwxyz1234567", "telegram_chat_id": "42"})
    return feed, fake, sent


def run():
    return asyncio.run(copytrade.run_once())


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
    assert len(reasons) == 2 and "cap" in reasons[0] and "minimum" in reasons[1]  # the old one is dropped silently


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
