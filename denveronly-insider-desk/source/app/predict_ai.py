"""Forward-only experiments. No trader, order credentials or real balances."""
import json

from . import db, lab_model, paper, quant

MODES = ("Classic", "Hybrid", "AI")
CATEGORIES = "cs2 dota nba tennis esports sports crypto economy politics culture other".split()
MARGIN = 0.05


def selected():
    mode = db.kv_get("predict_paper_strategy", "Hybrid")
    return mode if mode in MODES else "Hybrid"


def model_key(category):
    return "lab_model" if category == "global" else "lab_model_" + category


def estimate(x):
    category = CATEGORIES[int(x[11])]
    model = db.kv_get(model_key(category))
    if not model:
        category, model = "global", db.kv_get("lab_model")
    return lab_model.probability(model, x), category if model else None


def decide(mode, classic, probability, cost):
    if mode == "Classic":
        return classic
    if probability is None:
        return mode == "Hybrid" and classic
    return probability > cost + MARGIN and (mode == "AI" or classic)


def recent(token, price):
    # Only use a fresh recorded Lab snapshot, never substitute an estimated feature.
    if not db.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lab_s'"):
        return None, None, price
    row = db.one("SELECT x FROM lab_s WHERE tok=? AND ts>=? AND x IS NOT NULL AND y IS NULL "
                 "ORDER BY ts DESC,id DESC LIMIT 1", (token, db.now() - 120))
    if not row:
        return None, None, price
    x = json.loads(row["x"])
    p, source = estimate(x)
    return p, source, max(x[1], price) + x[9]


def consensus(s):
    from . import predict
    proven, _ = predict.proven_wallets()
    groups = [[], []]
    rows = db.all("""SELECT w,tok,sum(usd) usd FROM lab_s WHERE cond=? AND ts BETWEEN ? AND ?
                     GROUP BY w,tok""", (s["cond"], s["ts"] - 3600 * predict.cfg("window_h"), s["ts"]))
    for r in rows:
        if r["w"] in proven and r["usd"] >= predict.cfg("min_usd"):
            groups[int(r["tok"] != s["tok"])].append(dict(
                proven[r["w"]], wallet=r["w"], usd=r["usd"]))
    agree, against = groups
    ids = {a["wallet"] for a in agree}
    against = [a for a in against if a["wallet"] not in ids]
    timing = {"before": "pre", "live": "live"}.get(s["phase"])
    score = predict.score(agree, against, timing=timing, move=s["ask"] - s["px"])[0] if agree else 0
    return score, len(agree)


def observe(s, book, c, source):
    from . import predict
    # One common executable quote and one fixed-size allocation for all accounts.
    f = paper.sweep(book["asks"], True, c["stake"], min(.99, s["px"] + c["slip"]/100),
                    book["rate"], book["exp"])
    if not f["ok"] or f["usd"] < c["stake"] - 1e-6:
        return
    cost = f["usd"] / f["shares"]
    with predict.settings():
        score, voters = consensus(s)
    classic = score >= predict.cfg("min_score") and voters >= predict.cfg("min_wallets")
    for mode in MODES:
        # Missing predictions are excluded from the paired comparison.
        take = decide(mode, classic, s["p"], cost)

        if take:
            limits = db.one("""SELECT coalesce(sum(a.cost),0) tied,
                coalesce(sum(case when s.event=? then a.cost else 0 end),0) event_cost,
                coalesce(sum(case when s.w=? then a.cost else 0 end),0) wallet_cost
                FROM ai_trials a JOIN lab_s s ON a.sid=s.id
                WHERE a.mode=? AND a.cost>0 AND s.y IS NULL AND (a.source IS NULL)=?""",
                (s["event"], s["w"], mode, int(source is None)))
            take = (limits["tied"] + f["usd"] <= c["exposure"] and
                    limits["event_cost"] + f["usd"] <= c["event"] and
                    limits["wallet_cost"] + f["usd"] <= c["wallet"])
        db.run("""INSERT OR IGNORE INTO ai_trials
            (sid,mode,score,voters,source,entry,cost,qty) VALUES(?,?,?,?,?,?,?,?)""",
            (s["id"], mode, score, voters, source, cost,
             f["usd"] if take else 0, f["shares"] if take else 0))
    try:
        quant.observe(s, book, c, source, f, score, voters, classic, MARGIN)
    except Exception as exc:
        from . import lab
        lab.fail("QUANT: " + type(exc).__name__)


def summary(paired=True):
    from . import lab
    models = {}
    for category in ["global"] + CATEGORIES:
        model = db.kv_get(model_key(category))
        if model:
            models[category] = {k: model[k] for k in ("train","test","end","brier","market","baseline")}
    counts = [dict(r) for r in db.all("""SELECT category,count(*) n,count(distinct event) events
        FROM lab_s WHERE y IS NOT NULL AND x IS NOT NULL GROUP BY category""")]
    stats = [dict(r) for r in db.all("""SELECT mode,count(*) signals,
        sum(cost>0 AND y IS NULL) opened,sum(cost>0 AND y IS NOT NULL) closed,
        count(distinct case when cost>0 and y is not null then event end) events,
        sum(case when y is null then cost else 0 end) tied,
        sum(case when y is not null then cost else 0 end) spent,
        sum(case when y is not null then qty*y-cost else 0 end) pnl
        FROM ai_trials JOIN lab_s ON sid=id WHERE (source IS NOT NULL)=? GROUP BY mode""", (int(paired),))]
    recent_rows = [dict(r) for r in db.all("""SELECT ts,title,category,p,score,voters,source,entry,
        max(case when mode='Classic' then cost end) classic,
        max(case when mode='Hybrid' then cost end) hybrid,
        max(case when mode='AI' then cost end) ai
        FROM ai_trials JOIN lab_s ON sid=id WHERE sid IN
        (SELECT DISTINCT sid FROM ai_trials WHERE (source IS NOT NULL)=? ORDER BY sid DESC LIMIT 30)
        GROUP BY sid ORDER BY sid DESC""", (int(paired),))]
    return dict(report=db.kv_get("ai_report", {}), paired=paired, events=db.one("SELECT count(distinct event) n FROM lab_s WHERE y IS NOT NULL AND x IS NOT NULL")["n"], mode=selected(), enabled=lab.cfg()["enabled"], models=models, counts=counts,
                stats=stats, rows=recent_rows, feeds=lab.health["feeds"],
                extra=lab.health.get("extra", 0), categories=CATEGORIES)
