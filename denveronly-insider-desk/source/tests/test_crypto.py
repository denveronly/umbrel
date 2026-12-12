"""Hyperliquid whales, exchange flows, their scores, briefs and results (all network calls mocked)."""
import json

import pytest

from app import config, db, net, scoring
from app.bots import brief, chain, convergence, hyper, results

A, B = "0x" + "a" * 40, "0x" + "b" * 40
BINANCE = "34xp4vRoCGJym3xR7yCVPFHoCNxv4Twseo"


class Resp:
    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


def pos(coin, szi, entry=100.0, lev=10):
    return {"position": {"coin": coin, "szi": str(szi), "entryPx": str(entry), "positionValue": str(abs(szi) * entry),
                         "leverage": {"type": "cross", "value": lev}}}


# --- Hyperliquid: pure helpers ---------------------------------------------------

def test_diff_open_add_flip_and_cuts():
    cur = lambda szi: {"szi": szi, "entry": 90.0, "value": 0, "lev": 5}  # noqa: E731
    assert hyper.diff(None, cur(10), 100) == {"side": "long", "action": "opened", "usd": 1000.0, "size": 10,
                                              "position_usd": 1000.0, "entry": 90.0, "lev": 5}
    assert hyper.diff(cur(10), cur(15), 100)["usd"] == 500.0                       # added 5
    assert hyper.diff(cur(10), cur(-4), 100)["action"] == "flipped to"             # long -> short
    assert hyper.diff(cur(-4), cur(-4), 100) is None                               # unchanged
    assert hyper.diff(cur(10), cur(6), 100) is None                                # cut
    assert hyper.diff(cur(10), None, 100) is None                                  # closed


def test_leaderboard_and_positions_normalise():
    row = {"ethAddress": A.upper().replace("0X", "0x"), "accountValue": "5000000.5", "displayName": "Big Fish",
           "windowPerformances": [["day", {"pnl": "1"}], ["month", {"pnl": "2500000", "roi": "0.5"}]]}
    assert hyper.norm_leader(row) == {"wallet": A, "name": "Big Fish", "account": 5000000.5, "pnl": 2500000.0, "roi": 0.5}
    assert hyper.norm_leader({"ethAddress": "nope"}) is None
    p = hyper.norm_positions({"assetPositions": [pos("BTC", -2, 95000, 20), pos("NEAR", 0)]})
    assert p == {"BTC": {"szi": -2.0, "entry": 95000.0, "value": 190000.0, "lev": 20.0}}


def test_extra_wallets_setting():
    config.set_many({"hl_extra_wallets": f"Friend={A}, {B}; junk=0x12"})
    assert hyper.extra_wallets() == {A: "Friend", B: B[:8]}


# --- Hyperliquid: the desk ---------------------------------------------------------

@pytest.fixture
def hl(monkeypatch):
    state = {"positions": {A: [], B: []}, "mids": {"BTC": "100000", "NEAR": "3"}}

    async def fake_get(url, **kw):
        assert "leaderboard" in url
        rows = [{"ethAddress": w, "accountValue": "9000000", "displayName": n,
                 "windowPerformances": [["month", {"pnl": p}]]} for w, n, p in ((A, "Alpha", "900000"), (B, "Beta", "800000"))]
        rows.append({"ethAddress": "0x" + "c" * 40, "accountValue": "500", "windowPerformances": [["month", {"pnl": "9e9"}]]})
        return Resp({"leaderboardRows": rows})

    async def fake_request(method, url, json=None, **kw):
        assert url.endswith("/info")
        if json["type"] == "allMids":
            return Resp(state["mids"])
        if json["type"] == "clearinghouseState":
            return Resp({"assetPositions": state["positions"][json["user"]]})
        raise AssertionError(json)

    monkeypatch.setattr(net, "get", fake_get)
    monkeypatch.setattr(net, "request", fake_request)
    return state


async def test_first_look_is_a_baseline_then_big_bets_become_one_signal(hl):
    hl["positions"][A] = [pos("BTC", 50, 98000)]            # $5M long already held: baseline, not news
    note = await hyper.run_once()
    assert "2 traders, 0 big moves" in note
    assert db.one("SELECT rank FROM hl_traders WHERE wallet=?", (A,))["rank"] == 1
    assert not db.one("SELECT 1 AS x FROM hl_traders WHERE wallet=?", ("0x" + "c" * 40,))  # tiny account skipped

    hl["positions"][A] = [pos("BTC", 80, 99000, 15)]        # +30 BTC = $3M: big
    hl["positions"][B] = [pos("BTC", 5), pos("NEAR", 50000, 3, 5)]   # $500K BTC: too small; $150K NEAR: big
    note = await hyper.run_once()
    assert "2 big moves, 2 new signals" in note
    sigs = {r["ref"].split(":")[1]: r for r in db.all("SELECT * FROM signals WHERE kind='perp_whale'")}
    btc = json.loads(sigs["BTC"]["facts"])
    assert btc["side"] == "long" and btc["usd"] == 3_000_000 and btc["best_rank"] == 1 and btc["traders"][0]["lev"] == 15
    assert sigs["BTC"]["title"] == "Top trader Alpha added to long BTC: $3.0M"
    assert json.loads(sigs["NEAR"]["facts"])["usd"] == 150_000

    hl["positions"][B] = [pos("BTC", -20), pos("NEAR", 50000, 3, 5)]   # flips to a $2M short
    await hyper.run_once()
    short = db.one("SELECT title FROM signals WHERE ref LIKE 'perp:BTC:short:%'")
    assert short["title"] == "Top trader Beta flipped to short BTC: $2.0M"


async def test_no_coins_waits(hl):
    config.set_many({"hl_coins": " "})
    assert (await hyper.run_once()).startswith("waiting")


# --- exchange flows ----------------------------------------------------------------

def btc_tx(txid, ins, outs, confirmed=True, t=None):
    return {"txid": txid, "status": {"confirmed": confirmed, "block_time": t or db.now()},
            "vin": [{"prevout": {"scriptpubkey_address": a, "value": v}} for a, v in ins],
            "vout": [{"scriptpubkey_address": a, "value": v} for a, v in outs]}


def test_btc_flow_directions_and_internal_moves():
    w = chain.watchlist(f"Binance cold={BINANCE}, Binance=bc1qbin, Bitfinex=bc1qfin")
    assert w == {BINANCE: "Binance cold", "bc1qbin": "Binance", "bc1qfin": "Bitfinex"}
    dep = chain.btc_flow(btc_tx("t1", [("bc1quser", 300e8)], [(BINANCE, 299.9e8)]), w)
    assert dep["direction"] == "in" and dep["amount"] == 299.9 and dep["exchange"] == "Binance" and dep["counterparties"] == ["bc1quser"]
    wd = chain.btc_flow(btc_tx("t2", [(BINANCE, 500e8)], [("bc1qbuyer", 400e8), (BINANCE, 99.99e8)]), w)
    assert wd["direction"] == "out" and wd["amount"] == 400.01 and wd["counterparties"] == ["bc1qbuyer"]
    assert chain.btc_flow(btc_tx("t3", [(BINANCE, 500e8)], [("bc1qbin", 500e8)]), w) is None       # Binance to Binance
    assert chain.btc_flow(btc_tx("t4", [("bc1quser", 1e8)], [(BINANCE, 1e8)], confirmed=False), w) is None


def test_near_flow():
    w = chain.watchlist("Binance=binance-hot.near")
    tx = {"transaction_hash": "H1", "predecessor_account_id": "whale.near", "receiver_account_id": "binance-hot.near",
          "block_timestamp": "1765400000000000000", "actions": [{"action": "TRANSFER", "deposit": 2.5e29}],
          "outcomes": {"status": True}}
    f = chain.near_flow(tx, w)
    assert f["direction"] == "in" and f["amount"] == 250000 and f["ts"] == 1765400000 and f["counterparties"] == ["whale.near"]
    assert chain.near_flow({**tx, "outcomes": {"status": False}}, w) is None
    assert chain.near_flow({**tx, "actions": [{"action": "FUNCTION_CALL", "deposit": 1}]}, w) is None


async def test_chain_desk_baselines_then_fires(monkeypatch):
    config.set_many({"btc_watch": f"Binance={BINANCE}", "near_watch": "", "chain_min_usd": 5_000_000})
    txs = [btc_tx("old", [("bc1qa", 900e8)], [(BINANCE, 900e8)])]

    async def fake_get(url, **kw):
        assert url == f"https://mempool.space/api/address/{BINANCE}/txs"
        return Resp(txs)

    async def fake_mids():
        return {"BTC": 100000.0}

    monkeypatch.setattr(net, "get", fake_get)
    monkeypatch.setattr(chain, "mids", fake_mids)
    assert await chain.run_once() == "BTC: 1 wallets, 0 new"                      # old history is the baseline
    txs[:0] = [btc_tx("big", [("bc1qwhale", 1000e8)], [(BINANCE, 1000e8)]),       # $100M in
               btc_tx("small", [("bc1qsmall", 10e8)], [(BINANCE, 10e8)])]         # $1M: under the floor
    assert await chain.run_once() == "BTC: 1 wallets, 1 new"
    s = db.one("SELECT * FROM signals WHERE kind='exchange_flow'")
    assert s["title"] == "1,000 BTC ($100.0M) moved into Binance" and s["url"] == "https://mempool.space/tx/big"
    assert json.loads(s["facts"])["usd"] == 100_000_000


# --- scoring, context, results, briefs ---------------------------------------------------

def _add(kind, facts, ts, ref):
    db.run("INSERT INTO signals(kind,ref,title,url,facts,event_ts,created_ts) VALUES(?,?,?,?,?,?,?)",
           (kind, ref, ref, "https://example.org", json.dumps(facts), ts, ts))
    return db.one("SELECT id FROM signals WHERE ref=?", (ref,))["id"]


def test_scores_and_agreement():
    now = db.now()
    long_btc = {"coin": "BTC", "side": "long", "wallets": 2, "usd": 12e6, "best_rank": 3}
    out_btc = {"coin": "BTC", "direction": "out", "usd": 60e6, "chain": "btc"}
    pid = _add("perp_whale", long_btc, now, "p1")
    _add("exchange_flow", out_btc, now - 3600, "f1")
    _add("exchange_flow", {**out_btc, "direction": "in"}, now - 3600, "f2")       # opposite way: doesn't count
    _add("exchange_flow", {**out_btc, "coin": "NEAR"}, now - 3600, "f3")          # other coin: doesn't count
    sig = {"id": pid, "kind": "perp_whale", "facts": long_btc, "ticker": None, "event_ts": now}
    ctx = convergence.context(sig)
    assert ctx["flows_agree"] == 1
    parts = scoring.score("perp_whale", long_btc, ctx, None)
    assert parts == {"wallets": 18, "size": 20, "trader": 25, "flows": 10, "adjust": 0, "liked": 0}
    # NEAR sizes are judged on a tenth of the Bitcoin steps
    assert scoring.perp_size(1.2e6, "NEAR") == scoring.perp_size(12e6, "BTC")
    flow = scoring.score("exchange_flow", out_btc, {"same_flows": 0, "perps_agree": 1}, None)
    assert flow == {"size": 34, "repeat": 0, "perps": 20, "adjust": 0, "liked": 0}
    assert scoring.ceiling("exchange_flow", flow) == 59


def test_judge_crypto():
    h = 3600
    closes = [(1000 + i * h, 100 + i) for i in range(80)]
    up = results.judge_crypto(closes, 1000, 72, True)
    assert up["result"] == "right" and up["entry"] == 100 and up["exit"] == 172 and up["expected"] == "up"
    assert results.judge_crypto(closes, 1000, 72, False)["result"] == "wrong"
    assert results.judge_crypto(closes, 1000, 100, True) is None                  # exit hour not closed yet


async def test_results_desk_judges_crypto(monkeypatch):
    config.set_many({"crypto_result_hours": 24})
    t0 = db.now() - 30 * 3600
    sid = _add("exchange_flow", {"coin": "BTC", "direction": "in"}, t0, "f")

    async def fake_closes(coin, start, end):
        assert coin == "BTC"
        return [(t0 + i * 3600, 100000 - i * 100) for i in range(30)]

    monkeypatch.setattr(hyper, "hourly_closes", fake_closes)
    assert await results._crypto() == 1
    r = db.one("SELECT result, result_detail FROM signals WHERE id=?", (sid,))
    assert r["result"] == "right" and json.loads(r["result_detail"])["coin"] == "BTC"   # sent to exchange, price fell


def test_briefs_and_cards():
    perp = {"kind": "perp_whale", "score": 82, "url": "https://app.hyperliquid.xyz/explorer/address/" + A,
            "parts": {"wallets": 10}, "ai": None,
            "facts": {"coin": "BTC", "side": "short", "wallets": 1, "usd": 3e6, "avg_price": 99000.5, "max_lev": 20,
                      "traders": [{"name": "Alpha*_", "rank": 1, "action": "opened", "usd": 3e6, "position_usd": 3e6, "lev": 20}]}}
    lines = brief.lines(perp)
    assert lines[0] == "📉 **HYPERLIQUID SHORT · BTC · 82/100**"
    assert lines[1] == "1 · **Who** #1 Alpha opened $3.00M (position $3.00M, 20x)"
    assert lines[3] == "3 · **Entry** $99,000 average fill · up to 20x leverage"
    text, url, label = brief.telegram_card(perp)
    assert "HYPERLIQUID SHORT" in text and label == "👤 Open the trader" and url.startswith("https://app.hyperliquid.xyz")

    flow = {"kind": "exchange_flow", "score": 60, "url": "https://nearblocks.io/txns/H", "parts": {}, "ai": None,
            "facts": {"coin": "NEAR", "direction": "out", "exchange": "Binance", "wallet_label": "Binance hot",
                      "amount": 400000, "usd": 1.2e6, "price": 3.0, "counterparties": ["<b>x.near</b>"]}}
    lines = brief.lines(flow)
    assert lines[0] == "🔗 **NEAR OUT OF BINANCE · 60/100**"
    assert "often a sign of holding" in lines[3]
    text, _, label = brief.telegram_card(flow)
    assert "&lt;b&gt;" not in text and "<b>x.near</b>" not in text and label == "🔎 Open the transaction"
