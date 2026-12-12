"""BRIEF: a short card on Telegram. Who, exact size, entry price, why it scored, the official link.

Every figure in a brief is formatted here from filed facts. Claude supplies only the "why"
sentence; if Claude is unavailable the sentence is built from the score breakdown instead.

Lines are written in a tiny neutral markup (**bold** and <https://link>) that the dashboard
and the Telegram sender each turn into their own format. Third-party text goes through
_clean first, which strips the characters that markup uses, so a filing can't forge either.
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .. import config, db, llm, net, scoring
from . import results

NAME = "brief"
TELEGRAM = "https://api.telegram.org"

PART_WORDS = {
    "size": "size of the purchase", "role": "seniority of the buyer", "conviction": "how much it grew their holding",
    "cluster": "other buyers in the same name", "congress": "a member of Congress also bought",
    "insiders": "company insiders also bought", "committee": "committee jurisdiction",
    "freshness": "how quickly it was disclosed", "whales": "related prediction-market buying",
    "wallets": "number of top wallets", "price": "mid-range entry price", "equities": "overlap with equity signals",
    "liked": "you liked this person's earlier move",
    "trader": "trader's rank on the profit board", "flows": "exchange flows pointing the same way",
    "repeat": "other big transfers the same way", "perps": "top futures traders betting the same way",
}

KIND_WORDS = {"perp_whale": {"size": "size of the bet", "wallets": "number of top traders"},
              "exchange_flow": {"size": "size of the transfer"}}

ROLE_WORDS = {"director": "director", "officer": "officer", "ten_percent": "10% owner", "other": "insider"}


def money(usd: float | None) -> str:
    if usd is None:
        return "n/a"
    if usd >= 1e9:
        return f"${usd / 1e9:.2f}B"
    if usd >= 1e6:
        return f"${usd / 1e6:.2f}M"
    if usd >= 1e4:
        return f"${usd / 1e3:.0f}K"
    return f"${usd:,.0f}"


def _clean(s: Any, limit: int = 200) -> str:
    """Third-party text going into an alert: one line, no markup tricks, no pings."""
    s = " ".join(str(s or "").split())
    s = re.sub(r"[`*_~|>\[\]()]", "", s).replace("@", "@​")
    return s[:limit]


def fallback_why(kind: str, parts: dict[str, int]) -> str:
    top = sorted(((v, k) for k, v in parts.items() if v > 0 and k != "adjust"), reverse=True)[:3]
    if not top:
        return "Passed the hard filters; nothing else stands out."
    words = {**PART_WORDS, **KIND_WORDS.get(kind, {})}
    return "Scored on " + ", ".join(f"{words.get(k, k)} ({v}/{scoring.MAX[kind][k]})" for v, k in top) + "."


def lines(sig: dict[str, Any]) -> list[str]:
    out = _lines(sig)
    parts = sig["parts"] if isinstance(sig["parts"], dict) else json.loads(sig["parts"] or "{}")
    if parts.get("liked"):
        who = {"insider_buy": "insider", "congress_buy": "member", "whale_cluster": "wallet", "perp_whale": "trader",
               "exchange_flow": "wallet"}.get(sig["kind"], "actor")
        out.append(f"⭐ **Liked before** you liked an earlier move by this {who} (+{parts['liked']} points)")
    return out


def price(px: float | None) -> str:
    px = float(px or 0)
    return f"${px:,.0f}" if px >= 1000 else f"${px:,.2f}" if px >= 1 else f"${px:.4f}"


def _trader_bits(f: dict[str, Any]) -> list[str]:
    out = []
    for t in (f.get("traders") or [])[:4]:
        rank = f"#{t['rank']} " if t.get("rank") else ""
        lev = f", {t['lev']:g}x" if t.get("lev") else ""
        out.append(f"{rank}{_clean(t.get('name'), 24)} {t.get('action', '')} {money(t.get('usd'))} "
                   f"(position {money(t.get('position_usd'))}{lev})")
    return out


def _flow_meaning(f: dict[str, Any]) -> str:
    return ("sent to an exchange: often a sign of selling" if f.get("direction") == "in"
            else "taken off an exchange: often a sign of holding")


def _lines(sig: dict[str, Any]) -> list[str]:
    f = sig["facts"] if isinstance(sig["facts"], dict) else json.loads(sig["facts"])
    ai = sig.get("ai") if isinstance(sig.get("ai"), dict) else json.loads(sig.get("ai") or "{}")
    parts = sig["parts"] if isinstance(sig["parts"], dict) else json.loads(sig["parts"] or "{}")
    why = _clean(ai.get("why"), 220) or fallback_why(sig["kind"], parts)
    score, url = sig["score"], sig.get("url") or ""
    if sig["kind"] == "insider_buy":
        title = _clean(f.get("officer_title")) or " / ".join(
            ROLE_WORDS.get(r, r) for r in (f.get("role") or "other").split(",") if r)
        pct, after, shares = f.get("pct_increase"), f.get("shares_after"), f.get("shares", 0)
        if pct is None:
            grew = ""
        elif after and after - shares <= 0:
            grew = " · a new position"
        else:
            grew = f" · +{pct:g}% to their holding"
        return [
            f"🟢 **INSIDER BUY · {f.get('ticker') or _clean(f.get('issuer'), 40)} · {score}/100**",
            f"1 · **Who** {_clean(f.get('owner'), 80)}, {title} of {_clean(f.get('issuer'), 60)}: open-market purchase (Form 4 code P)",
            f"2 · **Size** {money(f.get('usd'))} · {f.get('shares', 0):,.0f} shares{grew}",
            f"3 · **Entry** ${f.get('avg_price', 0):,.2f} average · bought {f.get('tx_date')} · filed {f.get('filed')}",
            f"4 · **Why** {why}",
            f"5 · **Filing** <{url}>",
        ]
    if sig["kind"] == "congress_buy":
        who = ("Sen." if f.get("chamber") == "senate" else "Rep.") + f" {_clean(f.get('member'), 60)}"
        if f.get("state"):
            who += f" ({f['state']})"
        lag = f.get("lag_days")
        disclosed = f"disclosed {f.get('filed')}" + (f", {lag} days later" if lag is not None else "")
        return [
            f"🏛️ **CONGRESS BUY · {f.get('ticker')} · {score}/100**",
            f"1 · **Who** {who} · account: {_clean(', '.join(f.get('owners') or ['Self']), 60)}",
            f"2 · **Size** {f.get('amount_label')} (the law only requires a range)",
            f"3 · **Entry** bought {f.get('tx_date') or 'date not given'} · {disclosed} · price is not disclosed",
            f"4 · **Why** {why}",
            f"5 · **Filing** <{url}>",
        ]
    if sig["kind"] == "perp_whale":
        side = "LONG" if f.get("side") == "long" else "SHORT"
        return [
            f"{'📈' if side == 'LONG' else '📉'} **HYPERLIQUID {side} · {_clean(f.get('coin'), 12)} · {score}/100**",
            f"1 · **Who** " + "; ".join(_trader_bits(f)),
            f"2 · **Size** {money(f.get('usd'))} of new {side.lower()} {_clean(f.get('coin'), 12)} from "
            f"{f.get('wallets')} trader{'s' if f.get('wallets', 0) != 1 else ''}"
            + (f" within {f.get('span_min', 0):g} min" if f.get("wallets", 0) > 1 else ""),
            f"3 · **Entry** {price(f.get('avg_price'))} average fill" + (f" · up to {f['max_lev']:g}x leverage" if f.get("max_lev") else ""),
            f"4 · **Why** {why}",
            f"5 · **Trader** <{url}>",
        ]
    if sig["kind"] == "exchange_flow":
        into = "INTO" if f.get("direction") == "in" else "OUT OF"
        cps = ", ".join(_clean(c, 20) for c in (f.get("counterparties") or [])[:2])
        return [
            f"🔗 **{_clean(f.get('coin'), 8)} {into} {_clean(f.get('exchange'), 20).upper()} · {score}/100**",
            f"1 · **Who** {'from' if f.get('direction') == 'in' else 'to'} {cps or 'an unknown wallet'} · "
            f"exchange wallet: {_clean(f.get('wallet_label'), 30)}",
            f"2 · **Size** {f.get('amount', 0):,.2f} {_clean(f.get('coin'), 8)} · {money(f.get('usd'))}",
            f"3 · **Price** {price(f.get('price'))} per {_clean(f.get('coin'), 8)} at the time · {_flow_meaning(f)}",
            f"4 · **Why** {why}",
            f"5 · **Transaction** <{url}>",
        ]
    names = ", ".join(_clean(n, 24) for n in (f.get("wallet_names") or [])[:5])
    return [
        f"🐋 **WHALE CLUSTER · {score}/100**",
        f"1 · **Who** {f.get('wallets')} of the followed top wallets within {f.get('span_min', 0):g} min ({names})",
        f"2 · **Size** {money(f.get('usd'))} on \"{_clean(f.get('outcome'), 30)}\" in: {_clean(f.get('title'), 120)}",
        f"3 · **Entry** {f.get('avg_price', 0) * 100:.0f}¢ average",
        f"4 · **Why** {why}",
        f"5 · **Market** <{url}>",
    ]


def render(sig: dict[str, Any]) -> str:
    return "\n".join(lines(sig))[:3500]


_MARKUP = re.compile(r"(\*\*[^*]+\*\*|<https://[^>\s]+>)")


def to_html(text: str) -> str:
    """The neutral markup as Telegram HTML. Everything else is escaped."""
    out = []
    for p in _MARKUP.split(text):
        if p.startswith("**") and p.endswith("**") and len(p) > 4:
            out.append(f"<b>{html.escape(p[2:-2])}</b>")
        elif p.startswith("<https://"):
            out.append(f'<a href="{html.escape(p[1:-1], quote=True)}">open the source</a>')
        else:
            out.append(html.escape(p))
    return "".join(out)


def _bar(score: int) -> str:
    n = max(0, min(10, round(score / 10)))
    fill = "🟩" if score >= 80 else "🟨" if score >= 60 else "🟧"
    return fill * n + "⬜" * (10 - n)


def _e(s: Any, limit: int = 200) -> str:
    return html.escape(_clean(s, limit))


def telegram_card(sig: dict[str, Any]) -> tuple[str, str, str]:
    """The alert as Telegram HTML, plus the source link and its button label.

    The dashboard keeps the plain five lines; Telegram gets a roomier card with a score bar
    and the official source as a button. Every third-party value is cleaned and escaped.
    """
    f = sig["facts"] if isinstance(sig["facts"], dict) else json.loads(sig["facts"])
    ai = sig.get("ai") if isinstance(sig.get("ai"), dict) else json.loads(sig.get("ai") or "{}")
    parts = sig["parts"] if isinstance(sig["parts"], dict) else json.loads(sig["parts"] or "{}")
    why = _clean(ai.get("why"), 220) or fallback_why(sig["kind"], parts)
    score, url = int(sig["score"]), str(sig.get("url") or "")
    if sig["kind"] == "insider_buy":
        ticker = f.get("ticker") or _clean(f.get("issuer"), 40)
        title = _clean(f.get("officer_title")) or " / ".join(
            ROLE_WORDS.get(r, r) for r in (f.get("role") or "other").split(",") if r)
        pct, after, shares = f.get("pct_increase"), f.get("shares_after"), f.get("shares", 0)
        grew = "" if pct is None else (" · new position" if after and after - shares <= 0 else f" · +{pct:g}% to holding")
        head, label = f"🟢 <b>INSIDER BUY</b> · <b>{_e(ticker, 40)}</b>", "📄 Open the Form 4"
        body = [
            f"👤 <b>{_e(f.get('owner'), 80)}</b>, {html.escape(title)}",
            f"🏢 {_e(f.get('issuer'), 60)} · open-market purchase",
            f"💵 <b>{money(f.get('usd'))}</b> · {f.get('shares', 0):,.0f} shares{grew}",
            f"🎯 <b>${f.get('avg_price', 0):,.2f}</b> avg · bought {_e(f.get('tx_date'), 20)} · filed {_e(f.get('filed'), 20)}",
        ]
    elif sig["kind"] == "congress_buy":
        who = ("Sen." if f.get("chamber") == "senate" else "Rep.") + f" {_clean(f.get('member'), 60)}"
        if f.get("state"):
            who += f" ({_clean(f['state'], 4)})"
        lag = f.get("lag_days")
        head, label = f"🏛️ <b>CONGRESS BUY</b> · <b>{_e(f.get('ticker'), 12)}</b>", "📄 Open the disclosure"
        body = [
            f"👤 <b>{html.escape(who)}</b> · account: {_e(', '.join(f.get('owners') or ['Self']), 60)}",
            f"💵 <b>{_e(f.get('amount_label'), 40)}</b> (only a range is required)",
            f"📅 bought {_e(f.get('tx_date') or 'date not given', 20)} · disclosed {_e(f.get('filed'), 20)}"
            + (f", {lag} days later" if lag is not None else ""),
        ]
    elif sig["kind"] == "perp_whale":
        long_ = f.get("side") == "long"
        head = f"{'📈' if long_ else '📉'} <b>HYPERLIQUID {'LONG' if long_ else 'SHORT'}</b> · <b>{_e(f.get('coin'), 12)}</b>"
        label = "👤 Open the trader"
        body = [f"👤 {html.escape(b)}" for b in _trader_bits(f)] + [
            f"💵 <b>{money(f.get('usd'))}</b> new {'long' if long_ else 'short'} · {html.escape(price(f.get('avg_price')))} avg"
            + (f" · up to {f['max_lev']:g}x" if f.get("max_lev") else ""),
        ]
    elif sig["kind"] == "exchange_flow":
        into = f.get("direction") == "in"
        head = f"🔗 <b>{_e(f.get('coin'), 8)} {'INTO' if into else 'OUT OF'} {_e(f.get('exchange'), 20).upper()}</b>"
        label = "🔎 Open the transaction"
        cps = ", ".join(_clean(c, 20) for c in (f.get("counterparties") or [])[:2])
        body = [
            f"💵 <b>{f.get('amount', 0):,.2f} {_e(f.get('coin'), 8)}</b> · {money(f.get('usd'))} at {html.escape(price(f.get('price')))}",
            f"👛 {'from' if into else 'to'} {html.escape(cps or 'an unknown wallet')} · {_e(f.get('wallet_label'), 30)}",
            f"{'🔴' if into else '🟢'} {html.escape(_flow_meaning(f))}",
        ]
    else:
        names = ", ".join(_clean(n, 24) for n in (f.get("wallet_names") or [])[:5])
        head, label = "🐋 <b>WHALE CLUSTER</b> · Polymarket", "📈 Open the market"
        body = [
            f"❓ <b>{_e(f.get('title'), 120)}</b>",
            f"👛 {f.get('wallets')} top wallets within {f.get('span_min', 0):g} min" + (f" ({html.escape(names)})" if names else ""),
            f"💵 <b>{money(f.get('usd'))}</b> on “{_e(f.get('outcome'), 30)}” · {f.get('avg_price', 0) * 100:.0f}¢ avg",
        ]
    out = [head, f"{_bar(score)} <b>{score}</b>/100", "", *body, "", f"💡 <i>{html.escape(why)}</i>"]
    if parts.get("liked"):
        out.append(f"⭐ <b>Liked before</b> · +{int(parts['liked'])} points")
    return "\n".join(out)[:3900], url, label


def configured() -> bool:
    return bool(str(config.get("telegram_bot_token")).strip() and str(config.get("telegram_chat_id")).strip())


async def _telegram(method: str, token: str, *, wait: float = 0, **payload: Any) -> Any:
    """Call the Bot API. Errors never carry the token, which is part of the URL.
    `wait` is extra read time for a long-polling getUpdates."""
    kw: dict[str, Any] = {"timeout": 30 + wait} if wait else {}
    try:
        r = await net.request("POST", f"{TELEGRAM}/bot{token}/{method}", ok=(200,), retries=2, json=payload, **kw)
    except net.HttpError as e:
        if not e.status:
            raise RuntimeError("could not reach Telegram (network error)") from None
        try:
            why = str(json.loads(e.body).get("description") or "")
        except ValueError:
            why = ""
        why = why.replace(token, "…")[:160]
        if e.status == 401 or e.status == 404:
            raise RuntimeError("Telegram rejected the bot token: copy it again from @BotFather") from None
        if e.status == 403:
            raise RuntimeError(f"Telegram refused: {why or 'the bot cannot write to this chat'}. "
                               "Open the chat with your bot and press Start, or add the bot to the group.") from None
        if e.status == 409:
            raise RuntimeError("Another app is reading this bot's messages at the same time (Telegram: "
                               f"{why or 'conflict'}). Use a separate bot for Insider Desk, or type the chat id "
                               "by hand (message @userinfobot: it replies with your Id).") from None
        if "chat not found" in why.lower():
            raise RuntimeError("Telegram can't find that chat. Send your bot a message, clear the chat id "
                               "and press Test Telegram to find it again.") from None
        raise RuntimeError(f"Telegram rejected the message (HTTP {e.status}{': ' + why if why else ''})") from None
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram said no: {str(data.get('description') or 'unknown error')[:160]}")
    return data.get("result")


def _chat_of(update: dict[str, Any]) -> dict[str, Any] | None:
    """The chat any kind of update came from (message, edit, channel post, button, being added...)."""
    for v in update.values():
        if not isinstance(v, dict):
            continue
        chat = v.get("chat") or (v.get("message") or {}).get("chat")
        if isinstance(chat, dict) and chat.get("id") is not None:
            return chat
        who = v.get("from")
        if isinstance(who, dict) and who.get("id") is not None and not who.get("is_bot"):
            return {"id": who["id"], "type": "private", "first_name": who.get("first_name"),
                    "last_name": who.get("last_name"), "username": who.get("username")}
    return None


FIND_WAIT = 25  # seconds Test Telegram listens for your first message


async def find_chat() -> dict[str, Any]:
    """The most recent chat that wrote to the bot (or added it), from getUpdates.

    Listens for up to FIND_WAIT seconds, so you can press Test Telegram first and then write
    to the bot. When nothing arrives it says which bot it was listening as, because the usual
    cause is writing to a different bot than the token belongs to.
    """
    token = str(config.get("telegram_bot_token")).strip()
    if not token:
        raise RuntimeError("no Telegram bot token set")
    me = await _telegram("getMe", token) or {}
    bot = f"@{me['username']}" if me.get("username") else "your bot"
    hook = await _telegram("getWebhookInfo", token) or {}
    if hook.get("url"):
        raise RuntimeError(f"{bot} already sends its messages to another app (a webhook is set), so this app can't "
                           "see them. Create a separate bot with @BotFather for Insider Desk, or type the chat id by "
                           "hand (message @userinfobot in Telegram: it replies with your Id).")
    # No allowed_updates filter: the default set, so an earlier filter set by anything else is reset too.
    updates = await _telegram("getUpdates", token, wait=FIND_WAIT, limit=100, timeout=FIND_WAIT)
    for u in reversed(updates or []):
        chat = _chat_of(u) if isinstance(u, dict) else None
        if chat:
            name = chat.get("title") or " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) \
                or chat.get("username") or "chat"
            return {"id": str(chat["id"]), "name": str(name)[:60], "type": chat.get("type", ""), "bot": bot}
    raise RuntimeError(f"{bot} got no message in the last {FIND_WAIT} seconds or the last day. Check that you are "
                       f"writing to {bot} (this token's bot), send it any message, and press Test Telegram again. "
                       "Or type the chat id by hand: message @userinfobot in Telegram, it replies with your Id.")


async def send(text: str) -> None:
    await send_html(to_html(text)[:4000])


async def send_html(text: str, button: tuple[str, str] | None = None) -> None:
    """Send ready Telegram HTML, optionally with one link button under it."""
    token = str(config.get("telegram_bot_token")).strip()
    chat = str(config.get("telegram_chat_id")).strip()
    if not token:
        raise RuntimeError("no Telegram bot token set")
    if not chat:
        raise RuntimeError("no Telegram chat id set: press Test Telegram to find it")
    extra: dict[str, Any] = {}
    if button and button[1].startswith("https://"):
        extra["reply_markup"] = {"inline_keyboard": [[{"text": button[0], "url": button[1]}]]}
    await _telegram("sendMessage", token, chat_id=chat, text=text, parse_mode="HTML",
                    link_preview_options={"is_disabled": True}, **extra)


async def alert(sig: dict[str, Any]) -> bool:
    """Send one brief. Returns False (and leaves the signal un-alerted) if Telegram isn't set up or fails."""
    if not configured():
        return False
    try:
        text, url, label = telegram_card(sig)
        await send_html(text, (label, url))
    except Exception as e:
        db.log(NAME, f"alert not delivered: {e}", "error")
        return False
    db.log(NAME, f"sent to Telegram: {sig['title']} ({sig['score']}/100)")
    return True


def funnel(hours: float | None = 24) -> dict[str, Any]:
    """Totals for the last `hours` (None = since install)."""
    since = db.bucket(hours) if hours is not None else ""
    rows = db.all("SELECT bot, metric, SUM(n) AS n FROM funnel WHERE bucket > ? GROUP BY bot, metric", (since,))
    out: dict[str, Any] = {"scanned": 0, "killed": 0, "survivors": 0, "ai_noise": 0, "alerts": 0, "reasons": {}, "bots": {}}
    for r in rows:
        bot = out["bots"].setdefault(r["bot"], {"scanned": 0, "killed": 0, "survivors": 0, "ai_noise": 0, "alerts": 0})
        if r["metric"].startswith("killed:"):
            out["killed"] += r["n"]
            bot["killed"] += r["n"]
            key = r["metric"][7:]
            out["reasons"][key] = out["reasons"].get(key, 0) + r["n"]
        elif r["metric"] in bot:
            out[r["metric"]] += r["n"]
            bot[r["metric"]] += r["n"]
    # Whale buys that never joined a cluster are noise too, just never individually "killed".
    w = out["bots"].get("whales")
    if w:
        loose = max(0, w["scanned"] - w["killed"] - w["survivors"])
        w["killed"] += loose
        out["killed"] += loose
        if loose:
            out["reasons"]["no_cluster"] = loose
    out["noise_pct"] = round(100 * (out["killed"] + out["ai_noise"]) / out["scanned"], 1) if out["scanned"] else None
    return out


def digest_text() -> str:
    f = funnel(24)
    head = (f"📋 **Insider Desk · last 24 hours**\n"
            f"{f['scanned']:,} filings and trades scanned → {f['killed'] + f['ai_noise']:,} killed as noise"
            + (f" ({f['noise_pct']:g}%)" if f["noise_pct"] is not None else "")
            + f" → {max(0, f['survivors'] - f['ai_noise']):,} survivors → {f['alerts']:,} alerts")
    top = db.all("SELECT title, score, url FROM signals WHERE created_ts >= ? AND ai_status <> 'noise' "
                 "ORDER BY score DESC, id DESC LIMIT 5", (db.now() - 86400,))
    body = "\n".join(f"• **{r['score']}** {_clean(r['title'], 110)} <{r['url']}>" for r in top) or "• nothing survived the filters"
    rec = results.summary(int(config.get("min_score")))["all"]
    track = (f"Track record: {rec['hit_rate']}% right ({rec['right']} right, {rec['wrong']} wrong, "
             f"{rec['pending']} open)\n" if rec["hit_rate"] is not None else "")
    st = llm.status()
    tail = track + f"Claude calls today: {st['calls_today']}/{st['daily_cap']}" + (f" · {st['detail']}" if st["detail"] else "")
    return f"{head}\n**Top signals**\n{body}\n{tail}"


def local_now() -> datetime:
    """Now in the configured time zone, falling back to the container's own."""
    name = str(config.get("timezone") or "").strip()
    if name:
        try:
            return datetime.now(ZoneInfo(name))
        except Exception:
            pass
    return datetime.now().astimezone()


async def run_once() -> str | None:
    """Runs every minute; sends the digest once a day at the configured local hour."""
    if not config.get("digest_enabled") or not configured():
        return "digest off" if not config.get("digest_enabled") else "waiting: connect Telegram in Settings"
    now = local_now()
    today = now.strftime("%Y-%m-%d")
    if now.hour != int(config.get("digest_hour")) or db.kv_get("digest_day") == today:
        return f"next digest at {int(config.get('digest_hour')):02d}:00 {now.tzname() or ''}".rstrip()
    await send(digest_text())
    db.kv_set("digest_day", today)
    db.log(NAME, "daily digest sent")
    return "digest sent"
