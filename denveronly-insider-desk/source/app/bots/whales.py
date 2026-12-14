"""WHALE TRACKER: the most profitable Polymarket wallets, watched for clusters.

Polymarket trades settle on Polygon and are public. One good wallet buying is an opinion;
several of the best buying the same outcome within minutes of each other is a signal.

Noise killed here: sells, near-certain "cash parking" buys (95c+), short-interval coin-flip
markets, dust, and any buy that isn't part of a cluster.

NOTE: Polymarket moved its Data API from v1 to v2 in late 2026 and the two differ in field
spelling and response envelope. This module tries v2, falls back to v1, and accepts either
spelling, because it could not be exercised against the live API when it was written.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from .. import config, db, net
from . import add_signal

NAME = "whales"
LEADERBOARD_TTL = 6 * 3600
LOOKBACK = 2 * 3600     # only trades this recent can form a cluster
BUCKET = 6 * 3600       # at most one signal per market outcome per bucket
GAMMA = "https://gamma-api.polymarket.com"
TIMES_RECHECK = 6 * 3600  # markets with no start time yet are asked again after this


def _pick(d: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return default


def _f(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _ts(v: Any) -> int:
    if isinstance(v, str) and not v.replace(".", "", 1).isdigit():
        try:
            return int(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return 0
    n = _f(v)
    return int(n / 1000 if n > 1e11 else n)  # accept seconds or milliseconds


def _when(v: Any) -> int | None:
    """Gamma times come as ISO ("2026-12-13T00:30:00Z") or "2026-12-13 00:30:00+00"."""
    if not v or not isinstance(v, str):
        return None
    t = v.strip().replace(" ", "T", 1).replace("Z", "+00:00")
    if re.search(r"[+-]\d\d$", t):
        t += ":00"
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def market_times(m: dict[str, Any]) -> dict[str, Any]:
    """Start (game start for sports, else the event start) and end of one Gamma market."""
    events = [e for e in (m.get("events") or []) if isinstance(e, dict)]
    ev = events[0] if events else {}
    for kind, v in (("game", m.get("gameStartTime")), ("event", m.get("eventStartTime")),
                    ("event", ev.get("startTime")), ("market", m.get("startDate") or ev.get("startDate"))):
        ts = _when(v)
        if ts:
            start, start_kind = ts, kind
            break
    else:
        start, start_kind = None, None
    return {"start_ts": start, "start_kind": start_kind, "end_ts": _when(m.get("endDate") or ev.get("endDate"))}


async def _lookup_times(conds: list[str]) -> None:
    """Fill market_times for conditions not looked up yet. Best effort: never fails the run."""
    todo = [c for c in conds if not db.one(
        "SELECT 1 AS x FROM market_times WHERE condition_id=? AND (start_ts IS NOT NULL OR checked_ts > ?)",
        (c.lower(), db.now() - TIMES_RECHECK))]
    for i in range(0, len(todo), 20):
        chunk = todo[i:i + 20]
        try:
            r = await net.get(f"{GAMMA}/markets", params=[("condition_ids", c) for c in chunk], retries=1)
            rows = r.json()
        except net.Blocked:
            raise
        except Exception as e:
            db.log(NAME, f"market start times unavailable: {type(e).__name__}: {e}"[:300], "warn")
            return
        found = {str(m.get("conditionId") or "").lower(): m for m in (rows if isinstance(rows, list) else unwrap(rows))
                 if isinstance(m, dict)}
        for c in chunk:
            t = market_times(found.get(c.lower(), {}))
            db.run("INSERT INTO market_times(condition_id,start_ts,start_kind,end_ts,checked_ts) VALUES(?,?,?,?,?) "
                   "ON CONFLICT(condition_id) DO UPDATE SET start_ts=excluded.start_ts, start_kind=excluded.start_kind, "
                   "end_ts=excluded.end_ts, checked_ts=excluded.checked_ts",
                   (c.lower(), t["start_ts"], t["start_kind"], t["end_ts"], db.now()))


async def _backfill_times(days: int = 14) -> None:
    """Older clusters (stored before start times existed) get them too, once."""
    rows = [r for r in db.all("SELECT id, facts FROM signals WHERE kind='whale_cluster' AND created_ts > ?",
                              (db.now() - days * 86400,)) if "starts_ts" not in json.loads(r["facts"])]
    conds = {r["id"]: str(json.loads(r["facts"]).get("condition_id") or "") for r in rows}
    await _lookup_times([c for c in set(conds.values()) if c])
    for r in rows:
        mt = db.one("SELECT start_ts, start_kind, end_ts FROM market_times WHERE condition_id=?", (conds[r["id"]].lower(),))
        if mt:
            f = json.loads(r["facts"])
            f.update({"starts_ts": mt["start_ts"], "start_kind": mt["start_kind"], "ends_ts": mt["end_ts"]})
            db.run("UPDATE signals SET facts=? WHERE id=?", (json.dumps(f), r["id"]))


def unwrap(payload: Any) -> list[dict[str, Any]]:
    """v2 wraps rows in {"data": [...]}; v1 returns a bare list."""
    if isinstance(payload, dict):
        payload = payload.get("data", [])
    return [r for r in payload if isinstance(r, dict)] if isinstance(payload, list) else []


def norm_leader(row: dict[str, Any]) -> dict[str, Any] | None:
    wallet = str(_pick(row, "proxy_wallet", "proxyWallet", "user_id", "wallet", "address", default="")).lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", wallet):
        return None
    return {"wallet": wallet,
            "name": str(_pick(row, "user_name", "userName", "name", "pseudonym", default=wallet[:8]))[:60],
            "pnl": _f(_pick(row, "pnl", "profit")), "vol": _f(_pick(row, "volume", "vol")),
            "rank": int(_f(_pick(row, "rank", default=0)))}


def norm_trade(row: dict[str, Any], wallet_hint: str | None = None) -> dict[str, Any] | None:
    wallet = str(_pick(row, "proxy_wallet", "proxyWallet", "wallet", "user_id", "user", default=wallet_hint or "")).lower()
    cond = str(_pick(row, "condition_id", "conditionId", "market", default=""))
    size, price = _f(_pick(row, "size", "shares")), _f(_pick(row, "price"))
    ts = _ts(_pick(row, "timestamp", "match_time", "time", "created_at"))
    if not wallet or not cond or size <= 0 or not ts:
        return None
    outcome = str(_pick(row, "outcome", "outcome_name", default=_pick(row, "outcome_index", "outcomeIndex", default="")))
    idx = _pick(row, "outcome_index", "outcomeIndex")
    try:
        outcome_index = int(idx) if idx is not None else None
    except (TypeError, ValueError):
        outcome_index = None
    tx = str(_pick(row, "transaction_hash", "transactionHash", "tx_hash", "id", default=ts))
    return {
        "uid": f"{tx}:{wallet}:{cond}:{outcome}:{size}:{price}",
        "wallet": wallet, "side": str(_pick(row, "side", default="")).upper(),
        "condition_id": cond, "outcome": outcome, "outcome_index": outcome_index, "size": size, "price": price,
        "usd": _f(_pick(row, "usdc_size", "usdcSize", "cash", "notional")) or size * price, "ts": ts,
        "title": str(_pick(row, "title", "question", "market_title", default=""))[:200],
        "slug": str(_pick(row, "slug", "market_slug", default="")),
        "event_slug": str(_pick(row, "event_slug", "eventSlug", default="")),
    }


def find_clusters(trades: list[dict[str, Any]], *, window_s: int, min_wallets: int, min_usd: float) -> list[dict[str, Any]]:
    """Best window per market outcome in which >= min_wallets distinct wallets each bought >= min_usd."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        groups[(t["condition_id"], t["outcome"])].append(t)
    out = []
    for (cond, outcome), rows in groups.items():
        rows.sort(key=lambda t: t["ts"])
        best: dict[str, Any] | None = None
        left = 0
        for right in range(len(rows)):
            while rows[right]["ts"] - rows[left]["ts"] > window_s:
                left += 1
            window = rows[left:right + 1]
            per: dict[str, float] = defaultdict(float)
            for t in window:
                per[t["wallet"]] += t["usd"]
            big = {w: u for w, u in per.items() if u >= min_usd}
            if len(big) < min_wallets:
                continue
            mine = [t for t in window if t["wallet"] in big]
            usd, size = sum(t["usd"] for t in mine), sum(t["size"] for t in mine)
            cand = {
                "condition_id": cond, "outcome": outcome, "wallets": len(big),
                "wallet_usd": {w: round(u, 2) for w, u in sorted(big.items(), key=lambda x: -x[1])},
                "usd": round(usd, 2), "avg_price": round(usd / size, 4) if size else 0.0,
                "first_ts": mine[0]["ts"], "last_ts": mine[-1]["ts"],
                "span_min": round((mine[-1]["ts"] - mine[0]["ts"]) / 60, 1),
                "title": next((t["title"] for t in mine if t["title"]), ""),
                "outcome_index": next((t["outcome_index"] for t in mine if t.get("outcome_index") is not None), None),
                "slug": next((t["slug"] for t in mine if t["slug"]), ""),
                "event_slug": next((t["event_slug"] for t in mine if t["event_slug"]), ""),
            }
            if best is None or (cand["wallets"], cand["usd"]) > (best["wallets"], best["usd"]):
                best = cand
        if best:
            out.append(best)
    return out


async def _api(v2_path: str, v1_path: str, params: dict[str, Any], v1_params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Call the Data API, preferring whichever generation answered last time.
    v1_params: what to send to v1 when its parameter names differ (v2 filters a market with `condition`, v1 with `market`)."""
    base = str(config.get("polymarket_api")).rstrip("/")
    paths = {"v2": v2_path, "v1": v1_path}
    first = db.kv_get("polymarket_gen", "v2")
    last: Exception | None = None
    for gen in (first, "v1" if first == "v2" else "v2"):
        try:
            r = await net.get(base + paths[gen], params=v1_params if gen == "v1" and v1_params is not None else params, retries=1)
            rows = unwrap(r.json())
            db.kv_set("polymarket_gen", gen)
            return rows
        except net.Blocked:
            raise
        except (net.HttpError, ValueError) as e:  # 404/410 = wrong API generation: try the other
            last = e
    raise last or RuntimeError("Polymarket API unreachable")


async def _refresh_leaderboard() -> None:
    if db.now() - db.kv_get("whales_leaderboard_ts", 0) < LEADERBOARD_TTL and db.one("SELECT 1 AS x FROM whale_wallets LIMIT 1"):
        return
    n = int(config.get("whale_top_n"))
    rows = await _api("/v2/leaderboard", "/v1/leaderboard",
                      {"category": "OVERALL", "timePeriod": config.get("whale_period"), "orderBy": "PNL", "limit": n})
    leaders = [x for x in (norm_leader(r) for r in rows) if x][:n]
    if not leaders:
        raise RuntimeError("Polymarket leaderboard came back empty or in an unknown format")
    db.run("DELETE FROM whale_wallets")
    for i, w in enumerate(leaders, 1):
        db.run("INSERT OR REPLACE INTO whale_wallets(wallet,name,pnl,vol,rank,refreshed_ts) VALUES(?,?,?,?,?,?)",
               (w["wallet"], w["name"], w["pnl"], w["vol"], w["rank"] or i, db.now()))
    db.kv_set("whales_leaderboard_ts", db.now())
    db.log(NAME, f"following the top {len(leaders)} wallets by {config.get('whale_period').lower()} profit")


async def run_once() -> str | None:
    await _refresh_leaderboard()
    wallets = [r["wallet"] for r in db.all("SELECT wallet FROM whale_wallets ORDER BY rank")]
    exclude = None
    try:
        pattern = str(config.get("whale_exclude_regex")).strip()
        exclude = re.compile(pattern) if pattern else None
    except re.error:
        db.log(NAME, "the exclude regex in Settings is invalid; ignoring it", "warn")
    max_price = float(config.get("whale_max_price"))
    floor_ts = db.now() - LOOKBACK
    sem = asyncio.Semaphore(4)
    failures = 0

    async def pull(wallet: str) -> list[dict[str, Any]]:
        nonlocal failures
        async with sem:
            try:
                return [t for t in (norm_trade(r, wallet) for r in await _api(   # v2 and v1 name "makers too" differently
                    "/v2/trades", "/trades", {"user": wallet, "limit": 50, "taker_only": "false"},
                    v1_params={"user": wallet, "limit": 50, "takerOnly": "false"})) if t]
            except net.Blocked:
                raise
            except Exception:
                failures += 1
                return []

    fresh = 0
    for batch in await asyncio.gather(*(pull(w) for w in wallets)):
        for t in batch:
            if t["ts"] < floor_ts or not db.mark_seen("whale_trade", t["uid"]):
                continue
            db.count(NAME, "scanned")
            if t["side"] != "BUY":
                db.count(NAME, "killed:sell")
            elif exclude and exclude.search(t["title"]):
                db.count(NAME, "killed:excluded_market")
            elif t["price"] >= max_price:
                db.count(NAME, "killed:near_certain_price")
            else:
                fresh += 1
                db.run("INSERT OR IGNORE INTO whale_trades(uid,wallet,condition_id,outcome,outcome_index,size,price,usd,ts,"
                       "title,slug,event_slug) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (t["uid"], t["wallet"], t["condition_id"], t["outcome"], t["outcome_index"], t["size"], t["price"], t["usd"],
                        t["ts"], t["title"], t["slug"], t["event_slug"]))
    if failures == len(wallets) and wallets:
        raise RuntimeError("could not read trades for any followed wallet")

    recent = [dict(r) for r in db.all("SELECT * FROM whale_trades WHERE ts >= ?", (floor_ts,))]
    clusters = find_clusters(recent, window_s=int(config.get("whale_window_min")) * 60,
                             min_wallets=int(config.get("whale_min_wallets")), min_usd=float(config.get("whale_min_usd")))
    names = {r["wallet"]: r["name"] for r in db.all("SELECT wallet,name FROM whale_wallets")}
    await _lookup_times([c["condition_id"] for c in clusters if c.get("condition_id")])
    made = 0
    for c in clusters:
        facts = dict(c)
        mt = db.one("SELECT start_ts, start_kind, end_ts FROM market_times WHERE condition_id=?", (str(c["condition_id"]).lower(),))
        if mt:
            facts.update({"starts_ts": mt["start_ts"], "start_kind": mt["start_kind"], "ends_ts": mt["end_ts"]})
        facts["wallet_names"] = [names.get(w, w[:8]) for w in c["wallet_usd"]]
        slug = c["event_slug"] or c["slug"]
        url = f"https://polymarket.com/event/{slug}" if slug else "https://polymarket.com"
        ref = f"whale:{c['condition_id']}:{c['outcome']}:{c['first_ts'] // BUCKET}"
        prior = db.one("SELECT id, facts FROM signals WHERE ref=?", (ref,))
        if add_signal("whale_cluster", ref, ticker=None,
                      title=f"{c['wallets']} top wallets bought {c['outcome'] or 'one side'}: {c['title'] or 'a market'}",
                      url=url, facts=facts, event_ts=c["last_ts"]):
            made += 1
            db.count(NAME, "survivors")
            db.log(NAME, f"CLUSTER {c['wallets']} wallets, ${c['usd']:,.0f} on {c['outcome']}: {c['title']}")
        elif prior and json.loads(prior["facts"]).get("wallets") != c["wallets"]:
            db.run("UPDATE signals SET dirty=1 WHERE id=?", (prior["id"],))  # the cluster grew: re-score
    await _backfill_times()
    note = f"{len(wallets)} wallets, {fresh} qualifying buys, {made} new clusters"
    return note + (f" ({failures} wallets unreadable)" if failures else "")
