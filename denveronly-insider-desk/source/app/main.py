"""Insider Desk: one process. A scheduler runs the desks; FastAPI serves the dashboard."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import quote

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from . import __version__, auth, config, copytrade, db, deep, llm, marks, net, predict, scoring, wallets
from . import lab, predict_ai, quant
from .bots import brief, chain, congress, convergence, form4, hyper, results, whales

WEB = os.path.join(os.path.dirname(__file__), "web")


@dataclass
class Desk:
    name: str
    label: str
    what: str
    fn: Callable[[], Awaitable[str | None]]
    interval: Callable[[], int]
    enabled: Callable[[], bool] = lambda: True
    timeout: int = 900
    retry_floor: float = 60.0        # after an error, wait at least this long before the next run
    retry_cap: float = 6 * 3600.0    # and, error after error, never longer than this
    kick: asyncio.Event = field(default_factory=asyncio.Event)
    running: bool = False
    next_ts: float = 0.0


DESKS = [
    Desk("form4", "Form 4 Watch", "SEC EDGAR Form 4s: keeps only open-market cash buys (code P)",
         form4.run_once, lambda: config.get("form4_interval_s"), lambda: config.get("form4_enabled")),
    Desk("congress", "Congress Radar", "House Clerk and Senate eFD periodic transaction reports",
         congress.run_once, lambda: config.get("congress_interval_s"),
         lambda: config.get("congress_enabled") or config.get("senate_enabled"), timeout=1800),
    Desk("whales", "Whale Tracker", "Top Polymarket wallets: fires when several buy the same outcome together",
         whales.run_once, lambda: config.get("whales_interval_s"), lambda: config.get("whales_enabled")),
    Desk("hyper", "Hyperliquid Whales", "Top Hyperliquid futures traders: fires on a big new BTC or NEAR long or short",
         hyper.run_once, lambda: config.get("hl_interval_s"), lambda: config.get("hl_enabled")),
    Desk("chain", "Exchange Flows", "Big BTC and NEAR transfers into or out of exchange wallets",
         chain.run_once, lambda: config.get("chain_interval_s"), lambda: config.get("chain_enabled")),
    Desk("rank", "Wallet Ranker", "Win rate, ROI and copy profit of every followed Polymarket wallet (Polymarket tab)",
         wallets.rank_run_once, lambda: config.get("rank_interval_s"), lambda: config.get("rank_enabled"), timeout=1800),
    Desk("copy", "CopyBot", "Copies the buys and sells of the wallets you chose (Settings > CopyBot)",
         copytrade.run_once, lambda: config.get("copy_interval_s"), copytrade.any_enabled, timeout=300,
         retry_floor=10.0, retry_cap=60.0),   # a copy made minutes late is a copy not made: one bad answer must not pause the looking
    Desk("predict", "PredictBOT", "Dry-run bets where several proven wallets agree, scored out of 100 (PredictBOT tab)",
         predict.run_once, lambda: config.get("predict_interval_s"), lambda: config.get("predict_enabled"), timeout=300),
    Desk("convergence", "Convergence", "Scores every survivor out of 100; Claude makes the judgement calls",
         convergence.run_once, lambda: 20, timeout=1800),
    Desk("brief", "Brief", "Five-line Telegram alerts and the daily digest", brief.run_once, lambda: 60),
    Desk("results", "Results", "Checks each signal later: did the stock rise, did the whales' side win, did the coin move their way",
         results.run_once, lambda: 3600, timeout=1800),
]
BY_NAME = {d.name: d for d in DESKS}
predict.kick_rank = BY_NAME["rank"].kick.set


def _state(d: Desk, **kw: Any) -> None:
    db.run("INSERT OR IGNORE INTO bot_state(bot) VALUES(?)", (d.name,))
    sets = ", ".join(f"{k}=?" for k in kw)
    db.run(f"UPDATE bot_state SET {sets} WHERE bot=?", (*kw.values(), d.name))


async def _loop(d: Desk, delay: float) -> None:
    await asyncio.sleep(delay)
    backoff = 0.0
    while True:
        if d.enabled():
            d.running = True
            _state(d, last_run_ts=db.now())
            try:
                note = await asyncio.wait_for(d.fn(), d.timeout)
                _state(d, last_ok_ts=db.now(), last_error=None, note=note or "")
                db.run("UPDATE bot_state SET runs=runs+1 WHERE bot=?", (d.name,))
                backoff = 0.0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # a desk must never take the process down
                msg = f"{type(e).__name__}: {e}"[:400] if not isinstance(e, asyncio.TimeoutError) else "timed out"
                prev = db.one("SELECT last_error FROM bot_state WHERE bot=?", (d.name,))
                if not prev or prev["last_error"] != msg:
                    db.log(d.name, msg, "error")
                _state(d, last_error=msg)
                # A refusal (403) means slow right down; other errors retry sooner.
                if isinstance(e, net.Blocked):
                    backoff = min(6 * 3600.0, max(900.0, backoff * 2))
                else:
                    backoff = min(d.retry_cap, max(d.retry_floor, backoff * 2))
            finally:
                d.running = False
        wait = max(float(d.interval()), backoff) * random.uniform(1.0, 1.1)
        d.next_ts = time.time() + wait
        try:
            await asyncio.wait_for(d.kick.wait(), wait)
        except asyncio.TimeoutError:
            pass
        d.kick.clear()


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.connect()
    lab.init()
    predict.rule_run()
    if os.environ.get("DESK_NO_BOTS") != "1":
        auth.bootstrap(config.DATA_DIR)
        # Первый запуск после обновления не возобновляет торговлю сам.
        if not db.kv_get("copy_v117_paused"):
            config.set_many({copytrade.numbered("copy_enabled", i): False for i in (1, 2, 3)})
            db.kv_set("copy_v117_paused", True)
    db.prune()
    auth.prune()
    marks.backfill()
    marks.dirty_all_followups()  # so the "Liked before" points show up on signals stored before 1.2.0
    tasks = []
    if os.environ.get("DESK_NO_BOTS") != "1":
        tasks = [asyncio.create_task(_loop(d, 2 + i * 3)) for i, d in enumerate(DESKS)]
        tasks.extend(asyncio.create_task(worker()) for worker in (lab.scan,lab.track,lab.stream,lab.delayed,lab.settlements,lab.refresh_books))
        db.log("desk", f"Insider Desk {__version__} started")
        db.log("predict", f"mode={predict.kind()} enabled={predict.cfg('enabled')} "
               f"pause_entries={predict.cfg('pause_entries')} follow_exit={predict.cfg('follow_exit')} "
               f"lab={lab.cfg()['enabled']}")
    yield
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await net.close()


app = FastAPI(title="Insider Desk", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)


PUBLIC = {"/healthz", "/login", "/api/login"}


app.include_router(lab.api)

@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    password = os.environ.get("DASH_PASSWORD", "")
    if password and path != "/healthz":
        ok = False
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            try:
                _, _, given = base64.b64decode(header[6:]).decode().partition(":")
                ok = secrets.compare_digest(given, password)
            except Exception:
                ok = False
        if not ok:
            return Response("Sign in", 401, {"WWW-Authenticate": 'Basic realm="Insider Desk"'})
    # The login portal: everything but the login page itself needs a signed-in browser.
    worker = (request.method,path) in {("GET","/api/lab/data"),("POST","/api/lab/result")} and lab.authorized(request)
    if not worker and auth.enabled() and path not in PUBLIC and not auth.session_ok(request.cookies.get(auth.COOKIE)):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "sign in first"}, 401)
        if request.method in ("GET", "HEAD"):
            target = path + ("?" + request.url.query if request.url.query else "")
            return RedirectResponse("/login" + ("" if target == "/" else "?next=" + quote(target, safe="")), 303)
        return Response("Sign in first", 401)
    # Changes must come from this page's own script: a custom header forces a CORS preflight,
    # which other sites fail, so a stray web page can't rewrite settings behind your back.
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-desk") != "1":
        return JSONResponse({"detail": "missing X-Desk header"}, 403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if path == "/" or path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"ok": True, "version": __version__}


@app.get("/login")
async def login_page(request: Request) -> Response:
    if not auth.enabled() or auth.session_ok(request.cookies.get(auth.COOKIE)):
        return RedirectResponse("/", 303)
    return FileResponse(os.path.join(WEB, "login.html"), media_type="text/html", headers={"Cache-Control": "no-store"})


def _set_cookie(request: Request, response: Response, token: str) -> None:
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(auth.COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        secure=https, path="/")


@app.post("/api/login")
async def login(request: Request, body: dict[str, Any] = Body(...)) -> Response:
    user, password = str(body.get("username", ""))[:100], str(body.get("password", ""))[:300]
    try:
        ok = auth.verify(user, password)  # wrong ones are capped (auth.MAX_FAILS), so the scrypt cost stays small
    except auth.LockedOut as e:
        db.log("desk", "login refused: too many wrong passwords", "error")
        raise HTTPException(429, str(e)) from None
    if not ok:
        db.log("desk", f"wrong login for user {user[:40]!r}")
        raise HTTPException(401, "Wrong user name or password.")
    token = auth.new_session(request.headers.get("user-agent", ""))
    response = JSONResponse({"ok": True})
    _set_cookie(request, response, token)
    return response


@app.post("/api/logout")
async def logout(request: Request) -> Response:
    auth.end_session(request.cookies.get(auth.COOKIE))
    response = JSONResponse({"ok": True})
    response.delete_cookie(auth.COOKIE, path="/")
    return response


@app.get("/api/account")
async def account() -> dict[str, Any]:
    c = auth.credentials()
    return {"enabled": auth.enabled(), "username": c["user"], "initial_password": c["default"],
            "min_password": auth.MIN_PASSWORD}


@app.post("/api/account")
async def change_account(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Change the login. Needs the current password; other signed-in browsers are signed out."""
    try:
        auth.change(str(body.get("current", ""))[:300], str(body.get("username", ""))[:100],
                    str(body.get("password", ""))[:300], request.cookies.get(auth.COOKIE))
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    db.log("desk", "login changed (other browsers signed out)")
    return {"ok": True, "username": auth.credentials()["user"]}


@app.get("/")
async def index() -> Response:
    if config.get("ui") == "midnight":
        from pathlib import Path

        page = (Path(WEB) / "index.html").read_text(encoding="utf8")
        theme = (Path(WEB) / "midnight.html").read_text(encoding="utf8").replace("{{VERSION}}", __version__)
        return Response(page.replace("</body>", theme + "</body>"), media_type="text/html")
    page = "classic.html" if config.get("ui") == "classic" else "index.html"
    return FileResponse(os.path.join(WEB, page), media_type="text/html")


@app.get("/wallet")
async def wallet_page() -> FileResponse:
    """The signal desk page whatever the UI setting, so the classic page can link to wallet profiles."""
    return FileResponse(os.path.join(WEB, "index.html"), media_type="text/html")


def _desk_view(d: Desk) -> dict[str, Any]:
    row = db.one("SELECT * FROM bot_state WHERE bot=?", (d.name,))
    s = dict(row) if row else {}
    enabled = bool(d.enabled())
    note = s.get("note") or ""
    if not enabled:
        state = "off"
    elif d.running:
        state = "running"
    elif s.get("last_error"):
        state = "error"
    elif note.startswith("waiting"):
        state = "waiting"
    elif s.get("last_ok_ts"):
        state = "ok"
    else:
        state = "starting"
    return {"name": d.name, "label": d.label, "what": d.what, "state": state, "note": note,
            "error": s.get("last_error"), "last_run_ts": s.get("last_run_ts"), "last_ok_ts": s.get("last_ok_ts"),
            "runs": s.get("runs", 0), "interval_s": int(d.interval()), "next_ts": int(d.next_ts) if enabled else None}


def _day(offset_days: int) -> str:
    return datetime.fromtimestamp(db.now() - offset_days * 86400, timezone.utc).strftime("%Y-%m-%d")


@app.get("/api/overview")
async def overview() -> dict[str, Any]:
    claude = llm.status()
    setup = [
        {"key": "claude_code_oauth_token", "done": claude["state"] not in ("setup",),
         "text": "Connect your Claude subscription (run `claude setup-token`, paste the token)"},
        {"key": "sec_contact", "done": bool(str(config.get("sec_contact")).strip()) or not config.get("form4_enabled"),
         "text": "Add a contact e-mail for SEC EDGAR (required by the SEC for automated access)"},
        {"key": "telegram_bot_token", "done": brief.configured(),
         "text": "Connect a Telegram bot so alerts can reach you (Settings, then Test Telegram)"},
    ]
    daily = db.all("SELECT substr(bucket, 1, 10) AS day, metric, SUM(n) AS n FROM funnel WHERE bucket >= ? "
                   "GROUP BY day, metric", (_day(13),))
    days: dict[str, dict[str, int]] = {_day(i): {"scanned": 0, "killed": 0, "survivors": 0, "alerts": 0} for i in range(13, -1, -1)}
    for r in daily:
        slot = days.get(r["day"])
        if slot is None:
            continue
        key = "killed" if r["metric"].startswith("killed:") else r["metric"]
        if key in slot:
            slot[key] += r["n"]
    return {
        "version": __version__, "now": db.now(), "min_score": config.get("min_score"),
        "funnel_24h": brief.funnel(24), "funnel_all": brief.funnel(None),
        "days": [{"day": k, **v} for k, v in days.items()],
        "desks": [_desk_view(d) for d in DESKS], "claude": claude, "setup": setup,
        "pending_reviews": db.one("SELECT COUNT(*) AS n FROM signals WHERE ai_status='pending'")["n"],
        "results": results.summary(int(config.get("min_score"))),
    }


def _signal_view(row: Any) -> dict[str, Any]:
    s = dict(row)
    for k in ("facts", "parts", "ai"):
        s[k] = json.loads(s[k]) if s[k] else ({} if k != "ai" else None)
    s["max"] = scoring.MAX.get(s["kind"], {})
    s["result_detail"] = json.loads(s["result_detail"]) if s.get("result_detail") else None
    s["brief"] = brief.lines(s)
    return s


@app.get("/api/signals")
async def signals(kind: str = "", min_score: int = 0, show_noise: bool = True, liked: bool = False,
                  limit: int = 50, offset: int = 0) -> dict[str, Any]:
    where, params = ["score >= ?"], [min_score]
    if kind:
        where.append("kind = ?")
        params.append(kind)
    if not show_noise:
        where.append("ai_status <> 'noise'")
    if liked:
        where.append("id IN (SELECT signal_id FROM marks)")
    limit = max(1, min(limit, 200))
    rows = db.all(f"SELECT * FROM signals WHERE {' AND '.join(where)} ORDER BY created_ts DESC, id DESC LIMIT ? OFFSET ?",
                  (*params, limit, max(0, offset)))
    total = db.one(f"SELECT COUNT(*) AS n FROM signals WHERE {' AND '.join(where)}", params)["n"]
    ids = [r["id"] for r in rows]
    liked_ids, repeats = marks.marked_ids(ids), marks.repeats_of(ids)
    titles = marks.titles({i for v in repeats.values() for i in v})
    deeps = deep.views(ids)
    items = []
    for r in rows:
        v = _signal_view(r)
        v["liked"] = r["id"] in liked_ids
        v["repeat_of"] = repeats.get(r["id"], [])  # liked signals this is a later move of (same insider/wallet)
        v["liked_before"] = [{"id": i, "title": titles.get(i, "")} for i in v["repeat_of"]]
        v["deep"] = deeps.get(r["id"])  # Deep analyze: Claude's web research and odds, if asked for
        items.append(v)
    return {"total": total, "items": items}


@app.get("/api/liked")
async def liked() -> dict[str, Any]:
    """Liked signals, the later moves by the same insider, member or wallet, and the success metric."""
    return marks.summary()


@app.put("/api/signals/{signal_id}/like")
async def like(signal_id: int) -> dict[str, Any]:
    if not marks.mark(signal_id):
        raise HTTPException(404, "no such signal")
    return {"ok": True, "liked": True}


@app.delete("/api/signals/{signal_id}/like")
async def unlike(signal_id: int) -> dict[str, Any]:
    marks.unmark(signal_id)
    return {"ok": True, "liked": False}


@app.post("/api/signals/{signal_id}/deep")
async def deep_start(signal_id: int) -> dict[str, Any]:
    """Deep analyze: Claude searches the web about this signal and estimates its odds (runs in the background)."""
    try:
        return deep.start(signal_id)
    except LookupError:
        raise HTTPException(404, "no such signal") from None
    except deep.Refused as e:
        raise HTTPException(409, str(e)) from None


@app.get("/api/signals/{signal_id}/deep")
async def deep_get(signal_id: int) -> dict[str, Any]:
    return deep.view(signal_id) or {"status": "none"}


@app.get("/api/polymarket")
async def polymarket_ranking() -> dict[str, Any]:
    """Every known Polymarket wallet with win rate, ROI and the 30-day copy projection."""
    d = wallets.ranking()
    d["desk"] = _desk_view(BY_NAME["rank"])
    return d


@app.get("/api/wallets")
async def wallet_search(q: str = "") -> list[dict[str, Any]]:
    """Followed whale wallets (no query), or wallets matching a name or address."""
    return await wallets.search(q[:100])


@app.get("/api/wallets/{wallet}")
async def wallet_profile(wallet: str, refresh: bool = False, about: str = "") -> dict[str, Any]:
    """Track record of one Polymarket wallet: win rate, profit, by kind of market."""
    if not wallets.is_address(wallet):
        raise HTTPException(400, "not a wallet address (0x followed by 40 hex characters)")
    try:
        return await wallets.profile(wallet, refresh=refresh, about=about[:300])
    except (net.HttpError, RuntimeError) as e:
        raise HTTPException(502, f"Polymarket did not answer: {e}") from None


_copy_bg: set[asyncio.Task[Any]] = set()


def _copybot(bot: int) -> Any:
    """Every /api/copy call is about one CopyBot: ?bot=2 for CopyBot 2 (1 when left out)."""
    if bot not in copytrade.bots():
        raise HTTPException(404, f"there is no CopyBot {bot}: raise the number of CopyBots in Settings > CopyBot")
    return copytrade.use(bot)


@app.get("/api/copy")
async def copy_view(limit: int = 50, bot: int = 1) -> dict[str, Any]:
    """Auto-copy: on/off, mode, followed wallets, today's spend, positions it holds, latest copied trades."""
    with _copybot(bot):
        if not copytrade.cfg("copy_enabled") and not os.environ.get("DESK_NO_BOTS"):
            # This CopyBot is off, so the desk is not re-reading its prices: do it while somebody is looking, or the list shows old profits.
            t = asyncio.create_task(copytrade.upkeep())   # the task keeps this bot: a task starts with a copy of the context
            _copy_bg.add(t)
            t.add_done_callback(lambda done: (_copy_bg.discard(done), done.cancelled() or done.exception()))
        return copytrade.view(limit)


@app.get("/api/copy/audit.json")
async def copy_audit(bot: int = 1) -> Response:
    """Выгрузка по белому списку. Адреса заменяются внутри каждого отчёта."""
    with _copybot(bot):
        m = copytrade.mode()
        rows = db.all("SELECT id,ts,mode,wallet,side,token_id,condition_id,outcome,title,event_slug,"
                      "whale_usd,whale_price,whale_ts,usd,shares,price,status,whale_uid FROM copy_trades "
                      "WHERE mode=? ORDER BY id", (m,))
        aliases, trades = {}, []
        for row in rows:
            item = dict(row)
            w = item.pop("wallet").lower()
            item["wallet"] = aliases.setdefault(w, f"W{len(aliases)+1}")
            uid = item.pop("whale_uid") or ""
            item["source"] = next((k for k in ("manual", "settle", "exit", "residual") if uid.startswith(k+":")), "feed")
            trades.append(item)
        prices = db.all("SELECT token_id,price,closed,ts FROM copy_prices WHERE token_id IN "
                        "(SELECT token_id FROM copy_trades WHERE mode=?)", (m,))
        equity = db.all("SELECT ts,equity,cash,positions,pnl FROM copy_equity WHERE mode=? ORDER BY id", (m,))
        return JSONResponse({"version": __version__, "mode": m, "copy_trades": trades,
                             "copy_prices": [dict(x) for x in prices], "copy_equity": [dict(x) for x in equity]},
                            headers={"Cache-Control": "no-store", "Content-Disposition":
                                     f'attachment; filename="copybot-{bot}-{copytrade.kind()}-audit.json"'})


@app.get("/api/copy/bots")
async def copy_bots() -> dict[str, Any]:
    """Every CopyBot in short: name, on or off, dry or live, and the wallets it copies."""
    return {"bots": copytrade.summary(), "max": copytrade.MAX_BOTS}


@app.post("/api/copy/reconcile")
async def reconcile_copy(body: dict = Body(...), bot: int = 1):
    with _copybot(bot):
        async with copytrade._busy():
            try:
                copytrade.reconcile(
                    str(body["token"]),
                    body["ref"],
                    body["filled"],
                    float(body.get("shares", 0)),
                    float(body.get("usd", 0)),
                )
            except (KeyError, TypeError, ValueError, OverflowError) as e:
                raise HTTPException(400, str(e)) from None
        return {"ok": True}


@app.post("/api/copy/review/check")
async def check_copy_reviews(bot: int = 1) -> dict[str, Any]:
    """Ask Polymarket what became of this CopyBot's unconfirmed orders. Reads only, never places an order."""
    with _copybot(bot):
        settled = await copytrade.check_reviews(force=True)
        return {"settled": settled, "open": len(copytrade.reviews())}


@app.post("/api/copy/stop")
async def copy_stop(bot: int = 1) -> dict[str, Any]:
    """Kill switch (of one CopyBot)."""
    with _copybot(bot):
        await copytrade.stop("Stopped from the dashboard.")
    return {"ok": True}


@app.get("/api/copy/trades/{trade_id}")
async def copy_trade_detail(trade_id: int, bot: int = 1) -> dict[str, Any]:
    """Behind one copied or skipped trade: the wallet, all it bought and sold in that market and when, mid-game or not."""
    with _copybot(bot):
        d = await copytrade.detail(trade_id)
    if d is None:
        raise HTTPException(404, "no such trade")
    return d


@app.get("/api/copy/positions/{token_id}")
async def copy_position(token_id: str, bot: int = 1) -> dict[str, Any]:
    """Behind one open position: which copied wallets entered it, at what price and when, and their profit or loss now."""
    with _copybot(bot):
        d = await copytrade.position_detail(token_id)
    if d is None:
        raise HTTPException(404, "no such position")
    return d


@app.post("/api/copy/sell")
async def copy_sell(body: dict[str, Any] = Body(...), bot: int = 1) -> dict[str, Any]:
    """Sell button: sell all the bot holds of one outcome now; that outcome is never bought again."""
    with _copybot(bot):
        try:
            seen = body.get("price")
            row = await copytrade.manual_sell(str(body.get("token_id", "")), float(seen) if isinstance(seen, (int, float)) else None)
        except LookupError as e:
            raise HTTPException(404, str(e)) from None
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        except Exception as e:
            raise HTTPException(502, f"{type(e).__name__}: {e}"[:300]) from None
    if row["status"] == "failed":
        raise HTTPException(502, row["reason"])
    return {"ok": True, "trade": row}


@app.delete("/api/copy/blocked/{key}")
async def copy_unblock(key: str, bot: int = 1) -> dict[str, Any]:
    """Let CopyBot buy an outcome again after it was sold by hand."""
    with _copybot(bot):
        copytrade.unblock(key)
    return {"ok": True}


@app.post("/api/copy/reset-dry")
async def copy_reset_dry(bot: int = 1) -> dict[str, Any]:
    """Start the dry run over with the starting balance from Settings. Live trades are never touched."""
    with _copybot(bot):
        n = copytrade.reset_dry()
        db.log("copy", f"{copytrade.label()}: dry run restarted ({n} simulated trades forgotten)")
    return {"ok": True, "forgotten": n}


@app.post("/api/copy/refresh")
async def copy_refresh(bot: int = 1) -> dict[str, Any]:
    """Re-read prices (and the real balance in live mode) now."""
    with _copybot(bot):
        failed = await copytrade.upkeep(force=True)
        return {**copytrade.view(), "refresh_error": failed}


@app.post("/api/copy/wallets")
async def copy_follow(body: dict[str, Any] = Body(...), bot: int = 1) -> dict[str, Any]:
    """Attach a wallet to one CopyBot."""
    w = str(body.get("wallet", ""))
    if not wallets.is_address(w):
        raise HTTPException(400, "not a wallet address (0x followed by 40 hex characters)")
    with _copybot(bot):
        cur = copytrade.add_wallet(w, str(body.get("name", ""))[:40])
        db.log("copy", f"wallet added to {copytrade.label()}: {w}")
    return {"ok": True, "wallets": [{"name": n, "wallet": x} for n, x in cur], "bots": copytrade.summary()}


@app.delete("/api/copy/wallets/{wallet}")
async def copy_unfollow(wallet: str, bot: int = 1) -> dict[str, Any]:
    with _copybot(bot):
        cur = copytrade.remove_wallet(wallet)
    return {"ok": True, "wallets": [{"name": n, "wallet": x} for n, x in cur], "bots": copytrade.summary()}


@app.post("/api/copy/mode")
async def copy_mode(body: dict[str, Any] = Body(...), bot: int = 1) -> dict[str, Any]:
    """Dry run or real money for one CopyBot. Going live reads the real Polymarket balance first and starts the graph afresh."""
    want = str(body.get("mode", ""))
    if want not in ("live", "dry_run"):
        raise HTTPException(400, "mode is live or dry_run")
    with _copybot(bot):
        if want == "live":
            try:
                await copytrade.go_live()
            except RuntimeError as e:
                raise HTTPException(400, str(e)) from None
        else:
            copytrade.go_dry()
        if "enabled" in body:
            config.set_many({copytrade.ckey("copy_enabled"): bool(body["enabled"])})
        return copytrade.view()


@app.post("/api/copy/enable")
async def copy_enable(body: dict[str, Any] = Body(...), bot: int = 1) -> dict[str, Any]:
    """Turn one CopyBot on or off (in whatever mode it is in)."""
    with _copybot(bot):
        config.set_many({copytrade.ckey("copy_enabled"): bool(body.get("enabled"))})
        db.log("copy", f"{copytrade.label()} turned {'on' if body.get('enabled') else 'off'} from the dashboard")
        BY_NAME["copy"].kick.set()
        return copytrade.view()


@app.post("/api/copy/test")
async def copy_test(bot: int = 1) -> dict[str, Any]:
    """Is this Umbrel allowed to trade (Polymarket's geoblock answer), and does the key sign in? Shows the cash balance."""
    with _copybot(bot):
        return await copytrade.self_test()


@app.get("/api/events")
async def events(limit: int = 80) -> list[dict[str, Any]]:
    return [dict(r) for r in db.all("SELECT * FROM events ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),))]


@app.get("/api/settings")
async def get_settings() -> list[dict[str, Any]]:
    return config.public()


@app.put("/api/settings")
async def put_settings(values: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        config.set_many(values)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    if any(k.startswith("predict_") for k in values):
        predict.rule_run()
    llm.resume()  # a new token or model should be tried straight away
    if any(k.startswith(("copy", "polymarket")) for k in values):
        BY_NAME["copy"].kick.set()
    if "sec_contact" in values or "form4_enabled" in values:
        BY_NAME["form4"].kick.set()
    db.log("desk", "settings changed: " + ", ".join(sorted(values)))
    return {"ok": True}


BACKTEST_EVERY = 6 * 3600


def _bg(work: Any) -> None:
    t = asyncio.create_task(work)
    _copy_bg.add(t)
    t.add_done_callback(lambda done: (_copy_bg.discard(done), done.cancelled() or done.exception()))


@app.get("/api/predict/quant/history")
async def quant_history(mode: str = "QUANT", outcome: str = "all", before: int = 0):
    if mode not in quant.MODES or outcome not in quant.OUTCOMES or not 0 <= before < 2**63:
        raise HTTPException(400, "Неверный фильтр истории")
    return quant.history(mode, outcome, before)


@app.get("/api/predict/quant")
async def quant_view():
    return quant.report()


@app.get("/api/predict/trials")
async def paper_trials():
    from . import trials
    return trials.summary(lab.cfg()["enabled"])


@app.get("/api/predict/ai")
async def ai_view(paired: bool = True):
    return predict_ai.summary(paired)


@app.post("/api/predict/strategy")
async def ai_strategy(body: dict):
    if body.get("mode") not in predict_ai.MODES:
        raise HTTPException(400, "Unknown paper strategy")
    db.kv_set("predict_paper_strategy", body["mode"])
    predict.rule_run()
    return {"mode": predict_ai.selected()}


@app.get("/api/predict")
async def predict_view() -> dict[str, Any]:
    """PredictBOT: balance, open bets, scored outcomes, simulated trades and the backtest."""
    bt = db.kv_get("predict_backtest")
    if (predict.stale_replay(bt) or db.now() - bt.get("ts", 0) > BACKTEST_EVERY) and not predict.backtest_running() \
            and db.one("SELECT 1 AS x FROM predict_history LIMIT 1"):
        _bg(predict.backtest_async())   # in its own thread: the page answers now and shows it when done
    d = predict.view()
    d["desk"] = _desk_view(BY_NAME["predict"])
    d["rank_desk"] = _desk_view(BY_NAME["rank"])
    return d


@app.post("/api/predict/backtest")
async def predict_backtest() -> dict[str, Any]:
    """Replay the last 60 days again now (with the rule in Settings and every rule in the grid)."""
    if not db.one("SELECT 1 AS x FROM predict_history LIMIT 1"):
        raise HTTPException(409, "no history yet: the Wallet Ranker fills it on its next run (Polymarket tab, Re-rank now)")
    await predict.backtest_async()
    return await predict_view()


@app.post("/api/predict/refresh")
async def predict_refresh() -> dict[str, Any]:
    """Re-read the prices of PredictBOT's open bets now."""
    await predict.upkeep()
    return await predict_view()


@app.post("/api/predict/mode")
async def predict_mode(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Dry run or real money for PredictBOT. Going live reads the real Polymarket balance first and starts the graph afresh."""
    want = str(body.get("mode", ""))
    if want not in ("live", "dry_run"):
        raise HTTPException(400, "mode is live or dry_run")
    if "account" in body:
        try:
            config.set_many({"predict_account": int(body["account"])})
        except (TypeError, ValueError) as e:
            raise HTTPException(400, str(e)) from None
    if want == "live":
        try:
            await predict.go_live()
        except RuntimeError as e:
            raise HTTPException(400, str(e)) from None
    else:
        predict.go_dry()
    if "enabled" in body:
        config.set_many({"predict_enabled": bool(body["enabled"])})
        BY_NAME["predict"].kick.set()
    return await predict_view()


@app.post("/api/predict/enable")
async def predict_enable(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    config.set_many({"predict_enabled": bool(body.get("enabled"))})
    if body.get("enabled"):
        db.kv_set("predict_stopped", None)
        db.kv_set("predict_fails", 0)
    db.log("predict", "PredictBOT turned " + ("on" if body.get("enabled") else "off") + " from the dashboard")
    BY_NAME["predict"].kick.set()
    return await predict_view()


@app.post("/api/predict/review")
async def predict_review_order(body: dict = Body(...)):
    """Record an operator-verified outcome only. No call to the trading client."""
    from . import predict_review
    if body.get("verified") is not True:
        raise HTTPException(400, "Verify the execution with Polymarket first")
    try:
        predict_review.resolve(str(body.get("token")), body.get("ref"), body.get("filled"),
                               float(body.get("shares", 0)), float(body.get("usd", 0)), manual=True)
    except (ValueError, TypeError) as exc:
        raise HTTPException(409, str(exc)) from None
    return await predict_view()


@app.post("/api/predict/bet")
async def predict_bet(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Bet by hand on a scored outcome (live: real money). Followed out with its wallets like any other bet."""
    try:
        await predict.manual_bet(int(body.get("pick_id") or 0), float(body.get("usd") or 0))
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except (ValueError, TypeError) as e:
        raise HTTPException(409, str(e)) from None
    except RuntimeError as e:
        raise HTTPException(502, str(e)) from None
    return await predict_view()


@app.post("/api/predict/reset-dry")
async def predict_reset() -> dict[str, Any]:
    return {"ok": True, "forgotten": predict.reset_dry()}


@app.post("/api/desks/{name}/run")
async def run_desk(name: str) -> dict[str, Any]:
    d = BY_NAME.get(name)
    if d is None:
        raise HTTPException(404, "no such desk")
    d.kick.set()
    return {"ok": True}


@app.post("/api/test/claude")
async def test_claude() -> dict[str, Any]:
    try:
        return await llm.self_test()
    except llm.ClaudeError as e:
        raise HTTPException(502, str(e)) from None


@app.post("/api/test/telegram")
async def test_telegram() -> dict[str, Any]:
    """Finds the chat id when it is blank, saves it, then sends a test message."""
    found = None
    try:
        if not str(config.get("telegram_chat_id")).strip():
            found = await brief.find_chat()
            config.set_many({"telegram_chat_id": found["id"]})
            db.log("brief", f"Telegram chat found: {found['name']} ({found['type']})")
        await brief.send("✅ **Insider Desk** is connected. Alerts scoring "
                         f"{config.get('min_score')}/100 or more will arrive here as five-line briefs.")
    except Exception as e:
        raise HTTPException(502, str(e)) from None
    return {"ok": True, "chat": found}


@app.post("/api/test/digest")
async def test_digest() -> dict[str, Any]:
    try:
        await brief.send(brief.digest_text())
    except Exception as e:
        raise HTTPException(502, str(e)) from None
    return {"ok": True}
