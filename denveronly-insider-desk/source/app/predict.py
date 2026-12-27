"""PREDICTBOT: bets only where several proven Polymarket wallets agree. Separate simulated and live ledgers.

Copying one wallet copies its swings. PredictBOT instead waits until several wallets with a long, green track record
buy the same outcome within a few hours, gives that outcome a score out of 100 and bets a small, fixed share of its
balance only above a threshold, with a daily loss stop.

The score (each part's maximum in brackets):
  agreement (35)   how many proven wallets bought this outcome; proven wallets on the other side take points away
  quality   (25)   how good those wallets are: ROI, win rate and how many resolved bets that is based on
  conviction (15)  how big their buys are next to their own average bet
  timing    (10)   bought before the game or event started (in-play buys earn less)
  fresh      (5)   a young wallet with few bets put a lot of money on the same side (the classic insider pattern)
  price     (10)   the price has not run away since the wallets bought; above the limit the bet is skipped outright

Where the data comes from: the Whale Tracker's list of buys by the top wallets (table whale_trades) is the live feed;
the Wallet Ranker's record of each wallet (kv wallet_rank) says who is proven. The Ranker also hands every bet it
reads to remember(), which keeps them in predict_history for the backtest.

The backtest replays those wallets' resolved bets of the last 60 days with the same score and sizing. It is a rough
guide, not a promise: the wallets are today's top list (they are on it because they did well), the time a wallet
bought is not in Polymarket's position data (only when it resolved), and a wallet's record is taken from its bets
that resolved at least a day before, so it never sees the result it is scoring.

Dry run by default: the ledger (predict_trades, mode 'dry') is simulated money. Since 1.14.0 a live mode (Denis's ask)
places real orders through the Polymarket account of a CopyBot he picks (predict_account), with CopyBot's order code,
and keeps them apart in the same tables (mode 'live'); the balance is then the real one of that account.
"""
from __future__ import annotations

import asyncio
import bisect
import contextlib
import contextvars
import html
import json
import math
import os
import time
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterator

from . import config, db, net, predict_ai, predict_review, trials, wallets
from .bots import brief
from .bots import whales
from .bots.whales import market_times, norm_leader, norm_trade, unwrap

NAME = "predict"
GAMMA = "https://gamma-api.polymarket.com"
FILL_SLIP = 0.01        # a simulated buy pays this much over the price shown, as a real order would
BT_SLIP = 0.02          # in the backtest we come in after the wallets: this much over their average price
BT_DAYS = 60
FRESH_MAX_BETS = 15     # a wallet with fewer resolved bets than this is "fresh"
FRESH_MIN_USD = 5000    # ... and counts only when it put at least this much in
HISTORY_DAYS = 180      # predict_history keeps this much
GRID_WALLETS = (1, 2, 3, 4)
GRID_SCORES = (40, 50, 60, 70)
MAX = {"agree": 35, "quality": 25, "conviction": 15, "timing": 10, "fresh": 5, "price": 10}
POOL_EVERY = 12 * 3600  # the wider pool of wallets is re-read from the leaderboards this often
POOL_BOARDS = [(cat, period) for cat in ("OVERALL", "SPORTS", "POLITICS", "CRYPTO") for period in ("WEEK", "MONTH", "ALL")]
HOLD_STALE = 24 * 3600  # a wallet's open positions older than this no longer count as "still holds"
BUYS_KEEP = 3 * 86400
kick_rank: Any = None   # main.py sets this: asks the Wallet Ranker to run now, when the pool has wallets it never rated


_OPTS: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("predict_opts", default=None)


def cfg(key: str) -> Any:
    o = _OPTS.get()
    return o[key] if o is not None else config.get("predict_" + key)


def opts() -> dict[str, Any]:
    """PredictBOT's settings read once. Inside `with settings():` cfg() uses them and asks the database nothing,
    which a backtest scoring tens of thousands of bets (and a thread with no database of its own) needs."""
    return {f.key[len("predict_"):]: config.get(f.key) for f in config.FIELDS if f.key.startswith("predict_")}


@contextlib.contextmanager
def settings(o: dict[str, Any] | None = None) -> Iterator[None]:
    tok = _OPTS.set(o if o is not None else opts())
    try:
        yield
    finally:
        _OPTS.reset(tok)


def _log(text: str, level: str = "info") -> None:
    db.log(NAME, text, level)


def kind() -> str:
    """'live' or 'dry': which ledger this look writes to and the tab shows."""
    return "live" if cfg("mode") == "live" else "dry"


def account() -> int:
    """The CopyBot whose Polymarket account PredictBOT trades from in live mode (1 when that CopyBot does not exist)."""
    from . import copytrade
    n = int(cfg("account"))
    return n if n in copytrade.bots() else 1


def live_cash() -> float | None:
    v = db.kv_get("predict_live_cash")
    return float(v["usd"]) if isinstance(v, dict) and v.get("usd") is not None else None


async def read_live_cash(fresh: bool = False) -> float | None:
    """The real cash of the account PredictBOT trades from (copytrade reads it, as for that CopyBot)."""
    from . import copytrade
    with copytrade.use(account()):
        usd = await copytrade.read_live_cash(fresh)
    if usd is not None:
        db.kv_set("predict_live_cash", {"usd": usd, "ts": db.now()})
    return usd


def _clip(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


# --- who is proven --------------------------------------------------------------------------

def quality(t_all: dict[str, Any] | None, t_30: dict[str, Any] | None = None) -> float | None:
    """0..1 for a proven wallet, None for one that is not (too few bets, ROI under the floor, or red this month).

    t_all / t_30: wallets._tally() of its resolved bets (n, won, lost, win_rate, roi, pnl, avg_bet)."""
    if not t_all or (t_all.get("n") or 0) < int(cfg("min_resolved")):
        return None
    roi, win = t_all.get("roi"), t_all.get("win_rate")
    if roi is None or roi < float(cfg("min_roi")):
        return None
    if t_30 and (t_30.get("n") or 0) >= 3 and (t_30.get("pnl") or 0) < 0:
        return None   # "all green": a wallet losing money this month is not followed, whatever its record
    q = 0.45 * _clip(roi / 30) + 0.35 * _clip(((win or 50) - 45) / 25) \
        + 0.20 * _clip(math.log(t_all["n"] / max(1, int(cfg("min_resolved")))) / math.log(10))
    return round(0.1 + 0.9 * q, 3)   # a proven wallet is never worth nothing


def is_fresh(t_all: dict[str, Any] | None, usd: float) -> bool:
    return (not t_all or (t_all.get("n") or 0) < FRESH_MAX_BETS) and usd >= FRESH_MIN_USD


# --- the score ------------------------------------------------------------------------------

def score(agree: list[dict[str, Any]], against: list[dict[str, Any]], *, fresh: int = 0,
          move: float | None = None, timing: str | None = None) -> tuple[int, dict[str, int], list[str]]:
    """Score one outcome. agree/against: proven wallets as {name, q, usd, avg_bet}. move: price now minus the
    wallets' average price (None = unknown). timing: "pre" (bought before the start), "live" (in-play) or None."""
    n = len(agree)
    a = {0: 0, 1: 8, 2: 18, 3: 26, 4: 31}.get(n, 35)
    a = max(0, a - 10 * len(against))
    qual = round(25 * sum(w["q"] for w in agree) / n) if n else 0
    ratios = [w["usd"] / w["avg_bet"] for w in agree if w.get("avg_bet")]
    ratio = sorted(ratios)[len(ratios) // 2] if ratios else 1.0   # the middle wallet: one huge bet alone does not carry it
    conv = round(_clip(6 + 4.5 * math.log2(max(ratio, 0.01)), 0, 15))
    tim = {"pre": 10, "live": 4}.get(timing or "", 6)
    fr = 5 if fresh else 0
    lim = float(cfg("max_move"))
    if move is not None and move < 0 and cfg("max_drop"):
        lim = min(lim, float(cfg("max_drop")))
    pr = 6 if move is None else 10 if not move else round(10 * _clip(1 - abs(move) / lim)) if lim > 0 else 0
    parts = {"agree": a, "quality": qual, "conviction": conv, "timing": tim, "fresh": fr, "price": pr}
    why = [f"{n} proven wallet{'s' if n != 1 else ''} bought it"
           + (f", {len(against)} on the other side" if against else "")
           + (": " + ", ".join(w.get("name") or "?" for w in agree[:6]) if agree else ""),
           f"their record: quality {round(100 * sum(w['q'] for w in agree) / n) if n else 0}/100",
           f"they bet {ratio:.1f}× their usual size",
           {"pre": "bought before the start", "live": "bought in-play"}.get(timing or "", "start time unknown")]
    if fresh:
        why.append(f"{fresh} fresh wallet{'s' if fresh > 1 else ''} with few bets put {brief.money(FRESH_MIN_USD)}+ on it too")
    if move is not None:
        why.append(f"price {'up' if move > 0 else 'down' if move < 0 else 'unchanged'} {abs(move) * 100:.1f}¢ since they bought")
    return sum(parts.values()), parts, why


def stake(equity: float, sc: int, min_score: int | None = None) -> float:
    """A fixed small share of the balance: the set percent at the threshold, up to twice that at a score of 100."""
    lo = int(cfg("min_score")) if min_score is None else min_score
    mult = 1 + _clip((sc - lo) / max(1, 100 - lo))
    return round(min(float(cfg("max_bet_usd")), equity * float(cfg("bet_pct")) / 100 * mult), 2)


# --- history for the backtest (filled by the Wallet Ranker) ------------------------------------

def remember(wallet: str, rows: list[dict[str, Any]]) -> None:
    """Keep the resolved bets (and what is still open) the Wallet Ranker just read for one wallet. One transaction:
    a few thousand single writes per wallet, for a few hundred wallets, froze the whole app in 1.13.1."""
    floor = db.now() - HISTORY_DAYS * 86400
    w = wallet.lower()
    opened = [(w, r["condition_id"].lower(), r.get("outcome") or "", r.get("cost") or 0, r.get("avg_price") or 0, db.now())
              for r in rows if r.get("state") == "open" and r.get("condition_id") and (r.get("cost") or 0) >= 1]
    done = [(w, r["condition_id"].lower(), r.get("outcome") or "", r.get("cost") or 0, r.get("pnl") or 0, r.get("avg_price") or 0,
             r.get("exit_price"), r.get("ts") or 0, r.get("state"), (r.get("title") or "")[:200], r.get("slug") or "",
             r.get("event_slug") or "", r.get("category") or "")
            for r in rows if r.get("state") != "open" and (r.get("ts") or 0) >= floor and r.get("condition_id") and (r.get("cost") or 0) >= 1]
    c = db.conn()
    c.execute("BEGIN")
    try:
        c.execute("DELETE FROM predict_open WHERE wallet=?", (w,))
        c.executemany("INSERT OR REPLACE INTO predict_open(wallet,condition_id,outcome,cost,avg_price,ts) VALUES(?,?,?,?,?,?)", opened)
        c.executemany("INSERT INTO predict_history(wallet,condition_id,outcome,cost,pnl,avg_price,exit_price,ts,state,title,slug,event_slug,"
                      "category) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(wallet,condition_id,outcome) DO UPDATE SET cost=excluded.cost, "
                      "pnl=excluded.pnl, avg_price=excluded.avg_price, exit_price=excluded.exit_price, ts=excluded.ts, state=excluded.state",
                      done)
        c.execute("DELETE FROM predict_history WHERE wallet=? AND ts < ?", (w, floor))
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


# --- the wider pool of wallets ------------------------------------------------------------------

def pool() -> list[tuple[str, str]]:
    """Extra wallets PredictBOT wants rated (top of several leaderboards), when it is on and the setting allows."""
    if not cfg("enabled") or not cfg("more_wallets"):
        return []
    return [(r["wallet"], r["name"] or "") for r in db.all("SELECT wallet, name FROM predict_pool ORDER BY wallet")]


async def refresh_pool(force: bool = False) -> int:
    """Top wallets by profit this week, this month and all time, overall and in sports, politics and crypto."""
    have = db.one("SELECT COUNT(*) AS n FROM predict_pool")["n"]
    if not cfg("more_wallets") or (not force and have and db.now() - (db.kv_get("predict_pool_ts") or 0) < POOL_EVERY):
        return have
    found: dict[str, dict[str, Any]] = {}
    for cat, period in POOL_BOARDS:
        try:
            rows = await whales._api("/v2/leaderboard", "/v1/leaderboard",
                                     {"category": cat, "timePeriod": period, "orderBy": "PNL", "limit": 50})
        except net.Blocked:
            raise
        except Exception as e:   # a category Polymarket does not know is skipped
            _log(f"leaderboard {cat.lower()} {period.lower()} unavailable: {type(e).__name__}: {e}"[:300], "warn")
            continue
        for x in (norm_leader(r) for r in rows):
            if x:
                found.setdefault(x["wallet"], {"name": x["name"], "boards": []})["boards"].append(f"{cat.lower()} {period.lower()}")
    if found:
        db.run("DELETE FROM predict_pool")
        for w, v in found.items():
            db.run("INSERT INTO predict_pool(wallet,name,boards,ts) VALUES(?,?,?,?)", (w, v["name"], ", ".join(v["boards"]), db.now()))
        db.kv_set("predict_pool_ts", db.now())
        _log(f"wallet pool: {len(found)} wallets from {len(POOL_BOARDS)} leaderboards")
        rated = (db.kv_get("wallet_rank", {}) or {}).get("wallets") or {}
        if kick_rank and any(w not in rated for w in found):
            kick_rank()   # rate the new ones now, not in up to 6 hours
    return len(found) or have


async def read_buys(wallets: list[str]) -> int:
    """New buys of proven wallets the Whale Tracker does not follow, kept in predict_buys (same shape as whale_trades)."""
    if not wallets:
        return 0
    floor = db.now() - int(cfg("window_h")) * 3600
    sem = asyncio.Semaphore(6)
    max_px = float(config.get("whale_max_price"))

    async def one(w: str) -> list[dict[str, Any]]:
        async with sem:
            try:
                return [t for t in (norm_trade(r, w) for r in await whales._api(
                    "/v2/trades", "/trades", {"user": w, "limit": 100, "taker_only": "false"},
                    v1_params={"user": w, "limit": 100, "takerOnly": "false"})) if t]
            except net.Blocked:
                raise
            except Exception:
                return []
    n = 0
    for batch in await asyncio.gather(*(one(w) for w in wallets)):
        for t in batch:
            if t["side"] != "BUY" or t["ts"] < floor or t["price"] >= max_px:
                continue
            n += 1
            db.run("INSERT OR IGNORE INTO predict_buys(uid,wallet,condition_id,outcome,outcome_index,size,price,usd,ts,title,slug,event_slug) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (t["uid"], t["wallet"], t["condition_id"], t["outcome"], t["outcome_index"],
                                                           t["size"], t["price"], t["usd"], t["ts"], t["title"], t["slug"], t["event_slug"]))
    db.run("DELETE FROM predict_buys WHERE ts < ?", (db.now() - BUYS_KEEP,))
    return n


# --- the ledger -------------------------------------------------------------------------------

def portfolio(m: str | None = None) -> dict[str, Any]:
    """Dry run: the start you set, minus buys, plus payouts. Live: the real cash of the account. Open bets at the latest price."""
    m = m or kind()
    rows = db.all("SELECT token_id, MAX(title) AS title, MAX(outcome) AS outcome, MAX(event_slug) AS event_slug, MAX(id) AS last_id, "
                  "MAX(score) AS score, MAX(condition_id) AS condition_id, "
                  "SUM(CASE WHEN side='BUY' THEN usd ELSE 0 END) AS buy_usd, SUM(CASE WHEN side='BUY' THEN shares ELSE 0 END) AS buy_sh, "
                  "SUM(CASE WHEN side<>'BUY' THEN usd ELSE 0 END) AS out_usd, SUM(CASE WHEN side<>'BUY' THEN shares ELSE 0 END) AS out_sh "
                  "FROM predict_trades WHERE mode=? GROUP BY token_id ORDER BY last_id DESC", (m,))
    prices = {r["token_id"]: r for r in db.all("SELECT * FROM predict_prices")}
    bought = proceeds = realized = unrealized = value = 0.0
    held, closed, wins = [], 0, 0
    prices_ts = None
    for r in rows:
        avg = r["buy_usd"] / r["buy_sh"] if r["buy_sh"] else 0.0
        left = max(0.0, r["buy_sh"] - r["out_sh"])
        bought += r["buy_usd"]
        proceeds += r["out_usd"]
        got = r["out_usd"] - avg * min(r["out_sh"], r["buy_sh"])
        realized += got
        if left > 0.01:
            p = prices.get(r["token_id"])
            px = float(p["price"]) if p and p["price"] is not None else avg
            if p:
                prices_ts = min(prices_ts or p["ts"], p["ts"])
            held.append({"token_id": r["token_id"], "condition_id": r["condition_id"], "title": r["title"], "outcome": r["outcome"], "shares": round(left, 2),
                         "avg_price": round(avg, 4), "price": round(px, 4), "cost": round(left * avg, 2), "score": r["score"],
                         "value": round(left * px, 2), "pnl": round(left * (px - avg), 2),
                         "url": f"https://polymarket.com/event/{r['event_slug']}" if r["event_slug"] else ""})
            value += left * px
            unrealized += left * (px - avg)
        else:
            closed += 1
            wins += got > 0.005
    live = m == "live"
    start = None if live else float(cfg("dry_balance"))
    cash = live_cash() if live else start - bought + proceeds
    equity = None if cash is None else cash + value
    pnl = realized + unrealized
    return {"mode": m, "start": start, "cash": None if cash is None else round(cash, 2), "positions": round(value, 2),
            "equity": None if equity is None else round(equity, 2),
            "bought": round(bought, 2), "realized": round(realized, 2), "unrealized": round(unrealized, 2), "pnl": round(pnl, 2),
            "roi": round(100 * pnl / bought, 1) if bought > 0 else None,
            "growth": round(100 * (equity - start) / start, 1) if start and equity is not None else None,
            "bets": len(rows), "closed": closed, "wins": wins, "win_rate": round(100 * wins / closed) if closed else None,
            "held": held, "prices_ts": prices_ts}


def snapshot(force: bool = False) -> None:
    p = portfolio()
    if p["equity"] is None:
        return   # live, and the real balance has not been read yet
    last = db.one("SELECT ts, equity FROM predict_equity WHERE mode=? ORDER BY id DESC LIMIT 1", (p["mode"],))
    if last:
        same, age = abs(last["equity"] - p["equity"]) < 0.005, db.now() - last["ts"]
        if (same and age < 3600) or (not same and not force and age < 60):
            return
    db.run("INSERT INTO predict_equity(ts,mode,equity,cash,positions,pnl) VALUES(?,?,?,?,?,?)",
           (db.now(), p["mode"], p["equity"], p["cash"], p["positions"], p["pnl"]))


def live_base() -> tuple[float, float] | None:
    """(balance, profit) when live was switched on: the first point of the live graph."""
    r = db.one("SELECT equity, pnl FROM predict_equity WHERE mode='live' AND ts >= ? ORDER BY id LIMIT 1",
               (int(db.kv_get("predict_live_since") or 0),))
    return (float(r["equity"]), float(r["pnl"])) if r else None


def result_equity(p: dict[str, Any]) -> float | None:
    """The balance as PredictBOT's own trading made it. Live: the balance when live began plus the profit of the bets
    since, so money you put in or take out of the Polymarket account (or that a CopyBot on it spends) is no profit or loss."""
    if p["mode"] != "live":
        return p["equity"]
    b = live_base()
    return p["equity"] if b is None else round(b[0] + p["pnl"] - b[1], 2)


def history(points: int = 400) -> list[dict[str, Any]]:
    """The balance line of the current mode. Live starts afresh each time live is switched on, and shows the result of
    the bets only (start + profit), so a deposit or withdrawal is not a jump."""
    m = kind()
    since = int(db.kv_get("predict_live_since") or 0) if m == "live" else 0
    rows = db.all("SELECT ts, equity, pnl FROM predict_equity WHERE mode=? AND ts >= ? ORDER BY id", (m, since))
    step = max(1, len(rows) // points)
    keep = rows[::step] + ([rows[-1]] if rows and (len(rows) - 1) % step else [])
    b0 = (rows[0]["equity"], rows[0]["pnl"]) if rows and m == "live" else None
    return [{"ts": r["ts"], "equity": round(b0[0] + r["pnl"] - b0[1] if b0 else r["equity"], 2), "pnl": round(r["pnl"], 2)} for r in keep]


def day_start_equity(equity: float) -> float:
    """The balance when today (UTC) began, for the daily loss stop."""
    key = "predict_day" if kind() == "dry" else "predict_day:live"
    d = db.kv_get(key) or {}
    if d.get("day") != db.today():
        d = {"day": db.today(), "equity": equity}
        db.kv_set(key, d)
    return float(d["equity"])


def loss_stopped(equity: float) -> bool:
    lim = float(cfg("daily_loss_pct"))
    start = day_start_equity(equity)
    return lim > 0 and start > 0 and equity < start * (1 - lim / 100)


def rule_run() -> dict[str, Any]:
    """Persist a separate series per ledger. Old buys never acquire the new ID."""
    mode = kind()
    strategy = "Classic" if mode == "live" else predict_ai.selected()
    values = _OPTS.get() or opts()
    ignored = {"telegram", "enabled", "interval_s", "mode",
               "account" if mode == "dry" else "dry_balance"}
    ignored.add("pause_entries")
    signature = {k: v for k, v in values.items() if k not in ignored}
    signature["rules_version"] = 2
    key = "predict_series_" + mode
    run = db.kv_get(key, {})
    if run.get("config") != signature or run.get("strategy") != strategy:
        run = dict(id=run.get("id", 0) + 1, since=db.now(), config=signature, strategy=strategy)
        db.kv_set(key, run)
    return run


def forward_results() -> dict[str, Any]:
    run = rule_run()
    # A token is bought at most once per ledger. Include partial exits only once fully closed.
    rows = db.all("""SELECT token_id,
        SUM(CASE WHEN side='BUY' THEN usd ELSE 0 END) cost,
        SUM(CASE WHEN side='BUY' THEN -usd ELSE usd END) pnl,
        SUM(CASE WHEN side='BUY' THEN shares ELSE -shares END) remaining
        FROM predict_trades WHERE mode=? GROUP BY token_id
        HAVING MAX(rule_run)=?""", (kind(), run["id"]))
    closed = [r for r in rows if r["remaining"] <= 1e-7]
    cost = sum(r["cost"] for r in closed)
    pnl = sum(r["pnl"] for r in closed)
    won = sum(r["pnl"] > .005 for r in closed)
    lost = sum(r["pnl"] < -.005 for r in closed)
    return dict(since=run["since"], strategy=run["strategy"], opened=len(rows)-len(closed),
                closed=len(closed), won=won, lost=lost, profit=round(pnl, 2),
                win_rate=round(100 * won / (won + lost), 1) if won + lost else None,
                roi=round(100 * pnl / cost, 1) if cost else None)


def reset_dry() -> int:
    """Forget the simulated bets and their graph. Live trades are never touched."""
    n = db.one("SELECT COUNT(*) AS n FROM predict_trades WHERE mode='dry'")["n"]
    for t in ("predict_trades", "predict_equity"):
        db.run(f"DELETE FROM {t} WHERE mode='dry'")
    db.run("DELETE FROM predict_picks WHERE key NOT LIKE 'live:%'")
    db.run("DELETE FROM kv WHERE key='predict_day'")
    db.run("DELETE FROM kv WHERE key='predict_series_dry'")
    _log(f"dry run started over ({n} simulated trades erased)")
    return n


# --- Polymarket markets (Gamma) ---------------------------------------------------------------

def _json_list(v: Any) -> list[Any]:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return v if isinstance(v, list) else []


def _fresh() -> list[tuple[str, str]]:
    from .copytrade import _now_only   # Gamma keeps answers 5 minutes; a price we bet at must be now's
    return _now_only()


async def markets(conds: list[str], closed_too: bool = False) -> dict[str, dict[str, Any]]:
    """{condition id: Gamma market} for these markets. Ended markets are only listed when asked with closed=true."""
    found: dict[str, dict[str, Any]] = {}
    conds = sorted({c.lower() for c in conds if c})
    for i in range(0, len(conds), 20):
        chunk = conds[i:i + 20]
        for extra in ([], [("closed", "true")]) if closed_too else ([],):
            missing = [c for c in chunk if c not in found]
            if not missing:
                break
            r = await net.get(f"{GAMMA}/markets", params=[("condition_ids", c) for c in missing] + extra + _fresh(), retries=1)
            rows = r.json()
            for m in (rows if isinstance(rows, list) else unwrap(rows)):
                if isinstance(m, dict) and m.get("conditionId"):
                    found[str(m["conditionId"]).lower()] = m
    return found


def sides(m: dict[str, Any]) -> list[dict[str, Any]]:
    """The outcomes of one market: [{outcome, token_id, price}]."""
    out = []
    for i, (name, tok, px) in enumerate(zip(_json_list(m.get("outcomes")), _json_list(m.get("clobTokenIds")),
                                            _json_list(m.get("outcomePrices")))):
        try:
            out.append({"index": i, "outcome": str(name), "token_id": str(tok), "price": float(px)})
        except (TypeError, ValueError):
            continue
    return out


def side_of(m: dict[str, Any], outcome: str, index: int | None) -> dict[str, Any] | None:
    s = sides(m)
    return next((x for x in s if x["outcome"].lower() == (outcome or "").lower()), None) or \
        next((x for x in s if index is not None and x["index"] == index), None)


async def refresh_prices() -> int:
    held = db.all("SELECT token_id, MAX(condition_id) AS cond FROM predict_trades GROUP BY token_id "
                  "HAVING SUM(CASE WHEN side='BUY' THEN shares ELSE -shares END) > 0.01")
    if not held:
        return 0
    found = await markets([r["cond"] for r in held], closed_too=True)
    n = 0
    for r in held:
        m = found.get(str(r["cond"]).lower())
        x = next((s for s in sides(m) if s["token_id"] == r["token_id"]), None) if m else None
        if x:
            db.run("INSERT INTO predict_prices(token_id,condition_id,price,closed,ts) VALUES(?,?,?,?,?) ON CONFLICT(token_id) "
                   "DO UPDATE SET price=excluded.price, closed=excluded.closed, ts=excluded.ts",
                   (r["token_id"], str(r["cond"]).lower(), x["price"], int(bool(m.get("closed"))), db.now()))
            n += 1
    return n


def settle() -> list[dict[str, Any]]:
    """Ended markets pay out: $1 a share for the winning side, nothing for the other."""
    out = []
    for r in db.all("SELECT t.token_id, t.mode, MAX(t.condition_id) AS condition_id, MAX(t.title) AS title, MAX(t.outcome) AS outcome, "
                    "MAX(t.slug) AS slug, MAX(t.event_slug) AS event_slug, MAX(t.score) AS score, "
                    "SUM(CASE WHEN t.side='BUY' THEN t.shares ELSE -t.shares END) AS net, "
                    "SUM(CASE WHEN t.side='BUY' THEN t.usd ELSE 0 END) AS cost, "
                    "SUM(CASE WHEN t.side='BUY' THEN t.shares ELSE 0 END) AS bought, p.price "
                    "FROM predict_trades t JOIN predict_prices p ON p.token_id=t.token_id AND p.closed=1 "
                    "GROUP BY t.token_id, t.mode HAVING net > 0.01"):
        if r["mode"] == "live" and r["token_id"] in predict_review.pending():
            continue
        px = _clip(float(r["price"] or 0))
        paid = round(r["net"] * px, 2)
        cost = r["net"] * (r["cost"] / r["bought"] if r["bought"] else 0)
        why = ("market ended: this side won, " if px >= 0.99 else "market ended: this side lost, " if px <= 0.01
               else f"market ended at {px * 100:.0f}¢ a share, ") + f"{'+' if paid >= cost else '−'}${abs(paid - cost):,.2f}"
        if r["mode"] == "live" and paid > 0:
            why += ". Claim the winnings on polymarket.com"
        row = {"ts": db.now(), "mode": r["mode"], "pick_id": None, "side": "REDEEM", "token_id": r["token_id"], "condition_id": r["condition_id"],
               "outcome": r["outcome"], "title": r["title"], "slug": r["slug"], "event_slug": r["event_slug"],
               "usd": paid, "shares": r["net"], "price": px, "score": r["score"], "reason": why}
        db.run(f"INSERT INTO predict_trades({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
        out.append(row)
    return out


CASH_EVERY = 60


async def upkeep() -> None:
    await predict_review.check()
    if kind() == "live" and db.now() - ((db.kv_get("predict_live_cash") or {}).get("ts") or 0) >= CASH_EVERY:
        await read_live_cash()
    try:
        await refresh_prices()
    except net.Blocked:
        raise
    except Exception as e:
        _log(f"prices of open bets unavailable: {type(e).__name__}: {e}"[:300], "warn")
    for r in settle():
        _log(f"{r['title']} · {r['outcome']}: {r['reason']}")
    snapshot()


# --- following the wallets out ------------------------------------------------------------------

EXIT_EVERY = 300        # what the wallets behind each open bet hold is asked this often
EXIT_CONFIRM_S = 45     # a sale needs the same answer twice, this far apart (one odd answer must not sell)
EXIT_MIN_AGE = 600      # not in the first minutes after our own buy: the wallets may still be filling
EXIT_SOLD = 0.25        # a wallet holding under this share of the most it was seen holding has sold
EXIT_TRIES = 5          # live sales that failed this often are left alone (the market ends by itself)


def _open_bets() -> list[dict[str, Any]]:
    """Open bets of both ledgers, with the wallets that made them."""
    out = []
    for r in db.all("SELECT token_id, mode, MAX(condition_id) AS condition_id, MAX(title) AS title, MAX(outcome) AS outcome, "
                    "MAX(slug) AS slug, MAX(event_slug) AS event_slug, MAX(score) AS score, "
                    "MIN(CASE WHEN side='BUY' THEN pick_id END) AS pick_id, MAX(CASE WHEN side='BUY' THEN ts END) AS last_buy, "
                    "SUM(CASE WHEN side='BUY' THEN shares ELSE -shares END) AS left_sh FROM predict_trades "
                    "GROUP BY token_id, mode HAVING left_sh > 0.01"):
        pick = db.one("SELECT wallets FROM predict_picks WHERE id=?", (r["pick_id"],)) if r["pick_id"] else None
        ws = [w for w in (json.loads(pick["wallets"]) if pick and pick["wallets"] else []) if w.get("wallet")]
        if ws:
            out.append({**dict(r), "wallets": ws})
    return out


async def _holds(wallet: str, cond: str, token: str) -> float:
    """Shares of one outcome a wallet holds now. Raises when Polymarket's answer can't say (then nothing is sold)."""
    from . import copytrade
    pos, complete = await copytrade.open_positions(wallet, cond, check=True)
    if token in pos:
        return float(pos[token][0] or 0)
    if not complete:
        raise ValueError("incomplete list")
    return 0.0


async def follow_exits() -> list[dict[str, Any]]:
    """Sell an open bet once more than half of the wallets behind it have sold out of it (setting predict_follow_exit)."""
    if not cfg("follow_exit"):
        return []
    now = db.now()
    st = db.kv_get("predict_exit") or {}
    bets = _open_bets()
    keep = {f"{b['mode']}:{b['token_id']}" for b in bets}
    st = {k: v for k, v in st.items() if k in keep}
    prices = {r["token_id"]: r for r in db.all("SELECT * FROM predict_prices")}
    sold = []
    for b in bets:
        if b["mode"] == "live" and b["token_id"] in predict_review.pending():
            continue
        k = f"{b['mode']}:{b['token_id']}"
        s = st.setdefault(k, {"peak": {}, "checked": 0, "out_since": None, "tries": 0})
        due = now - s["checked"] >= EXIT_EVERY or (s["out_since"] and now - s["out_since"] >= EXIT_CONFIRM_S)
        if not due or now - (b["last_buy"] or 0) < EXIT_MIN_AGE or s["tries"] >= EXIT_TRIES:
            continue
        s["checked"] = now
        try:
            held = await asyncio.gather(*(_holds(w["wallet"], b["condition_id"], b["token_id"]) for w in b["wallets"]))
        except Exception:
            continue   # one wallet unreadable: say nothing about anyone this time
        out = []
        for w, sh in zip(b["wallets"], held):
            peak = max(float(s["peak"].get(w["wallet"], 0)), sh)
            s["peak"][w["wallet"]] = peak
            if sh <= 0.01 or sh < EXIT_SOLD * peak:
                out.append(w.get("name") or w["wallet"][:8])
        if 2 * len(out) <= len(b["wallets"]):
            s["out_since"] = None
            continue
        if not s["out_since"]:
            s["out_since"] = now   # sold on this answer: check again in 45 s before selling
            continue
        p = prices.get(b["token_id"])
        px = float(p["price"]) if p and p["price"] is not None else None
        if px is None or p["closed"] or now - int(p["ts"]) > 2 * EXIT_EVERY or not 0.02 < px < 0.98:
            continue   # no fresh price, or the market is all but decided: let it end
        why = f"{len(out)} of {len(b['wallets'])} wallets behind this bet sold: {', '.join(out[:6])}"
        row = await _exit_sale(b, px, why)
        if row is None:
            s["tries"] += 1
            continue
        s["out_since"] = None
        sold.append(row)
    db.kv_set("predict_exit", st)
    return sold


async def _exit_sale(b: dict[str, Any], px: float, why: str) -> dict[str, Any] | None:
    shares, usd, price, order_id = b["left_sh"], b["left_sh"] * px, px, None
    if b["mode"] == "live":
        from . import copytrade
        try:
            with copytrade.use(account()):
                async with copytrade._busy():
                    res = await predict_review.place(account(), "SELL", b["token_id"], shares,
                                                     max(0.01, px - float(cfg("max_move"))), px, dict(b, reason=why))
        except Exception as e:
            res = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
        if not res.get("ok") or not float(res.get("shares") or 0):
            _log(f"LIVE sale failed ({b['title']} · {b['outcome']}): {res.get('error') or 'nothing filled'}", "warn")
            return None
        shares, usd, price, order_id = float(res["shares"]), float(res["usd"]), float(res["price"] or px), res.get("order_id")
        db.kv_set("predict_live_cash", {**(db.kv_get("predict_live_cash") or {}), "ts": 0})   # re-read the cash on the next look
    row = {"ts": db.now(), "mode": b["mode"], "pick_id": b["pick_id"], "side": "SELL", "token_id": b["token_id"],
           "condition_id": b["condition_id"], "outcome": b["outcome"], "title": b["title"], "slug": b["slug"],
           "event_slug": b["event_slug"], "usd": round(usd, 4), "shares": round(shares, 4), "price": round(price, 4),
           "score": b["score"], "reason": why, "order_id": order_id}
    if b["mode"] != "live":
        db.run(f"INSERT INTO predict_trades({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
    _log(f"{'LIVE ' if b['mode'] == 'live' else ''}sold {b['title']} · {b['outcome']} at {price * 100:.1f}¢ for ${usd:,.2f}: {why}")
    if cfg("telegram") and brief.configured():
        try:
            head = "🔴 <b>PredictBOT LIVE: sold</b>" if b["mode"] == "live" else "🔮 <b>PredictBOT dry run: would sell</b>"
            await brief.send_html("\n".join([head, f"<b>{html.escape(b['title'] or 'market')}</b>", f"Outcome: {html.escape(b['outcome'] or '?')}",
                                             f"Sold: ${usd:,.2f} at {price * 100:.1f}¢", html.escape(why)]))
        except Exception:
            pass
    return row


# --- one look ---------------------------------------------------------------------------------

def proven_wallets() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """({wallet: {name, q, avg_bet}} for proven wallets, {wallet: record} for every ranked one)."""
    ranked = (db.kv_get("wallet_rank", {}) or {}).get("wallets") or {}
    proven = {}
    for w, s in ranked.items():
        q = quality(s.get("resolved"), s.get("last_30d"))
        if q is not None:
            proven[w.lower()] = {"name": s.get("name") or w[:8], "q": q, "avg_bet": (s.get("resolved") or {}).get("avg_bet") or 0}
    return proven, {w.lower(): s for w, s in ranked.items()}


def candidates(proven: dict[str, dict[str, Any]], ranked: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Only purchases in the configured window count as votes. Old opposing positions can veto."""
    floor = db.now() - int(cfg("window_h")) * 3600
    names = {r["wallet"]: r["name"] for r in db.all("SELECT wallet, name FROM whale_wallets")}
    per: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(lambda: defaultdict(dict))
    info: dict[tuple[str, str], dict[str, Any]] = {}
    seen: set[str] = set()
    # Columns named, never *: on an Umbrel installed before outcome_index existed, whale_trades has it as its last
    # column, and a UNION of * matched columns by position (1.13.1/1.13.2 read predict_buys' price as dollars and
    # its time as the title, so the wider pool's buys never counted).
    cols = "uid, wallet, condition_id, outcome, outcome_index, size, price, usd, ts, title, slug, event_slug"
    busy = bots()
    now = db.now()
    for t in db.all(f"SELECT {cols} FROM whale_trades WHERE ts >= ? UNION ALL SELECT {cols} FROM predict_buys WHERE ts >= ? "
                    "ORDER BY ts", (floor, floor)):
        if t["ts"] > now or t["wallet"].lower() in busy:
            continue
        if t["uid"] in seen:
            continue
        seen.add(t["uid"])
        cond, w = t["condition_id"].lower(), t["wallet"].lower()
        x = per[cond][t["outcome"] or ""].setdefault(w, {"usd": 0.0, "size": 0.0, "first": t["ts"], "last": t["ts"]})
        x["usd"] += t["usd"] or 0
        x["size"] += t["size"] or 0
        x["last"] = t["ts"]
        info.setdefault((cond, t["outcome"] or ""), {"title": t["title"], "slug": t["slug"], "event_slug": t["event_slug"],
                                                     "outcome_index": t["outcome_index"]})
    min_usd, need = float(cfg("min_usd")), int(cfg("min_wallets"))
    holds: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(lambda: defaultdict(dict))
    if per:
        marks = ",".join("?" * len(per))
        for h in db.all(f"SELECT * FROM predict_open WHERE ts >= ? AND cost >= ? AND condition_id IN ({marks})",
                        (db.now() - HOLD_STALE, min_usd, *per.keys())):
            if h["wallet"] in proven and h["wallet"] not in busy:
                holds[h["condition_id"]][h["outcome"] or ""][h["wallet"]] = {"usd": h["cost"], "avg_price": h["avg_price"]}
    out = []
    for cond, outs in per.items():
        for outcome, buyers in outs.items():
            agree = [{"wallet": w, **proven[w], "usd": b["usd"], "size": b["size"], "first": b["first"], "last": b["last"], "holds": False}
                     for w, b in buyers.items() if w in proven and b["usd"] >= min_usd]
            if not agree:
                continue   # nobody proven acted lately: nothing new to follow
            if len(agree) < need:
                continue
            ids = {a["wallet"] for a in agree}
            against = {w: {"wallet": w, **proven[w], "usd": b["usd"]} for o, bs in outs.items() if o != outcome
                       for w, b in bs.items() if w in proven and b["usd"] >= min_usd and w not in ids}
            for o, hs in holds[cond].items():
                if o != outcome:
                    for w, hld in hs.items():
                        if w not in ids:
                            against.setdefault(w, {"wallet": w, **proven[w], "usd": hld["usd"]})
            fresh = sum(1 for w, b in buyers.items() if w not in proven and is_fresh((ranked.get(w) or {}).get("resolved"), b["usd"]))
            bought = [a for a in agree if not a["holds"]]
            usd, size = sum(a["usd"] for a in bought), sum(a["size"] for a in bought)
            for a in agree:
                a["name"] = names.get(a["wallet"]) or a["name"]
            out.append({"condition_id": cond, "outcome": outcome, **info[(cond, outcome)], "agree": agree, "against": list(against.values()),
                        "fresh": fresh, "usd": usd, "whale_price": usd / size if size else None,
                        "first": min(a["first"] for a in bought), "last": max(a["last"] for a in bought)})
    return out


def _asset_conflict(c):
    group = trials.assets(c)
    if not group:
        return False
    return any(group & trials.assets(row) for row in db.all("""
        SELECT max(title) title, max(event_slug) event FROM predict_trades
        WHERE mode=? GROUP BY token_id HAVING sum(CASE WHEN side='BUY' THEN shares ELSE -shares END) > 0.01
    """, (kind(),)))


def _open_in_event(slug: str) -> int:
    """Open bets on markets of one event (e.g. every "Bitcoin in December" price line): they win or lose together."""
    return db.one("SELECT COUNT(*) AS n FROM (SELECT token_id FROM predict_trades WHERE mode=? AND (event_slug=? OR slug=?) "
                  "GROUP BY token_id HAVING SUM(CASE WHEN side='BUY' THEN shares ELSE -shares END) > 0.01)", (kind(), slug, slug))["n"]


def bots() -> set[str]:
    """Wallets that buy so often they look like trading bots or market makers (Flaznorp: ~9,000 buys a day).
    Their buy says little about who will win, so they count neither for nor against."""
    lim = int(cfg("max_buys_day"))
    if not lim:
        return set()
    since = db.now() - 86400
    return {r["w"].lower() for r in db.all(
        "SELECT wallet AS w FROM (SELECT wallet FROM whale_trades WHERE ts >= ? UNION ALL SELECT wallet FROM predict_buys WHERE ts >= ?) "
        "GROUP BY wallet HAVING COUNT(*) > ?", (since, since, lim))}


RETRY_FAILED_S = 3 * 3600   # a market whose live order failed is left alone this long (an empty book stays empty for a while)


def _held_markets() -> set[str]:
    """Markets not to look at again: bet on already, or (live) the order failed lately."""
    out = {str(r["c"]).lower() for r in db.all("SELECT DISTINCT condition_id AS c FROM predict_trades WHERE side='BUY' AND mode=?",
                                               (kind(),))}
    if kind() == "live":
        out |= {str(r["c"]).lower() for r in db.all("SELECT condition_id AS c FROM predict_picks WHERE decision='failed' "
                                                    "AND key LIKE 'live:%' AND updated_ts>=?", (db.now() - RETRY_FAILED_S,))}
    return out


def _pick(c: dict[str, Any], **kw: Any) -> int:
    key = ("live:" if kind() == "live" else "") + f"{c['condition_id']}:{c['outcome']}"
    row = {"key": key, "ts": db.now(), "condition_id": c["condition_id"], "outcome": c["outcome"], "title": c.get("title") or "",
           "slug": c.get("slug") or "", "event_slug": c.get("event_slug") or "",
           "wallets": json.dumps([{"name": a["name"], "wallet": a["wallet"], "usd": round(a["usd"], 2), "q": a["q"], "holds": a.get("holds", False)}
                               for a in c["agree"]]),
           "against": len(c["against"]), "whale_price": c.get("whale_price"), "first_ts": c["first"], **kw}
    old = db.one("SELECT id, decision FROM predict_picks WHERE key=?", (key,))
    if old and old["decision"] == "bet":
        return old["id"]   # a bet is final: its row keeps the score it was made on
    if old:
        sets = {k: v for k, v in row.items() if k not in ("key", "ts")}
        db.run(f"UPDATE predict_picks SET {', '.join(k + '=?' for k in sets)}, updated_ts=? WHERE id=?",
               (*sets.values(), db.now(), old["id"]))
        return old["id"]
    return db.run(f"INSERT INTO predict_picks({','.join(row)},updated_ts) VALUES({','.join('?' * len(row))},?)",
                  (*row.values(), db.now()))


def card(row: dict[str, Any], c: dict[str, Any]) -> str:
    e = html.escape
    head = "🔴 <b>PredictBOT LIVE: bought</b>" if row.get("mode") == "live" else "🔮 <b>PredictBOT dry run: would bet</b>"
    return "\n".join([f"{head} · score {row['score']}/100",
                      f"<b>{e(row['title'] or 'market')}</b>", f"Outcome: {e(row['outcome'] or '?')}",
                      f"Bet: ${row['usd']:,.2f} at {row['price'] * 100:.1f}¢",
                      "Wallets: " + e(", ".join(a["name"] for a in c["agree"][:6]))])


FAIL_LIMIT = 3      # live orders failing in a row before PredictBOT switches itself off


async def _live_buy(token_id: str, usd: float, price: float, c: dict[str, Any], manual: bool = False) -> dict[str, Any]:
    """A real market order (fill-and-kill) through the chosen CopyBot's account, never above price + the run-up limit.
    Takes that CopyBot's lock, so its own orders and this one never cross."""
    from . import copytrade
    worst = min(0.99 if manual else float(cfg("max_price")), price + float(cfg("max_move")),
                (c.get("whale_price") or 1) + float(cfg("max_move")))
    try:
        with copytrade.use(account()):
            async with copytrade._busy():
                res = await predict_review.place(account(), "BUY", token_id, usd, worst, price, c, manual=manual)
    except Exception as e:
        res = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
    if res.get("ok") and float(res.get("shares") or 0) > 0:
        db.kv_set("predict_fails", 0)
        cash = live_cash()
        if cash is not None:
            db.kv_set("predict_live_cash", {"usd": round(cash - float(res["usd"]), 2), "ts": db.now() - CASH_EVERY + 5})
        return res
    if res.get("ok"):
        res = {"ok": False, "error": "nothing filled at or under " + f"{worst * 100:.1f}¢"}
    if manual or res.get("uncertain") or res.get("blocked") or predict_review.pending():
        return res   # you see it at once; it does not count toward switching PredictBOT off
    fails = int(db.kv_get("predict_fails") or 0) + 1
    db.kv_set("predict_fails", fails)
    _log(f"LIVE order failed ({fails} in a row): {res.get('error')}", "warn")
    if fails >= FAIL_LIMIT:
        config.set_many({"predict_enabled": False})
        db.kv_set("predict_fails", 0)
        # kept apart from the log: the log keeps only the last 2000 lines, which CopyBot can fill in a night
        db.kv_set("predict_stopped", {"ts": db.now(), "why": f"{FAIL_LIMIT} live orders failed in a row. Last: {res.get('error')}"[:400]})
        _log(f"PredictBOT switched itself off after {FAIL_LIMIT} failed live orders in a row", "error")
        if brief.configured():
            try:
                await brief.send_html(f"⛔ <b>PredictBOT stopped</b>: {FAIL_LIMIT} live orders failed in a row. "
                                      f"Last: {html.escape(str(res.get('error')))}")
            except Exception:
                pass
    return res


async def go_live() -> dict[str, Any]:
    """Switch to real money: read the real balance first (refused if it can't be read), then start the live graph afresh."""
    from . import copytrade
    with copytrade.use(account()):
        if not str(copytrade.cfg("polymarket_private_key")).strip():
            raise RuntimeError(f"PredictBOT stays in dry run: {_acct_label()} has no Polymarket private key (Settings > {_acct_label()})")
    o = config.get("predict_mode")
    config.set_many({"predict_mode": "live"})
    try:
        usd = await read_live_cash(fresh=True)
    except Exception as e:
        usd, err = None, f"{type(e).__name__}: {e}"
    else:
        err = "" if usd is not None else "the balance could not be read (see the log)"
    if usd is None:
        config.set_many({"predict_mode": o})
        raise RuntimeError("PredictBOT stays in dry run: " + err)
    db.kv_set("predict_live_since", db.now())
    db.kv_set("predict_fails", 0)
    db.kv_set("predict_stopped", None)
    db.run("DELETE FROM kv WHERE key='predict_day:live'")
    with settings():
        snapshot(force=True)
    _log(f"switched to LIVE: real orders from {_acct_label()}'s Polymarket account, balance ${usd:,.2f}")
    return {"ok": True, "cash": usd}


def go_dry() -> None:
    config.set_many({"predict_mode": "dry_run"})
    _log("switched back to dry run (live positions are kept and still valued and settled)")


def _acct_label() -> str:
    n = account()
    return "CopyBot" if n == 1 else f"CopyBot {n}"


async def run_once() -> str | None:
    with settings():   # read once per look, not once per wallet
        return await _run_once()


async def _run_once() -> str | None:
    series = rule_run()  # capture before the first await, together with this scan's settings
    await upkeep()
    try:
        for r in await follow_exits():
            snapshot(force=True)
    except net.Blocked:
        raise
    except Exception as e:
        _log(f"could not check whether the wallets sold: {type(e).__name__}: {e}"[:300], "warn")
    if config.get("predict_pause_entries") or (kind() == "live" and predict_review.pending()):
        return "entries paused, monitoring exits"
    try:
        await refresh_pool()
    except net.Blocked:
        raise
    except Exception as e:
        _log(f"could not read the leaderboards for the wallet pool: {type(e).__name__}: {e}"[:300], "warn")
    proven, ranked = proven_wallets()
    if not ranked:
        return "waiting for the Wallet Ranker (Polymarket tab) to rate the top wallets"
    followed = {r["wallet"] for r in db.all("SELECT wallet FROM whale_wallets")} if config.get("whales_enabled") else set()
    await read_buys(sorted(w for w in proven if w not in followed))
    cands = candidates(proven, ranked)
    held = _held_markets()
    fresh_cands = [c for c in cands if c["condition_id"] not in held]
    info = await markets([c["condition_id"] for c in fresh_cands], closed_too=True) if fresh_cands else {}
    p = portfolio()
    live = p["mode"] == "live"
    strategy = series["strategy"]
    stopped = p["equity"] is not None and loss_stopped(result_equity(p))
    cash = p["cash"]
    made = 0
    max_px, min_px, max_move = float(cfg("max_price")), float(cfg("min_price")), float(cfg("max_move"))
    max_days, need = int(cfg("max_days")), int(cfg("min_score"))
    max_drop, per_event = float(cfg("max_drop")), int(cfg("max_per_event"))
    for c in sorted(fresh_cands, key=lambda c: -len(c["agree"])):
        if config.get("predict_pause_entries") or (live and (not config.get("predict_enabled") or predict_review.pending())):
            break
        m = info.get(c["condition_id"])
        side = side_of(m, c["outcome"], c.get("outcome_index")) if m else None
        times = market_times(m) if m else {"start_ts": None, "end_ts": None}
        price = side["price"] if side else None
        move = None if price is None or not c["whale_price"] else price - c["whale_price"]
        timing = None
        if times.get("start_ts") and times.get("start_kind") in ("event", "game"):
            timing = "pre" if db.now() < times["start_ts"] else "live"
        sport = (times.get("start_kind") == "game" or (m or {}).get("sportsMarketType")
                 or wallets.category(c.get("title"), c.get("event_slug")) in ("sports", "esports"))
        sc, parts, why = score(c["agree"], c["against"], fresh=c["fresh"], move=move, timing=timing)
        skip = ""
        probability, source, cost = None, None, 0.0
        if strategy != "Classic" and side and price is not None:
            probability, source, cost = predict_ai.recent(side["token_id"], min(.99, price + FILL_SLIP))
            why.append(f"{strategy}: {source} {probability:.1%}" if probability is not None else
                       ("Hybrid → Classic: no fresh model signal" if strategy == "Hybrid" else "AI: no forecast"))
        if c["condition_id"] in _held_markets():
            skip = "already bet in this market"
        elif not m or not side:
            skip = "Polymarket did not list this market"
        elif m.get("closed") or m.get("active") is False:
            skip = "market closed"
        elif sport and timing != "pre":
            skip = "sport: game started or no confirmed start time"
        elif _asset_conflict(c):
            skip = "already exposed to this asset (BTC, ETH or SOL)"
        elif strategy != "AI" and sc < need:
            skip = f"score {sc} is under {need}"
        elif not live and not predict_ai.decide(strategy, sc >= need, probability, cost):
            skip = "AI: no fresh forecast" if probability is None else f"{strategy}: edge at most 5 pp"
        elif price > max_px:
            skip = f"price {price * 100:.0f}¢ is above {max_px * 100:.0f}¢"
        elif price < min_px:
            skip = f"price {price * 100:.1f}¢ is under {min_px * 100:.0f}¢"
        elif move is not None and move > max_move:
            skip = f"price ran up {move * 100:.1f}¢ since the wallets bought (limit {max_move * 100:.0f}¢)"
        elif move is not None and max_drop and -move > max_drop:
            skip = f"price fell {-move * 100:.1f}¢ since the wallets bought (limit {max_drop * 100:.0f}¢): the game may have turned"
        elif per_event and (c.get("event_slug") or c.get("slug")) and _open_in_event(c.get("event_slug") or c.get("slug")) >= per_event:
            skip = f"already {per_event} open bet{'s' if per_event > 1 else ''} on this event (they rise and fall together)"
        elif max_days and times.get("end_ts") and times["end_ts"] - db.now() > max_days * 86400:
            skip = f"market ends in {(times['end_ts'] - db.now()) // 86400} days (limit {max_days})"
        elif stopped:
            skip = f"daily loss stop: the balance fell over {float(cfg('daily_loss_pct')):g}% today"
        elif cash is None:
            skip = "the Polymarket balance has not been read yet"
        usd = 0.0
        if not skip:
            usd = min(stake(p["equity"], sc), round(cash, 2))
            if live:
                usd = math.floor(usd)   # whole dollars, as CopyBot sends them; Polymarket's least order is $1
            if usd < 1:
                skip = "not enough " + ("cash in the Polymarket account" if live else "dry-run cash") + " left"
        fill_res: dict[str, Any] = {}
        if not skip and live:
            pid = _pick(c, score=sc, parts=json.dumps(parts), reasons=json.dumps(why), price=price,
                        token_id=side["token_id"], decision="pending", why="Sending order")
            data = dict(c, pick_id=pid, rule_run=series["id"], score=sc, game_start=times.get("start_ts") if sport else None,
                        reason=f"score {sc}: " + "; ".join(why[:2]))
            fill_res = await _live_buy(side["token_id"], usd, price, data)
            if side["token_id"] in predict_review.pending():
                break
            if not fill_res.get("ok"):
                skip = "order failed: " + str(fill_res.get("error") or "no answer")
        pid = _pick(c, score=sc, parts=json.dumps(parts), reasons=json.dumps(why), price=price,
                    token_id=side["token_id"] if side else None,
                    decision=("failed" if fill_res and not fill_res.get("ok") else "skip") if skip else "bet", why=skip)
        if skip:
            continue
        if live:
            usd, fill = float(fill_res["usd"]), float(fill_res["price"] or price)
            shares = float(fill_res["shares"])
        else:
            fill = min(0.99, price + FILL_SLIP)
            shares = round(usd / fill, 4)
        row = {"ts": db.now(), "mode": p["mode"], "pick_id": pid, "rule_run": series["id"], "side": "BUY", "token_id": side["token_id"], "condition_id": c["condition_id"],
               "outcome": c["outcome"], "title": c.get("title") or "", "slug": c.get("slug") or "", "event_slug": c.get("event_slug") or "",
               "usd": usd, "shares": shares, "price": fill, "score": sc,
               "reason": f"score {sc}: " + "; ".join(why[:2]), "order_id": fill_res.get("order_id") or ""}
        if not live:
            db.run(f"INSERT INTO predict_trades({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
        db.run("INSERT INTO predict_prices(token_id,condition_id,price,closed,ts) VALUES(?,?,?,0,?) ON CONFLICT(token_id) "
               "DO UPDATE SET price=excluded.price, ts=excluded.ts", (side["token_id"], c["condition_id"], price, db.now()))
        cash -= usd
        made += 1
        _log(f"{'LIVE' if live else 'dry'} bet ${usd:,.2f} on {c['outcome']} at {fill * 100:.1f}¢ (score {sc}): {c.get('title')}")
        if cfg("telegram") and brief.configured():
            try:
                slug = c.get("event_slug") or c.get("slug")
                await brief.send_html(card(row, c), ("Open market", f"https://polymarket.com/event/{slug}" if slug else ""))
            except Exception as e:
                _log(f"Telegram message not delivered: {e}", "warn")
    if made:
        snapshot(force=True)
    open_n = len(p["held"]) + made
    note = (f"{len(proven)} proven wallets, {len(cands)} outcomes with {cfg('min_wallets')}+ of them, "
            f"{made} new bet{'s' if made != 1 else ''} this look, {open_n} open")
    return note + (" · daily loss stop on" if stopped else "")


async def manual_bet(pick_id: int, usd: float) -> dict[str, Any]:
    """Your own bet on a scored outcome, at the price now. It is linked to that outcome's wallets like any other bet,
    so it is sold when most of them sell (setting predict_follow_exit). Raises LookupError / ValueError / RuntimeError."""
    with settings():
        return await _manual_bet(pick_id, usd)


async def _manual_bet(pick_id: int, usd: float) -> dict[str, Any]:
    if config.get("predict_pause_entries") or (kind() == "live" and (not config.get("predict_enabled") or predict_review.pending())):
        raise ValueError("Entries stopped or pending review")
    pick = db.one("SELECT * FROM predict_picks WHERE id=?", (pick_id,))
    if not pick:
        raise LookupError("no such scored outcome")
    cond = str(pick["condition_id"]).lower()
    live = kind() == "live"
    if cond in {str(r["c"]).lower() for r in db.all("SELECT DISTINCT condition_id AS c FROM predict_trades WHERE side='BUY' AND mode=?", (kind(),))}:
        raise ValueError("PredictBOT already has a bet in this market")
    m = (await markets([cond], closed_too=True)).get(cond)
    side = side_of(m, pick["outcome"], None) if m else None
    if not side:
        raise RuntimeError("Polymarket did not list this market")
    if m.get("closed") or m.get("active") is False:
        raise ValueError("this market is closed")
    price = side["price"]
    if not 0.01 <= price <= 0.98:
        raise ValueError(f"the price is {price * 100:.1f}¢: nothing to win at this price")
    p = portfolio()
    if p["cash"] is None:
        raise RuntimeError("the Polymarket balance has not been read yet: press ↻")
    usd = math.floor(usd) if live else round(usd, 2)
    if usd < 1:
        raise ValueError("the least bet is $1")
    if usd > p["cash"]:
        raise ValueError(f"only ${p['cash']:,.2f} left in " + ("the Polymarket account" if live else "the dry run"))
    c = {"whale_price": pick["whale_price"], "agree": json.loads(pick["wallets"] or "[]")}
    if live:
        data = dict(pick, pick_id=pick_id, whale_price=None, reason="your own bet")
        res = await _live_buy(side["token_id"], usd, price, data, manual=True)
        if not res.get("ok"):
            if predict_review.pending():
                raise RuntimeError("Order unconfirmed. Check Polymarket before retrying.")
            raise RuntimeError("Polymarket did not fill the order: " + str(res.get("error") or "no answer"))
        usd, fill, shares, order_id = float(res["usd"]), float(res["price"] or price), float(res["shares"]), res.get("order_id") or ""
    else:
        fill = min(0.99, price + FILL_SLIP)
        shares, order_id = round(usd / fill, 4), ""
    row = {"ts": db.now(), "mode": kind(), "pick_id": pick_id, "side": "BUY", "token_id": side["token_id"], "condition_id": pick["condition_id"],
           "outcome": pick["outcome"], "title": pick["title"] or "", "slug": pick["slug"] or "", "event_slug": pick["event_slug"] or "",
           "usd": usd, "shares": shares, "price": fill, "score": pick["score"],
           "reason": f"your own bet (score {pick['score']})", "order_id": order_id}
    if not live:
        db.run(f"INSERT INTO predict_trades({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
    db.run("INSERT INTO predict_prices(token_id,condition_id,price,closed,ts) VALUES(?,?,?,0,?) ON CONFLICT(token_id) "
           "DO UPDATE SET price=excluded.price, ts=excluded.ts", (side["token_id"], pick["condition_id"], price, db.now()))
    db.run("UPDATE predict_picks SET decision='bet', why='your own bet', updated_ts=? WHERE id=?", (db.now(), pick_id))
    snapshot(force=True)
    _log(f"{'LIVE' if live else 'dry'} bet by hand ${usd:,.2f} on {pick['outcome']} at {fill * 100:.1f}¢ (score {pick['score']}): {pick['title']}")
    if cfg("telegram") and brief.configured():
        try:
            slug = pick["event_slug"] or pick["slug"]
            await brief.send_html(card(row, c), ("Open market", f"https://polymarket.com/event/{slug}" if slug else ""))
        except Exception:
            pass
    return row


# --- backtest -----------------------------------------------------------------------------------

class _Record:
    """One wallet's resolved bets in time order, to ask "what was its record before T?" quickly."""

    def __init__(self, rows: list[tuple[Any, ...]]):
        rows = sorted(rows, key=lambda r: r[7])
        self.ts = [r[7] for r in rows]
        self.cum = [(0, 0, 0, 0.0, 0.0)]
        n = won = lost = 0
        cost = pnl = 0.0
        for r in rows:
            n += 1
            won += r[4] > 0.005
            lost += r[4] < -0.005
            cost += r[3]
            pnl += r[4]
            self.cum.append((n, won, lost, cost, pnl))

    def tally(self, t_from: int, t_to: int) -> dict[str, Any]:
        a, b = bisect.bisect_left(self.ts, t_from), bisect.bisect_left(self.ts, t_to)
        n, won, lost, cost, pnl = (y - x for x, y in zip(self.cum[a], self.cum[b]))
        return {"n": n, "won": won, "lost": lost, "win_rate": round(100 * won / (won + lost), 1) if won + lost else None,
                "roi": round(100 * pnl / cost, 1) if cost > 0 else None, "pnl": pnl, "avg_bet": cost / n if n else 0}


def _events(days: int, conn: sqlite3.Connection, names: dict[str, str], as_of: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Every market outcome of the last `days` that a rated wallet bet on, with who was in (and how good each was
    then) and how it ended. Reads through `conn`, which may be a connection of the backtest's own thread."""
    cur = conn.execute("SELECT wallet, condition_id, outcome, cost, pnl, avg_price, exit_price, ts FROM predict_history "
                       "WHERE state IN ('won','lost','flat') AND cost >= 1 AND ts<=?", (as_of,))
    cur.row_factory = None   # plain tuples: a few hundred thousand rows must stay small
    rows = []
    while batch := cur.fetchmany(5000):
        rows += batch
    by_w: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
    for r in rows:
        by_w[r[0]].append(r)
    rec = {w: _Record(v) for w, v in by_w.items()}
    floor = as_of - days * 86400
    groups: dict[tuple[str, str], list[tuple[Any, ...]]] = defaultdict(list)
    for r in rows:
        groups[(r[1], r[2])].append(r)
    by_cond: dict[str, list[str]] = defaultdict(list)
    for cond, outcome in groups:
        by_cond[cond].append(outcome)
    min_usd = float(cfg("min_usd"))
    qcache: dict[tuple[str, int], tuple[float | None, dict[str, Any]]] = {}

    def judge(w: str, before: int) -> tuple[float | None, dict[str, Any]]:
        k = (w, before // 3600)   # a wallet's record an hour either way is the same record
        if k not in qcache:
            t_all = rec[w].tally(0, before)
            qcache[k] = (quality(t_all, rec[w].tally(before - 30 * 86400, before)), t_all)
        return qcache[k]

    out = []
    for (cond, outcome), g in groups.items():
        t = min(r[7] for r in g)
        if t < floor:
            continue
        before = t - 86400   # only bets that ended a day or more before this one count toward a wallet's record
        wallets = []
        for r in g:
            q, t_all = judge(r[0], before)
            wallets.append({"name": names.get(r[0]) or r[0][:8], "usd": r[3], "avg_price": r[5], "q": q,
                            "avg_bet": t_all["avg_bet"], "fresh": q is None and is_fresh(t_all, r[3])})
        against = sum(1 for o in by_cond[cond] if o != outcome for r in groups[(cond, o)]
                      if r[3] >= min_usd and judge(r[0], before)[0] is not None)
        exits = [(r[6], r[3]) for r in g if r[6] is not None]
        held = [x for x, _ in exits if x <= 0.03 or x >= 0.97]
        if held:
            result, how = (1.0 if sum(held) / len(held) >= 0.5 else 0.0), "resolved"
        elif exits:
            result, how = sum(x * c for x, c in exits) / sum(c for _, c in exits), "they sold"
        else:
            continue
        if not any(w["q"] is not None for w in wallets):
            continue   # no rule ever bets where no proven wallet was
        out.append({"cond": cond, "outcome": outcome, "ts": t, "wallets": wallets, "against": against, "result": result, "how": how})
    out.sort(key=lambda e: e["ts"])
    span = {"wallets": len(by_w), "bets": len(rows), "from_ts": min((r[7] for r in rows), default=None), "markets": len(groups)}
    return out, span


def _simulate(events: list[dict[str, Any]], min_wallets: int, min_score: int, keep: bool = False) -> dict[str, Any]:
    start = float(cfg("dry_balance"))
    min_usd, max_px, min_px = float(cfg("min_usd")), float(cfg("max_price")), float(cfg("min_price"))
    loss = float(cfg("daily_loss_pct"))
    eq, peak, dd = start, start, 0.0
    day, day_eq = "", start
    n = won = lost = 0
    staked = 0.0
    curve, bets = [{"ts": events[0]["ts"] if events else int(time.time()), "equity": start}], []
    for e in events:
        agree = [w for w in e["wallets"] if w["q"] is not None and w["usd"] >= min_usd]
        if len(agree) < min_wallets:
            continue
        fresh = sum(1 for w in e["wallets"] if w["fresh"])
        against = [{}] * e["against"]
        cost = sum(a["usd"] for a in agree)
        entry = min(0.99, sum(a["avg_price"] * a["usd"] for a in agree) / cost + BT_SLIP)
        if entry > max_px or entry < min_px:
            continue
        sc, parts, why = score(agree, against, fresh=fresh, move=BT_SLIP, timing=None)
        if sc < min_score:
            continue
        d = datetime.fromtimestamp(e["ts"], timezone.utc).strftime("%Y-%m-%d")
        if d != day:
            day, day_eq = d, eq
        if loss > 0 and eq < day_eq * (1 - loss / 100):
            continue
        usd = stake(eq, sc, min_score)
        if usd < 1 or usd > eq:
            continue
        ret = e["result"] / entry - 1
        eq += usd * ret
        staked += usd
        n += 1
        won += ret > 0
        lost += ret < 0
        peak = max(peak, eq)
        dd = max(dd, (peak - eq) / peak if peak else 0)
        if keep:
            curve.append({"ts": e["ts"], "equity": round(eq, 2)})
            bets.append({"ts": e["ts"], "cond": e["cond"], "outcome": e["outcome"], "score": sc, "parts": parts, "why": why,
                         "wallets": [a["name"] for a in agree], "entry": round(entry, 4), "result": round(e["result"], 4),
                         "how": e["how"], "usd": usd, "pnl": round(usd * ret, 2)})
    out = {"min_wallets": min_wallets, "min_score": min_score, "bets": n, "won": won, "lost": lost,
           "win_rate": round(100 * won / (won + lost), 1) if won + lost else None, "staked": round(staked, 2),
           "profit": round(eq - start, 2), "roi": round(100 * (eq - start) / staked, 1) if staked else None,
           "end": round(eq, 2), "growth": round(100 * (eq - start) / start, 1) if start else None,
           "max_drawdown": round(100 * dd, 1)}
    if keep:
        out["curve"] = curve
        out["list"] = bets[::-1][:150]
    return out


def replay_inputs(o: dict[str, Any]) -> dict[str, Any]:
    return {k: o[k] for k in ("min_wallets", "min_score", "dry_balance", "min_usd", "max_price",
                               "min_price", "daily_loss_pct", "bet_pct", "max_bet_usd", "max_move",
                               "min_resolved", "min_roi")}


def stale_replay(bt) -> bool:
    return not bt or not bt.get("periods") or bt.get("inputs") != replay_inputs(_OPTS.get() or opts())


def _compute(days: int, o: dict[str, Any], names: dict[str, str], path: str | None) -> dict[str, Any]:
    """The backtest itself: pure arithmetic on a read of the history. Runs in a thread with a connection of its own."""
    with settings(o):
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True) if path else db.conn()
        try:
            as_of = db.now()
            events, span = _events(max(days, BT_DAYS), conn, names, as_of)
        finally:
            if path:
                conn.close()
        def window(n: int):
            cutoff = as_of - n * 86400
            return [e for e in events if e["ts"] >= cutoff]

        selected = window(days)
        grid = [_simulate(selected, w, sc) for w in GRID_WALLETS for sc in GRID_SCORES]
        thresholds = int(cfg("min_wallets")), int(cfg("min_score"))
        mine = _simulate(selected, *thresholds, keep=True)
        periods = []
        for n in (10, 30, 60):
            result = mine if n == days else _simulate(window(n), *thresholds)
            periods.append(dict(days=n, **{k: v for k, v in result.items() if k not in ("curve", "list")}))
    fair = [g for g in grid if g["bets"] >= 10 and g["min_wallets"] >= 2]
    best = max(fair, key=lambda g: (g["profit"], -g["max_drawdown"]), default=None)
    return {"ts": as_of, "days": days, "periods": periods, "inputs": replay_inputs(o), "span": span, "grid": grid, "current": mine,
            "best": {"min_wallets": best["min_wallets"], "min_score": best["min_score"]} if best else None,
            "start": float(o["dry_balance"])}


def _finish(res: dict[str, Any]) -> dict[str, Any]:
    """Titles and links for the bets listed (only those), then keep the result."""
    conds = {b["cond"] for b in res["current"].get("list", [])}
    if conds:
        info = {r["condition_id"]: r for r in db.all(
            f"SELECT condition_id, MAX(title) AS title, MAX(event_slug) AS ev, MAX(slug) AS slug FROM predict_history "
            f"WHERE condition_id IN ({','.join('?' * len(conds))}) GROUP BY condition_id", tuple(conds))}
        for b in res["current"]["list"]:
            r = info.get(b["cond"])
            slug = r and (r["ev"] or r["slug"])
            b["title"] = r["title"] if r else ""
            b["url"] = f"https://polymarket.com/event/{slug}" if slug else ""
    db.kv_set("predict_backtest", res)
    return res


def _names() -> dict[str, str]:
    return {w: (s.get("name") or "") for w, s in ((db.kv_get("wallet_rank", {}) or {}).get("wallets") or {}).items()}


def backtest(days: int = BT_DAYS) -> dict[str, Any]:
    """Replay the last `days` here and now (tests, and the in-memory database)."""
    return _finish(_compute(days, opts(), _names(), None))


_bt_task: asyncio.Task[Any] | None = None
APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


async def _in_child(days: int, o: dict[str, Any], names: dict[str, str], path: str) -> dict[str, Any]:
    """Run _compute in a separate Python process. A thread was not enough: with a few hundred thousand bets, building
    and freeing them held Python's lock for most of a second at a time, and the web page froze with it."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "from app import predict; predict._child()", cwd=APP_ROOT,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate(json.dumps({"days": days, "opts": o, "names": names, "path": path}).encode())
    if proc.returncode != 0:
        raise RuntimeError("backtest failed: " + err.decode(errors="replace")[-300:])
    return json.loads(out)


def _child() -> None:
    a = json.load(sys.stdin)
    json.dump(_compute(a["days"], a["opts"], a["names"], a["path"]), sys.stdout)


async def backtest_async(days: int = BT_DAYS) -> dict[str, Any]:
    """The same in a process of its own, so the web page and the other desks keep running meanwhile. One at a time."""
    global _bt_task
    if _bt_task is None or _bt_task.done():
        path = db.path()
        if not path:
            return backtest(days)
        _bt_task = asyncio.create_task(_in_child(days, opts(), _names(), path))
    return _finish(await asyncio.shield(_bt_task))


def backtest_running() -> bool:
    return _bt_task is not None and not _bt_task.done()


# --- the tab ------------------------------------------------------------------------------------

def view() -> dict[str, Any]:
    with settings():
        return _view()


def _view() -> dict[str, Any]:
    p = portfolio()
    held = p.pop("held")
    picks = []
    for r in db.all("SELECT * FROM predict_picks ORDER BY updated_ts DESC, id DESC LIMIT 60"):
        x = dict(r)
        for k in ("parts", "reasons", "wallets"):
            x[k] = json.loads(x[k]) if x.get(k) else ([] if k != "parts" else {})
        x["url"] = f"https://polymarket.com/event/{x['event_slug'] or x['slug']}" if (x["event_slug"] or x["slug"]) else ""
        picks.append(x)
    trades = [dict(r) for r in db.all("SELECT * FROM predict_trades WHERE mode=? ORDER BY id DESC LIMIT 60", (p["mode"],))]
    for t in trades:
        t["url"] = f"https://polymarket.com/event/{t['event_slug'] or t['slug']}" if (t["event_slug"] or t["slug"]) else ""
    proven, ranked = proven_wallets()
    bt = db.kv_get("predict_backtest")
    hist = db.one("SELECT COUNT(*) AS n, COUNT(DISTINCT wallet) AS w, MIN(ts) AS t FROM predict_history")
    return {"live_exits": bool(cfg("follow_exit") and any(b["mode"] == "live" for b in _open_bets())),
            "paused": cfg("pause_entries"), "reviews": list(predict_review.pending().values()),
            "forward": forward_results(), "strategy": predict_ai.selected(), "enabled": bool(cfg("enabled")), "mode": p["mode"], "account": _acct_label(),
            "live_cash_ts": (db.kv_get("predict_live_cash") or {}).get("ts"), "portfolio": p, "held": held, "history": history(),
            "picks": picks, "trades": trades, "max": MAX,
            "proven": sorted(({"wallet": w, **v} for w, v in proven.items()), key=lambda x: -x["q"]), "ranked": len(ranked),
            "pool": len(pool()),
            "rule": {k: cfg(k) for k in ("min_wallets", "min_score", "bet_pct", "max_bet_usd", "daily_loss_pct", "window_h",
                                         "min_usd", "max_price", "min_price", "max_move", "max_days", "min_resolved", "min_roi",
                                         "dry_balance")},
            "day_stop": loss_stopped(result_equity(p)) if p["bets"] and p["equity"] is not None else False,
            "result": ({"start": live_base()[0], "pnl": round(p["pnl"] - live_base()[1], 2)} if p["mode"] == "live" and live_base() else None),
            "stopped": None if cfg("enabled") else db.kv_get("predict_stopped"),
            "backtest": None if stale_replay(bt) else bt, "backtest_running": backtest_running(), "history_rows": {"bets": hist["n"], "wallets": hist["w"], "from_ts": hist["t"]}}
