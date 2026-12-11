"""BRIEF: five lines on Discord. Who, exact size, entry price, why it scored, the official link.

Every figure in a brief is formatted here from filed facts. Claude supplies only the "why"
sentence; if Claude is unavailable the sentence is built from the score breakdown instead.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .. import config, db, llm, net, scoring

NAME = "brief"
WEBHOOK = re.compile(r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+/?$")

PART_WORDS = {
    "size": "size of the purchase", "role": "seniority of the buyer", "conviction": "how much it grew their holding",
    "cluster": "other buyers in the same name", "congress": "a member of Congress also bought",
    "insiders": "company insiders also bought", "committee": "committee jurisdiction",
    "freshness": "how quickly it was disclosed", "whales": "related prediction-market buying",
    "wallets": "number of top wallets", "price": "mid-range entry price", "equities": "overlap with equity signals",
}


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
    """Third-party text going into Discord: one line, no markdown tricks, no pings."""
    s = " ".join(str(s or "").split())
    s = re.sub(r"[`*_~|>\[\]()]", "", s).replace("@", "@​")
    return s[:limit]


def fallback_why(kind: str, parts: dict[str, int]) -> str:
    top = sorted(((v, k) for k, v in parts.items() if v > 0 and k != "adjust"), reverse=True)[:3]
    if not top:
        return "Passed the hard filters; nothing else stands out."
    return "Scored on " + ", ".join(f"{PART_WORDS.get(k, k)} ({v}/{scoring.MAX[kind][k]})" for v, k in top) + "."


def lines(sig: dict[str, Any]) -> list[str]:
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
    return "\n".join(lines(sig))[:1900]


async def send(text: str) -> None:
    url = str(config.get("discord_webhook_url")).strip()
    if not url:
        raise RuntimeError("no Discord webhook set")
    if not WEBHOOK.match(url):
        raise RuntimeError("the Discord webhook URL doesn't look like https://discord.com/api/webhooks/<id>/<token>")
    try:
        await net.request("POST", url, ok=(200, 204), retries=3,
                          json={"content": text[:1990], "flags": 4, "allowed_mentions": {"parse": []}})
    except net.HttpError as e:
        # never echo the URL: it is the secret
        if not e.status:
            raise RuntimeError("could not reach Discord (network error)") from None
        raise RuntimeError(f"Discord rejected the message (HTTP {e.status})") from None


async def alert(sig: dict[str, Any]) -> bool:
    """Send one brief. Returns False (and leaves the signal un-alerted) if Discord isn't set up or fails."""
    if not str(config.get("discord_webhook_url")).strip():
        return False
    try:
        await send(render(sig))
    except Exception as e:
        db.log(NAME, f"alert not delivered: {e}", "error")
        return False
    db.log(NAME, f"pinged Discord: {sig['title']} ({sig['score']}/100)")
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
    st = llm.status()
    tail = f"Claude calls today: {st['calls_today']}/{st['daily_cap']}" + (f" · {st['detail']}" if st["detail"] else "")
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
    if not config.get("digest_enabled") or not str(config.get("discord_webhook_url")).strip():
        return "digest off" if not config.get("digest_enabled") else "waiting: add a Discord webhook in Settings"
    now = local_now()
    today = now.strftime("%Y-%m-%d")
    if now.hour != int(config.get("digest_hour")) or db.kv_get("digest_day") == today:
        return f"next digest at {int(config.get('digest_hour')):02d}:00 {now.tzname() or ''}".rstrip()
    await send(digest_text())
    db.kv_set("digest_day", today)
    db.log(NAME, "daily digest sent")
    return "digest sent"
