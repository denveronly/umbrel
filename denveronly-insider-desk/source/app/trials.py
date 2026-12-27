"""Forward-only paper strategies. Shares Lab's fills, limits and settlement."""
import re
from . import db, paper

MODES = ("Conservative", "Specialist", "Smart Hybrid")
STAKE = 5
ASSETS = (r"\b(btc|bitcoin)\b", r"\b(eth|ethereum)\b", r"\b(sol|solana)\b")


def assets(row):
    r = dict(row)
    text = " ".join(r.get(k) or "" for k in ("title", "event", "event_slug", "slug"))
    return {i for i, pattern in enumerate(ASSETS) if re.search(pattern, text, re.I)}


def observe(s, book, config, phase):
    from . import lab

    now = s["ts"]
    stamp = float(book.get("timestamp") or 0) / 1000
    if not 0 <= now - s["src"] <= 120 or not max(s["src"], now - 30) <= stamp < now + 1:
        return
    if phase == "live" or (s["category"] not in ("crypto", "economy", "politics", "culture")
                           and phase != "before"):
        return
    if abs(s["ask"] - s["px"]) > .02000001:
        return
    bound = min(.99, s["px"] + min(config["slip"], 2) / 100)
    f = paper.sweep(book["asks"], True, STAKE, bound, book["rate"], book["exp"])
    if not f["ok"] or f["usd"] < STAKE or s["px"] - f["price"] > .02000001:
        return

    modes = []
    peer = db.one("""SELECT 1 FROM lab_s WHERE tok=? AND w<>? AND ts BETWEEN ? AND ?
                   AND src BETWEEN ? AND ? AND id<? AND y IS NULL LIMIT 1""",
                  (s["tok"], s["w"], now-120, now, now-120, now, s["id"]))
    if peer:
        modes.append(MODES[0])
    # J simulates holding to resolution. Give each event one vote, using its first entry.
    history = db.one("""WITH firsts AS (
        SELECT min(s.id) sid FROM lab_s s CROSS JOIN lab_p p ON s.id=p.sid AND p.r='J'
        WHERE s.w=? AND s.category=? AND s.event<>? AND s.ts<?
        GROUP BY s.event)
        SELECT count(*) n, avg(net/cost) roi FROM firsts JOIN lab_p USING(sid)
        WHERE r='J' AND closed>=? AND closed<? AND why='settled'""",
        (s["w"], s["category"], s["event"], now, now-30*86400, now))
    if history["n"] >= 20 and history["roi"] > 0:
        modes.append(MODES[1])
        if s["p"] is not None and s["p"] >= STAKE / f["shares"] + .05:
            modes.append(MODES[2])

    group = assets(s)
    for mode in modes:
        positions = db.all("""SELECT s.event,s.title,s.cond FROM lab_p p JOIN lab_s s ON p.sid=s.id
                              WHERE p.r=? AND p.closed IS NULL""", (mode,))
        if any(r["event"] == s["event"] or r["cond"] == s["cond"] or group & assets(r)
               for r in positions):
            continue
        lab.enter(s, mode, book, config, STAKE, bound)


def summary(enabled):
    rows = db.all("""SELECT r,category,count(*)-count(closed) active,count(closed) done,
                     sum(case when net>0 then 1 else 0 end) wins,sum(net) profit,
                     sum(case when closed is not null then cost end) cost
                     FROM lab_p JOIN lab_s ON sid=id WHERE r IN (?,?,?) GROUP BY r,category""", MODES)
    return dict(enabled=enabled, modes=MODES, stake=STAKE, rows=[dict(r) for r in rows])
