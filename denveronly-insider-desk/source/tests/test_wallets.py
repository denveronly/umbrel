import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app import db, net, wallets

W = "0x" + "ab" * 20


class R:
    def __init__(self, payload, status=200):
        self.payload, self.status_code = payload, status

    def json(self):
        return self.payload


def v2(cond, title, cost, pnl, status, ts=1765400000, value=0.0, outcome="Yes", slug="s"):
    return {"proxy_wallet": W, "condition_id": cond, "title": title, "slug": slug, "event_slug": slug + "-ev",
            "outcome": outcome, "avg_price": 0.5, "total_size": cost * 2, "total_cost_usdc": cost,
            "realized_pnl": pnl if status == "CLOSED" else 0, "total_pnl": pnl, "unrealized_pnl": pnl,
            "current_value": value, "current_price": 0.6, "last_event_at": ts, "status": status, "name": "fantasy7788"}


def test_categories():
    c = wallets.category
    assert c("Counter-Strike: Natus Vincere vs FURIA - Map 3 Winner") == "esports"
    assert c("LoL: T1 vs Gen.G", "lol-t1-gen-2026-12-13") == "esports"
    assert c("Bitcoin Up or Down - December 13, 3PM ET") == "crypto"
    assert c("Lakers vs. Celtics") == "sports"
    assert c("Will Trump win the 2028 election?") == "politics"
    assert c("Fed decision in January?") == "economy"
    assert c("Will it snow in Kyiv on Christmas?") == "other"


def test_both_generations_normalise_and_unredeemed_losers_count():
    closed_v2 = wallets.norm_position(v2("0xc1", "A vs B", 100, 80, "CLOSED"), "CLOSED")
    closed_v1 = wallets.norm_position({"proxyWallet": W, "conditionId": "0xC1", "avgPrice": 0.5, "totalBought": 200,
                                       "realizedPnl": 80, "curPrice": 1, "timestamp": 1765400000, "title": "A vs B",
                                       "slug": "s", "eventSlug": "s-ev", "outcome": "Yes"}, "CLOSED")
    for k in ("condition_id", "cost", "pnl", "state", "ts", "category"):
        assert closed_v2[k] == closed_v1[k], k
    assert closed_v1["state"] == "won" and closed_v1["cost"] == 100
    # v1 /positions: market resolved against them, never redeemed -> a loss, not an open bet
    lost = wallets.norm_position({"conditionId": "0xc2", "avgPrice": 0.4, "totalBought": 500, "size": 500, "initialValue": 200,
                                  "currentValue": 0, "cashPnl": -200, "realizedPnl": 0, "curPrice": 0, "redeemable": True,
                                  "title": "X", "endDate": "2026-12-01"}, "")
    assert lost["state"] == "lost" and lost["pnl"] == -200
    opened = wallets.norm_position({"conditionId": "0xc3", "avgPrice": 0.4, "totalBought": 100, "size": 100, "initialValue": 40,
                                    "currentValue": 55, "cashPnl": 15, "realizedPnl": 0, "curPrice": 0.55, "redeemable": False,
                                    "title": "Y"}, "")
    assert opened["state"] == "open" and opened["value"] == 55
    # v2 REDEEMABLE_LOST with a missing pnl still counts as a loss of the stake
    rl = wallets.norm_position({**v2("0xc4", "Z", 50, 0, "REDEEMABLE_LOST"), "total_pnl": None, "unrealized_pnl": None}, "REDEEMABLE_LOST")
    assert rl["state"] == "lost" and rl["pnl"] == -50


def test_stake_is_lifetime_shares_times_average_price_not_the_leftover_basis():
    # Denis's case: 72.7K shares of G2 at 56c, sold or redeemed except a small leftover worth $896 of basis
    row = {"condition_id": "0xg2", "title": "Valorant: Sentinels vs G2 Esports (BO3)", "outcome": "G2 Esports",
           "avg_price": 0.56, "total_size": 72700, "current_size": 1600, "entry_cost_usdc": 880, "total_cost_usdc": 896,
           "realized_pnl": 32000, "status": "CLOSED"}
    p = wallets.norm_position(row, "CLOSED")
    assert p["cost"] == 40712 and p["pnl"] == 32000 and p["state"] == "won" and p["category"] == "esports"
    assert wallets.norm_position({**row, "avg_price": None, "total_size": None}, "CLOSED")["cost"] == 896  # last resort


def test_sold_before_the_end_is_told_apart_from_held():
    # Denis's case: Natus at 34c, $322K staked, sold mid-match at a profit, Natus then lost
    row = {"condition_id": "0xn", "title": "Counter-Strike: Natus Vincere vs FURIA (BO5)", "outcome": "Natus Vincere",
           "avg_price": 0.34, "total_size": 947058.8, "realized_pnl": 142000, "current_price": 0, "status": "CLOSED"}
    p = wallets.norm_position(row, "CLOSED")
    assert p["state"] == "won" and p["how"] == "sold" and p["exit_price"] == 0.4899 and p["price"] == 0
    held = wallets.norm_position({**row, "realized_pnl": 947058.8 * 0.66}, "CLOSED")
    assert held["how"] == "held" and held["exit_price"] == 1
    lost = wallets.norm_position({**row, "realized_pnl": -322000}, "CLOSED")
    assert lost["how"] == "held" and lost["exit_price"] == 0 and lost["state"] == "lost"


def test_analysis_numbers():
    rows = [wallets.norm_position(*a) for a in [
        (v2("0x1", "Counter-Strike: NAVI vs FURIA", 1000, 600, "CLOSED", ts=db.now() - 86400), "CLOSED"),
        (v2("0x2", "Dota 2: Spirit vs Falcons", 1000, -1000, "REDEEMABLE_LOST", ts=db.now() - 2 * 86400), "REDEEMABLE_LOST"),
        (v2("0x3", "Will Trump win?", 2000, 500, "CLOSED", ts=db.now() - 90 * 86400), "CLOSED"),
        (v2("0x4", "Lakers vs. Celtics", 300, 30, "OPEN", value=330), "OPEN"),
    ]]
    a = wallets.analyse(W, rows + [rows[0]], about="Counter-Strike: Natus Vincere vs FURIA - Map 3 Winner")
    r = a["resolved"]
    assert (r["n"], r["won"], r["lost"], r["win_rate"], r["pnl"], r["cost"], r["roi"]) == (3, 2, 1, 66.7, 100, 4000, 2.5)
    assert a["last_30d"]["n"] == 2 and a["last_30d"]["win_rate"] == 50.0
    es = next(c for c in a["by_category"] if c["category"] == "esports")
    assert (es["n"], es["won"], es["lost"], es["pnl"], es["roi"]) == (2, 1, 1, -400, -20.0)
    assert a["by_category"][0]["category"] == "esports"     # most bets first
    assert a["focus"] == "esports" and a["focus_label"] == "Esports"
    assert a["open"] == {"n": 1, "value": 330, "unrealized": 30}
    assert a["form"] == "WL" + "W" and a["best"]["pnl"] == 600 and a["worst"]["pnl"] == -1000
    assert a["name"] == "fantasy7788" and a["profile_url"].endswith(W)
    assert a["recent"][0]["url"] == "https://polymarket.com/event/s-ev"


def test_desk_record_counts_only_signals_with_this_wallet():
    def sig(ref, wallet_usd, result):
        db.run("INSERT INTO signals(kind,ref,title,url,facts,score,created_ts,event_ts,result) VALUES(?,?,?,?,?,?,?,?,?)",
               ("whale_cluster", ref, "t " + ref, "https://x", json.dumps({"wallet_usd": wallet_usd}), 50, db.now(), db.now(), result))
    sig("a", {W: 100, "0x" + "cd" * 20: 5}, "right")
    sig("b", {W: 100}, "wrong")
    sig("c", {W: 100}, "pending")
    sig("d", {"0x" + "cd" * 20: 5}, "right")
    d = wallets.desk_record(W)
    assert (d["signals"], d["right"], d["wrong"], d["hit_rate"]) == (3, 1, 1, 50.0)


@pytest.fixture
def api(monkeypatch):
    calls = []

    async def fake_get(url, params=None, **kw):
        calls.append((url, dict(params or {})))
        if url.endswith("/v2/positions"):
            st = params["status"]
            if st == "CLOSED" and "cursor" not in params:
                return R({"data": [v2("0x1", "CS2: A vs B", 100, 50, "CLOSED")], "pagination": {"next_cursor": "p2"}})
            if st == "CLOSED":
                return R({"data": [v2("0x2", "CS2: C vs D", 100, -100, "CLOSED")], "pagination": {"next_cursor": None}})
            return R({"data": [], "pagination": {"next_cursor": None}})
        if url.endswith("/public-search"):
            return R({"profiles": [{"name": "lllllllllll", "proxyWallet": "0x" + "ef" * 20}]})
        raise AssertionError(url)

    monkeypatch.setattr(net, "get", fake_get)
    return calls


def test_profile_pages_through_v2_and_caches(api):
    p = asyncio.run(wallets.profile(W.upper().replace("0X", "0x")))
    assert p["resolved"]["n"] == 2 and p["resolved"]["win_rate"] == 50.0 and not p["truncated"]
    assert [c[1].get("cursor") for c in api if c[1]["status"] == "CLOSED"] == [None, "p2"]
    assert all(c[1]["sort_by"] == "TIMESTAMP" and c[1]["sort_direction"] == "DESC" for c in api)  # never biggest-profit-first
    n = len(api)
    asyncio.run(wallets.profile(W))
    assert len(api) == n            # served from the cache
    asyncio.run(wallets.profile(W, refresh=True))
    assert len(api) == 2 * n
    with pytest.raises(ValueError):
        asyncio.run(wallets.profile("fantasy7788"))


def test_api_endpoints(api, monkeypatch):
    monkeypatch.setenv("DESK_NO_BOTS", "1")
    from app import main
    monkeypatch.setattr(db, "connect", lambda *a, **k: db.conn())
    db.run("INSERT INTO whale_wallets(wallet,name,pnl,vol,rank,refreshed_ts) VALUES(?,?,?,?,?,?)", (W, "fantasy7788", 9e5, 1e7, 3, db.now()))
    with TestClient(main.app) as c:
        assert c.get("/api/wallets").json()[0]["name"] == "fantasy7788"
        found = c.get("/api/wallets", params={"q": "lll"}).json()
        assert [f["name"] for f in found] == ["lllllllllll"]
        assert c.get("/api/wallets", params={"q": "fant"}).json()[0]["wallet"] == W
        r = c.get(f"/api/wallets/{W}", params={"about": "Counter-Strike map winner"})
        assert r.status_code == 200
        body = r.json()
        assert body["followed"]["rank"] == 3 and body["focus"] == "esports" and body["name"] == "fantasy7788"
        assert c.get("/api/wallets/nope").status_code == 400


def test_copy_projection_uses_auto_copy_sizing():
    from app import config
    config.set_many({"copy_sizing": "percent", "copy_pct": 1, "copy_max_bet_usd": 50, "copy_min_whale_usd": 100,
                     "copy_max_price": 0.95})
    now = db.now()
    rows = [wallets.norm_position(*a) for a in [
        (v2("0x1", "A vs B", 2000, 1000, "CLOSED", ts=now - 86400), "CLOSED"),       # $20 copy, +50% -> +$10
        (v2("0x2", "C vs D", 10000, -10000, "CLOSED", ts=now - 86400), "CLOSED"),    # $100 capped to $50 -> -$50
        (v2("0x3", "E vs F", 50, 50, "CLOSED", ts=now - 86400), "CLOSED"),           # whale bet under $100: skipped
        (v2("0x4", "G vs H", 2000, 2000, "CLOSED", ts=now - 40 * 86400), "CLOSED"),  # older than 30 days
        (v2("0x5", "I vs J", 2000, 300, "OPEN"), "OPEN"),                            # not resolved
    ]]
    c = wallets.copy_projection(rows + [rows[0]])   # a duplicate is counted once
    assert {k: c[k] for k in ("bets", "staked", "profit", "roi", "won", "lost", "capped")} == {
        "bets": 2, "staked": 70, "profit": -40, "roi": -57.1, "won": 1, "lost": 1, "capped": 1}
    assert c["skipped"] == {"small": 1, "price": 0} and (c["uncapped_staked"], c["uncapped_profit"]) == (120, -90)
    assert c["prop_roi"] == -75.0 and c["bumped"] == 0


def test_a_profitable_whale_can_lose_for_you_when_the_cap_flattens_its_bets():
    # Denis's case: ROI +42% over 5 bets, his copy negative. One huge winner, small losers; $50 cap.
    from app import config
    config.set_many({"copy_sizing": "percent", "copy_pct": 0.01, "copy_max_bet_usd": 50, "copy_min_whale_usd": 100})
    now = db.now()
    bets = [("0x1", 2_000_000, 1_400_000)] + [(f"0x{i}", 500_000, -500_000) for i in range(2, 4)] + \
           [(f"0x{i}", 600_000, 60_000) for i in range(4, 6)]
    rows = [wallets.norm_position(v2(c, "A vs B", cost, pnl, "CLOSED", ts=now - 3600), "CLOSED") for c, cost, pnl in bets]
    whale_roi = wallets.analyse(W, rows)["last_30d"]["roi"]
    c = wallets.copy_projection(rows)
    assert whale_roi > 0 and c["profit"] < 0 and c["capped"] == 3 and c["uncapped_profit"] > 0
    assert c["prop_roi"] == whale_roi          # a true percent copy earns exactly the whale's ROI
    config.set_many({"copy_max_bet_usd": 1000})
    assert wallets.copy_projection(rows)["roi"] == whale_roi


def test_ranker_reads_followed_copied_and_looked_up_wallets(api):
    from app import config
    other, looked = "0x" + "cd" * 20, "0x" + "ef" * 20
    db.run("INSERT INTO whale_wallets(wallet,name,pnl,vol,rank,refreshed_ts) VALUES(?,?,?,?,?,?)", (W, "fantasy7788", 1, 1, 1, db.now()))
    config.set_many({"copy_wallets": f"Pal={other}"})
    db.kv_set(f"wallet_pos5:{looked}", {"ts": db.now(), "rows": [], "truncated": False})
    assert [w for w, _ in wallets.rank_wallets()] == [W, other, looked]
    note = asyncio.run(wallets.rank_run_once())
    assert note == "ranked 3 wallets"
    r = wallets.ranking()
    by = {x["wallet"]: x for x in r["wallets"]}
    assert by[W]["name"] == "fantasy7788" and by[W]["resolved"]["n"] == 1 and by[other]["name"] == "Pal"
    assert "copy_30d" in by[W] and r["copy"]["sizing"] in ("percent", "fixed")
    assert all(c[1].get("cursor") is None for c in api if c[1].get("status") == "CLOSED")  # light: one page only


def test_positions_without_a_purchase_price_stay_out_of_win_rate_and_roi():
    # Denis's wallet: Exact Score "Yes @ 0c, $0, $0" dust and Harry Kane "No @ 0c, $0, +$219" from a neg-risk conversion
    real = wallets.norm_position(v2("0x1", "A vs B", 100, 50, "CLOSED", ts=db.now() - 60), "CLOSED")
    kane = wallets.norm_position({"condition_id": "0xk", "title": "Will Harry Kane win SPOTY?", "outcome": "No", "avg_price": 0,
                                  "total_size": 300, "realized_pnl": 219, "status": "CLOSED", "last_event_at": db.now()}, "CLOSED")
    dust = wallets.norm_position({"condition_id": "0xd", "title": "Exact Score: 2-4?", "outcome": "Yes", "avg_price": 0.001,
                                  "total_size": 5, "realized_pnl": -0.005, "status": "CLOSED", "last_event_at": db.now()}, "CLOSED")
    a = wallets.analyse(W, [real, kane, dust])
    assert (a["resolved"]["n"], a["resolved"]["won"], a["resolved"]["pnl"], a["resolved"]["roi"]) == (1, 1, 50, 50.0)
    assert a["free"] == {"n": 2, "pnl": 218.99, "hidden": 1}
    assert [(r["title"][:9], r["free"]) for r in a["recent"]] == [("Will Harr", True), ("A vs B", False)]
