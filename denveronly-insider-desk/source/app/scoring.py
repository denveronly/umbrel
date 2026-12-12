"""The convergence rubric. Every number here is computed in code from filed facts.

Claude contributes only the judgement calls (does this committee oversee this company?
is this whale market about the same thing? do the footnotes make it noise?) as enums,
which map to fixed points below. It never supplies a dollar figure, a price or a score.

Each kind of signal is scored out of 100. A lone big purchase lands around 40-55 by
design: 80+ needs independent things lining up (a cluster, a committee match, overlap).
"""
from __future__ import annotations

import math
import re
from typing import Any

# kind -> part -> max points (what the dashboard shows as "x / max")
# "liked" is yours, not the rubric's: +5 when you liked an earlier move by the same insider,
# member or wallet. The total is still capped at 100.
LIKED = 5
MAX = {
    "insider_buy": {"size": 25, "role": 20, "conviction": 10, "cluster": 25, "congress": 10, "whales": 5, "adjust": 5,
                    "liked": LIKED},
    "congress_buy": {"size": 25, "freshness": 15, "committee": 25, "cluster": 20, "insiders": 10, "whales": 5, "adjust": 0,
                     "liked": LIKED},
    "whale_cluster": {"wallets": 40, "size": 25, "price": 15, "equities": 15, "adjust": 5, "liked": LIKED},
    "perp_whale": {"wallets": 30, "size": 25, "trader": 25, "flows": 15, "adjust": 5, "liked": LIKED},
    "exchange_flow": {"size": 40, "repeat": 25, "perps": 30, "adjust": 5, "liked": LIKED},
}
# Parts that only Claude can award.
AI_PARTS = {
    "insider_buy": ("whales", "adjust"),
    "congress_buy": ("committee", "whales"),
    "whale_cluster": ("equities", "adjust"),
    "perp_whale": ("adjust",),
    "exchange_flow": ("adjust",),
}
ADJUST_MIN = -15

_TOP_ROLE = re.compile(r"\b(ceo|chief executive|cfo|chief financial|chair(man|woman|person)?|founder|president)\b", re.I)


def insider_size(usd: float) -> int:
    if usd <= 0:
        return 0
    lo, hi = math.log10(250_000), math.log10(5_000_000)
    pts = 8 + (math.log10(usd) - lo) / (hi - lo) * 17
    return int(round(max(0, min(25, pts))))


def insider_role(role: str, title: str | None) -> int:
    roles = set((role or "").split(","))
    if title and _TOP_ROLE.search(title):
        return 20
    if "officer" in roles:
        return 14
    if "director" in roles:
        return 10
    if "ten_percent" in roles:
        return 5
    return 3


def insider_conviction(pct_increase: float | None) -> int:
    """How much the purchase grew the insider's own holding."""
    if pct_increase is None:
        return 3
    if pct_increase >= 50:
        return 10
    if pct_increase >= 20:
        return 7
    if pct_increase >= 5:
        return 4
    return 1


def congress_size(amount_min: float | None) -> int:
    a = amount_min or 0
    for floor, pts in ((1_000_000, 25), (500_000, 21), (250_000, 18), (100_000, 14), (50_000, 10), (15_000, 6)):
        if a >= floor:
            return pts
    return 2


def congress_freshness(lag_days: int | None) -> int:
    """Members have up to 45 days to disclose. A trade disclosed within a week is rare and worth more."""
    if lag_days is None:
        return 4
    if lag_days <= 7:
        return 15
    if lag_days <= 15:
        return 10
    if lag_days <= 30:
        return 6
    return 2


def whale_wallets(n: int) -> int:
    return 40 if n >= 5 else 30 if n == 4 else 20 if n == 3 else 10 if n == 2 else 0


def whale_size(usd: float) -> int:
    for floor, pts in ((500_000, 25), (100_000, 20), (25_000, 12), (5_000, 6)):
        if usd >= floor:
            return pts
    return 2


def whale_price(avg: float) -> int:
    """Buying near 0 or 1 carries little information; mid-priced buys are a real opinion."""
    if 0.15 <= avg <= 0.85:
        return 15
    if 0.05 <= avg < 0.15 or 0.85 < avg <= 0.92:
        return 8
    return 0


def _ladder(usd: float, steps: tuple[tuple[float, int], ...], scale: float, floor_pts: int) -> int:
    for floor, pts in steps:
        if usd >= floor * scale:
            return pts
    return floor_pts


def coin_scale(coin: str | None) -> float:
    """Smaller coins trade a tenth of Bitcoin's size, so their size steps are a tenth too."""
    return 1.0 if str(coin or "").upper() in ("BTC", "ETH") else 0.1


def perp_wallets(n: int) -> int:
    return 30 if n >= 4 else 24 if n == 3 else 18 if n == 2 else 10 if n == 1 else 0


def perp_size(usd: float, coin: str | None) -> int:
    return _ladder(usd, ((25e6, 25), (10e6, 20), (5e6, 15), (1e6, 10), (250e3, 6)), coin_scale(coin), 2)


def perp_trader(best_rank: int) -> int:
    """Rank on the monthly profit board of the best trader in the signal; 0 = a wallet you added yourself."""
    if best_rank <= 0:
        return 12
    return 25 if best_rank <= 5 else 20 if best_rank <= 10 else 14 if best_rank <= 25 else 8


def flow_size(usd: float, coin: str | None) -> int:
    return _ladder(usd, ((100e6, 40), (50e6, 34), (25e6, 28), (10e6, 20), (5e6, 14)), coin_scale(coin), 8)


def _clamp(v: Any, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return 0


def score(kind: str, facts: dict[str, Any], ctx: dict[str, Any], ai: dict[str, Any] | None) -> dict[str, int]:
    """Points per part. `ctx` is what else the database knows about this ticker (see convergence.context)."""
    ai = ai or {}
    committee = ai.get("committee_match", "none")
    whales = 5 if ai.get("whale_overlap") == "related" else 0
    if kind == "insider_buy":
        others = ctx.get("other_insiders", 0)
        parts = {
            "size": insider_size(facts.get("usd", 0)),
            "role": insider_role(facts.get("role", ""), facts.get("officer_title")),
            "conviction": insider_conviction(facts.get("pct_increase")),
            "cluster": 25 if others >= 2 else 15 if others == 1 else 0,
            "congress": (6 + {"strong": 4, "plausible": 2}.get(committee, 0)) if ctx.get("congress_buys") else 0,
            "whales": whales,
            "adjust": _clamp(ai.get("adjust", 0), ADJUST_MIN, 5),
        }
    elif kind == "congress_buy":
        others = ctx.get("other_members", 0)
        parts = {
            "size": congress_size(facts.get("amount_min")),
            "freshness": congress_freshness(facts.get("lag_days")),
            "committee": {"strong": 25, "plausible": 12}.get(committee, 0),
            "cluster": 20 if others >= 2 else 10 if others == 1 else 0,
            "insiders": 10 if ctx.get("insider_buys") else 0,
            "whales": whales,
            "adjust": _clamp(ai.get("adjust", 0), ADJUST_MIN, 0),
        }
    elif kind == "whale_cluster":
        parts = {
            "wallets": whale_wallets(facts.get("wallets", 0)),
            "size": whale_size(facts.get("usd", 0)),
            "price": whale_price(facts.get("avg_price", 0)),
            "equities": {"direct": 15, "related": 8}.get(ai.get("equity_overlap", "none"), 0),
            "adjust": _clamp(ai.get("adjust", 0), ADJUST_MIN, 5),
        }
    elif kind == "perp_whale":
        agree = ctx.get("flows_agree", 0)
        parts = {
            "wallets": perp_wallets(facts.get("wallets", 0)),
            "size": perp_size(facts.get("usd", 0), facts.get("coin")),
            "trader": perp_trader(int(facts.get("best_rank") or 0)),
            "flows": 15 if agree >= 2 else 10 if agree == 1 else 0,
            "adjust": _clamp(ai.get("adjust", 0), ADJUST_MIN, 5),
        }
    elif kind == "exchange_flow":
        same, perps = ctx.get("same_flows", 0), ctx.get("perps_agree", 0)
        parts = {
            "size": flow_size(facts.get("usd", 0), facts.get("coin")),
            "repeat": 25 if same >= 3 else 18 if same == 2 else 10 if same == 1 else 0,
            "perps": 30 if perps >= 2 else 20 if perps == 1 else 0,
            "adjust": _clamp(ai.get("adjust", 0), ADJUST_MIN, 5),
        }
    else:
        raise ValueError(f"unknown signal kind: {kind}")
    parts["liked"] = LIKED if ctx.get("liked_before") else 0
    return parts


def total(parts: dict[str, int]) -> int:
    return max(0, min(100, sum(parts.values())))


def ceiling(kind: str, parts: dict[str, int]) -> int:
    """Best score still possible if Claude awarded everything it can. Used to skip pointless calls."""
    best = dict(parts)
    for p in AI_PARTS[kind]:
        best[p] = MAX[kind][p]
    if kind == "insider_buy" and parts.get("congress"):
        best["congress"] = MAX[kind]["congress"]
    return total(best)
