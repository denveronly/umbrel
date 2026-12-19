"""Forward-only Strategy Lab experiments. No order client or model uploads."""
import math
from collections import OrderedDict, Counter
from dataclasses import dataclass, field

from . import db

MODES = ("Classic", "Hybrid", "AI", "QUANT", "QUANT + HMM")
WARMUP = 5
GAP = 90
MAX_TOKENS = 1200
states = OrderedDict()


@dataclass
class Filter:
    stamp: float
    mid: float
    mean: float
    variance: float
    ewma: float = 0.0
    fast: float = .1
    n: int = 1

    def advance(self, stamp, mid, spread):
        # Time-normalized midpoint innovations; ignore repeated timestamps.
        dt = stamp - self.stamp
        if dt <= 0:
            return
        scale = max(.001, spread / 2)
        innovation = (mid - self.mid) / math.sqrt(max(1., dt))
        # Two-state Gaussian HMM with fixed transition probabilities, filtered
        # online (no smoothing with later observations). One step per quote.
        prior = self.fast * .85 + (1 - self.fast) * .04
        z = min(12., abs(innovation) / scale)
        odds = prior / (1 - prior) * math.exp(.5 * z*z * (1 - 1/16)) / 4
        self.fast = odds / (1 + odds)
        # Scalar random-walk Kalman filter. Noise uses the prior EWMA only.
        forecast = self.variance + (.000001 + self.ewma) * dt
        gain = forecast / (forecast + scale**2)
        self.mean += gain * (mid - self.mean)
        self.variance = (1 - gain) * forecast
        self.ewma = .9 * self.ewma + .1 * innovation**2
        self.stamp, self.mid = stamp, mid
        self.n += 1


# Stoikov-style finite horizon approximation. State = spread band and
# top-level imbalance bucket. Estimate E[delta mid] + P E[next adjustment]
# from past transitions, shrunk towards zero. Separate by token.
@dataclass
class BookState:
    bucket: int
    mid: float
    stamp: float
    transitions: dict = field(default_factory=dict)
    drift: Counter = field(default_factory=Counter)

    def update(self, bucket, mid, stamp):
        if stamp > self.stamp:
            self.transitions.setdefault(self.bucket, Counter())[bucket] += 1
            self.drift[self.bucket] += mid - self.mid
            self.bucket, self.mid, self.stamp = bucket, mid, stamp

    def price(self, spread, imbalance):
        seen = sum(self.transitions.get(self.bucket, {}).values())
        if seen < 12:
            return self.mid + spread * imbalance / 2, "weighted"
        values = {}
        for _ in range(3):
            values = {k: (self.drift[k] + sum(n * values.get(j, 0) for j, n in row.items()))
                      / (sum(row.values()) + 5) for k, row in self.transitions.items()}
        return self.mid + max(-spread/2, min(spread/2, values[self.bucket])), "transition"


def init():
    states.clear()
    db.conn().executescript("""
    CREATE INDEX IF NOT EXISTS lab_event_idx ON lab_s(event,id);
    CREATE TABLE IF NOT EXISTS quant_samples(
        sid INTEGER PRIMARY KEY, status TEXT NOT NULL, source TEXT, entry REAL,
        mid REAL, micro REAL, method TEXT, imbalance REAL, sigma REAL,
        smooth REAL, fast REAL, ticks INTEGER, edge REAL, score INTEGER, voters INTEGER);
    CREATE TABLE IF NOT EXISTS quant_trials(
        sid INTEGER, mode TEXT, cost REAL, qty REAL, reason TEXT, settled INTEGER DEFAULT 0, PRIMARY KEY(sid,mode));
    CREATE INDEX IF NOT EXISTS quant_bets ON quant_trials(mode,sid) WHERE cost>0;
    CREATE INDEX IF NOT EXISTS quant_open ON quant_trials(mode,sid) WHERE cost>0 AND settled=0;
    CREATE TRIGGER IF NOT EXISTS quant_settle AFTER UPDATE OF y ON lab_s
    WHEN NEW.y IS NOT NULL BEGIN
        UPDATE quant_trials SET settled=1 WHERE sid=NEW.id;
    END;
    """)
    if not db.kv_get("quant_start"):
        db.kv_set("quant_start", dict(ts=db.now(), sid=db.one("SELECT coalesce(max(id),0) n FROM lab_s")["n"]))


def level_size(levels, price):
    return sum(float(r["size"]) for r in levels if float(r["price"]) == price)


def tick(tok, stamp, bid, ask, book=None):
    """Use exchange time. Top-only messages can update filters but never invent depth."""
    if not (math.isfinite(stamp) and 0 < bid < ask < 1):
        return None
    old = states.get(tok)
    if old and stamp < old[0].stamp:
        return None
    mid, spread = (bid + ask) / 2, ask - bid
    if old and stamp - old[0].stamp <= GAP:
        filt, chain = old
        if stamp == filt.stamp and mid != filt.mid:
            return None
        filt.advance(stamp, mid, spread)
    else:
        filt, chain = Filter(stamp, mid, mid, (spread/2)**2), None
    states[tok] = filt, chain
    states.move_to_end(tok)
    if len(states) > MAX_TOKENS:
        states.popitem(last=False)
    if not book:
        return None
    b, a = level_size(book["bids"], bid), level_size(book["asks"], ask)
    if not (min(b,a) > 0 and math.isfinite(b+a)):
        return None
    imbalance = (b-a)/(b+a)
    bucket = int(spread > .0100001)*5 + min(4, int((imbalance+1)*2.5))
    if chain is None or stamp - chain.stamp > GAP:
        chain = BookState(bucket, mid, stamp)
        states[tok] = filt, chain
    elif stamp == chain.stamp and bucket != chain.bucket:
        return None
    else:
        chain.update(bucket, mid, stamp)
    micro, method = chain.price(spread, imbalance)
    return dict(mid=mid, micro=micro, method=method, imbalance=imbalance,
                sigma=math.sqrt(filt.ewma), smooth=filt.mean, fast=filt.fast, ticks=filt.n)


def record_tick(tok, book, bid, ask):
    try:
        stamp = float(book["timestamp"]) / 1000
        if not 0 <= db.now() + 1 - stamp <= 31:
            return None
        return tick(tok, stamp, bid, ask, book if "bids" in book and "asks" in book else None)
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return None


def decision(q, hmm, margin):
    # Keep the CatBoost outcome probability separate from short-term prices.
    if q["edge"] <= margin + q["sigma"]:
        return "edge"
    if q["micro"] <= q["mid"] + 1e-10:
        return "book"
    if q["mid"] - q["smooth"] > max(.005, q["sigma"]):
        return "jump"
    if hmm and q["fast"] >= .6:
        return "fast"
    return "buy"


def observe(s, book, c, source, fill, score, voters, classic, margin):
    start = db.kv_get("quant_start")
    if not start or db.one("SELECT 1 FROM lab_s WHERE event=? AND id<=? LIMIT 1",
                           (s["event"], start["sid"])):
        return
    data = record_tick(s["tok"], book, s["bid"], s["ask"])
    entry = fill["usd"] / fill["shares"]
    p = s["p"]
    edge = p - entry if p is not None else None
    status = ("model" if edge is None else "quote" if not data else
              "warmup" if data["ticks"] < WARMUP else "ready")
    row = dict(sid=s["id"], status=status, source=source, entry=entry, score=score,
               voters=voters, edge=edge, **(data or {}))
    conn = db.conn()
    conn.execute("SAVEPOINT quant_write")
    try:
        added = conn.execute(f"INSERT OR IGNORE INTO quant_samples({','.join(row)}) "
                             f"VALUES({','.join('?' for _ in row)})", tuple(row.values()))
        if added.rowcount and status == "ready":
            allocate(s, c, row, fill, classic, margin)
    except Exception:
        conn.execute("ROLLBACK TO quant_write")
        raise
    finally:
        conn.execute("RELEASE quant_write")


def allocate(s, c, q, fill, classic, margin):
    ai = "buy" if s["p"] > q["entry"] + margin else "edge"
    choices = ("buy" if classic else "score", ai if classic else "score", ai,
               decision(q, False, margin), decision(q, True, margin))
    limits = {r["mode"]: r for r in db.all("""
        SELECT mode,sum(cost) tied,sum(case when event=? then cost else 0 end) ev,
        sum(case when w=? then cost else 0 end) wallet
        FROM quant_trials JOIN lab_s ON sid=id WHERE cost>0 AND settled=0 AND y IS NULL GROUP BY mode
    """, (s["event"], s["w"]))}
    for mode, reason in zip(MODES, choices):
        used = limits.get(mode, {})
        if reason == "buy" and any((used[k] if used else 0) + fill["usd"] > c[cap] + 1e-7
                                   for k, cap in (("tied","exposure"),("ev","event"),("wallet","wallet"))):
            reason = "limit"
        take = reason == "buy"
        db.run("INSERT INTO quant_trials(sid,mode,cost,qty,reason) VALUES(?,?,?,?,?)",
               (s["id"], mode, fill["usd"] if take else 0, fill["shares"] if take else 0, reason))


OUTCOMES = {"all": "1", "open": "s.y IS NULL", "won": "s.y=1", "lost": "s.y=0"}
PAGE_SIZE = 25


def history(mode, outcome, before):
    # Use signal IDs as cursors so new entries cannot shift older pages.
    rows = [dict(r) for r in db.all(f"""
        SELECT t.sid,s.ts,s.title,s.category,s.y,s.finished,s.p,q.source,q.entry,
               t.cost,t.qty,t.qty*s.y AS payout,t.qty*s.y-t.cost AS pnl
        FROM quant_trials t JOIN lab_s s ON s.id=t.sid JOIN quant_samples q ON q.sid=t.sid
        WHERE t.mode=? AND t.cost>0 AND {OUTCOMES[outcome]} AND t.sid<?
        ORDER BY t.sid DESC LIMIT ?""", (mode, before or 2**63-1, PAGE_SIZE+1))]
    return dict(rows=rows[:PAGE_SIZE], more=len(rows)>PAGE_SIZE)


def drawdowns():
    # Net simultaneous settlements before updating the realized profit peak.
    curves = {}
    for r in db.conn().execute("""
        SELECT mode,finished,sum(qty*y-cost) change
        FROM quant_trials JOIN lab_s ON sid=id
        WHERE cost>0 AND y IS NOT NULL GROUP BY mode,finished ORDER BY mode,finished
    """):
        total, peak, worst = curves.get(r["mode"], (0, 0, 0))
        total += r["change"]
        curves[r["mode"]] = total, max(peak, total), max(worst, peak-total)
    return {mode: values[2] for mode, values in curves.items()}


def report():
    from . import lab
    counts = {r["status"]: r["n"] for r in db.all("SELECT status,count(*) n FROM quant_samples GROUP BY status")}
    stats = [dict(r) for r in db.all("""
        SELECT mode, count(*) bets, sum(y IS NULL) opened, sum(y IS NOT NULL) closed,
        count(distinct case when y IS NOT NULL then event end) events,
        sum(case when y IS NULL then cost else 0 end) tied,
        sum(case when y IS NOT NULL then cost else 0 end) spent,
        sum(case when y IS NOT NULL then qty*y-cost else 0 end) pnl,
        coalesce(sum(y=1),0) wins FROM quant_trials JOIN lab_s ON sid=id WHERE cost>0 GROUP BY mode""")]
    drops = drawdowns()
    now = db.now()
    for r in stats:
        positions = db.all("""
            SELECT tok,qty,cost,finished AS closed FROM quant_trials JOIN lab_s ON sid=id
            WHERE mode=? AND cost>0 AND settled=0 AND y IS NULL""", (r["mode"],))
        marked, oldest, unrealized = lab.valuation(positions, now)
        r.update(losses=r["closed"]-(r["wins"] or 0), drawdown=drops.get(r["mode"]),
                 marked=marked, oldest=oldest,
                 value=None if unrealized is None else r["tied"]+unrealized)
    rows = [dict(r) for r in db.all("""
        SELECT q.*,s.ts,s.title,s.category,s.p,s.y,t.reason,h.reason hmm,c.reason classic,b.reason hybrid,a.reason ai
        FROM quant_samples q JOIN lab_s s ON s.id=q.sid
        LEFT JOIN quant_trials t ON t.sid=q.sid AND t.mode='QUANT'
        LEFT JOIN quant_trials h ON h.sid=q.sid AND h.mode='QUANT + HMM'
        LEFT JOIN quant_trials c ON c.sid=q.sid AND c.mode='Classic'
        LEFT JOIN quant_trials b ON b.sid=q.sid AND b.mode='Hybrid'
        LEFT JOIN quant_trials a ON a.sid=q.sid AND a.mode='AI'
        ORDER BY q.sid DESC LIMIT 40""")]
    return dict(start=db.kv_get("quant_start"), enabled=lab.cfg()["enabled"], modes=MODES,
                counts=counts, stats=stats, rows=rows, warmup=WARMUP)
