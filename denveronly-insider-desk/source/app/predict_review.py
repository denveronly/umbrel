"""Durable PredictBOT order journal, separate from CopyBot's positions."""
import asyncio
import math
import secrets

from . import config, copytrade, db

KEY = "predict_pending_orders"
_sending = set()


def pending():
    return db.kv_get(KEY, {})


def resolve(token, ref, filled, shares=0, usd=0, *, manual=False):
    """Synchronous and atomic. A stale answer cannot finish a second order."""
    jobs = pending()
    job = jobs.get(token)
    if not job or job["ref"] != ref or ref in _sending:
        raise ValueError("Order is being submitted or was already reviewed")
    buy = job["side"] == "BUY"
    if type(filled) is not bool:
        raise ValueError("Confirm whether it filled")
    if filled:
        if not (0 < usd <= shares < math.inf and (usd if buy else shares) <= job["amount"] + .0001):
            raise ValueError("Amounts do not match the order")
        if job["order_id"] and db.one("SELECT 1 FROM predict_trades WHERE mode='live' AND lower(order_id)=lower(?)",
                                      (job["order_id"],)):
            raise ValueError("Order already recorded")
    reason = "Manual review" if manual else "Polymarket"
    db.run("SAVEPOINT predict_fill")
    try:
        if filled:
            row = {k: job[k] for k in ("ts", "side", "title", "condition_id", "outcome", "slug", "event_slug",
                                        "pick_id", "rule_run", "score", "order_id")}
            row.update(mode="live", token_id=token, shares=shares, usd=usd, price=usd/shares,
                       reason=reason + " · " + job["reason"])
            db.run(f"INSERT INTO predict_trades({','.join(row)}) VALUES({','.join('?'*len(row))})",
                   tuple(row.values()))
            db.run("""INSERT OR IGNORE INTO predict_prices(token_id,condition_id,price,closed,ts)
                      VALUES(?,?,?,0,?)""", (token, job["condition_id"], job["px"], job["ts"]))
            db.kv_set("predict_live_cash", {**(db.kv_get("predict_live_cash") or {}), "ts": 0})
        if buy:
            db.run("UPDATE predict_picks SET decision=?,why=?,updated_ts=? WHERE id=?",
                   ("bet" if filled else "failed", reason + (" · filled" if filled else " · not filled"),
                    db.now(), job["pick_id"]))
        jobs.pop(token)
        db.kv_set(KEY, jobs)
    except BaseException:
        db.run("ROLLBACK TO predict_fill")
        raise
    finally:
        db.run("RELEASE predict_fill")


async def check():
    for tok, job in pending().items():
        if not copytrade.ORDER_ID.fullmatch(job["order_id"]) or job["ref"] in _sending:
            continue
        if job["account"] not in copytrade.bots():
            continue
        try:
            with copytrade.use(job["account"]):
                client = await copytrade.live_client()
                filled, shares, usd, note = await asyncio.wait_for(
                    copytrade._order_outcome(client, job, tok, require_order=True), 10)
                if filled is not None:
                    resolve(tok, job["ref"], filled, shares, usd)
                    db.log("predict", f"Polymarket: {job['side']} {tok} · {note}")
        except Exception as exc:
            db.log("predict", f"Order under review: {type(exc).__name__}", "warn")


async def place(account, side, token, amount, limit, price, data, *, manual=False):
    """Call under the shared account lock. Persist intent before network submission."""
    buy = side == "BUY"
    ref = secrets.token_hex(12)
    epoch = config.epochs[account]
    if buy and pending():
        return dict(ok=False, uncertain=True, error="Check pending orders")
    trader = copytrade.LiveTrader(await copytrade.live_client())
    job = {k: data.get(k) for k in ("condition_id", "outcome", "title", "slug", "event_slug",
                                    "score", "pick_id", "rule_run", "reason")}
    job.update(ts=db.now(), account=account, side=side, amount=amount, px=price,
               token=token, ref=ref, order_id="")

    def guard():
        if config.get("predict_account") != account or not config.get("predict_enabled"):
            raise copytrade.Stopped("PredictBOT stopped or account changed")
        if buy and (config.get("predict_mode") != "live" or config.get("predict_pause_entries")):
            raise copytrade.Stopped("Entries paused")
        if buy and data.get("game_start") and db.now() >= data["game_start"]:
            raise copytrade.Stopped("Game started")
        if not buy:
            if not config.get("predict_follow_exit"):
                raise copytrade.Stopped("Automatic exits disabled")
            left = db.one("""SELECT sum(CASE WHEN side='BUY' THEN shares ELSE -shares END) n
                             FROM predict_trades WHERE mode='live' AND token_id=?""", (token,))["n"]
            if (left or 0) + .000001 < amount:
                raise copytrade.Stopped("Position changed")
        if config.epochs[account] != epoch:
            raise copytrade.Stopped("Account changed")
        if buy and db.one("SELECT 1 FROM predict_trades WHERE mode='live' AND side='BUY' AND condition_id=?",
                          (job["condition_id"],)):
            raise copytrade.Stopped("Market already entered")

    jobs = pending()
    if token in jobs or (buy and jobs):
        return dict(ok=False, uncertain=True, error="Check pending orders")
    guard()
    if not manual and buy:
        from . import predict
        if predict._asset_conflict(data):
            return dict(ok=False, blocked=True, error="Asset already held")
        cap = config.get("predict_max_per_event")
        slug = data.get("event_slug") or data.get("slug")
        if cap and slug and predict._open_in_event(slug) >= cap:
            return dict(ok=False, blocked=True, error="Event limit")
    trader.before_post = guard
    jobs[token] = job
    db.kv_set(KEY, jobs)
    if buy:
        db.run("UPDATE predict_picks SET decision='pending',why='Awaiting confirmation' WHERE id=? AND decision<>'bet'",
               (job["pick_id"],))
    _sending.add(ref)
    try:
        try:
            res = await (trader.buy if buy else trader.sell)(token, amount, limit, price)
        except copytrade.Stopped as e:
            res = dict(ok=False, blocked=True, error=str(e))
        except Exception as exc:
            res = copytrade.order_error(exc, False)
    finally:
        _sending.discard(ref)
    jobs = pending()
    jobs[token]["order_id"] = str(res.get("order_id") or "")
    db.kv_set(KEY, jobs)
    if res.get("uncertain"):
        db.log("predict", f"{side} {token} unconfirmed. New live entries paused.", "warn")
    else:
        resolve(token, ref, bool(res.get("ok")), res.get("shares", 0), res.get("usd", 0))
    return res
