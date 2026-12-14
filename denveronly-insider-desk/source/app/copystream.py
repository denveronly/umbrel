"""Polymarket's live stream of trades, for CopyBot.

Asking the Data API every few seconds shows a trade only once Polymarket has listed it there, which takes from a few
seconds to minutes. The live stream (the one polymarket.com's own activity ticker uses) says every trade on the whole
site as it happens, each with the wallet that made it. This module listens to it, keeps the trades of the wallets
CopyBot copies and wakes CopyBot at once.

It only makes CopyBot hear sooner. Nothing depends on it: when the stream cannot be reached, goes quiet or says
something this code does not understand, CopyBot keeps looking every few seconds exactly as before.

The stream's address, subscription and message come from Polymarket's real-time-data-client (topic `activity`, types
`trades` and `orders_matched`, no sign-in) and its RTDS documentation (text `PING` every 5 seconds).
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable

from . import config, db, net

URL = "wss://ws-live-data.polymarket.com"
SUBSCRIBE = {"action": "subscribe", "subscriptions": [{"topic": "activity", "type": "trades"},
                                                      {"topic": "activity", "type": "orders_matched"}]}
PING_EVERY = 5          # seconds between the text PINGs the stream's documentation asks for
SILENCE = 10            # the stream says dozens of trades a second: this long without one means it has stopped
KEEP = 600              # a heard trade is kept this long, or until the slower feed lists it too
SHORT = 60              # a connection that went silent sooner than this did not live long
RETRY = (2, 5, 15, 30)  # seconds before connecting again, growing with each failure in a row
AGAIN = 0.5             # and after a connection that worked and went quiet

state: dict[str, Any] = {"state": "off", "since": 0, "messages": 0, "heard": 0, "last_message": 0.0, "last_heard": 0, "error": ""}
on_trade: Callable[[], None] | None = None   # called when a copied wallet's trade is heard (main wakes the CopyBot desk)
_heard: dict[str, list[dict[str, Any]]] = {}  # wallet -> its trades as the stream said them, oldest first
_fresh = False                                # something was heard that no look has picked up yet
_ping = False   # People who measured it found the stream delivers better without the documented PINGs, so it starts
                # without them. If connections then keep dying young, the PINGs are sent after all.
_short = 0      # connections in a row that went silent young
_wanted: tuple[float, frozenset[str]] = (0.0, frozenset())


def _set(what: str, error: str = "") -> None:
    if state["state"] != what or state["error"] != error:
        state.update(state=what, since=db.now(), error=error[:200])
        if what in ("connected", "failing"):
            db.log("copy", "live stream of trades connected" if what == "connected" else f"live stream of trades not working: {error[:200]}",
                   "info" if what == "connected" else "warn")


def wanted() -> frozenset[str]:
    """Wallets some switched-on CopyBot copies (or still follows out), re-read every few seconds."""
    global _wanted
    if time.monotonic() - _wanted[0] > 5:
        from . import copytrade   # here, not at the top: copytrade imports this module
        _wanted = (time.monotonic(), frozenset(copytrade.watched()))
    return _wanted[1]


def take(raw: Any) -> int:
    """One message from the stream. Returns how many trades of copied wallets it held."""
    global _fresh
    state["messages"] += 1
    state["last_message"] = time.time()
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str) or len(raw) < 20:
        return 0   # PONG and the like
    low = raw.lower()
    mine = [w for w in wanted() if w in low]   # cheap: almost every message is somebody else's trade
    if not mine:
        return 0
    try:
        msg = json.loads(raw)
    except ValueError:
        return 0
    from . import copytrade
    n = 0
    for m in (msg if isinstance(msg, list) else [msg]):
        p = m.get("payload") if isinstance(m, dict) else None
        if not isinstance(p, dict) or m.get("topic") != "activity":
            continue
        wallet = str(p.get("proxyWallet") or p.get("proxy_wallet") or "").lower()
        if wallet not in mine:
            continue   # the wallet was only mentioned (a name, a bio), it did not trade
        t = copytrade.norm(p, wallet)
        if not t:
            continue
        t["live"], t["heard_ts"] = True, time.time()
        rows = _heard.setdefault(wallet, [])
        if any(copytrade.same_fill(t, x) for x in rows):
            continue   # `trades` and `orders_matched` both say it
        rows.append(t)
        del rows[:-200]
        n += 1
    if n:
        state["heard"] += n
        state["last_heard"] = db.now()
        _fresh = True
        if on_trade:
            on_trade()
    return n


def heard(wallet: str) -> list[dict[str, Any]]:
    """What the stream said this wallet traded lately (copies: the caller may change them)."""
    rows = _heard.get(wallet.lower())
    if not rows:
        return []
    cut = time.time() - KEEP
    rows[:] = [t for t in rows if t["heard_ts"] >= cut]
    return [dict(t) for t in rows]


def forget(wallet: str, key: str) -> None:
    """The slower feed lists this fill now, so every CopyBot gets it from there: the heard copy is done with."""
    from . import copytrade
    rows = _heard.get(wallet.lower())
    if rows:
        rows[:] = [t for t in rows if copytrade.fill_key(t) != key]


def pending() -> bool:
    """True once after something new was heard: the next look should not wait for the slower feed."""
    global _fresh
    was, _fresh = _fresh, False
    return was


def status() -> dict[str, Any]:
    quiet = time.time() - state["last_message"] if state["last_message"] else None
    return {"state": state["state"], "since": state["since"], "error": state["error"], "heard": state["heard"],
            "last_heard": state["last_heard"] or None, "messages": state["messages"], "reconnects": state.get("reconnects", 0),
            "quiet_s": round(quiet, 1) if quiet is not None else None}


async def connect() -> Any:
    from websockets.asyncio.client import connect as ws_connect   # comes with Polymarket's SDK
    return await ws_connect(URL, open_timeout=15, ping_interval=None, max_size=4 * 1024 * 1024, max_queue=2048,
                            user_agent_header=net.GENERIC_UA)


async def _session() -> None:
    ws = await connect()
    try:
        await ws.send(json.dumps(SUBSCRIBE))
        last_ping, last_real, first = time.monotonic(), time.monotonic(), True
        while True:
            if not _should_run():
                return
            try:
                raw = await asyncio.wait_for(ws.recv(), PING_EVERY)
            except asyncio.TimeoutError:
                raw = None
            if raw is not None:
                take(raw)
                if len(raw) >= 20:   # a trade, not a PONG
                    last_real = time.monotonic()
                    if first:
                        first = False
                        _set("connected")
            if time.monotonic() - last_real > SILENCE:
                raise TimeoutError(f"nothing heard for {SILENCE} s")   # open but silent: start over
            if _ping and time.monotonic() - last_ping >= PING_EVERY:
                last_ping = time.monotonic()
                await ws.send("PING")
    finally:
        try:
            await asyncio.wait_for(ws.close(), 3)
        except Exception:
            pass


def _should_run() -> bool:
    from . import copytrade
    return bool(config.get("copy_stream")) and copytrade.any_enabled() and bool(wanted())


async def run() -> None:
    """Keep listening for as long as the app runs. Never raises: without the stream CopyBot is as it was."""
    global _ping, _short
    fails = 0
    while True:
        began, before = time.monotonic(), state["messages"]
        try:
            if not _should_run():
                _set("off")
                await asyncio.sleep(5)
                continue
            if state["state"] == "off":
                _set("connecting")
            await _session()
            fails = 0
        except asyncio.CancelledError:
            raise
        except Exception as e:
            worked = state["messages"] - before > 100
            if worked:   # it was heard and then went quiet, as this stream does: connect again, nothing to report
                fails = 0
                state["reconnects"] = state.get("reconnects", 0) + 1
                _short = _short + 1 if time.monotonic() - began < SHORT else 0
                if _short >= 3 and not _ping:
                    _ping = True
                    db.log("copy", "live stream keeps going quiet within a minute: sending it the PINGs its documentation asks for")
            else:
                fails += 1
                _set("failing" if fails >= 3 else "connecting", f"{type(e).__name__}: {e}")
            await asyncio.sleep(RETRY[min(fails, len(RETRY)) - 1] if fails else AGAIN)
