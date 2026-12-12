"""HYPERLIQUID WHALES: the most profitable perp traders, watched for big BTC and NEAR bets.

Hyperliquid is a futures exchange that runs on its own chain, so every account's open
positions are public: coin, long or short, size, entry price and leverage. The leaderboard
names the accounts that made the most money this month; this desk follows the top of it
(plus any wallets you add) and fires when one or more of them open or add to a position
in a watched coin above the size floor.

Noise killed here: reductions and closes, small adds, coins you don't watch, and the
positions a wallet already held when it was first seen (those are the baseline, not a move).

Prices for the whole app's crypto side (exchange flows, results) come from the same public
info endpoint: `allMids` for the current price, `candleSnapshot` for hourly closes.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from .. import config, db, net
from . import add_signal
from .whales import find_clusters

NAME = "hyper"
LEADERBOARD_TTL = 12 * 3600
LOOKBACK = 6 * 3600      # only moves this recent can form a signal
BUCKET = 6 * 3600        # at most one signal per coin and side per bucket
MIDS_TTL = 60
BIG_COINS = {"BTC", "ETH"}
_ADDR = re.compile(r"0x[0-9a-f]{40}")


def _f(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def coins() -> list[str]:
    return [c for c in (x.strip().upper() for x in re.split(r"[,\s;]+", str(config.get("hl_coins")))) if c]


def min_usd(coin: str) -> float:
    return float(config.get("hl_min_usd_btc") if coin in BIG_COINS else config.get("hl_min_usd_other"))


def scale(coin: str) -> float:
    """Size thresholds for smaller coins are a tenth of Bitcoin's: a $2M NEAR position is huge."""
    return 1.0 if coin in BIG_COINS else 0.1


def extra_wallets() -> dict[str, str]:
    """Wallets you added in Settings: 'Name=0xabc..., 0xdef...' -> {wallet: name}."""
    out = {}
    for item in re.split(r"[,;\n]+", str(config.get("hl_extra_wallets"))):
        name, _, addr = item.strip().rpartition("=")
        addr = addr.strip().lower()
        if _ADDR.fullmatch(addr):
            out[addr] = name.strip()[:40] or addr[:8]
    return out


# --- API -------------------------------------------------------------------------

def _base() -> str:
    return str(config.get("hl_api")).rstrip("/")


async def info(body: dict[str, Any]) -> Any:
    r = await net.request("POST", _base() + "/info", json=body, retries=1)
    return r.json()


async def mids() -> dict[str, float]:
    """Current mid price per coin, cached for a minute."""
    cached = db.kv_get("hl_mids")
    if cached and db.now() - cached.get("ts", 0) < MIDS_TTL:
        return cached["px"]
    raw = await info({"type": "allMids"})
    px = {str(k).upper(): _f(v) for k, v in (raw or {}).items() if _f(v) > 0} if isinstance(raw, dict) else {}
    if not px:
        raise RuntimeError("Hyperliquid returned no prices")
    db.kv_set("hl_mids", {"ts": db.now(), "px": px})
    return px


async def hourly_closes(coin: str, start: int, end: int) -> list[tuple[int, float]]:
    """(close time in seconds, close) for each finished hour between start and end."""
    raw = await info({"type": "candleSnapshot",
                      "req": {"coin": coin, "interval": "1h", "startTime": start * 1000, "endTime": end * 1000}})
    out = []
    for c in raw or []:
        if isinstance(c, dict) and _f(c.get("c")) > 0 and c.get("T"):
            out.append((int(_f(c["T"]) / 1000), _f(c["c"])))
    out.sort()
    return out


def norm_leader(row: dict[str, Any], period: str = "month") -> dict[str, Any] | None:
    wallet = str(row.get("ethAddress") or row.get("user") or row.get("address") or "").lower()
    if not _ADDR.fullmatch(wallet):
        return None
    perf = {}
    for item in row.get("windowPerformances") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[1], dict):
            perf[str(item[0])] = item[1]
    p = perf.get(period) or {}
    return {"wallet": wallet, "name": str(row.get("displayName") or wallet[:8])[:40],
            "account": _f(row.get("accountValue")), "pnl": _f(p.get("pnl")), "roi": _f(p.get("roi"))}


def norm_positions(state: Any) -> dict[str, dict[str, float]]:
    """clearinghouseState -> {coin: {szi, entry, value, lev}}; szi < 0 is a short."""
    out: dict[str, dict[str, float]] = {}
    for ap in (state or {}).get("assetPositions") or [] if isinstance(state, dict) else []:
        p = ap.get("position") if isinstance(ap, dict) else None
        if not isinstance(p, dict) or not p.get("coin"):
            continue
        szi = _f(p.get("szi"))
        if szi == 0:
            continue
        lev = p.get("leverage")
        out[str(p["coin"]).upper()] = {"szi": szi, "entry": _f(p.get("entryPx")), "value": abs(_f(p.get("positionValue"))),
                                       "lev": _f(lev.get("value") if isinstance(lev, dict) else lev)}
    return out


def diff(prev: dict[str, float] | None, cur: dict[str, float] | None, px: float) -> dict[str, Any] | None:
    """The bet added between two snapshots of one coin, or None for no change, a cut or a close."""
    p = prev["szi"] if prev else 0.0
    c = cur["szi"] if cur else 0.0
    if c == 0:
        return None
    side = "long" if c > 0 else "short"
    if p == 0:
        action, added = "opened", abs(c)
    elif (p > 0) != (c > 0):
        action, added = "flipped to", abs(c)
    elif abs(c) > abs(p):
        action, added = "added to", abs(c) - abs(p)
    else:
        return None
    return {"side": side, "action": action, "usd": round(added * px, 2), "size": added,
            "position_usd": round(abs(c) * px, 2), "entry": cur["entry"] if cur else 0, "lev": cur["lev"] if cur else 0}


# --- the desk --------------------------------------------------------------------

async def _refresh_leaderboard() -> None:
    if db.now() - db.kv_get("hl_leaderboard_ts", 0) < LEADERBOARD_TTL and db.one("SELECT 1 AS x FROM hl_traders LIMIT 1"):
        return
    r = await net.get(str(config.get("hl_leaderboard_url")), retries=1, timeout=120)
    payload = r.json()
    rows = payload.get("leaderboardRows") if isinstance(payload, dict) else payload
    floor = float(config.get("hl_min_account"))
    leaders = [x for x in (norm_leader(r) for r in rows or [] if isinstance(r, dict)) if x
               and x["account"] >= floor and x["pnl"] > 0]
    leaders.sort(key=lambda x: -x["pnl"])
    leaders = leaders[:int(config.get("hl_top_n"))]
    if not leaders:
        raise RuntimeError("Hyperliquid leaderboard came back empty or in an unknown format")
    db.run("DELETE FROM hl_traders")
    for i, w in enumerate(leaders, 1):
        db.run("INSERT OR REPLACE INTO hl_traders(wallet,name,account,pnl,rank,refreshed_ts) VALUES(?,?,?,?,?,?)",
               (w["wallet"], w["name"], w["account"], w["pnl"], i, db.now()))
    db.kv_set("hl_leaderboard_ts", db.now())
    db.log(NAME, f"following the top {len(leaders)} Hyperliquid traders by monthly profit")


def followed() -> dict[str, dict[str, Any]]:
    out = {r["wallet"]: dict(r) for r in db.all("SELECT wallet,name,account,pnl,rank FROM hl_traders ORDER BY rank")}
    for w, name in extra_wallets().items():
        out.setdefault(w, {"wallet": w, "name": name, "account": 0, "pnl": 0, "rank": 0})
    return out


async def run_once() -> str | None:
    watch = coins()
    if not watch:
        return "waiting: no coins to watch (Settings > Hyperliquid Whales)"
    try:
        await _refresh_leaderboard()
    except net.Blocked:
        raise
    except Exception as e:
        if not extra_wallets() and not db.one("SELECT 1 AS x FROM hl_traders LIMIT 1"):
            raise
        db.log(NAME, f"leaderboard refresh failed, keeping the last list: {e}", "warn")
    people = followed()
    px = await mids()
    sem = asyncio.Semaphore(4)
    failures = 0

    async def pull(wallet: str) -> tuple[str, dict[str, dict[str, float]] | None]:
        nonlocal failures
        async with sem:
            try:
                return wallet, norm_positions(await info({"type": "clearinghouseState", "user": wallet}))
            except net.Blocked:
                raise
            except Exception:
                failures += 1
                return wallet, None

    moves = 0
    known = set(db.kv_get("hl_baselined", []))
    for wallet, pos in await asyncio.gather(*(pull(w) for w in people)):
        if pos is None:
            continue
        prev = {r["coin"]: dict(r) for r in db.all("SELECT coin, szi, entry, value, lev FROM hl_positions WHERE wallet=?", (wallet,))}
        for coin in watch:
            cur, before = pos.get(coin), prev.get(coin)
            if wallet in known and px.get(coin):
                d = diff(before, cur, px[coin])
                if d:
                    db.count(NAME, "scanned")
                    if d["usd"] < min_usd(coin):
                        db.count(NAME, "killed:small_add")
                    else:
                        moves += 1
                        db.run("INSERT INTO hl_moves(wallet,coin,side,action,usd,size,px,entry,lev,position_usd,ts) "
                               "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                               (wallet, coin, d["side"], d["action"], d["usd"], d["size"], px[coin], d["entry"], d["lev"],
                                d["position_usd"], db.now()))
                elif before and not cur:
                    db.count(NAME, "scanned")
                    db.count(NAME, "killed:closed")
            if cur:
                db.run("INSERT OR REPLACE INTO hl_positions(wallet,coin,szi,entry,value,lev,ts) VALUES(?,?,?,?,?,?,?)",
                       (wallet, coin, cur["szi"], cur["entry"], cur["value"], cur["lev"], db.now()))
            else:
                db.run("DELETE FROM hl_positions WHERE wallet=? AND coin=?", (wallet, coin))
        known.add(wallet)
    db.kv_set("hl_baselined", sorted(known))
    if failures == len(people) and people:
        raise RuntimeError("could not read positions for any followed trader")

    made = _signals(people)
    note = f"{len(people)} traders, {moves} big moves, {made} new signals"
    return note + (f" ({failures} unreadable)" if failures else "")


def _signals(people: dict[str, dict[str, Any]]) -> int:
    floor_ts = db.now() - LOOKBACK
    rows = [dict(r) for r in db.all("SELECT * FROM hl_moves WHERE ts >= ?", (floor_ts,))]
    made = 0
    for coin in {r["coin"] for r in rows}:
        trades = [{"wallet": r["wallet"], "condition_id": coin, "outcome": r["side"], "usd": r["usd"],
                   "size": r["size"], "price": r["px"], "ts": r["ts"], "title": "", "slug": "", "event_slug": "",
                   "outcome_index": None} for r in rows if r["coin"] == coin]
        for c in find_clusters(trades, window_s=int(config.get("hl_window_min")) * 60,
                               min_wallets=int(config.get("hl_min_wallets")), min_usd=min_usd(coin)):
            side = c["outcome"]
            mine = [r for r in rows if r["coin"] == coin and r["side"] == side and r["wallet"] in c["wallet_usd"]
                    and c["first_ts"] <= r["ts"] <= c["last_ts"]]
            traders = []
            for w, usd in c["wallet_usd"].items():
                p = people.get(w, {"name": w[:8], "rank": 0, "pnl": 0, "account": 0})
                last = max((r for r in mine if r["wallet"] == w), key=lambda r: r["ts"])
                traders.append({"wallet": w, "name": p["name"], "rank": p["rank"], "pnl": p["pnl"], "usd": usd,
                                "action": last["action"], "position_usd": last["position_usd"], "lev": last["lev"],
                                "entry": last["entry"]})
            facts = {"coin": coin, "side": side, "wallets": c["wallets"], "wallet_usd": c["wallet_usd"],
                     "wallet_names": [t["name"] for t in traders], "traders": traders, "usd": c["usd"],
                     "avg_price": round(c["avg_price"], 6), "first_ts": c["first_ts"], "last_ts": c["last_ts"],
                     "span_min": c["span_min"], "best_rank": min((t["rank"] for t in traders if t["rank"]), default=0),
                     "max_lev": max((t["lev"] for t in traders), default=0)}
            first = traders[0]
            url = f"https://app.hyperliquid.xyz/explorer/address/{first['wallet']}"
            who = f"{c['wallets']} top traders" if c["wallets"] > 1 else f"Top trader {first['name']}"
            verb = "went" if c["wallets"] > 1 else first["action"]
            title = f"{who} {verb} {side} {coin}: {_money(c['usd'])}"
            ref = f"perp:{coin}:{side}:{c['first_ts'] // BUCKET}"
            prior = db.one("SELECT id, facts FROM signals WHERE ref=?", (ref,))
            if add_signal("perp_whale", ref, ticker=None, title=title, url=url, facts=facts, event_ts=c["last_ts"]):
                made += 1
                db.count(NAME, "survivors")
                db.log(NAME, f"{title}")
            elif prior:
                old = json.loads(prior["facts"])
                if (old.get("wallets"), old.get("usd")) != (c["wallets"], c["usd"]):
                    db.run("UPDATE signals SET dirty=1 WHERE id=?", (prior["id"],))
    return made


def _money(usd: float) -> str:
    if usd >= 1e6:
        return f"${usd / 1e6:.1f}M"
    if usd >= 1e3:
        return f"${usd / 1e3:.0f}K"
    return f"${usd:,.0f}"
