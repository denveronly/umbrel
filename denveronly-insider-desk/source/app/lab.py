"""Независимый бумажный эксперимент. Нет доступа к торговому клиенту или ключам."""

import asyncio, hashlib, json, math, re, secrets, statistics
from collections import defaultdict
from pathlib import Path
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from . import db, copytrade as ct, paper, predict, wallets, net, lab_model
from .bots import whales
from . import predict_ai, quant, trials

api = APIRouter()
RULES = dict(
    A="Все входы · 15 мин",
    B="Размер ≥ 3 медиан",
    C="До матча",
    D="Во время матча",
    E="Первый вход",
    F="Повторный вход",
    G="От 2 адресов",
    H="От 3 адресов",
    I="Ждать цену кита",
    J="До расчёта",
    K="Выход по продаже кита",
    L="Выход через 5 мин",
    M="Бонус за повторы",
    N="Откат на 2¢",
    O="Сильная категория",
    P="Модель · запас 5 п.п.",
    Q="Узкий спред и гибкий допуск",
    R="Совпадение разных историй",
    S="Спред ≤ 1¢ · расчёт",
    T="Спред ≤ 1¢ · продажа кита",
    U="До матча · расчёт",
    V="В игре · расчёт",
    W="Размер ≥ 3 медиан · расчёт",
    X="Повтор за 6 ч · расчёт",
    Y="≥ 2 адресов за 120 с · расчёт",
    Z="Не дороже кита · расчёт",
)
DEFAULT = dict(
    enabled=False,
    auto=False,
    profit_extra=20,
    count=20,
    addresses="",
    stake=5,
    event=20,
    wallet=50,
    exposure=200,
    dayloss=30,
    drawdown=100,
    slip=2,
    maxage=60,
)
LIMITS = dict(
    count=(1, 200),
    profit_extra=(0, 50),
    stake=(1, 50),
    event=(1, 1000),
    wallet=(1, 1000),
    exposure=(1, 1000),
    dayloss=(1, 1000),
    drawdown=(1, 1000),
    slip=(0, 10),
    maxage=(5, 180),
)
HORIZONS = [1, 5, 15, 30, 60, 300, 900]
CATEGORIES = predict_ai.CATEGORIES
top = {}
books = {}
pages = {}
diagnostics = {}
HOLD = frozenset("JKPSTUVWXYZ").union(trials.MODES)
health = dict(ws="—", feeds=0, errors=0, last=0, message="")


def cfg():
    return DEFAULT | db.kv_get("lab_cfg", {})


def init():
    books.clear()
    pages.clear()
    diagnostics.clear()
    db.conn().executescript("""
 CREATE TABLE IF NOT EXISTS lab_s(id INTEGER PRIMARY KEY,uid TEXT UNIQUE,ts INTEGER,src INTEGER,w TEXT,tok TEXT,cond TEXT,event TEXT,title TEXT,category TEXT,phase TEXT,px REAL,usd REAL,ask REAL,bid REAL,x TEXT,p REAL,y INTEGER,finished INTEGER,marks TEXT DEFAULT '{}',note TEXT);
 CREATE INDEX IF NOT EXISTS lab_condition_time ON lab_s(cond,ts);
 CREATE INDEX IF NOT EXISTS lab_time ON lab_s(ts);
 CREATE INDEX IF NOT EXISTS lab_source ON lab_s(w,tok,ts);
 CREATE INDEX IF NOT EXISTS lab_specialist ON lab_s(w,category,event,id);
 CREATE INDEX IF NOT EXISTS lab_token ON lab_s(tok,ts);
 CREATE TABLE IF NOT EXISTS lab_p(sid INTEGER,r TEXT,cost REAL,qty REAL,opened INTEGER,closed INTEGER,net REAL,why TEXT,PRIMARY KEY(sid,r));
 CREATE INDEX IF NOT EXISTS lab_active ON lab_p(closed,r);
 CREATE INDEX IF NOT EXISTS lab_rule ON lab_p(r,closed);
 CREATE TABLE IF NOT EXISTS lab_cash(r TEXT PRIMARY KEY,gain REAL,peak REAL);
 CREATE TRIGGER IF NOT EXISTS lab_close AFTER UPDATE OF closed ON lab_p
 WHEN OLD.closed IS NULL AND NEW.closed IS NOT NULL
 BEGIN
 INSERT INTO lab_cash VALUES(NEW.r,NEW.net,max(0,NEW.net))
 ON CONFLICT(r) DO UPDATE SET peak=max(peak,gain+NEW.net),gain=gain+NEW.net;
 END;
 CREATE TABLE IF NOT EXISTS lab_seen(uid TEXT PRIMARY KEY,ts INTEGER);
 """)
    quant.init()


def category(t):
    text = (t["title"] + " " + t.get("event_slug", "")).lower()
    for k, rx in [
        ("cs2", r"counter.strike|cs.?2|csgo"),
        ("dota", "dota"),
        ("nba", r"\bnba\b"),
        ("tennis", r"tennis|\batp\b|\bwta\b"),
    ]:
        if re.search(rx, text):
            return k
    return wallets.category(t["title"], t.get("event_slug", ""))


def active():
    return [
        dict(r)
        for r in db.all(
            "SELECT p.*,s.event,s.w,s.tok,s.px,s.ts,s.cond,s.category,s.y FROM lab_p p JOIN lab_s s ON p.sid=s.id WHERE closed IS NULL"
        )
    ]


def risk(rule, s, c, cost):
    # У каждого правила одинаковый отдельный банк. Лимиты не суммируют взаимоисключающие эксперименты.
    day = db.now() // 86400 * 86400
    # Не суммируем всю историю в цикле при каждом новом сигнале.
    total = db.one("SELECT gain,peak FROM lab_cash WHERE r=?", (rule,))
    gain, peak = (total["gain"], total["peak"]) if total else (0.0, 0.0)
    today = db.one(
        "SELECT coalesce(sum(net),0) n FROM lab_p WHERE r=? AND closed>=?", (rule, day)
    )["n"]
    a = db.one(
        """SELECT coalesce(sum(cost),0) used,
        coalesce(sum(case when s.event=? then cost else 0 end),0) ev,
        coalesce(sum(case when s.w=? then cost else 0 end),0) whale
        FROM lab_p p JOIN lab_s s ON s.id=p.sid WHERE r=? AND closed IS NULL""",
        (s["event"], s["w"], rule),
    )
    return (
        today > -c["dayloss"]
        and peak - gain < c["drawdown"]
        and a["used"] + cost <= min(c["exposure"], 1000 + gain) + 1e-7
        and a["ev"] + cost <= c["event"] + 1e-7
        and a["whale"] + cost <= c["wallet"] + 1e-7
    )


def close(row, amount, why):
    db.run(
        "UPDATE lab_p SET closed=?,net=?,why=? WHERE sid=? AND r=? AND closed IS NULL",
        (db.now(), amount - row["cost"], why, row["sid"], row["r"]),
    )


def enter(s, rule, book, c, amount, bound):
    if not db.one("SELECT 1 FROM lab_s WHERE id=? AND y IS NULL", (s["id"],)):
        return False
    f = paper.sweep(
        book["asks"], True, amount, min(0.99, bound), book["rate"], book["exp"]
    )
    if not f["ok"] or f["usd"] < 1 or not risk(rule, s, c, f["usd"]):
        return False
    db.run(
        "INSERT OR IGNORE INTO lab_p(sid,r,cost,qty,opened) VALUES(?,?,?,?,?)",
        (s["id"], rule, f["usd"], f["shares"], db.now()),
    )
    return True


def choices(s, x):
    _, ask, _, _, rel, n, _, repeat, _, fee, _, _ = x
    rules = list("AJKLM")
    if rel >= 3:
        rules.append("B")
    if s["phase"] == "before":
        rules.append("C")
    if s["phase"] == "live":
        rules.append("D")
    rules.append("F" if repeat else "E")
    if n >= 2:
        rules.append("G")
    if n >= 3:
        rules.append("H")
    old = db.one(
        "SELECT count(distinct event) n,sum(net) pnl FROM lab_p p JOIN lab_s s ON p.sid=s.id WHERE r='A' AND w=? AND category=? AND closed BETWEEN ? AND ?",
        (s["w"], s["category"], s["ts"] - 30 * 86400, s["ts"] - 1),
    )
    if old["n"] >= 20 and old["pnl"] > 0:
        rules.append("O")
    if s["p"] is not None and s["p"] > ask + fee + 0.05:
        rules.append("P")
    # Matched entry filters with settlement instead of the 15-minute exit.
    for base, twin in zip("CDBFG", "UVWXY"):
        if base in rules:
            rules.append(twin)
    return rules


async def quote(tok, cond):
    async def get(path, **kwargs):
        return (await net.get(paper.HOST + path, retries=0, **kwargs)).json()

    if not re.fullmatch(r"0x[0-9a-f]{64}", cond):
        raise ValueError("condition")
    b, meta = await asyncio.wait_for(
        asyncio.gather(
            get("/book", params={"token_id": tok}), get("/clob-markets/" + cond)
        ),
        7,
    )
    if (
        str(b["asset_id"]) != tok
        or b["market"].lower() != cond
        or abs(db.now() - float(b["timestamp"]) / 1000) > 30
        or not ("t" in meta or "fd" in meta)
    ):
        raise ValueError("book")
    fd = meta.get("fd") or {"r": 0, "e": 0}
    b.update(
        rate=float(fd["r"]),
        exp=float(fd["e"]),
        ask=min((float(a["price"]) for a in b["asks"]), default=None),
        bid=max((float(a["price"]) for a in b["bids"]), default=None),
    )
    stamp = float(b["timestamp"]) / 1000
    if math.isfinite(stamp):
        books[tok] = (stamp, b)
        if b["bid"] and b["ask"]:
            quant.record_tick(tok, b, b["bid"], b["ask"])
    return b


def diverse_pair(voters, tok, now):
    # Сходство прошлых исходов — прокси, а не доказательство разных владельцев.
    history = []
    for w in sorted(voters)[:20]:
        items = {
            r["tok"]
            for r in db.all(
                "SELECT DISTINCT tok FROM lab_s WHERE w=? AND ts BETWEEN ? AND ? AND tok<>? ORDER BY ts DESC LIMIT 100",
                (w, now - 30 * 86400, now - 121, tok),
            )
        }
        if len(items) < 10:
            continue
        if any(
            len(items & other) / min(len(items), len(other)) < 0.5 for other in history
        ):
            return True
        history.append(items)
    return False


def signal(t, b, c):
    now = db.now()
    w, tok, cond = t["wallet"], t["token_id"], t["condition_id"].lower()
    if now - t["ts"] > c["maxage"] or now < t["ts"]:
        return
    prev = db.all(
        "SELECT usd,tok,ts FROM lab_s WHERE w=? ORDER BY id DESC LIMIT 100", (w,)
    )
    rel = (
        t["usd"] / statistics.median([v["usd"] for v in prev]) if len(prev) >= 10 else 0
    )
    reps = db.all(
        "SELECT ts FROM lab_s WHERE w=? AND tok=? AND ts>?", (w, tok, now - 21600)
    )
    voters = {
        v["w"]
        for v in db.all(
            "SELECT DISTINCT w FROM lab_s WHERE tok=? AND ts>=?", (tok, now - 120)
        )
    } | {w}
    tm = ct._times(cond)
    phase = ct.phase(t["ts"], tm["start_ts"], tm["start_kind"])
    cat = category(t)
    ask, bid = b.get("ask"), b.get("bid")
    s = dict(
        uid=t["uid"],
        ts=now,
        src=t["ts"],
        w=w,
        tok=tok,
        cond=cond,
        event=t.get("event_slug") or cond,
        title=t["title"] + " · " + str(t["outcome"]),
        category=cat,
        phase=phase,
        px=t["price"],
        usd=t["usd"],
        ask=ask,
        bid=bid,
        x=None,
        p=None,
        note="Нет свежего стакана",
    )
    if ask and bid and 0 < bid <= ask < 1:
        fee = b["rate"] * (ask * (1 - ask)) ** b["exp"]
        x = [
            t["price"],
            ask,
            ask - bid,
            math.log1p(t["usd"]),
            min(rel, 100),
            len(voters),
            now - t["ts"],
            len(reps),
            {"live": 1, "before": -1}.get(phase, 0),
            fee,
            math.log1p(
                sum(
                    float(a["size"])
                    for a in b["asks"]
                    if float(a["price"]) <= ask + 0.01
                )
            ),
            CATEGORIES.index(cat) if cat in CATEGORIES else 10,
        ]
        if not all(map(math.isfinite, x)):
            return
        probability, source = predict_ai.estimate(x)
        s.update(x=json.dumps(x), p=probability, note="")
    if db.one("SELECT id FROM lab_s WHERE uid=?", (s["uid"],)):
        return
    s["id"] = db.run(
        f"INSERT INTO lab_s({','.join(s)}) VALUES({','.join('?'*len(s))})",
        tuple(s.values()),
    )
    if not s["x"]:
        return
    try:
        predict_ai.observe(s, b, c, source)
    except Exception as exc:
        fail("PredictBOT AI: " + type(exc).__name__)
    try:
        trials.observe(s, b, c, ct.phase(now, tm["start_ts"], tm["start_kind"]))
    except Exception as exc:
        fail("Paper trials: " + type(exc).__name__)
    bound = s["px"] + c["slip"] / 100
    rules = choices(s, x)
    if ask - bid <= 0.01000001:
        rules.extend("QST")
    if len(voters) >= 2 and diverse_pair(voters, tok, now):
        rules.append("R")
    if ask <= s["px"]:
        rules.extend("IZ")
    if ask <= s["px"] - 0.02:
        rules.append("N")
    minutes = len(
        {z["ts"] // 60 for z in reps if z["ts"] >= (tm["start_ts"] or 0)} | {now // 60}
    )
    for rule in rules:
        bonus = (
            sum(minutes > v for v in (4, 6, 8))
            if rule == "M" and phase == "live"
            else 0
        )
        ceiling = bound
        if rule == "Q":
            ceiling = min(bound, s["px"] + min(s["px"] * 0.03, (1 - s["px"]) * 0.1))
        if rule == "P":
            ceiling = min(bound, s["p"] - 0.05 - fee)
        enter(
            s,
            rule,
            b,
            c,
            c["stake"] + bonus,
            s["px"] - (0.02 if rule == "N" else 0) if rule in ("I", "N", "Z") else ceiling,
        )
    if not db.one("SELECT sid FROM lab_p WHERE sid=? AND r='A'", (s["id"],)):
        db.run(
            "UPDATE lab_s SET note=? WHERE id=?",
            ("Цена выше лимита" if ask > bound else "Лимит риска или глубина", s["id"]),
        )


async def on_sale(w, tok, cond, ts):
    rows = db.all(
        "SELECT p.* FROM lab_p p JOIN lab_s s ON p.sid=s.id WHERE r IN ('K','T') AND closed IS NULL AND w=? AND tok=? AND s.src<=?",
        (w, tok, ts),
    )
    if rows:
        book = await quote(tok, cond)
        for rule in ("K", "T"):
            positions = [r for r in rows if r["r"] == rule]
            if positions:
                await exit_book(positions, book, "sell")


async def exit_book(rows, b, why):
    qty = sum(r["qty"] for r in rows)
    f = paper.sweep(b["bids"], False, qty, 0.001, b["rate"], b["exp"])
    if f["ok"] and f["shares"] >= qty - 1e-6:
        for row in rows:
            close(row, f["usd"] * row["qty"] / qty, why)


async def fetch_sources(c):
    manual = re.findall(r"0x[0-9a-fA-F]{40}", c["addresses"])
    addresses = [v.lower() for v in manual]
    for n in ct.bots():
        with ct.use(n):
            addresses.extend(w for _, w in ct.follow_list())
    extra = c.get("profit_extra", 0) if c["enabled"] else 0
    if c["auto"] or extra:
        if db.now() >= db.kv_get("lab_board_next", 0):
            db.kv_set("lab_board_next", db.now() + 600)
            boards = []

            found = []
            for cat, period in predict.POOL_BOARDS:
                try:
                    data = await whales._api(
                        "/v2/leaderboard",
                        "/v1/leaderboard",
                        dict(category=cat, timePeriod=period, orderBy="PNL", limit=50),
                    )
                    leaders = [a for a in map(whales.norm_leader, data) if a]
                    found.extend(a["wallet"] for a in leaders)
                    boards.append([a["wallet"] for a in sorted(leaders, key=lambda a: -a["pnl"])
                                   if math.isfinite(a["pnl"]) and a["pnl"] > 0])
                except Exception:
                    fail("Рейтинг недоступен")
            if found:
                db.kv_set("lab_board", list(dict.fromkeys(found)))
                db.kv_set("lab_board_next", db.now() + 21600)
                db.kv_set("lab_board_ts", db.now())
                db.kv_set("lab_profit", profit_pool(boards))
        if c["auto"]:
            addresses.extend(db.kv_get("lab_board", []))
    base = list(dict.fromkeys(w.lower() for w in addresses))[: c["count"]]
    if extra:
        pool = db.kv_get("lab_profit", [])
        added = [w for w in pool if w not in base][:min(extra, 200-len(base))]
    else:
        added = []
    health["extra"] = len(added)
    return base + added


def profit_pool(boards):
    # Round-robin across leaderboards. Never add addresses to a real bot.
    from itertools import zip_longest
    ordered = list(dict.fromkeys(w for group in zip_longest(*boards) for w in group if w))
    proven = {r["w"] for r in db.all("""SELECT w FROM lab_p JOIN lab_s ON sid=id
        WHERE r='A' AND closed>=? GROUP BY w HAVING count(distinct event)>=20 AND sum(net)>0""",
        (db.now()-30*86400,))}
    return sorted(ordered, key=lambda w: w not in proven)


def fail(msg):
    health["errors"] += 1
    health["message"] = msg


def read_page(w, rows, now, maxage):
    info = diagnostics.setdefault(w, dict(full=0, gaps=0, errors=0, offline=False))
    if isinstance(rows, BaseException):
        info["errors"] += 1
        info["offline"] = True
        fail("Ошибка ленты")
        return []
    info["offline"] = False
    valid = [t for t in rows if t["wallet"] == w]
    ids = {t["uid"] for t in valid}
    prev = pages.get(w)
    if len(valid) >= 100 and ids != prev:
        info["full"] += 1
        if prev and ids.isdisjoint(prev) and min(t["ts"] for t in valid) >= now - maxage:
            info["gaps"] += 1
    if ids:
        pages[w] = ids
    key = "lab_start_" + w
    first = not db.kv_get(key)
    events = []
    for t in valid:
        if not now - maxage <= t["ts"] <= now:
            continue
        if db.one("SELECT 1 FROM lab_seen WHERE uid=?", (t["uid"],)):
            continue
        db.run("INSERT OR IGNORE INTO lab_seen VALUES(?,?)", (t["uid"], now))
        if not first:
            events.append(t)
    if first:
        db.kv_set(key, 1)
    return events


async def scan():
    while True:
        try:
            c = cfg()
            if c["enabled"]:
                addresses = await fetch_sources(c)
                health["feeds"] = len(addresses)
                if addresses and health["message"].startswith("Добавьте"):
                    health["message"] = ""
                if not addresses:
                    health["message"] = "Добавьте адреса или включите рейтинг"
                for i in range(0, len(addresses), 6):
                    if cfg() != c:
                        break
                    batch = addresses[i : i + 6]
                    results = await asyncio.gather(
                        *(ct._read_feed(w) for w in batch), return_exceptions=True
                    )
                    events = []
                    for w, rows in zip(batch, results):
                        events.extend(read_page(w, rows, db.now(), c["maxage"]))
                    if events:
                        try:
                            await asyncio.wait_for(
                                whales._lookup_times(
                                    list({e["condition_id"].lower() for e in events})
                                ),
                                4,
                            )
                        except Exception:
                            pass
                    for t in ct.merge(events):
                        if cfg() != c:
                            break
                        try:
                            if t["side"] == "SELL":
                                await on_sale(
                                    t["wallet"],
                                    t["token_id"],
                                    t["condition_id"].lower(),
                                    t["ts"],
                                )
                            else:
                                try:
                                    b = await quote(
                                        t["token_id"], t["condition_id"].lower()
                                    )
                                except Exception:
                                    b = {}
                                    fail("Нет свежего стакана")
                                if cfg() == c:
                                    signal(t, b, c)
                        except Exception as exc:
                            fail(type(exc).__name__)
                db.run("DELETE FROM lab_seen WHERE ts<?", (db.now() - 86400,))
                health["last"] = db.now()
        except Exception as exc:
            fail(type(exc).__name__)
        await asyncio.sleep(6)


def recent():
    return [
        dict(r)
        for r in db.all(
            "SELECT * FROM lab_s WHERE ts>=? AND y IS NULL ORDER BY id DESC LIMIT 600",
            (db.now() - 920,),
        )
    ]


async def stream():
    import websockets

    while True:
        try:
            tokens = {r["tok"] for r in recent()} if cfg()["enabled"] else set()
            if not tokens:
                health["ws"] = "Ожидание"
                await asyncio.sleep(2)
                continue
            async with websockets.connect(
                "wss://ws-subscriptions-clob.polymarket.com/ws/market",
                open_timeout=8,
                close_timeout=2,
            ) as ws:
                await ws.send(
                    json.dumps(
                        dict(
                            type="market",
                            assets_ids=list(tokens),
                            custom_feature_enabled=True,
                        )
                    )
                )
                health["ws"] = "Подключён"
                ping = check = db.now()
                while True:
                    if db.now() - check >= 2:
                        if not cfg()["enabled"]:
                            break
                        new = {r["tok"] for r in recent()}
                        if not new:
                            break
                        for op, ids in [
                            ("subscribe", new - tokens),
                            ("unsubscribe", tokens - new),
                        ]:
                            if ids:
                                await ws.send(
                                    json.dumps(
                                        dict(
                                            operation=op,
                                            assets_ids=list(ids),
                                            custom_feature_enabled=True,
                                        )
                                    )
                                )
                        tokens = new
                        check = db.now()
                    if db.now() - ping >= 9:
                        await ws.send("PING")
                        ping = db.now()
                    try:
                        msg = await asyncio.wait_for(ws.recv(), 1)
                    except asyncio.TimeoutError:
                        continue
                    if msg in ("PONG", "pong"):
                        continue
                    events = json.loads(msg)
                    for e in events if isinstance(events, list) else [events]:
                        tok = e.get("asset_id")
                        if tok not in tokens:
                            continue
                        if e.get("event_type") == "book":
                            bid = max((float(a["price"]) for a in e["bids"]), default=0)
                            ask = min((float(a["price"]) for a in e["asks"]), default=1)
                        elif e.get("event_type") == "best_bid_ask":
                            bid = float(e.get("best_bid") or 0)
                            ask = float(e.get("best_ask") or 1)
                        else:
                            continue
                        if 0 < bid <= ask < 1:
                            top[tok] = (db.now(), bid, ask)
                            quant.record_tick(tok, e, bid, ask)
        except Exception as exc:
            health["ws"] = "Повтор подключения · " + type(exc).__name__
            await asyncio.sleep(8)


async def track():
    while True:
        try:
            if cfg()["enabled"]:
                for r in recent():
                    price = top.get(r["tok"])
                    if not price or price[0] < r["ts"] or db.now() - price[0] > 10:
                        continue
                    marks = json.loads(r["marks"])
                    for h in HORIZONS:
                        if str(h) not in marks and h <= price[0] - r["ts"] <= h + max(
                            2, h * 0.1
                        ):
                            marks[str(h)] = [price[0] - r["ts"], price[1], price[2]]
                            db.run(
                                "UPDATE lab_s SET marks=? WHERE id=?",
                                (json.dumps(marks), r["id"]),
                            )
                for tok in list(top):
                    if db.now() - top[tok][0] > 920:
                        top.pop(tok, None)
        except Exception as exc:
            fail(type(exc).__name__)
        await asyncio.sleep(0.5)


async def delayed():
    while True:
        try:
            c = cfg()
            if c["enabled"]:
                waiting = db.all(
                    """SELECT s.* FROM lab_s s WHERE ts>=? AND x IS NOT NULL AND y IS NULL AND
       (SELECT count(*) FROM lab_p WHERE sid=s.id AND r IN ('I','N'))<2 ORDER BY id DESC LIMIT 40""",
                    (db.now() - 60,),
                )
                waitbooks = {}
                for r in waiting:
                    if cfg() != c:
                        break
                    q = top.get(r["tok"])
                    if q and db.now() - q[0] < 5 and q[2] > r["px"]:
                        continue
                    try:
                        if r["tok"] not in waitbooks:
                            waitbooks[r["tok"]] = await quote(r["tok"], r["cond"])
                        b = waitbooks[r["tok"]]
                    except Exception:
                        continue
                    if db.now() - r["ts"] > 60 or cfg() != c:
                        continue
                    for rule, diff in [("I", 0), ("N", 0.02)]:
                        if r["px"] > diff:
                            enter(r, rule, b, c, c["stake"], r["px"] - diff)
                groups = defaultdict(list)
                for r in active():
                    if r["r"] in HOLD:
                        continue
                    if db.now() - r["opened"] >= (300 if r["r"] == "L" else 900):
                        groups[r["tok"], r["r"]].append(r)
                books = {}
                for (tok, rule), rows in groups.items():
                    if cfg() != c:
                        break
                    try:
                        if tok not in books:
                            books[tok] = await quote(tok, rows[0]["cond"])
                        await exit_book(rows, books[tok], "timer")
                    except Exception:
                        fail("Нет котировки для выхода по времени")
        except Exception as exc:
            fail(type(exc).__name__)
        await asyncio.sleep(6)


def resolve(markets):
    for cond, m in markets.items():
        if (
            not m.get("closed")
            or str(m.get("umaResolutionStatus") or "resolved").lower() != "resolved"
        ):
            continue
        for side in predict.sides(m):
            px = side["price"]
            if px not in (0, 1):
                continue
            for s in db.all(
                "SELECT id FROM lab_s WHERE cond=? AND tok=? AND y IS NULL",
                (cond, side["token_id"]),
            ):
                for row in db.all(
                    "SELECT * FROM lab_p WHERE sid=? AND closed IS NULL", (s["id"],)
                ):
                    close(row, row["qty"] * px, "settled")
                db.run(
                    "UPDATE lab_s SET y=?,finished=? WHERE id=?",
                    (int(px), db.now(), s["id"]),
                )


async def settlements():
    offset = 0
    while True:
        try:
            if cfg()["enabled"]:
                conds = [
                    r["cond"]
                    for r in db.all(
                        "SELECT DISTINCT cond FROM lab_s WHERE y IS NULL ORDER BY cond LIMIT 100 OFFSET ?",
                        (offset,),
                    )
                ]
                offset = offset + 100 if len(conds) == 100 else 0
                if conds:
                    resolve(await predict.markets(conds, True))
        except Exception as exc:
            fail(type(exc).__name__)
        await asyncio.sleep(90)


async def refresh_books():
    # Limit additional traffic and reuse quotes from signal/exit processing.
    last = {}
    while True:
        await asyncio.sleep(2)
        try:
            now = db.now()
            for tok, (stamp, _) in list(books.items()):
                if now - stamp > 30:
                    del books[tok]
            if not cfg()["enabled"]:
                continue
            tokens = {r["tok"]: r["cond"] for r in db.all(
                """SELECT tok,cond FROM lab_p JOIN lab_s ON sid=id WHERE closed IS NULL
                UNION SELECT tok,cond FROM quant_trials JOIN lab_s ON sid=id
                WHERE cost>0 AND settled=0 AND y IS NULL"""
            )}
            last = {k: v for k, v in last.items() if k in tokens}
            due = [k for k in tokens if now - books.get(k, (0,))[0] >= 20
                   and now - last.get(k, 0) >= 15]
            if due:
                # Share the 30-second freshness window across Lab and QUANT.
                batch = sorted(due, key=lambda k: last.get(k, 0))[:4]
                last.update(dict.fromkeys(batch, now))
                results = await asyncio.gather(
                    *(quote(tok, tokens[tok]) for tok in batch), return_exceptions=True
                )
                errors = sum(isinstance(result, Exception) for result in results)
                if errors:
                    health["quote_errors"] = health.get("quote_errors", 0) + errors
        except Exception:
            health["quote_errors"] = health.get("quote_errors", 0) + 1


def valuation(rows, now):
    # Consume each bid only once per token in a virtual portfolio.
    groups = defaultdict(list)
    for r in rows:
        if r["closed"] is None:
            groups[r["tok"]].append(r)
    marked = 0
    pnl = 0.0
    oldest = None
    for tok, positions in groups.items():
        stamp, b = books.get(tok, (0, None))
        if not b or not 0 <= now - stamp <= 30:
            continue
        qty = sum(p["qty"] for p in positions)
        try:
            f = paper.sweep(b["bids"], False, qty, 0.001, b["rate"], b["exp"])
        except (ValueError, KeyError, TypeError):
            continue
        if f["ok"] and f["shares"] >= qty - 1e-6:
            pnl += f["usd"] - sum(p["cost"] for p in positions)
            marked += len(positions)
            oldest = stamp if oldest is None else min(stamp, oldest)
    complete = marked == sum(map(len, groups.values()))
    return marked, oldest, pnl if complete else None


def stats(days):
    now = db.now()
    data = db.all(
        """SELECT p.*,s.tok,s.w,s.category,s.ask,s.px,s.src,s.ts,s.event FROM lab_p p JOIN lab_s s ON p.sid=s.id WHERE ts>=? AND r NOT IN (?,?,?) ORDER BY closed,sid""",
        (now - days * 86400 if days else 0, *trials.MODES),
    )

    def group(key, all_rules=False):
        out = defaultdict(list)
        for row in data:
            if all_rules or row["r"] == "A":
                out[key(row)].append(row)
        result = []
        for k, rows in out.items():
            done = [z for z in rows if z["closed"]]
            cost = sum(z["cost"] for z in done)
            peak = dd = netto = 0
            for z in done:
                netto += z["net"]
                peak = max(peak, netto)
                dd = max(dd, peak - netto)
            loss = -sum(z["net"] for z in done if z["net"] < 0)
            marked, stamp, floating = valuation(rows, now)
            total = netto + floating if floating is not None else None
            result.append(
                dict(
                    k=k,
                    marked=marked,
                    oldest=stamp,
                    floating=round(floating, 2) if floating is not None else None,
                    total=round(total, 2) if total is not None else None,
                    equity=round(1000 + total, 2) if all_rules and not days and total is not None else None,
                    sales=sum(z["why"] == "sell" for z in done),
                    settled=sum(z["why"] == "settled" for z in done),
                    n=len(done),
                    events=len({z["event"] for z in done}),
                    open=len(rows) - len(done),
                    tied=round(sum(z["cost"] for z in rows if not z["closed"]), 2),
                    win=(
                        round(100 * sum(z["net"] > 0 for z in done) / len(done), 1)
                        if done
                        else None
                    ),
                    profit=round(netto, 2),
                    roi=round(netto * 100 / cost, 2) if cost else None,
                    dd=round(dd, 2),
                    pf=round(1 + netto / loss, 2) if loss else None,
                    lag=round(statistics.median(z["ts"] - z["src"] for z in rows), 1),
                    slip=round(
                        100 * statistics.median(z["ask"] - z["px"] for z in rows), 2
                    ),
                )
            )
        return sorted(result, key=lambda x: -x["n"])

    return dict(
        rules=group(lambda z: z["r"], True),
        whales=group(lambda z: z["w"]),
        categories=group(lambda z: z["w"] + " · " + z["category"]),
        prices=group(
            lambda z: str(int(z["ask"] * 10) * 10)
            + "–"
            + str(int(z["ask"] * 10) * 10 + 10)
            + "¢"
        ),
    )


@api.get("/lab")
async def page():
    return FileResponse(
        Path(__file__).parent / "web" / "lab.html",
        headers={"Cache-Control": "no-store"},
    )


@api.get("/api/lab")
async def view(days: int = 30):
    if days not in [0, 7, 30, 60, 90]:
        raise HTTPException(400)
    model = db.kv_get("lab_model") or {}
    recent_rows = [
        dict(r)
        for r in db.all(
            "SELECT ts,src,title,category,w,px,ask,bid,marks,p,y,note FROM lab_s ORDER BY id DESC LIMIT 60"
        )
    ]
    counts = dict(
        db.one(
            "SELECT count(*) total,count(x) quotes,count(case when x is not null then y end) labels FROM lab_s"
        )
    )
    return dict(
        config=cfg(),
        health=health,
        diagnostics=diagnostics,
        counts=counts,
        names=RULES,
        category_models=[cat for cat in CATEGORIES if db.kv_get(predict_ai.model_key(cat))],
        model={
            k: model[k]
            for k in ("train", "test", "market", "baseline", "brier", "end")
            if k in model
        },
        news=db.kv_get("lab_news", {}),
        rows=recent_rows,
        stats=stats(days),
    )


@api.post("/api/lab/settings")
async def settings(body: dict):
    c = cfg()
    for k, v in body.items():
        if k in LIMITS and type(v) == int and LIMITS[k][0] <= v <= LIMITS[k][1]:
            c[k] = v
        elif k in ("enabled", "auto") and type(v) == bool:
            c[k] = v
        elif (
            k == "addresses"
            and isinstance(v, str)
            and len(v) <= 10000
            and all(wallets.is_address(w) for w in v.split())
        ):
            c[k] = v
        else:
            raise HTTPException(400, "Проверьте поле " + k)
    db.kv_set("lab_cfg", c)
    return c


@api.post("/api/lab/key")
async def key(body: dict):
    secret = secrets.token_urlsafe(32) if body.get("issue") else ""
    db.kv_set("lab_key", hashlib.sha256(secret.encode()).hexdigest() if secret else "")
    return {"key": secret}


@api.post("/api/lab/remove")
async def remove():
    for category in ["global"] + CATEGORIES:
        db.kv_set(predict_ai.model_key(category), None)
    return {"ok": True}


def authorized(request):
    token = request.headers.get("X-Lab-Key", "")
    return bool(
        token
        and secrets.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), db.kv_get("lab_key", "")
        )
    )


@api.get("/api/lab/data")
async def dataset():
    rows = db.all(
        "SELECT ts,finished,event,x,y FROM lab_s WHERE x IS NOT NULL AND y IS NOT NULL ORDER BY ts DESC LIMIT 50000"
    )
    return dict(
        features=lab_model.FEATURES,
        categories=CATEGORIES,
        category_protocol=1,
        rows=[
            [
                r["ts"],
                r["finished"],
                hashlib.sha256(r["event"].encode()).hexdigest()[:20],
                json.loads(r["x"]),
                r["y"],
            ]
            for r in reversed(rows)
        ],
        titles=[
            r["title"]
            for r in db.all(
                "SELECT DISTINCT title FROM lab_s ORDER BY id DESC LIMIT 15"
            )
        ],
    )


@api.post("/api/lab/result")
async def result(request: Request):
    raw = bytearray()
    async for part in request.stream():
        if len(raw) + len(part) > 1500000:
            raise HTTPException(413)
        raw.extend(part)
    try:
        d = json.loads(raw)
        if not isinstance(d, dict):
            raise ValueError("object")
        if "model" in d:
            category = d.get("category", "global")
            if category not in ["global"] + CATEGORIES:
                raise ValueError("category")
            model = lab_model.validate(d["model"])
            if category != "global" and not model["brier"] < d.get("reference_brier", 0) <= 1:
                raise ValueError("reference")
            if model["brier"] >= min(model["market"], model["baseline"]):
                raise ValueError("quality")
            db.kv_set(
                predict_ai.model_key(category),
                {
                    k: model[k]
                    for k in (
                        "train",
                        "test",
                        "baseline",
                        "market",
                        "brier",
                        "cutoff",
                        "end",
                        "features",
                        "trees",
                        "bias",
                        "scale",
                    )
                },
            )
        elif "training" in d:
            # Only numeric diagnostics, no arbitrary strings or account settings.
            stats = d["training"]
            if not isinstance(stats, dict) or not stats:
                raise ValueError("report")
            for name, values in stats.items():
                if name not in ["global"] + CATEGORIES or not isinstance(values, list) or len(values) != 6:
                    raise ValueError("report")
                if any(type(v) != int or not 0 <= v <= 50000 for v in values):
                    raise ValueError("report")
            db.kv_set("ai_report", {"ts": db.now(), "stats": stats})
        elif isinstance(d.get("news"), str):
            db.kv_set("lab_news", dict(ts=db.now(), text=d["news"][:6000]))
        else:
            raise ValueError()
    except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
        raise HTTPException(400, "Invalid payload")
    return {"ok": True}
