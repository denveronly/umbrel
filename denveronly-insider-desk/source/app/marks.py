"""Signals you liked, and whether the same insider, member or wallet came back afterwards.

One click on a signal stores a positive mark. Every signal is indexed by who made the move
(an insider's SEC CIK, a member's bioguide id, each Polymarket wallet in a cluster), so any
later signal by the same actor is linked back to the mark. That repeat activity, plus the
price move since the mark where a later public price exists, is the success metric.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from . import db

DAY = 86400


def actors(kind: str, facts: dict[str, Any]) -> list[str]:
    """Stable keys for whoever made this move."""
    out: list[str] = []
    if kind == "insider_buy":
        cik = str(facts.get("owner_cik") or "").strip().lstrip("0")
        if cik:
            out.append(f"cik:{cik}")
        elif facts.get("owner"):
            out.append("insider:" + " ".join(str(facts["owner"]).lower().split()))
    elif kind == "congress_buy":
        if facts.get("bioguide"):
            out.append(f"bioguide:{str(facts['bioguide']).upper()}")
        elif facts.get("member"):
            out.append("member:" + " ".join(str(facts["member"]).lower().split()))
    elif kind == "whale_cluster":
        out.extend(f"wallet:{str(w).lower()}" for w in (facts.get("wallet_usd") or {}))
    elif kind == "perp_whale":
        out.extend(f"hl:{str(w).lower()}" for w in (facts.get("wallet_usd") or {}))
    elif kind == "exchange_flow":
        out.extend(f"{facts.get('chain', 'chain')}:{c}" for c in (facts.get("counterparties") or [])[:5])
    return out


def index(signal_id: int, kind: str, facts: dict[str, Any]) -> None:
    """(Re)write the actor keys of one signal. Whale clusters can grow, so this replaces."""
    db.run("DELETE FROM signal_actors WHERE signal_id=?", (signal_id,))
    for a in actors(kind, facts):
        db.run("INSERT OR IGNORE INTO signal_actors(signal_id, actor) VALUES(?,?)", (signal_id, a))


def backfill() -> int:
    """Index signals stored before this feature existed. Returns how many were indexed."""
    rows = db.all("SELECT id, kind, facts FROM signals WHERE id NOT IN (SELECT signal_id FROM signal_actors)")
    for r in rows:
        index(r["id"], r["kind"], json.loads(r["facts"]))
    return len(rows)


def mark(signal_id: int) -> bool:
    """Store a positive mark. False if there is no such signal."""
    row = db.one("SELECT id, kind, facts FROM signals WHERE id=?", (signal_id,))
    if row is None:
        return False
    index(row["id"], row["kind"], json.loads(row["facts"]))
    db.run("INSERT OR IGNORE INTO marks(signal_id, ts) VALUES(?,?)", (signal_id, db.now()))
    dirty_followups(signal_id)  # their "Liked before" points change
    return True


def unmark(signal_id: int) -> None:
    db.run("DELETE FROM marks WHERE signal_id=?", (signal_id,))
    dirty_followups(signal_id)


def dirty_followups(signal_id: int) -> None:
    """Ask Convergence to re-score later moves by the same actor (their "Liked before" part)."""
    db.run("UPDATE signals SET dirty=1 WHERE id IN (SELECT b.signal_id FROM signal_actors a "
           "JOIN signal_actors b ON b.actor = a.actor AND b.signal_id <> a.signal_id "
           "JOIN signals s ON s.id = b.signal_id JOIN signals m ON m.id = a.signal_id "
           "WHERE a.signal_id = ? AND s.event_ts > m.event_ts)", (signal_id,))


def dirty_all_followups() -> None:
    for r in db.all("SELECT signal_id FROM marks"):
        dirty_followups(r["signal_id"])


def liked_before(signal_id: int) -> list[int]:
    """Liked signals by the same insider, member or wallet that came before this one."""
    return repeats_of([signal_id]).get(signal_id, [])


def titles(ids: Iterable[int]) -> dict[int, str]:
    ids = list(ids)
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    return {r["id"]: r["title"] for r in db.all(f"SELECT id, title FROM signals WHERE id IN ({q})", ids)}


def marked_ids(ids: Iterable[int]) -> set[int]:
    ids = list(ids)
    if not ids:
        return set()
    q = ",".join("?" * len(ids))
    return {r["signal_id"] for r in db.all(f"SELECT signal_id FROM marks WHERE signal_id IN ({q})", ids)}


def repeats_of(ids: Iterable[int]) -> dict[int, list[int]]:
    """For each given signal: the marked signals it is a later move of (same actor, later in time)."""
    ids = list(ids)
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    out: dict[int, list[int]] = {}
    for r in db.all(
            "SELECT DISTINCT b.signal_id AS sid, m.signal_id AS mid FROM marks m "
            "JOIN signal_actors a ON a.signal_id = m.signal_id "
            "JOIN signal_actors b ON b.actor = a.actor AND b.signal_id <> a.signal_id "
            "JOIN signals sm ON sm.id = m.signal_id JOIN signals sb ON sb.id = b.signal_id "
            f"WHERE b.signal_id IN ({q}) AND sb.event_ts > sm.event_ts AND sb.ai_status <> 'noise' "
            "ORDER BY m.signal_id", ids):
        out.setdefault(r["sid"], []).append(r["mid"])
    return out


def followups(signal_id: int) -> list[dict[str, Any]]:
    """Later moves by the same insider, member or wallet as this signal, newest first."""
    return [dict(r) for r in db.all(
        "SELECT DISTINCT s.id, s.kind, s.title, s.ticker, s.score, s.url, s.event_ts FROM signal_actors a "
        "JOIN signal_actors b ON b.actor = a.actor AND b.signal_id <> a.signal_id "
        "JOIN signals s ON s.id = b.signal_id JOIN signals m ON m.id = a.signal_id "
        "WHERE a.signal_id = ? AND s.event_ts > m.event_ts AND s.ai_status <> 'noise' "
        "ORDER BY s.event_ts DESC, s.id DESC", (signal_id,))]


def _latest_price(kind: str, facts: dict[str, Any], since_ts: int) -> tuple[float, int, str] | None:
    """The newest public price seen after the signal: (price, ts, where it came from)."""
    if kind == "insider_buy" and facts.get("ticker"):
        r = db.one("SELECT avg_price, filed_ts FROM insider_buys WHERE ticker=? AND filed_ts>? AND avg_price>0 "
                   "AND accession<>? ORDER BY filed_ts DESC LIMIT 1",
                   (facts["ticker"], since_ts, facts.get("accession", "")))
        if r:
            return float(r["avg_price"]), int(r["filed_ts"]), "a later Form 4 purchase price"
    elif kind == "whale_cluster" and facts.get("condition_id"):
        r = db.one("SELECT price, ts FROM whale_trades WHERE condition_id=? AND outcome IS ? AND ts>? "
                   "ORDER BY ts DESC LIMIT 1", (facts["condition_id"], facts.get("outcome"), since_ts))
        if r:
            return float(r["price"]), int(r["ts"]), "a later top-wallet trade on this outcome"
    return None


def _price(m: dict[str, Any], kind: str, facts: dict[str, Any], event_ts: int) -> dict[str, Any]:
    """Entry vs. the latest price seen. The latest one is kept, since trades it came from get pruned."""
    entry = facts.get("avg_price") if kind in ("insider_buy", "whale_cluster") else None
    if not entry:
        return {"entry_price": None, "last_price": None, "move_pct": None,
                "price_note": "Congress reports do not disclose a price" if kind == "congress_buy" else None}
    seen = _latest_price(kind, facts, max(event_ts, m["last_price_ts"] or 0))
    if seen:
        db.run("UPDATE marks SET last_price=?, last_price_ts=?, last_price_src=? WHERE signal_id=?",
               (seen[0], seen[1], seen[2], m["signal_id"]))
        m.update(last_price=seen[0], last_price_ts=seen[1], last_price_src=seen[2])
    last = m["last_price"]
    return {"entry_price": float(entry), "last_price": last, "last_price_ts": m["last_price_ts"],
            "move_pct": round((last - entry) / entry * 100, 1) if last else None,
            "price_note": m["last_price_src"] if last else "no later public price yet"}


def summary() -> dict[str, Any]:
    """Every liked signal with its follow-ups, and the totals for the dashboard."""
    items = []
    for r in db.all("SELECT m.signal_id, m.ts AS marked_ts, m.last_price, m.last_price_ts, m.last_price_src, "
                    "s.kind, s.title, s.ticker, s.score, s.url, s.event_ts, s.facts "
                    "FROM marks m JOIN signals s ON s.id = m.signal_id ORDER BY m.ts DESC, m.signal_id DESC"):
        m = dict(r)
        facts = json.loads(m.pop("facts"))
        fu = followups(m["signal_id"])
        items.append({
            "id": m["signal_id"], "kind": m["kind"], "title": m["title"], "ticker": m["ticker"], "score": m["score"],
            "url": m["url"], "event_ts": m["event_ts"], "marked_ts": m["marked_ts"],
            "n_followups": len(fu), "last_followup_ts": fu[0]["event_ts"] if fu else None, "followups": fu[:5],
            **_price(m, m["kind"], facts, m["event_ts"]),
        })
    came_back = sum(1 for i in items if i["n_followups"])
    moves = [i["move_pct"] for i in items if i["move_pct"] is not None]
    return {
        "liked": len(items), "came_back": came_back,
        "hit_rate": round(came_back / len(items) * 100) if items else None,
        "followups": sum(i["n_followups"] for i in items),
        "priced": len(moves), "avg_move_pct": round(sum(moves) / len(moves), 1) if moves else None,
        "items": items,
    }
