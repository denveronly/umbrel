"""RESULTS: was each signal right? Green if it was, red if it wasn't, no light while it's open.

Stock signals (insider and Congress buys) are judged on price, from the moment the signal
became public, not from the insider's own trade date, because that is when you could have
acted on it:
  entry = close of the first trading day that ended after the filing was public
          (Form 4: its exact filing time; Congress reports carry only a date, so the day after)
  exit  = close of the first trading day at least `result_days` calendar days after the entry
  right = exit > entry. Prices are split- and dividend-adjusted daily closes from Yahoo Finance.

Whale clusters are judged by the market itself: right if the outcome the wallets bought won.

Crypto signals (Hyperliquid bets, exchange flows) are judged on the coin's hourly closes from
Hyperliquid: entry = first hourly close after the signal, exit = first close at least
`crypto_result_hours` later. A long or coins leaving an exchange is right if the price rose;
a short or coins sent to an exchange is right if it fell.

"na" means it can never be judged (no ticker, no price history, a 50-50 resolution) and,
like pending, shows no light.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .. import config, db, net

NAME = "results"
DAY = 86400
NY = ZoneInfo("America/New_York")
CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
# Yahoo turns away library user agents; this is a plain browser string, nothing personal.
YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                               "Chrome/131.0 Safari/537.36", "Accept": "application/json"}
WHALE_RECHECK = 6 * 3600
WHALE_GIVE_UP = 400 * DAY
STOCK_BATCH = 40


# --- pure helpers (unit-tested) ----------------------------------------------

def public_ts(kind: str, facts: dict[str, Any], event_ts: int) -> int:
    """When anyone could first have acted on the signal."""
    if kind == "congress_buy" and facts.get("filed"):
        try:
            d = date.fromisoformat(str(facts["filed"])[:10])
            return int(datetime.combine(d, time(23, 59), NY).timestamp())  # date only: assume end of day
        except ValueError:
            pass
    return int(event_ts)


def yahoo_symbol(ticker: str) -> str:
    return ticker.replace(".", "-")  # BRK.B -> BRK-B


def daily_closes(payload: dict[str, Any]) -> list[tuple[date, float]]:
    """(New York trading date, adjusted close) from a v8 chart response, oldest first."""
    res = ((payload.get("chart") or {}).get("result") or [None])[0] or {}
    stamps = res.get("timestamp") or []
    ind = res.get("indicators") or {}
    adj = ((ind.get("adjclose") or [{}])[0] or {}).get("adjclose")
    close = ((ind.get("quote") or [{}])[0] or {}).get("close")
    series = adj if adj and len(adj) == len(stamps) else close
    out = []
    for ts, px in zip(stamps, series or []):
        if px is None or px <= 0:
            continue
        out.append((datetime.fromtimestamp(int(ts), NY).date(), float(px)))
    out.sort()
    return out


def judge_stock(closes: list[tuple[date, float]], public: int, days: int) -> dict[str, Any] | None:
    """None while the exit day hasn't closed yet."""
    pub = datetime.fromtimestamp(public, NY)
    entry = None
    for d, px in closes:
        if datetime.combine(d, time(16, 0), NY) > pub:
            entry = (d, px)
            break
    if entry is None:
        return None
    target = entry[0] + timedelta(days=days)
    exit_ = next(((d, px) for d, px in closes if d >= target), None)
    if exit_ is None:
        return None
    move = (exit_[1] - entry[1]) / entry[1] * 100
    return {"result": "right" if exit_[1] > entry[1] else "wrong",
            "entry_date": entry[0].isoformat(), "entry": round(entry[1], 4),
            "exit_date": exit_[0].isoformat(), "exit": round(exit_[1], 4),
            "move_pct": round(move, 1), "days": days}


def winning_index(row: dict[str, Any]) -> int | None:
    """Index of the outcome that paid out, None if unresolved or split evenly."""
    if str(row.get("status") or "").lower() != "resolved":
        return None
    try:
        pays = [float(p) for p in row.get("payouts") or []]
    except (TypeError, ValueError):
        return None
    if len(pays) < 2 or max(pays) <= 0 or pays.count(max(pays)) > 1:
        return None
    return pays.index(max(pays))


def outcome_index(facts: dict[str, Any]) -> int | None:
    idx = facts.get("outcome_index")
    if isinstance(idx, int):
        return idx
    name = str(facts.get("outcome") or "").strip().lower()
    if name.isdigit():
        return int(name)
    return {"yes": 0, "no": 1}.get(name)


def judge_crypto(closes: list[tuple[int, float]], event_ts: int, hours: int, up: bool) -> dict[str, Any] | None:
    """None while the exit hour hasn't closed yet."""
    entry = next(((t, px) for t, px in closes if t >= event_ts), None)
    if entry is None:
        return None
    exit_ = next(((t, px) for t, px in closes if t >= entry[0] + hours * 3600), None)
    if exit_ is None:
        return None
    move = (exit_[1] - entry[1]) / entry[1] * 100
    return {"result": "right" if (exit_[1] > entry[1]) == up and exit_[1] != entry[1] else "wrong",
            "expected": "up" if up else "down", "entry_ts": entry[0], "entry": entry[1],
            "exit_ts": exit_[0], "exit": exit_[1], "move_pct": round(move, 2), "hours": hours}


# --- the desk ------------------------------------------------------------------

def _set(sig_id: int, result: str, detail: dict[str, Any] | None) -> None:
    db.run("UPDATE signals SET result=?, result_ts=?, result_detail=?, result_checked_ts=? WHERE id=?",
           (result, db.now(), json.dumps(detail) if detail else None, db.now(), sig_id))


async def _closes(ticker: str, start: int, end: int, cache: dict[str, Any]) -> list[tuple[date, float]] | None:
    """None means Yahoo has no such symbol."""
    key = f"{ticker}:{start // DAY}:{end // DAY}"
    if key not in cache:
        try:
            r = await net.get(CHART.format(symbol=yahoo_symbol(ticker)), headers=YAHOO_HEADERS, retries=1,
                              params={"period1": start, "period2": end, "interval": "1d", "events": "div,splits"})
            cache[key] = daily_closes(r.json())
        except net.HttpError as e:
            if e.status == 404:
                cache[key] = None
            else:
                raise
    return cache[key]


async def _stocks(days: int) -> tuple[int, int]:
    due = db.now() - days * DAY
    rows = db.all("SELECT id, kind, ticker, facts, event_ts FROM signals WHERE result='pending' "
                  "AND kind IN ('insider_buy','congress_buy') AND event_ts <= ? "
                  "AND (result_checked_ts IS NULL OR result_checked_ts < ?) ORDER BY event_ts LIMIT ?",
                  (due, db.now() - 12 * 3600, STOCK_BATCH))
    judged = waiting = 0
    cache: dict[str, Any] = {}
    for r in rows:
        if not r["ticker"]:
            _set(r["id"], "na", {"note": "no ticker on the filing"})
            continue
        facts = json.loads(r["facts"])
        pub = public_ts(r["kind"], facts, r["event_ts"])
        closes = await _closes(r["ticker"], pub - 5 * DAY, min(db.now(), pub + (days + 12) * DAY), cache)
        if closes is None:
            _set(r["id"], "na", {"note": f"no price history for {r['ticker']}"})
            continue
        verdict = judge_stock(closes, pub, days)
        if verdict is None:
            waiting += 1
            db.run("UPDATE signals SET result_checked_ts=? WHERE id=?", (db.now(), r["id"]))
            continue
        _set(r["id"], verdict["result"], verdict)
        judged += 1
    return judged, waiting


async def _whales() -> int:
    rows = db.all("SELECT id, facts, event_ts FROM signals WHERE result='pending' AND kind='whale_cluster' "
                  "AND (result_checked_ts IS NULL OR result_checked_ts < ?) ORDER BY event_ts LIMIT 100",
                  (db.now() - WHALE_RECHECK,))
    by_cond: dict[str, list[tuple[int, dict[str, Any], int]]] = {}
    for r in rows:
        f = json.loads(r["facts"])
        if not f.get("condition_id"):
            _set(r["id"], "na", {"note": "no market id"})
            continue
        by_cond.setdefault(str(f["condition_id"]), []).append((r["id"], f, r["event_ts"]))
    base = str(config.get("polymarket_api")).rstrip("/")
    conds = list(by_cond)
    judged = 0
    for i in range(0, len(conds), 20):
        chunk = conds[i:i + 20]
        r = await net.get(f"{base}/v2/resolutions", params={"condition": ",".join(chunk)}, retries=1)
        payload = r.json()
        found = {str(x.get("condition_id") or "").lower(): x for x in (payload.get("data") or [])
                 if isinstance(x, dict)} if isinstance(payload, dict) else {}
        for cond in chunk:
            row = found.get(cond.lower())
            for sig_id, f, event_ts in by_cond[cond]:
                win = winning_index(row) if row else None
                if win is None:
                    if row and str(row.get("status") or "").lower() == "resolved":
                        _set(sig_id, "na", {"note": "market resolved without a single winner"})
                    elif db.now() - event_ts > WHALE_GIVE_UP:
                        _set(sig_id, "na", {"note": "market still unresolved after 400 days"})
                    else:
                        db.run("UPDATE signals SET result_checked_ts=? WHERE id=?", (db.now(), sig_id))
                    continue
                mine = outcome_index(f)
                if mine is None:
                    _set(sig_id, "na", {"note": "could not tell which outcome the wallets bought"})
                    continue
                _set(sig_id, "right" if mine == win else "wrong",
                     {"outcome": f.get("outcome"), "won": mine == win, "entry": f.get("avg_price"),
                      "resolved_at": row.get("resolved_at")})
                judged += 1
    return judged


async def _crypto() -> int:
    from . import convergence, hyper
    hours = int(config.get("crypto_result_hours"))
    rows = db.all("SELECT id, kind, facts, event_ts FROM signals WHERE result='pending' "
                  "AND kind IN ('perp_whale','exchange_flow') AND event_ts <= ? "
                  "AND (result_checked_ts IS NULL OR result_checked_ts < ?) ORDER BY event_ts LIMIT 40",
                  (db.now() - hours * 3600, db.now() - 3600))
    judged = 0
    for r in rows:
        f = json.loads(r["facts"])
        coin = str(f.get("coin") or "")
        if not coin:
            _set(r["id"], "na", {"note": "no coin on the signal"})
            continue
        closes = await hyper.hourly_closes(coin, r["event_ts"] - 3600, min(db.now(), r["event_ts"] + (hours + 6) * 3600))
        verdict = judge_crypto(closes, r["event_ts"], hours, convergence.bullish(r["kind"], f))
        if verdict is None:
            if db.now() - r["event_ts"] > hours * 3600 + 7 * DAY:
                _set(r["id"], "na", {"note": f"no {coin} prices for that time"})
            else:
                db.run("UPDATE signals SET result_checked_ts=? WHERE id=?", (db.now(), r["id"]))
            continue
        verdict["coin"] = coin
        _set(r["id"], verdict["result"], verdict)
        judged += 1
    return judged


async def run_once() -> str | None:
    days = int(config.get("result_days"))
    notes, errors = [], []
    try:
        judged, waiting = await _stocks(days)
        notes.append(f"stocks: {judged} judged" + (f", {waiting} waiting for the exit close" if waiting else ""))
    except net.Blocked:
        raise
    except Exception as e:
        errors.append(f"stocks: {type(e).__name__}: {e}")
    try:
        notes.append(f"whales: {await _whales()} resolved")
    except net.Blocked:
        raise
    except Exception as e:
        errors.append(f"whales: {type(e).__name__}: {e}")
    try:
        notes.append(f"crypto: {await _crypto()} judged")
    except net.Blocked:
        raise
    except Exception as e:
        errors.append(f"crypto: {type(e).__name__}: {e}")
    if errors:
        raise RuntimeError("; ".join(errors + notes))
    return "; ".join(notes)


def summary(min_score: int) -> dict[str, Any]:
    """Hit rate overall and for signals at or above the alert line."""
    def count(extra: str = "", params: tuple = ()) -> dict[str, Any]:
        row = db.one("SELECT SUM(result='right') AS r, SUM(result='wrong') AS w, SUM(result='pending') AS p "
                     f"FROM signals WHERE ai_status<>'noise' {extra}", params)
        r, w, p = row["r"] or 0, row["w"] or 0, row["p"] or 0
        return {"right": r, "wrong": w, "pending": p, "hit_rate": round(r / (r + w) * 100) if r + w else None}
    return {"all": count(), "alert_line": count("AND score >= ?", (min_score,)), "days": int(config.get("result_days")),
            "crypto_hours": int(config.get("crypto_result_hours"))}
