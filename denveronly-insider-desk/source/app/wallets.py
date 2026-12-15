"""WALLET PROFILE: how good is one Polymarket wallet, really?

Pulls the wallet's public positions from the Polymarket Data API and turns them into a track
record: resolved bets, win rate, profit and ROI, the same split by kind of market (esports,
sports, politics, crypto...), the open book, and how the desk's own signals with this wallet
turned out.

A bet counts as resolved when the position is closed (sold or redeemed) or its market has
resolved but it was never redeemed (losers usually are never redeemed, so skipping those would
make every wallet look like a genius). Won = it made money, lost = it lost money.

Like whales.py this tries the v2 Data API first and falls back to v1, accepting either spelling.
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from typing import Any

from . import config, db, net, predict
from .bots.whales import _f, _pick, _ts, _when, unwrap

TTL = 15 * 60
GAMMA = "https://gamma-api.polymarket.com"
ADDR = re.compile(r"0x[0-9a-fA-F]{40}")
V2_PAGES = 5        # x 1000 rows per status
V1_CLOSED_PAGES = 40  # x 50 rows
V1_OPEN_PAGES = 4   # x 500 rows
FREE_BELOW = 1.0    # USD: a position bought for less has no real stake (split/convert/dust)

# Kind of market, guessed from its title and slug. First match wins, so esports sits before
# sports ("A vs B") and crypto before everything ("Bitcoin up or down").
CATEGORIES: list[tuple[str, str, re.Pattern[str]]] = [
    ("esports", "Esports", re.compile(
        r"counter-strike|\bcs ?2\b|\bcs:?go\b|\bdota\b|league of legends|\blol\b|valorant|overwatch|rocket league|"
        r"call of duty|starcraft|rainbow six|\bmlbb\b|mobile legends|honor of kings|\besports?\b|\biem\b|\bblast\b|\bpgl\b|"
        r"\besl\b|\blck\b|\blec\b|\blpl\b|\bvct\b|^(cs2|csgo|dota2|lol|val|r6|codm?|ow|mlbb)-", re.I)),
    ("crypto", "Crypto", re.compile(
        r"bitcoin|\bbtc\b|ethereum|\beth\b|solana|\bsol\b|\bxrp\b|dogecoin|\bdoge\b|crypto|up or down|\bbnb\b|"
        r"hyperliquid|\bhype\b|memecoin|\bfdv\b|airdrop|\btoken\b", re.I)),
    ("economy", "Economy & markets", re.compile(
        r"\bfed\b|interest rate|rate cut|rate hike|\bcpi\b|inflation|\bgdp\b|recession|unemployment|jobs report|"
        r"s&p|nasdaq|dow jones|\bstocks?\b|earnings|\bipo\b|treasury|tesla|nvidia|apple|market cap", re.I)),
    ("politics", "Politics & world", re.compile(
        r"election|president|trump|biden|harris|vance|senate|congress|governor|mayor|parliament|prime minister|"
        r"\bvote\b|nominee|nomination|democrat|republican|\bgop\b|putin|zelensk|ukraine|russia|israel|gaza|iran|"
        r"ceasefire|\bwar\b|tariff|supreme court|impeach|cabinet|primary|\bpope\b|nato|china|minister", re.I)),
    ("sports", "Sports", re.compile(
        r"\bnba\b|\bnfl\b|\bnhl\b|\bmlb\b|\bufc\b|\bmma\b|\bwnba\b|\bncaa\b|premier league|champions league|la liga|"
        r"serie a|bundesliga|ligue 1|\bepl\b|\bmls\b|tennis|\batp\b|\bwta\b|\bf1\b|formula 1|grand prix|fifa|world cup|"
        r"super bowl|stanley cup|\bboxing\b|\bgolf\b|\bpga\b|cricket|\bipl\b|olympic|\bfc\b|\bvs\.?\b|\bo/u\b|spread|"
        r"^(nba|nfl|nhl|mlb|epl|ucl|mls|atp|wta|ufc|cbb|cfb|lal|sea|bun|fl1)-", re.I)),
    ("culture", "Culture & tech", re.compile(
        r"oscar|grammy|emmy|movie|box office|album|spotify|billboard|tweet|elon|musk|openai|chatgpt|\bai\b|"
        r"youtube|tiktok|mrbeast|taylor swift|netflix|time person of the year|eurovision", re.I)),
]
CAT_LABEL = {k: label for k, label, _ in CATEGORIES} | {"other": "Other"}


def category(title: str, slug: str = "") -> str:
    for text in (title or "", slug or ""):  # the title decides; the slug only when the title says nothing
        for key, _, rx in CATEGORIES:
            if rx.search(text):
                return key
    return "other"


def is_address(s: str) -> bool:
    return bool(ADDR.fullmatch((s or "").strip()))


# --- normalising both API generations -------------------------------------------------------

def norm_position(row: dict[str, Any], status: str | None = None) -> dict[str, Any] | None:
    """One position as {state, cost, pnl, value, ...}. state: won/lost/flat (resolved) or open."""
    cond = str(_pick(row, "condition_id", "conditionId", default="")).lower()
    if not cond:
        return None
    st = str(status or _pick(row, "status", default="")).upper()
    avg = _f(_pick(row, "avg_price", "avgPrice"))
    bought = _f(_pick(row, "total_size", "totalBought"))
    size = _f(_pick(row, "current_size", "size"))
    # The stake is every share ever bought x the average entry price. total_cost_usdc / entry_cost_usdc
    # (v2) and initialValue (v1) are the basis of what is still held: ~0 or a small leftover once closed.
    cost = avg * bought or _f(_pick(row, "total_cost_usdc", "entry_cost_usdc", "initialValue"))
    cur = _f(_pick(row, "current_price", "curPrice"))
    value = _f(_pick(row, "current_value", "currentValue"))
    realized = _f(_pick(row, "realized_pnl", "realizedPnl"))
    redeemable = bool(_pick(row, "redeemable", default=False)) or st in ("REDEEMABLE", "REDEEMABLE_LOST")
    if st == "CLOSED" or (not st and "cashPnl" not in row and "current_value" not in row and "currentValue" not in row):
        resolved, pnl = True, realized                       # v2 CLOSED or v1 /closed-positions
    elif redeemable or st == "REDEEMABLE_LOST":
        resolved = True                                      # market resolved, position still sitting there
        tot = _pick(row, "total_pnl")
        pnl = _f(tot) if tot is not None else _f(_pick(row, "cashPnl", "unrealized_pnl")) + realized
        if st == "REDEEMABLE_LOST" and pnl >= 0:
            pnl = -(cost or avg * size)
    else:
        resolved = False
        pnl = _f(_pick(row, "unrealized_pnl", "cashPnl")) + realized
    ts = _ts(_pick(row, "last_event_at", "timestamp", default=0)) or (_when(_pick(row, "end_date", "endDate")) or 0)
    title = str(_pick(row, "title", default=""))[:200]
    slug = str(_pick(row, "slug", default=""))
    ev = str(_pick(row, "event_slug", "eventSlug", default=""))
    state = "open" if not resolved else ("won" if pnl > 0.005 else "lost" if pnl < -0.005 else "flat")
    # Average exit price per share: what they got back, sold or redeemed. Near 0 or 1 = held to the end;
    # anything in between = sold (at least partly) before the market settled.
    exit_price = how = None
    if resolved and bought > 0:
        exit_price = round(max(0.0, min(1.0, avg + pnl / bought)), 4)
        how = "held" if exit_price <= 0.03 or exit_price >= 0.97 else "sold"
    return {"condition_id": cond, "outcome": str(_pick(row, "outcome", default="")), "title": title, "slug": slug,
            "event_slug": ev, "cost": round(cost, 2), "pnl": round(pnl, 2), "value": round(value, 2),
            "price": round(cur, 4), "avg_price": round(avg, 4), "ts": ts, "state": state,
            "exit_price": exit_price, "how": how,
            "category": category(title, slug or ev), "name": str(_pick(row, "name", "pseudonym", default=""))[:60]}


# --- fetching -------------------------------------------------------------------------------

def _base() -> str:
    return str(config.get("polymarket_api")).rstrip("/")


async def _v2(wallet: str, pages: int = V2_PAGES) -> tuple[list[dict[str, Any]], bool]:
    rows, truncated = [], False
    for status in ("CLOSED", "REDEEMABLE", "REDEEMABLE_LOST", "OPEN"):
        cursor = None
        for page in range(pages):
            # Newest first. The default for CLOSED is biggest profit first, which for a wallet with more
            # bets than we read keeps only the winners and makes the win rate look like 95%+.
            params: dict[str, Any] = {"user": wallet, "status": status, "limit": 1000,
                                      "sort_by": "TIMESTAMP", "sort_direction": "DESC"}
            if cursor:
                params["cursor"] = cursor
            r = (await net.get(_base() + "/v2/positions", params=params, retries=1)).json()
            rows += [p for p in (norm_position(x, status) for x in unwrap(r)) if p]
            cursor = ((r.get("pagination") or {}) if isinstance(r, dict) else {}).get("next_cursor")
            if not cursor:
                break
            if page == pages - 1:
                truncated = True
    return rows, truncated


async def _v1(wallet: str, pages: int = V1_CLOSED_PAGES) -> tuple[list[dict[str, Any]], bool]:
    rows, truncated = [], False
    for i in range(pages):
        got = unwrap((await net.get(_base() + "/closed-positions", params={
            "user": wallet, "limit": 50, "offset": i * 50, "sortBy": "TIMESTAMP", "sortDirection": "DESC"}, retries=1)).json())
        rows += [p for p in (norm_position(x, "CLOSED") for x in got) if p]
        if len(got) < 50:
            break
        truncated = i == pages - 1
    for i in range(V1_OPEN_PAGES):
        got = unwrap((await net.get(_base() + "/positions", params={
            "user": wallet, "limit": 500, "offset": i * 500, "sizeThreshold": 0}, retries=1)).json())
        rows += [p for p in (norm_position(x, "") for x in got) if p]
        if len(got) < 500:
            break
    return rows, truncated


async def fetch_positions(wallet: str, light: bool = False) -> tuple[list[dict[str, Any]], bool, str]:
    first = db.kv_get("polymarket_gen", "v2")
    last: Exception | None = None
    for gen in (first, "v1" if first == "v2" else "v2"):
        try:
            rows, truncated = await (_v2(wallet, 1) if gen == "v2" else _v1(wallet, 20)) if light else \
                await (_v2 if gen == "v2" else _v1)(wallet)
            return rows, truncated, gen
        except net.Blocked:
            raise
        except (net.HttpError, ValueError) as e:
            last = e
    raise last or RuntimeError("Polymarket API unreachable")


# --- the numbers ----------------------------------------------------------------------------

def _tally(rows: list[dict[str, Any]]) -> dict[str, Any]:
    won = sum(1 for r in rows if r["state"] == "won")
    lost = sum(1 for r in rows if r["state"] == "lost")
    cost, pnl = sum(r["cost"] for r in rows), sum(r["pnl"] for r in rows)
    return {"n": len(rows), "won": won, "lost": lost,
            "win_rate": round(100 * won / (won + lost), 1) if won + lost else None,
            "pnl": round(pnl, 2), "cost": round(cost, 2), "roi": round(100 * pnl / cost, 1) if cost > 0 else None,
            "avg_bet": round(cost / len(rows), 2) if rows else 0}


def _url(r: dict[str, Any]) -> str:
    slug = r.get("event_slug") or r.get("slug")
    return f"https://polymarket.com/event/{slug}" if slug else ""


def analyse(wallet: str, positions: list[dict[str, Any]], *, about: str = "") -> dict[str, Any]:
    seen, uniq = set(), []
    for p in positions:  # a position can show in two lists while it is being redeemed
        key = (p["condition_id"], p["outcome"])
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    # Positions with no real purchase price (under $1): shares that came from a split, a merge or a
    # neg-risk conversion, or dust. Their P&L is real but has no stake behind it, so they would make
    # win rate and ROI meaningless; they are counted apart. Zero-cost, zero-result ones are hidden.
    allres = sorted((p for p in uniq if p["state"] != "open"), key=lambda p: -p["ts"])
    resolved = [p for p in allres if p["cost"] >= FREE_BELOW]
    free = [p for p in allres if p["cost"] < FREE_BELOW]
    opened = sorted((p for p in uniq if p["state"] == "open" and (p["cost"] >= FREE_BELOW or p["value"] >= FREE_BELOW)),
                    key=lambda p: -p["value"])
    shown = [p for p in allres if p["cost"] >= FREE_BELOW or abs(p["pnl"]) >= FREE_BELOW]
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in resolved:
        groups[p["category"]].append(p)
    by_cat = sorted(({"category": k, "label": CAT_LABEL[k], **_tally(v)} for k, v in groups.items()), key=lambda c: -c["n"])
    recent30 = [p for p in resolved if p["ts"] >= db.now() - 30 * 86400]
    pick = lambda p: {"title": p["title"], "outcome": p["outcome"], "cost": p["cost"], "pnl": p["pnl"], "ts": p["ts"],  # noqa: E731
                      "state": p["state"], "category": p["category"], "avg_price": p["avg_price"], "url": _url(p),
                      "exit_price": p.get("exit_price"), "how": p.get("how"), "price": p.get("price"),
                      "free": p["cost"] < FREE_BELOW}
    best = max(resolved, key=lambda p: p["pnl"], default=None)
    worst = min(resolved, key=lambda p: p["pnl"], default=None)
    lb = db.one("SELECT name, pnl, vol, rank FROM whale_wallets WHERE wallet=?", (wallet,))
    name = (lb["name"] if lb else "") or next((p["name"] for p in uniq if p["name"]), "")
    focus = category(about) if about else None
    return {
        "wallet": wallet, "name": name, "profile_url": f"https://polymarket.com/profile/{wallet}",
        "followed": dict(lb) if lb else None,
        "resolved": _tally(resolved), "last_30d": _tally(recent30),
        "open": {"n": len(opened), "value": round(sum(p["value"] for p in opened), 2),
                 "unrealized": round(sum(p["pnl"] for p in opened), 2)},
        "by_category": by_cat, "focus": focus, "focus_label": CAT_LABEL.get(focus or "", None),
        "form": "".join({"won": "W", "lost": "L"}.get(p["state"], "·") for p in resolved[:20]),
        "best": pick(best) if best and best["pnl"] > 0 else None,
        "worst": pick(worst) if worst and worst["pnl"] < 0 else None,
        "recent": [pick(p) for p in shown[:25]],
        "free": {"n": len(free), "pnl": round(sum(p["pnl"] for p in free), 2),
                 "hidden": sum(1 for p in free if abs(p["pnl"]) < FREE_BELOW)},
        "open_bets": [pick(p) | {"value": p["value"], "price": p["price"]} for p in opened[:15]],
        "desk": desk_record(wallet),
    }


def desk_record(wallet: str) -> dict[str, Any]:
    """The desk's own whale signals that included this wallet, and how they turned out."""
    rows = db.all("SELECT id, title, score, result, created_ts, facts FROM signals WHERE kind='whale_cluster' AND facts LIKE ? "
                  "ORDER BY created_ts DESC", (f"%{wallet}%",))
    rows = [r for r in rows if wallet in (json.loads(r["facts"]).get("wallet_usd") or {})]
    right = sum(1 for r in rows if r["result"] == "right")
    wrong = sum(1 for r in rows if r["result"] == "wrong")
    return {"signals": len(rows), "right": right, "wrong": wrong,
            "hit_rate": round(100 * right / (right + wrong), 1) if right + wrong else None,
            "items": [{"id": r["id"], "title": r["title"], "score": r["score"], "result": r["result"], "ts": r["created_ts"]}
                      for r in rows[:10]]}


async def profile(wallet: str, *, refresh: bool = False, about: str = "") -> dict[str, Any]:
    wallet = wallet.strip().lower()
    if not is_address(wallet):
        raise ValueError("not a wallet address (0x followed by 40 hex characters)")
    key = f"wallet_pos5:{wallet}"  # v2 of the cache: 1.6.0/1.6.1 stakes and order were wrong
    cached = db.kv_get(key)
    if cached and not refresh and db.now() - cached["ts"] < TTL:
        rows, truncated, ts = cached["rows"], cached["truncated"], cached["ts"]
    else:
        rows, truncated, _ = await fetch_positions(wallet)
        ts = db.now()
        db.kv_set(key, {"ts": ts, "rows": rows, "truncated": truncated})
        _forget_old()
    out = analyse(wallet, rows, about=about)
    out.update({"fetched_ts": ts, "truncated": truncated})
    return out


def _forget_old() -> None:
    """Keep at most 30 cached wallets."""
    db.run("DELETE FROM kv WHERE key LIKE 'wallet_positions:%' OR key LIKE 'wallet_pos2:%' OR key LIKE 'wallet_pos3:%' OR key LIKE 'wallet_pos4:%'")  # older caches
    keys = db.all("SELECT key FROM kv WHERE key LIKE 'wallet_pos5:%' ORDER BY key")
    if len(keys) > 30:
        stamps = sorted(((db.kv_get(k["key"]) or {}).get("ts", 0), k["key"]) for k in keys)
        for _, k in stamps[:len(keys) - 30]:
            db.run("DELETE FROM kv WHERE key=?", (k,))


async def search(q: str) -> list[dict[str, Any]]:
    """Followed wallets matching a name or address, then Polymarket profiles by name."""
    q = q.strip()
    if not q:
        return [{"wallet": r["wallet"], "name": r["name"], "rank": r["rank"], "pnl": r["pnl"], "followed": True}
                for r in db.all("SELECT * FROM whale_wallets ORDER BY rank LIMIT 50")]
    if is_address(q):
        return [{"wallet": q.lower(), "name": "", "followed": False}]
    out = [{"wallet": r["wallet"], "name": r["name"], "rank": r["rank"], "pnl": r["pnl"], "followed": True}
           for r in db.all("SELECT * FROM whale_wallets WHERE name LIKE ? OR wallet LIKE ? ORDER BY rank LIMIT 20",
                           (f"%{q}%", f"%{q.lower()}%"))]
    try:
        r = (await net.get(f"{GAMMA}/public-search", params={"q": q[:60], "search_profiles": "true", "limit_per_type": 10},
                           retries=1)).json()
        for p in (r.get("profiles") or []) if isinstance(r, dict) else []:
            w = str(p.get("proxyWallet") or "").lower()
            if is_address(w) and all(o["wallet"] != w for o in out):
                out.append({"wallet": w, "name": str(p.get("name") or p.get("pseudonym") or "")[:60], "followed": False})
    except Exception as e:  # search by name is a nicety; addresses and followed names still work
        db.log("wallets", f"Polymarket profile search failed: {type(e).__name__}: {e}"[:300], "warn")
    return out[:25]


# --- the Polymarket tab: every known wallet ranked -------------------------------------------

RANK_KEY = "wallet_rank"
RANK_AT_ONCE = 4   # wallets read side by side (PredictBOT can add a few hundred)


def copy_projection(rows: list[dict[str, Any]], days: int = 30) -> dict[str, Any]:
    """What copying this wallet's resolved bets of the last `days` with your CopyBot sizing would have made.
    Uses the same per-bet size, cap, minimum whale bet and price ceiling as CopyBot; not the daily cap."""
    from . import copytrade
    floor_ts = db.now() - days * 86400
    min_whale, max_bet = float(config.get("copy_min_whale_usd")), float(config.get("copy_max_bet_usd"))
    max_price = float(config.get("copy_max_price"))
    staked = profit = free_profit = free_staked = 0.0
    n = won = lost = capped = bumped = 0
    whale_cost = whale_pnl = 0.0
    pct_mode, pct = config.get("copy_sizing") != "fixed", float(config.get("copy_pct"))
    skipped = {"small": 0, "price": 0}
    seen = set()
    for r in rows:
        key = (r["condition_id"], r["outcome"])  # a position can show in two lists while it is being redeemed
        if r["state"] == "open" or r["ts"] < floor_ts or r["cost"] < FREE_BELOW or key in seen:
            continue
        seen.add(key)
        if r["cost"] < min_whale:
            skipped["small"] += 1
            continue
        if r["avg_price"] > max_price:
            skipped["price"] += 1
            continue
        want = copytrade.size_usd(r["cost"])
        if pct_mode and want > r["cost"] * pct / 100 * 1.25:
            bumped += 1  # the $1 minimum / whole-dollar round-up made this copy noticeably bigger than the percent
        whale_cost, whale_pnl = whale_cost + r["cost"], whale_pnl + r["pnl"]
        stake = min(want, max_bet)
        capped += stake < want
        ret = r["pnl"] / r["cost"]
        staked, profit = staked + stake, profit + stake * ret
        free_staked, free_profit = free_staked + want, free_profit + want * ret
        won += r["pnl"] > 0.005
        lost += r["pnl"] < -0.005
        n += 1
    return {"bets": n, "won": won, "lost": lost, "capped": capped, "max_bet": max_bet, "skipped": skipped,
            "staked": round(staked, 2), "profit": round(profit, 2), "roi": round(100 * profit / staked, 1) if staked else None,
            # a true percent copy (no rounding, no cap) earns exactly the whale's ROI on these same bets
            "prop_roi": round(100 * whale_pnl / whale_cost, 1) if whale_cost else None, "bumped": bumped,
            # the same bets without the max-bet cap: shows how much the cap changes the picture
            "uncapped_staked": round(free_staked, 2), "uncapped_profit": round(free_profit, 2)}


def summary(wallet: str, rows: list[dict[str, Any]], name: str = "") -> dict[str, Any]:
    a = analyse(wallet, rows)
    top = max(a["by_category"], key=lambda c: c["n"], default=None)
    return {"wallet": wallet, "name": name or a["name"], "followed": a["followed"], "resolved": a["resolved"],
            "last_30d": a["last_30d"], "open": a["open"], "form": a["form"][:10],
            "main_kind": top["label"] if top else None, "copy_30d": copy_projection(rows)}


def rank_wallets() -> list[tuple[str, str]]:
    """Followed top wallets, wallets you copy, and wallets you looked up."""
    from . import copytrade
    out: dict[str, str] = {r["wallet"]: r["name"] for r in db.all("SELECT wallet, name FROM whale_wallets ORDER BY rank")}
    for name, w in copytrade.follow_list():
        out.setdefault(w, name)
    for k in db.all("SELECT key FROM kv WHERE key LIKE 'wallet_pos5:%'"):
        out.setdefault(k["key"].split(":", 1)[1], "")
    for w, name in predict.pool():   # PredictBOT's wider pool (more leaderboards), when it is on
        out.setdefault(w, name)
    return list(out.items())


async def rank_run_once() -> str | None:
    wallets = rank_wallets()
    if not wallets:
        return "waiting for the Whale Tracker to load the leaderboard"
    done: dict[str, Any] = {}
    failed = 0
    sem = asyncio.Semaphore(RANK_AT_ONCE)

    async def one(w: str, name: str) -> None:
        nonlocal failed
        async with sem:
            try:
                rows, truncated, _ = await fetch_positions(w, light=True)
            except net.Blocked:
                raise
            except Exception:
                failed += 1
                return
        done[w] = summary(w, rows, name) | {"truncated": truncated, "ts": db.now()}
        try:
            predict.remember(w, rows)   # PredictBOT's backtest replays these; its open ones count as "still holds"
        except Exception as e:
            db.log("rank", f"could not keep {w[:10]}'s bets for PredictBOT: {type(e).__name__}: {e}"[:300], "warn")

    await asyncio.gather(*(one(w, name) for w, name in wallets))
    if failed == len(wallets):
        raise RuntimeError("could not read any wallet from Polymarket")
    old = db.kv_get(RANK_KEY, {}) or {}
    keep = {w: v for w, v in (old.get("wallets") or {}).items() if w in dict(wallets) and w not in done}
    db.kv_set(RANK_KEY, {"ts": db.now(), "wallets": keep | done})
    return f"ranked {len(done)} wallets" + (f" ({failed} unreadable)" if failed else "")


def ranking() -> dict[str, Any]:
    d = db.kv_get(RANK_KEY, {}) or {}
    return {"ts": d.get("ts"), "wallets": list((d.get("wallets") or {}).values()),
            "copy": {"sizing": config.get("copy_sizing"), "pct": float(config.get("copy_pct")),
                     "fixed_usd": float(config.get("copy_fixed_usd")), "max_bet_usd": float(config.get("copy_max_bet_usd")),
                     "min_whale_usd": float(config.get("copy_min_whale_usd"))}}
