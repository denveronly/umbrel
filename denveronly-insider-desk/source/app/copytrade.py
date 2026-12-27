"""AUTO-COPY: follow one or more Polymarket wallets and copy their trades with your own money.

Every few seconds the desk reads the newest trades of the wallets in Settings > CopyBot from the
public Data API (the same feed the wallet profile uses). A new BUY is copied at a size that follows
the whale's (by default 0.01% of their stake, rounded up to whole dollars); a new SELL sells the same
share of the position the bot built for you (whale sold half -> you sell half).

Safety, because this spends real money:
  * off by default, and in dry-run mode by default (simulated using public order books);
  * per-bet and daily caps; a price cap so it never buys near-certain outcomes or chases the price;
  * no buys in markets that end more than a set number of days away (money locked for months);
  * trades older than a couple of minutes are never copied (no back-filling history on first start);
  * it only ever sells shares it bought itself, never positions you opened by hand;
  * every copied trade, and every failure, goes to Telegram;
  * a kill switch (Stop all copying), and it stops itself after repeated order failures.

Orders go through Polymarket's official Python SDK (`polymarket-client`), signed with the private
key saved in Settings. The key stays in this app's database on the Umbrel and is only used to sign.
"""
from __future__ import annotations

import asyncio
import html
import secrets
import json
import math
import re
import time
from datetime import datetime, timezone
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Protocol

from . import config, db, net, paper
from .bots import brief, whales
from .bots.whales import _api as _data_api, _f, _pick, norm_trade, unwrap

NAME = "copy"
MIN_ORDER_USD = 1.0     # Polymarket's smallest market order
FAIL_LIMIT = 3          # live order failures in a row before the bot stops itself
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
ADDR = re.compile(r"0x[0-9a-fA-F]{40}")
KEY = re.compile(r"(?:0x)?[0-9a-fA-F]{64}")



# --- more than one CopyBot ---------------------------------------------------------------------
# Up to three CopyBots run side by side. Each has its own wallets, settings, ledger, balance and chart, and its own
# Polymarket account or CopyBot 1's. Everything below works for "the current bot", set with use(n):
#   settings   copy_pct -> copy2_pct (cfg/ckey); the two polling intervals and the number of bots are shared
#   ledger     copy_trades.mode and copy_equity.mode hold "dry"/"live" for CopyBot 1 and "dry:2"/"live:2" for
#              CopyBot 2, so every query that asks for its mode already sees only its own bot
#   notes      kv keys and the seen-list get "#2" (K, _seen)
MAX_BOTS = 3
SHARED = ("copy_interval_s", "copy_price_interval_s", "copy_bots")
ACCOUNT = ("polymarket_private_key", "polymarket_wallet", "polymarket_relayer_key", "polymarket_relayer_address")
_bot: ContextVar[int] = ContextVar("copybot", default=1)


def bot() -> int:
    return _bot.get()


@contextmanager
def use(n: int) -> Iterator[None]:
    """Everything inside works for CopyBot n."""
    token = _bot.set(int(n))
    try:
        yield
    finally:
        _bot.reset(token)


def bots() -> list[int]:
    """The CopyBots that exist (Settings > CopyBot > Number of CopyBots)."""
    return list(range(1, max(1, min(MAX_BOTS, int(config.get("copy_bots")))) + 1))


def label(n: int | None = None) -> str:
    n = bot() if n is None else n
    return "CopyBot" if n == 1 else f"CopyBot {n}"


def numbered(key: str, n: int) -> str:
    """The name of a CopyBot 1 setting for CopyBot n: copy_pct -> copy2_pct, polymarket_wallet -> polymarket2_wallet."""
    if n == 1 or key in SHARED:
        return key
    head, _, tail = key.partition("_")
    return f"{head}{n}_{tail}"


def own_account(n: int | None = None) -> bool:
    """Does this CopyBot trade from a Polymarket account of its own? (No key of its own = CopyBot 1's account.)"""
    n = bot() if n is None else n
    return n == 1 or bool(str(config.get(numbered("polymarket_private_key", n))).strip())


def ckey(key: str) -> str:
    """The setting the current bot reads for a CopyBot 1 setting name."""
    n = bot()
    if key in ACCOUNT and not own_account(n):
        return key
    return numbered(key, n)


def cfg(key: str) -> Any:
    return config.get(ckey(key))


def book(kind: str, n: int | None = None) -> str:
    """The ledger's name for one bot's dry or live trades."""
    n = bot() if n is None else n
    return kind if n == 1 else f"{kind}:{n}"


def is_live(m: str | None = None) -> bool:
    return (m or mode()).startswith("live")


def kind() -> str:
    """"dry" or "live", for words a person reads (mode() is the ledger's name and differs per bot)."""
    return "live" if is_live() else "dry"


def bot_of(m: str) -> int:
    return int(m.partition(":")[2] or 1)


def K(key: str) -> str:
    """A kv key of the current bot."""
    return key if bot() == 1 else f"{key}#{bot()}"


def _seen() -> str:
    return K("copy")


def _log(text: str, level: str = "info") -> None:
    db.log(NAME, text if bot() == 1 else f"[{label()}] {text}", level)


def any_enabled() -> bool:
    return any(config.get(numbered("copy_enabled", n)) for n in bots())


_locks: dict[Any, tuple[Any, asyncio.Lock]] = {}
_bg: set[asyncio.Task[Any]] = set()


def _lock(name: Any) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    held = _locks.get(name)
    if held is None or held[0] is not loop:
        held = _locks[name] = (loop, asyncio.Lock())
    return held[1]


def _busy() -> asyncio.Lock:
    """One decision at a time per CopyBot. Copying trades, following exits and the Sell button run side by side
    since 1.12.1, and each reads the ledger, places an order and writes the ledger: two of them on one position
    must not overlap (the same shares sold twice, or a buy slipping past a limit)."""
    return _lock(bot())


def _later(work: Any) -> asyncio.Task[Any]:
    """Do it without making the copying wait (a Telegram alert, prices). The task keeps this CopyBot."""
    task = asyncio.create_task(work)
    _bg.add(task)
    task.add_done_callback(lambda done: (_bg.discard(done), done.cancelled() or done.exception()))
    return task


async def drain() -> None:
    """Wait until everything started with _later is finished (tests, and anyone who needs the books settled)."""
    while _bg:
        await asyncio.gather(*list(_bg), return_exceptions=True)


class Stopped(RuntimeError):
    """Copying was switched off by the kill switch or by itself."""


# --- settings helpers --------------------------------------------------------------------------

UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def clean_key(raw: Any) -> str:
    v = re.sub(r"\s+", "", str(raw)).strip("'\"`")
    if UUID.fullmatch(v):
        raise ValueError("That is a Polymarket Relayer API key (it has dashes). It goes in the \"Relayer API key\" field "
                         "below. This field needs your wallet's private key: 64 hex characters (email accounts: "
                         "reveal.magic.link/polymarket > Export Private Key).")
    if ADDR.fullmatch(v):
        raise ValueError("That is a wallet address (40 hex characters), not a private key. Addresses go in "
                         "\"Polymarket wallet address\" or \"Relayer key address\". This field needs the private key: "
                         "64 hex characters (email accounts: reveal.magic.link/polymarket > Export Private Key).")
    if v and not KEY.fullmatch(v):
        raise ValueError("That is not a wallet private key: it should be 64 hex characters (0-9, a-f), with or "
                         "without 0x in front. Never paste a seed phrase (words) here.")
    return ("0x" + v[2:] if v.lower().startswith("0x") else "0x" + v) if v else ""


def clean_relayer_key(raw: Any) -> str:
    v = re.sub(r"\s+", "", str(raw)).strip("'\"`")
    if v and not UUID.fullmatch(v):
        raise ValueError("Relayer API key: paste the API Key from polymarket.com > Settings > API keys "
                         "(it looks like 01a2706b-4c80-7c0a-...).")
    return v.lower()


def clean_address(raw: Any) -> str:
    v = str(raw).strip()
    if v and not ADDR.fullmatch(v):
        raise ValueError("an address is 0x followed by 40 hex characters")
    return v.lower()


def follow_list(raw: str | None = None) -> list[tuple[str, str]]:
    """'Name=0xabc, 0xdef' -> [(name, wallet)]. Bare addresses get their first 8 characters as name."""
    out, seen = [], set()
    for part in str(cfg("copy_wallets") if raw is None else raw).split(","):
        part = part.strip()
        if not part:
            continue
        name, _, addr = part.rpartition("=")
        m = ADDR.search(addr or part)
        if not m:
            continue
        w = m.group(0).lower()
        if w not in seen:
            seen.add(w)
            out.append((name.strip()[:40] or w[:8], w))
    return out


def clean_follow(raw: Any) -> str:
    v = str(raw).strip()
    bad = [p.strip() for p in v.split(",") if p.strip() and not ADDR.search(p)]
    if bad:
        raise ValueError(f"copy_wallets: '{bad[0][:40]}' has no wallet address (0x + 40 hex characters)")
    return ", ".join(f"{n}={w}" if n != w[:8] else w for n, w in follow_list(v))


def size_usd(whale_usd: float) -> float:
    """What one copied buy spends, before the caps. Rounded up to whole dollars, at least $1."""
    if cfg("copy_sizing") == "fixed":
        raw = float(cfg("copy_fixed_usd"))
    else:
        raw = whale_usd * float(cfg("copy_pct")) / 100.0
    return float(max(MIN_ORDER_USD, math.ceil(round(raw, 6))))


def mode() -> str:
    """The current bot's ledger: "dry" or "live" (CopyBot 2: "dry:2", "live:2"). Ask is_live() which of the two."""
    return book("live" if cfg("copy_mode") == "live" else "dry")


def spent_today(m: str | None = None) -> float:
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    m = m or mode()
    row = db.one("SELECT COALESCE(SUM(usd),0) AS s FROM copy_trades WHERE side='BUY' AND mode=? AND ts>=? "
                 "AND status IN ('filled','dry')", (m, int(day)))
    return float(row["s"])


def held_shares(token_id: str, m: str | None = None) -> float:
    """Shares of this outcome the bot bought for you and has not sold yet (its own ledger)."""
    m = m or mode()
    row = db.one("SELECT COALESCE(SUM(CASE WHEN side='BUY' THEN shares ELSE -shares END),0) AS s FROM copy_trades "
                 "WHERE token_id=? AND mode=? AND status IN ('filled','dry')", (token_id, m))
    return max(0.0, round(float(row["s"]), 6))


# --- the trading side --------------------------------------------------------------------------

class Trader(Protocol):
    async def buy(self, token_id: str, usd: float, max_price: float, ref_price: float) -> dict[str, Any]: ...
    async def sell(self, token_id: str, shares: float, min_price: float, ref_price: float) -> dict[str, Any]: ...
    async def shares(self, token_id: str) -> float | None: ...


class DryTrader:
    """Legacy fixture for offline tests only. The actual dry-run path uses paper.BookTrader."""

    async def buy(self, token_id: str, usd: float, max_price: float, ref_price: float) -> dict[str, Any]:
        px = max(0.001, ref_price)
        return {"ok": True, "usd": usd, "shares": round(usd / px, 4), "price": px, "order_id": ""}

    async def sell(self, token_id: str, shares: float, min_price: float, ref_price: float) -> dict[str, Any]:
        return {"ok": True, "usd": round(shares * ref_price, 2), "shares": shares, "price": ref_price, "order_id": ""}

    async def shares(self, token_id: str) -> float | None:
        return None


def order_error(exc, preparing):
    """Отказ в подготовке и явный HTTP-отказ не равны потере ответа после POST."""
    import httpx
    from polymarket import errors as sdk

    status = getattr(exc, "status", None) or getattr(getattr(exc, "response", None), "status_code", None)
    limited = isinstance(exc, sdk.RateLimitError) or status == 429
    if limited:
        delay = getattr(exc, "retry_after", None) or 10
        db.kv_set(K("copy_backoff"), db.now() + max(1, math.ceil(float(delay))))
    local = isinstance(
        exc,
        (
            sdk.UserInputError,
            sdk.SigningError,
            sdk.CancelledSigningError,
            sdk.InsufficientLiquidityError,
            sdk.InsufficientAllowanceError,
        ),
    )
    conn = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, ConnectionRefusedError))
    label = type(exc).__name__ + (f" HTTP {status}" if status else "")
    if preparing or local or conn or limited or status in (400, 401, 403, 404, 405, 413, 415, 422):
        return dict(
            ok=False,
            definite=True,
            retryable=limited or conn or (preparing and not local and not status),
            error=("Order not sent: " if preparing or local or conn else "Order rejected: ") + label,
        )
    return dict(ok=False, uncertain=True, error=f"Order state unknown ({label}), check account")


class LiveTrader:
    """Polymarket's official SDK. Market orders, fill-and-kill, bounded by a worst acceptable price."""

    def __init__(self, client: Any):
        self.c = client
        self.before_post = None

    async def _place(self, **kw):
        # Для CopyBot отделяем сетевую подготовку подписи от единственного POST.
        if self.before_post and hasattr(self.c, "create_market_order") and hasattr(self.c, "post_order"):
            try:
                signed = await self.c.create_market_order(**kw)
            except Exception as exc:
                return order_error(exc, True)
            self.before_post()
            response = await self.c.post_order(signed)
        else:
            if self.before_post:
                self.before_post()
            response = await self.c.place_market_order(**kw)
        return self._result(response, kw["side"])

    @staticmethod
    def _result(r: Any, side: str) -> dict[str, Any]:
        if not getattr(r, "ok", False):
            return {"ok": False, "error": f"{getattr(r, 'code', 'rejected')}: {getattr(r, 'message', '')}"[:300]}
        making, taking = float(r.making_amount), float(r.taking_amount)
        if getattr(r, "status", "matched") != "matched" or not (0 < making < math.inf and 0 < taking < math.inf):
            return {
                "ok": False,
                "uncertain": True,
                "order_id": str(r.order_id),
                "error": f"Unconfirmed order {r.order_id}: check executions before restarting",
            }
        usd, shares = (making, taking) if side == "BUY" else (taking, making)
        return {
            "ok": True,
            "usd": round(usd, 4),
            "shares": round(shares, 4),
            "price": round(usd / shares, 4) if shares else None,
            "order_id": str(r.order_id),
        }

    # Polymarket refuses a price limit off the market's tick ("max_price must conform to tick size 0.01"). Whole cents
    # fit every tick (0.01 or 0.001): a buy's limit is rounded down, a sale's up, so neither ever gets worse.
    @staticmethod
    def cents_down(p: float) -> float:
        return min(0.99, max(0.01, math.floor(round(p * 100, 6)) / 100))

    @staticmethod
    def cents_up(p: float) -> float:
        return min(0.99, max(0.01, math.ceil(round(p * 100, 6)) / 100))

    async def buy(self, token_id: str, usd: float, max_price: float, ref_price: float) -> dict[str, Any]:
        return await self._place(
            token_id=token_id,
            side="BUY",
            amount=f"{usd:.2f}",
            max_price=f"{self.cents_down(max_price):.2f}",
            order_type="FAK",
        )

    async def sell(self, token_id: str, shares: float, min_price: float, ref_price: float) -> dict[str, Any]:
        shares = math.floor(shares * 100 + 1e-6) / 100  # rounded down: 2.857 held must not become an order for 2.86
        if shares < 0.01:
            return {"ok": False, "error": "not_filled: less than 0.01 shares to sell"}
        return await self._place(
            token_id=token_id,
            side="SELL",
            shares=f"{shares:.2f}",
            min_price=f"{self.cents_up(min_price):.2f}",
            order_type="FAK",
        )

    async def shares(self, token_id: str) -> float | None:
        try:
            b = await self.c.get_balance_allowance(asset_type="CONDITIONAL", token_id=token_id)
            return int(b.balance) / 1e6
        except Exception:
            return None


_clients: dict[tuple[str, str], Any] = {}


def _account_id() -> tuple[str, str]:
    return (str(cfg("polymarket_private_key")).strip(),
            str(cfg("polymarket_wallet")).strip() + "|" + str(cfg("polymarket_relayer_key")) + str(cfg("polymarket_relayer_address")))


async def live_client() -> Any:
    """The SDK client, made once per key and wallet (two CopyBots on one account share it). Deriving API
    credentials needs one signature."""
    key, wallet = str(cfg("polymarket_private_key")).strip(), str(cfg("polymarket_wallet")).strip()
    if not key:
        raise RuntimeError("no Polymarket private key in Settings > CopyBot. The Relayer API key alone can't sign "
                           "orders: it only pays gas for wallet setup. Email accounts export it at reveal.magic.link/polymarket.")
    wallet_id = _account_id()
    if wallet_id in _clients:
        return _clients[wallet_id]
    async with _lock("client"):   # two CopyBots on one account, trading at the same moment, make one client
        return _clients.get(wallet_id) or await _new_client(key, wallet, wallet_id)


async def _new_client(key: str, wallet: str, wallet_id: tuple[str, str]) -> Any:
    try:
        from polymarket import AsyncSecureClient  # heavy (eth libraries): only loaded for live trading
    except ImportError as e:
        raise RuntimeError(f"the Polymarket SDK is not installed in this image ({e})") from None
    in_use = set()
    for n in bots():
        with use(n):
            in_use.add(_account_id())
    for old in [k for k in _clients if k not in in_use]:   # an account no bot uses any more (key or wallet changed)
        try:
            await _clients.pop(old).close()
        except Exception:
            pass
    extra: dict[str, Any] = {}
    rkey, raddr = str(cfg("polymarket_relayer_key")).strip(), str(cfg("polymarket_relayer_address")).strip()
    if rkey and raddr:
        from polymarket.auth import RelayerApiKey  # lets the SDK do wallet setup and approvals without gas
        extra["api_key"] = RelayerApiKey(key=rkey, address=raddr)
    _clients[wallet_id] = await AsyncSecureClient.create(private_key=key, wallet=wallet or None, **extra)
    return _clients[wallet_id]


async def trader() -> Trader:
    return LiveTrader(await live_client()) if is_live() else paper.BookTrader()


# --- reading the whale -------------------------------------------------------------------------

def norm(row: dict[str, Any], wallet: str) -> dict[str, Any] | None:
    t = norm_trade(row, wallet)
    if not t or t["side"] not in ("BUY", "SELL"):
        return None
    t["token_id"] = str(_pick(row, "asset", "asset_id", "token_id", "tokenId", default=""))
    t["tx"] = _pick(row, "transaction_hash", "transactionHash", "tx_hash", "id")
    return t if t["token_id"] and 0 < t["price"] <= 1 and 0 < t["usd"] < math.inf and math.isfinite(t["size"]) else None


def _fresh(params: dict[str, Any]) -> dict[str, Any]:
    """The same question with a number of its own, so the answer is made now and not taken from a store.
    Polymarket's network (CloudFront) keeps the answer to each Data API address for 5 minutes ("Cache-Control:
    public, max-age=300"). CopyBot asks the same address again and again, so until 1.12.2 it was mostly handed
    a list of trades up to 5 minutes old: more than a third of all buys came too late to copy. Measured on
    Denis's Umbrel on 14 Dec 2026: the plain address gave a list 210 s old, the same one with `_=<now>` a fresh one."""
    return {**params, "_": str(time.time_ns() // 1_000_000)}


def _now_only() -> list[tuple[str, str]]:
    """The same for Gamma, whose prices are kept for 5 minutes too: a price shown, sold at or compared with must be now's."""
    return [("_", _fresh({})["_"])]


async def _api(v2_path: str, v1_path: str, params: dict[str, Any], v1_params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Polymarket's Data API for CopyBot: always the answer of this moment (see _fresh). The other desks, which
    are in no hurry, keep using whales._api and its stored answers."""
    return await _data_api(v2_path, v1_path, _fresh(params), v1_params=None if v1_params is None else _fresh(v1_params))


FEED_WAIT = 15          # one wallet's feed may take this long to answer before the look goes on without it
_feed: dict[str, Any] | None = None   # one look's answers (a list, or the error), so two CopyBots on one wallet ask once
_looked: dict[tuple[int, str], int] = {}   # when each CopyBot last read each wallet's feed: says who was late


def _all(**more: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Trades the wallet made as taker and as maker, asked the way each Data API generation names it: v2 leaves the
    maker side (the whale's limit orders that got filled) out unless told `taker_only=false`, v1 `takerOnly=false`."""
    return {**more, "taker_only": "false"}, {**more, "takerOnly": "false"}


async def _read_feed(wallet: str) -> list[dict[str, Any]]:
    v2p, v1p = _all(user=wallet, limit=100)
    rows = await asyncio.wait_for(_api("/v2/trades", "/trades", v2p, v1_params=v1p), FEED_WAIT)
    return sorted((t for t in (norm(r, wallet) for r in rows) if t), key=lambda t: t["ts"])


async def read_feeds(wallets: list[str]) -> None:
    """Ask Polymarket for every wallet's trades at the same moment, so the last wallet is not looked at later than the first."""
    assert _feed is not None
    got = await asyncio.gather(*(_read_feed(w) for w in wallets), return_exceptions=True)
    for w, rows in zip(wallets, got):
        if isinstance(rows, asyncio.CancelledError):
            raise rows
        _feed[w] = TimeoutError(f"no answer in {FEED_WAIT} s") if isinstance(rows, asyncio.TimeoutError) else rows


async def whale_trades(wallet: str) -> list[dict[str, Any]]:
    if _feed is None:
        return await _read_feed(wallet)
    if wallet not in _feed:
        await read_feeds([wallet])
    if isinstance(_feed[wallet], BaseException):
        raise _feed[wallet]
    return [dict(t) for t in _feed[wallet]]


def _market(cond: str, **more: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The same question for both Data API generations: v2 names the market filter `condition`, v1 `market`."""
    v2p, v1p = _all(**more)
    return {"condition": cond, **v2p}, {"market": cond, **v1p}


async def _v2_rows(path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """One extra question to the v2 Data API only (never switches the API generation the app uses)."""
    return unwrap((await net.get(str(config.get("polymarket_api")).rstrip("/") + path, params=_fresh(params), retries=1)).json())


_pos: dict[tuple[str, str], asyncio.Task[Any]] | None = None   # one look's questions about what a wallet holds in a market
AHEAD = 60              # at most this many of them are asked ahead in one look


def _ask_ahead(wallet: str, cond: str) -> asyncio.Task[Any] | None:
    """Start asking what the wallet holds in a market, without waiting for the answer. Every new trade of a look
    is asked about at once, so the trades are not held up one behind the other by Polymarket's answers."""
    if _pos is None:
        return None
    key = (wallet.lower(), str(cond).lower())
    if key not in _pos and len(_pos) < AHEAD:
        _pos[key] = _later(_open_positions(wallet, cond, False))
    return _pos.get(key)


async def open_positions(wallet: str, cond: str | None = None, check: bool = False) -> tuple[dict[str, tuple[float, float | None]], bool]:
    """What a wallet holds now: {token id: (shares, average entry price)}, and whether that list is complete.
    Only a complete list can say that the wallet holds none of something.
    check: for a decision that sells. Raises if the answer may not be the whole truth about this market."""
    asked = _ask_ahead(wallet, cond) if cond and not check else None
    if asked is not None:
        return await asyncio.shield(asked)   # the answer of this look, shared by every trade and CopyBot that needs it
    return await _open_positions(wallet, cond, check)


async def _open_positions(wallet: str, cond: str | None, check: bool) -> tuple[dict[str, tuple[float, float | None]], bool]:
    v2: dict[str, Any] = {"user": wallet, "status": "OPEN", "limit": 1000}
    v1: dict[str, Any] = {"user": wallet, "limit": 500, "sizeThreshold": 0.1}
    if cond:
        v2["condition"], v1["market"] = cond, cond
    rows = await _api("/v2/positions", "/positions", v2, v1_params=v1)
    # A full page, or a round number the server may have cut the list to, can be hiding more.
    complete = len(rows) < 500 and len(rows) not in (50, 100, 200)
    if cond and db.kv_get("polymarket_gen", "v2") == "v2":
        try:   # shares that can be merged with the other side may be listed under their own status
            rows = rows + await _v2_rows("/v2/positions", {**v2, "status": "MERGEABLE"})
        except Exception:
            if check:
                raise
    if cond and check and any(str(_pick(r, "condition_id", "conditionId", default=cond)).lower() != cond.lower() for r in rows):
        raise ValueError("the market filter was not applied")   # then a missing row proves nothing
    out: dict[str, tuple[float, float | None]] = {}
    for r in rows:
        tok = str(_pick(r, "token_id", "asset", "asset_id", default=""))
        if tok:
            out[tok] = (_f(_pick(r, "current_size", "size")), _f(_pick(r, "avg_price", "avgPrice")) or None)
    return out, complete


async def whale_left(wallet: str, t: dict[str, Any]) -> float | None:
    """Shares of this outcome the whale still holds after a sell (None = could not tell)."""
    try:
        pos, complete = await open_positions(wallet, str(t["condition_id"]))
    except Exception:
        return None
    if t["token_id"] in pos:
        return pos[t["token_id"]][0]
    return 0.0 if complete else None   # no open position in it any more: they sold everything


def merge(trades: list[dict[str, Any]], window: int = 0, cutoff: int = 0) -> list[dict[str, Any]]:
    # Время считаем от первого фрагмента. Цепочка мелких покупок не растягивает окно.
    groups = []
    for t in sorted(trades, key=lambda x: x["ts"]):
        key = (t["wallet"], t["token_id"], t["side"], t["ts"] < cutoff)
        if groups:
            first = groups[-1][0]
            same_tx = t.get("tx") and t.get("tx") == first.get("tx") and t["ts"] == first["ts"]
        if not groups or key != previous or not (same_tx or window and t["ts"] - first["ts"] <= window):
            groups.append([])
        groups[-1].append(t)
        previous = key
    out = []
    for g in groups:
        if len(g) == 1:
            out.append(g[0])
            continue
        size = sum(t["size"] for t in g)
        usd = sum(t["usd"] for t in g)
        out.append(
            {
                **g[-1],
                "uid": g[0]["uid"] + f"+{len(g) - 1}",
                "uids": [t["uid"] for t in g],
                "size": size,
                "usd": usd,
                "price": round(usd / size, 4) if size else g[-1]["price"],
                "fills": len(g),
            }
        )
    return sorted(out, key=lambda t: t["ts"])


# --- balance, profit, ROI ----------------------------------------------------------------------

GAMMA = "https://gamma-api.polymarket.com"
CASH_EVERY = 60         # the real Polymarket cash is re-read at most this often
POINT_GAP = 60          # at most one chart point a minute from price moves (a trade always adds one)
DONE = "status IN ('filled','dry')"


def _json_list(v: Any) -> list[Any]:
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return v if isinstance(v, list) else []


def market_prices(m: dict[str, Any]) -> dict[str, tuple[float, bool]]:
    """{token id: (price, market closed)} from one Gamma market. A closed market's prices are its payouts."""
    tokens, prices = _json_list(m.get("clobTokenIds")), _json_list(m.get("outcomePrices"))
    closed = bool(m.get("closed"))
    out = {}
    for tok, px in zip(tokens, prices):
        try:
            out[str(tok)] = (float(px), closed)
        except (TypeError, ValueError):
            continue
    return out


async def refresh_prices() -> int:
    """Current price of every outcome the bot holds, in either mode. Returns how many were found."""
    held = db.all("SELECT token_id, MAX(condition_id) AS cond FROM copy_trades WHERE " + DONE + " GROUP BY token_id, mode "
                  "HAVING SUM(CASE WHEN side='BUY' THEN shares ELSE -shares END) > 0.01")
    conds = sorted({str(r["cond"]).lower() for r in held if r["cond"]})
    want = {r["token_id"] for r in held}
    found: dict[str, tuple[float, bool, str]] = {}
    for i in range(0, len(conds), 20):
        chunk = conds[i:i + 20]
        for extra in ([], [("closed", "true")]):   # ended markets are only listed when asked for
            missing = [c for c in chunk if not any(v[2] == c for v in found.values())]
            if not missing:
                break
            r = await net.get(f"{GAMMA}/markets", params=[("condition_ids", c) for c in missing] + extra + _now_only(), retries=1)
            rows = r.json()
            for m in (rows if isinstance(rows, list) else unwrap(rows)):
                if isinstance(m, dict):
                    cond = str(m.get("conditionId") or "").lower()
                    for tok, (px, closed) in market_prices(m).items():
                        found[tok] = (px, closed, cond)
    n = 0
    for tok in want:
        if tok in found:
            px, closed, cond = found[tok]
            db.run("INSERT INTO copy_prices(token_id,condition_id,price,closed,ts) VALUES(?,?,?,?,?) ON CONFLICT(token_id) "
                   "DO UPDATE SET price=excluded.price, closed=excluded.closed, ts=excluded.ts", (tok, cond, px, int(closed), db.now()))
            n += 1
    return n


def settle() -> list[dict[str, Any]]:
    """Markets that ended while the bot held them: the shares pay out $1 or nothing, and the position is closed."""
    out = []
    rows = db.all("SELECT t.token_id, t.mode, MAX(t.condition_id) AS condition_id, MAX(t.title) AS title, MAX(t.outcome) AS outcome, "
                  "MAX(t.slug) AS slug, MAX(t.event_slug) AS event_slug, MAX(t.wallet) AS wallet, "
                  "SUM(CASE WHEN t.side='BUY' THEN t.shares ELSE -t.shares END) AS net, "
                  "SUM(CASE WHEN t.side='BUY' THEN t.usd ELSE 0 END) AS bought_usd, "
                  "SUM(CASE WHEN t.side='BUY' THEN t.shares ELSE 0 END) AS bought_sh, p.price "
                  "FROM copy_trades t JOIN copy_prices p ON p.token_id = t.token_id AND p.closed = 1 "
                  "WHERE t.mode IN (?,?) AND t." + DONE + " GROUP BY t.token_id, t.mode HAVING net > 0.01",   # not "shares": that is a column
                  (book("dry"), book("live")))
    for r in rows:
        px = max(0.0, min(1.0, float(r["price"] or 0)))
        paid = round(r["net"] * px, 2)
        cost = basis(r["mode"], r["token_id"])[r["token_id"]][1]
        why = ("market ended: this side won, " if px >= 0.99 else "market ended: this side lost, " if px <= 0.01
               else f"market ended at {px * 100:.0f}¢ a share, ") + f"{'+' if paid >= cost else '−'}{brief.money(abs(paid - cost))}"
        if is_live(r["mode"]) and paid > 0:
            why += ". Claim the winnings on polymarket.com"
        row = {"ts": db.now(), "mode": r["mode"], "wallet": r["wallet"], "whale_uid": f"settle:{r['token_id']}:{db.now()}",
               "side": "REDEEM", "token_id": r["token_id"], "condition_id": r["condition_id"], "outcome": r["outcome"],
               "title": r["title"], "slug": r["slug"], "event_slug": r["event_slug"], "whale_usd": 0, "whale_price": px,
               "whale_ts": db.now(), "usd": paid, "shares": r["net"], "price": px,
               "status": "dry" if not is_live(r["mode"]) else "filled", "reason": why, "order_id": ""}
        db.run(f"INSERT INTO copy_trades({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
        out.append(row)
    return out


def live_cash() -> float | None:
    """Real Polymarket cash, as last read (None = not read yet)."""
    v = db.kv_get(K("copy_live_cash"))
    return float(v["usd"]) if isinstance(v, dict) and v.get("usd") is not None else None


async def read_live_cash(fresh: bool = False) -> float | None:
    """Ask Polymarket for the account's cash. On failure: the last known amount, or None when fresh=True."""
    try:
        c = await live_client()
        usd = round(int((await c.get_balance_allowance(asset_type="COLLATERAL")).balance) / 1e6, 2)
    except Exception as e:
        _log(f"could not read the Polymarket balance: {type(e).__name__}: {e}"[:300], "warn")
        return None if fresh else live_cash()
    db.kv_set(K("copy_live_cash"), {"usd": usd, "ts": db.now()})
    return usd


def basis(m, token=None):
    """Скользящая себестоимость. Закрытая позиция не меняет цену следующего входа."""
    where = " AND token_id=?" if token is not None else ""
    args = (m, token) if token is not None else (m,)
    state = {}
    for r in db.all("SELECT token_id,side,shares,usd FROM copy_trades WHERE mode=? AND " + DONE + where + " ORDER BY id", args):
        key = r["token_id"]
        qty, cost, realized = state.get(key, (0., 0., 0.))
        if r["side"] == "BUY":
            qty += r["shares"]
            cost += r["usd"]
        else:
            removed = cost * min(1., r["shares"]/qty) if qty > 0 else 0.
            realized += r["usd"] - removed
            qty = max(0., qty-r["shares"])
            cost = max(0., cost-removed)
        state[key] = (qty, cost, realized)
    return state


def portfolio(m: str | None = None) -> dict[str, Any]:
    """Balance, profit and ROI of one mode, from the bot's own ledger and the latest prices.

    Dry run: cash = the starting balance you set, minus buys, plus sells and payouts.
    Live: cash = what Polymarket says the account holds. Open positions count at the current price.
    """
    m = m or mode()
    rows = db.all("SELECT t.token_id, MAX(t.title) AS title, MAX(t.outcome) AS outcome, MAX(t.event_slug) AS event_slug, MAX(t.id) AS last_id, "
                  "SUM(CASE WHEN t.side='BUY' THEN t.usd ELSE 0 END) AS buy_usd, SUM(CASE WHEN t.side='BUY' THEN t.shares ELSE 0 END) AS buy_sh, "
                  "SUM(CASE WHEN t.side<>'BUY' THEN t.usd ELSE 0 END) AS out_usd, SUM(CASE WHEN t.side<>'BUY' THEN t.shares ELSE 0 END) AS out_sh "
                  "FROM copy_trades t WHERE t.mode=? AND t." + DONE + " GROUP BY t.token_id ORDER BY last_id DESC", (m,))
    prices = {r["token_id"]: r for r in db.all("SELECT * FROM copy_prices")}
    whales_in = whale_states(m)
    bought = proceeds = realized = unrealized = value = 0.0
    held, prices_ts, checked_ts = [], None, 0
    history = basis(m)
    for r in rows:
        left, cost, closed_profit = history[r["token_id"]]
        avg = cost / left if left else 0.
        bought += r["buy_usd"]
        proceeds += r["out_usd"]
        realized += closed_profit
        if left > 0.01:
            p = prices.get(r["token_id"])
            px = float(p["price"]) if p and p["price"] is not None else avg   # no price yet: counted at what was paid
            if p:
                prices_ts = min(prices_ts or p["ts"], p["ts"])
                checked_ts = max(checked_ts, p["ts"])
            held.append({"token_id": r["token_id"], "title": r["title"], "outcome": r["outcome"], "shares": round(left, 2),
                         "avg_price": round(avg, 4), "price": round(px, 4), "priced": bool(p), "price_ts": p["ts"] if p else None,
                         "cost": round(left * avg, 2),
                         "value": round(left * px, 2), "pnl": round(left * (px - avg), 2), "net_usd": round(left * avg, 2),
                         "whales": whales_in.get(r["token_id"], []),
                         # decided markets are left alone: there the wallet's position stops being "open" by itself
                         "whale_out": 0.02 < px < 0.98 and not (p and p["closed"]) and bool(whales_in.get(r["token_id"]))
                         and all(w["state"] == "out" for w in whales_in[r["token_id"]]),
                         "url": f"https://polymarket.com/event/{r['event_slug']}" if r["event_slug"] else ""})
            value += left * px
            unrealized += left * (px - avg)
    pnl = realized + unrealized
    start = float(cfg("copy_dry_balance")) if not is_live(m) else None
    cash = start - bought + proceeds if not is_live(m) else live_cash()
    equity = None if cash is None else cash + value
    return {"mode": m, "start": start, "cash": None if cash is None else round(cash, 2), "positions": round(value, 2),
            "equity": None if equity is None else round(equity, 2), "bought": round(bought, 2), "proceeds": round(proceeds, 2),
            "realized": round(realized, 2), "unrealized": round(unrealized, 2), "pnl": round(pnl, 2),
            "roi": round(100 * pnl / bought, 1) if bought > 0 else None,
            "growth": round(100 * (equity - start) / start, 1) if not is_live(m) and start else None,
            "held": held, "prices_ts": prices_ts, "checked_ts": checked_ts or None, "bets": len(rows)}


def by_wallet(m: str | None = None) -> dict[str, dict[str, Any]]:
    """What copying each wallet has brought so far in one mode: bets, money, profit, ROI and wins.

    Attribute copied sales to the source wallet and distribute manual exits among current holders.
    """
    m = m or mode()
    # Считаем в момент сделки: будущая покупка не получает часть прошлой продажи.
    prices = {r["token_id"]: r for r in db.all("SELECT token_id, price FROM copy_prices")}
    tokens = {}
    for r in db.all("SELECT * FROM copy_trades WHERE mode=? AND " + DONE + " ORDER BY id", (m,)):
        wallet = r["wallet"].lower()
        pieces = tokens.setdefault(r["token_id"], {})
        if r["side"] == "BUY":
            piece = pieces.setdefault(wallet, dict(wallet=wallet, title=r["title"], outcome=r["outcome"],
                event_slug=r["event_slug"], qty=0., cost=0., buy_usd=0., proceeds=0., realized=0.))
            piece["qty"] += r["shares"]
            piece["cost"] += r["usd"]
            piece["buy_usd"] += r["usd"]
            piece["ts"] = r["ts"]
            continue
        total = sum(x["qty"] for x in pieces.values())
        if total <= 0 or r["shares"] <= 0:
            continue
        # Обычная продажа относится к конкретному киту, общая — ко всем текущим долям.
        own = pieces.get(wallet, {}).get("qty", 0.)
        direct = not _own(r["whale_uid"]) and own >= r["shares"] - 1e-7
        for w, piece in pieces.items():
            if not piece["qty"] or (direct and w != wallet):
                continue
            fraction = 1. if direct else piece["qty"]/total
            sold = min(piece["qty"], r["shares"]*fraction)
            removed = piece["cost"]*sold/piece["qty"]
            piece["qty"] -= sold
            piece["cost"] -= removed
            piece["proceeds"] += r["usd"]*fraction
            piece["realized"] += r["usd"]*fraction - removed
            piece["ts"] = r["ts"]
    out: dict[str, dict[str, Any]] = {}

    def blank() -> dict[str, Any]:
        return {"bets": 0, "open": 0, "closed": 0, "wins": 0, "bought": 0.0, "proceeds": 0.0, "value": 0.0, "realized": 0.0,
                "unrealized": 0.0, "buys": 0, "sells": 0, "skipped": 0, "failed": 0, "since": None, "positions": []}

    for tok, pieces in tokens.items():
        for r in pieces.values():
            mine = r["qty"]
            avg = r["cost"]/mine if mine else 0.
            p = prices.get(tok)
            px = float(p["price"]) if p and p["price"] is not None else avg
            realized = r["realized"]
            unrealized = mine * (px - avg)
            is_open = mine > 0.01
            w = out.setdefault(r["wallet"].lower(), blank())
            w["bets"] += 1
            w["open" if is_open else "closed"] += 1
            w["wins"] += int(not is_open and realized > 0.005)
            w["bought"] += r["buy_usd"]
            w["proceeds"] += r["proceeds"]
            w["value"] += mine * px if is_open else 0.0
            w["realized"] += realized
            w["unrealized"] += unrealized if is_open else 0.0
            w["positions"].append({"title": r["title"], "outcome": r["outcome"], "cost": round(r["buy_usd"], 2), "open": is_open,
                                   "pnl": round(realized + (unrealized if is_open else 0.0), 2), "ts": r["ts"],
                                   "url": f"https://polymarket.com/event/{r['event_slug']}" if r["event_slug"] else ""})
    for r in db.all("SELECT wallet, status, side, COUNT(*) AS n, MIN(ts) AS first FROM copy_trades WHERE mode=? AND side<>'REDEEM' "
                    "AND whale_uid NOT LIKE 'manual:%' GROUP BY wallet, status, side", (m,)):
        w = out.setdefault(r["wallet"].lower(), blank())
        key = "skipped" if r["status"] == "skipped" else "failed" if r["status"] == "failed" else "buys" if r["side"] == "BUY" else "sells"
        w[key] += r["n"]
        w["since"] = min(w["since"] or r["first"], r["first"])
    for w in out.values():
        pnl = w["realized"] + w["unrealized"]
        w["pnl"] = round(pnl, 2)
        w["roi"] = round(100 * pnl / w["bought"], 1) if w["bought"] > 0 else None
        w["win_rate"] = round(100 * w["wins"] / w["closed"]) if w["closed"] else None
        for k in ("bought", "proceeds", "value", "realized", "unrealized"):
            w[k] = round(w[k], 2)
        w["positions"] = sorted(w["positions"], key=lambda x: -x["ts"])[:300]
    return out


def snapshot(m: str | None = None, force: bool = False) -> None:
    """Note the balance for the chart: after a trade, when prices moved it (at most once a minute), or once an hour."""
    p = portfolio(m)
    equity = p["equity"] if p["equity"] is not None else p["positions"]
    last = db.one("SELECT ts, equity FROM copy_equity WHERE mode=? ORDER BY id DESC LIMIT 1", (p["mode"],))
    if last:
        same, age = abs(last["equity"] - equity) < 0.005, db.now() - last["ts"]
        if (same and age < 3600) or (not same and not force and age < POINT_GAP):
            return
    db.run("INSERT INTO copy_equity(ts,mode,equity,cash,positions,pnl) VALUES(?,?,?,?,?,?)",
           (db.now(), p["mode"], equity, p["cash"], p["positions"], p["pnl"]))


def history(m: str, points: int = 400) -> list[dict[str, Any]]:
    """Chart points. Live: only since the last switch to live, so the graph starts afresh at the real balance."""
    since = int(db.kv_get(K("copy_live_since"), 0) or 0) if is_live(m) else 0
    rows = db.all("SELECT ts, equity, pnl FROM copy_equity WHERE mode=? AND ts>=? ORDER BY id", (m, since))
    step = max(1, len(rows) // points)
    keep = rows[::step] + ([rows[-1]] if rows and (len(rows) - 1) % step else [])
    return [{"ts": r["ts"], "equity": round(r["equity"], 2), "pnl": round(r["pnl"], 2)} for r in keep]


WHALE_POS_EVERY = 60    # what each copied wallet still holds is re-read at most this often
WHALE_POS_STALE = 600   # older than this, it says nothing any more


def _open_by_wallet(m: str) -> dict[str, set[str]]:
    """{wallet: outcomes the bot still holds that were bought by copying it}."""
    out: dict[str, set[str]] = {}
    for r in db.all("SELECT b.wallet, b.token_id FROM copy_trades b WHERE b.mode=? AND b.side='BUY' AND b." + DONE + " AND b.token_id IN ("
                    "SELECT token_id FROM copy_trades WHERE mode=? AND " + DONE + " GROUP BY token_id "
                    "HAVING SUM(CASE WHEN side='BUY' THEN shares ELSE -shares END) > 0.01) GROUP BY b.wallet, b.token_id", (m, m)):
        out.setdefault(r["wallet"].lower(), set()).add(r["token_id"])
    return out


async def refresh_whale_positions(force: bool = False) -> None:
    """Ask Polymarket what each copied wallet holds now, to tell 'whale still in' from 'whale got out'."""
    for wallet, toks in _open_by_wallet(mode()).items():
        seen = db.kv_get(K(f"copy_whale_pos:{wallet}"))
        if not force and isinstance(seen, dict) and db.now() - int(seen.get("ts") or 0) < WHALE_POS_EVERY:
            continue
        try:
            pos, complete = await asyncio.wait_for(open_positions(wallet), 15)
        except Exception:
            continue   # keep what was known; it goes stale by itself
        db.kv_set(K(f"copy_whale_pos:{wallet}"), {"ts": db.now(), "complete": complete, "n": len(pos),
                                               "pos": {t: [round(pos[t][0], 2), pos[t][1]] for t in toks if t in pos}})


def whale_states(m: str) -> dict[str, list[dict[str, Any]]]:
    """{outcome: [for each wallet it was copied from: 'in' (still holds), 'out' (holds none) or 'unknown']}."""
    who, out = names(), {}
    for wallet, toks in _open_by_wallet(m).items():
        seen = db.kv_get(K(f"copy_whale_pos:{wallet}"))
        fresh = isinstance(seen, dict) and db.now() - int(seen.get("ts") or 0) < WHALE_POS_STALE
        for tok in toks:
            row = (seen.get("pos") or {}).get(tok) if fresh else None
            state = "unknown" if not fresh else "in" if row and row[0] >= 0.1 else "out" if seen.get("complete") or row else "unknown"
            out.setdefault(tok, []).append({"wallet": wallet, "name": who.get(wallet, wallet[:8]), "state": state,
                                            "shares": row[0] if row else None, "ts": seen.get("ts") if fresh else None})
    return out


async def upkeep(force: bool = False) -> str | None:
    """Prices, ended markets, the real balance and one point for the chart. Never stops the copying.
    Returns why the prices could not be read, if they could not."""
    if not force and db.now() - int(db.kv_get(K("copy_upkeep_ts"), 0)) < int(cfg("copy_price_interval_s")):
        return None
    db.kv_set(K("copy_upkeep_ts"), db.now())
    failed = None
    try:
        if force or db.now() - int(db.kv_get("copy_prices_ts", 0)) >= 4:   # prices are the same for every CopyBot: one read serves all
            db.kv_set("copy_prices_ts", db.now())
            await asyncio.wait_for(refresh_prices(), 30)
    except Exception as e:
        failed = f"{type(e).__name__}: {e}"[:200]
        _log(f"prices not refreshed: {failed}", "warn")
    try:
        await refresh_whale_positions(force)
        if cfg("copy_enabled"):
            await follow_exits(force)
    except Stopped:
        raise
    except Exception as e:
        _log(f"whale positions not followed: {type(e).__name__}: {e}"[:300], "warn")
    if reviews():
        await check_reviews()   # before settle(): an order found filled may be in a market that has ended
    settled = settle()
    for row in settled:
        _log(f"{row['title'][:60]}: {row['reason']}")
        if cfg("copy_telegram") and brief.configured():
            try:
                await brief.send_html(f"🏁 <b>{label()}{' dry run' if not is_live(row['mode']) else ''}</b>\n<b>{html.escape(row['title'] or 'market')}</b>\n"
                                      f"Outcome: {html.escape(row['outcome'] or '?')}\n{html.escape(row['reason'])}")
            except Exception:
                pass
    if is_live() and str(cfg("polymarket_private_key")).strip():
        seen = db.kv_get(K("copy_live_cash"))
        if force or not isinstance(seen, dict) or db.now() - int(seen.get("ts") or 0) >= CASH_EVERY:
            async with _busy():   # not while a copy is being made: its order would be missing from the balance read
                await read_live_cash()
    snapshot(force=force or bool(settled))
    return failed


def is_blocked(token_id: str, condition_id: str = "") -> bool:
    """Did you sell this outcome by hand in this CopyBot? (A market sold before 1.11.4 may still be blocked as a whole.)"""
    return bool(db.one("SELECT 1 AS x FROM copy_blocks WHERE bot=? AND token_id=?", (bot(), str(token_id)))
                or (bot() == 1 and condition_id
                    and db.one("SELECT 1 AS x FROM copy_blocked WHERE condition_id=?", (str(condition_id).lower(),))))


def blocked() -> list[dict[str, Any]]:
    """Each row has `key`: what Allow again sends back."""
    rows = [{**dict(r), "key": r["token_id"]} for r in db.all("SELECT * FROM copy_blocks WHERE bot=?", (bot(),))]
    if bot() == 1:
        rows += [{**dict(r), "key": r["condition_id"], "token_id": "", "outcome": ""} for r in db.all("SELECT * FROM copy_blocked")]
    return sorted(rows, key=lambda r: -r["ts"])


def unblock(key: str) -> None:
    """key: the outcome's token id (or a market's condition id, for a block made before 1.11.4)."""
    db.run("DELETE FROM copy_blocks WHERE bot=? AND token_id=?", (bot(), str(key)))
    if bot() == 1:
        db.run("DELETE FROM copy_blocked WHERE condition_id=?", (str(key).lower(),))


_selling = asyncio.Lock()   # one Sell at a time: two clicks must not sell the same shares twice


async def manual_sell(token_id: str, seen_price: float | None = None) -> dict[str, Any]:
    """Sell button: sell everything the bot holds of one outcome now, and never buy that outcome again.

    The price is read again first. seen_price is the price on the screen when the button was pressed:
    if the market is now more than the slippage setting below it, nothing is sold and the person is told,
    so a sale never brings clearly less than what was confirmed.
    Dry run: sold at the latest Polymarket price. Live: a real market order that takes at most the
    slippage setting below the confirmed price; whatever does not fill stays yours and can be sold again.
    """
    async with _selling, _busy():
        return await _manual_sell(token_id, seen_price)


async def _manual_sell(token_id: str, seen_price: float | None) -> dict[str, Any]:
    m, revision = mode(), config.epochs[bot()]
    pos = db.one("SELECT MAX(condition_id) AS condition_id, MAX(title) AS title, MAX(outcome) AS outcome, MAX(slug) AS slug, "
                 "MAX(event_slug) AS event_slug, MAX(wallet) AS wallet, "
                 "SUM(CASE WHEN side='BUY' THEN usd ELSE 0 END) AS buy_usd, SUM(CASE WHEN side='BUY' THEN shares ELSE 0 END) AS buy_sh "
                 "FROM copy_trades WHERE token_id=? AND mode=? AND " + DONE, (token_id, m))
    if pos is None or not pos["condition_id"] or held_shares(token_id, m) <= 0.01:
        raise LookupError("CopyBot holds none of this")
    try:
        await asyncio.wait_for(refresh_prices(), 15)   # sell at the price of this moment, not of the last check
    except Exception:
        pass
    p = db.one("SELECT price, closed FROM copy_prices WHERE token_id=?", (token_id,))
    q, cost, _ = basis(m, token_id)[token_id]
    avg = cost / q if q else 0.
    px = float(p["price"]) if p and p["price"] is not None else avg
    if p and p["closed"]:
        raise ValueError("this market has already ended: it is paid out by itself")
    slip = float(cfg("copy_slippage"))
    qty = held_shares(token_id, m)   # counted after the wait: a copied sell may have gone through meanwhile
    if seen_price is not None and seen_price > 0 and px < seen_price - slip - 1e-9:
        raise ValueError(f"the price moved. It was {seen_price * 100:.1f}¢ when you pressed Sell and is {px * 100:.1f}¢ now, so this would "
                         f"bring about ${qty * px:,.2f}, not ${qty * seen_price:,.2f}. Nothing was sold. Press Sell again if you still want to")
    floor = max(0.01, (seen_price if seen_price and seen_price > 0 else px) - slip)
    tr = await trader()
    if is_live(m):
        real = await tr.shares(token_id)
        if real is not None:
            qty = min(qty, real)
    if qty <= 0.01:
        raise LookupError("CopyBot no longer holds these shares" if not is_live(m) else "your Polymarket account no longer holds these shares")
    if revision != config.epochs[bot()]:
        raise ValueError("Settings changed. Review the position again")
    cond = str(pos["condition_id"]).lower()
    # Block first: even if the order fails, the wish "not this one any more" stands.
    db.run("INSERT OR REPLACE INTO copy_blocks(bot,token_id,condition_id,title,outcome,ts) VALUES(?,?,?,?,?,?)",
           (bot(), token_id, cond, pos["title"], pos["outcome"], db.now()))
    t = {"_mode": m, "wallet": pos["wallet"], "uid": f"manual:{token_id}:{db.now()}", "side": "SELL", "token_id": token_id,
         "condition_id": pos["condition_id"], "outcome": pos["outcome"], "title": pos["title"], "slug": pos["slug"] or "",
         "event_slug": pos["event_slug"] or "", "usd": 0.0, "price": px, "ts": db.now()}
    guard=Guarded(tr,revision)
    guard.manual=True
    try:
        result = await guard._send(tr.sell, (token_id, qty, floor, px))
    except ReviewDecision as exc:
        raise ValueError("Settings changed before sale") from exc
    if not result.get("ok"):
        row = _record(t, "failed", "sold by you: " + (result.get("error") or "order refused"), result)
    else:
        got, cost = float(result.get("usd") or 0), float(result.get("shares") or 0) * avg
        if is_live(m) and live_cash() is not None:
            db.kv_set(K("copy_live_cash"), {"usd": round(live_cash() + got, 2), "ts": db.now()})
        row = _record(t, "dry" if not is_live(m) else "filled",
                      f"sold by you, {'+' if got >= cost else '−'}${abs(got - cost):,.2f}. CopyBot will not buy this outcome again", result)
        row["profit"] = round(got - cost, 2)
        snapshot(force=True)
    _log(f"{row['status']}: manual SELL {row['title'][:60]} ({row['reason']})", "error" if row["status"] == "failed" else "info")
    if cfg("copy_telegram") and brief.configured():
        try:
            head = f"🔴 {label()}: your sell FAILED" if row["status"] == "failed" else f"🖐 {label()}" + (" dry run" if not is_live(m) else "") + ": sold by you"
            body = f"You: {brief.money(row['usd'])} · {row['shares']:.2f} shares at {(row['price'] or 0) * 100:.1f}¢\n" if row["status"] != "failed" else ""
            await brief.send_html(f"<b>{head}</b>\n<b>{html.escape(row['title'] or 'market')}</b>\nOutcome: {html.escape(row['outcome'] or '?')}\n"
                                  f"{body}<i>{html.escape(row['reason'])}</i>", ("Open market", _url(t)))
        except Exception as e:
            _log(f"Telegram alert not delivered: {e}", "warn")
    return row


def reset_dry() -> int:
    """Start the dry run over: forget its simulated trades and its chart. Live trades are never touched."""
    dry = book("dry")
    for key in list(_pending):
        if key[0] == dry:
            del _pending[key]
    n = db.one("SELECT COUNT(*) AS n FROM copy_trades WHERE mode=?", (dry,))["n"]
    db.run("DELETE FROM copy_trades WHERE mode=?", (dry,))
    db.run("DELETE FROM copy_equity WHERE mode=?", (dry,))
    snapshot(dry, force=True)
    return n


async def market_end(condition_id: str) -> int | None:
    """When this market is due to end (Polymarket's Gamma API, remembered in market_times). None = unknown."""
    cond = str(condition_id).lower()
    try:
        await asyncio.wait_for(whales._lookup_times([cond]), 8)
    except Exception:
        pass  # unknown end date: the buy is copied rather than held up
    row = db.one("SELECT end_ts FROM market_times WHERE condition_id=?", (cond,))
    return row["end_ts"] if row else None


# --- the desk ----------------------------------------------------------------------------------

def _record(t: dict[str, Any], status: str, reason: str = "", fill: dict[str, Any] | None = None) -> dict[str, Any]:
    fill = fill or {}
    row = {"ts": db.now(), "mode": t.get("_mode", mode()), "wallet": t["wallet"], "whale_uid": t["uid"], "side": t["side"],
           "token_id": t["token_id"], "condition_id": t["condition_id"], "outcome": t["outcome"], "title": t["title"],
           "slug": t.get("slug", ""), "event_slug": t.get("event_slug", ""), "whale_usd": round(t["usd"], 2),
           "whale_price": t["price"], "whale_ts": t["ts"], "usd": round(float(fill.get("usd") or 0), 6),
           "shares": float(fill.get("shares") or 0), "price": fill.get("price"), "status": status,
           "reason": reason[:300], "order_id": fill.get("order_id") or ""}
    row_id=db.run(f"INSERT INTO copy_trades({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
    if fill.get("uncertain"):
        pending=reviews()
        tok=row["token_id"]
        if tok in pending:
            pending[tok]["row_id"]=row_id
            pending[tok]["title"]=row["title"]
            db.kv_set(K("copy_review"),pending)
    return row


def _url(t: dict[str, Any]) -> str:
    slug = t.get("event_slug") or t.get("slug")
    return f"https://polymarket.com/event/{slug}" if slug else f"https://polymarket.com/profile/{t['wallet']}"


def card(row: dict[str, Any], whale_name: str) -> str:
    e = html.escape
    dry = not is_live(row["mode"])
    me = label(bot_of(row["mode"]))
    head = {"filled": f"🟢 {me} copied", "dry": f"🧪 {me} dry run: would copy", "failed": f"🔴 {me} FAILED to copy"}.get(
        row["status"], f"⚪ {me} skipped")
    verb = "BUY" if row["side"] == "BUY" else "SELL"
    lines = [f"<b>{head} {verb}</b> · {e(whale_name)}", f"<b>{e(row['title'] or 'market')}</b>",
             f"Outcome: {e(row['outcome'] or '?')}"]
    if row["status"] in ("filled", "dry"):
        px = f" at {row['price'] * 100:.1f}¢" if row.get("price") else ""
        lines.append(f"You: {brief.money(row['usd'])} · {row['shares']:.2f} shares{px}")
    lines.append(f"Whale: {brief.money(row['whale_usd'])} at {row['whale_price'] * 100:.1f}¢")
    if row["reason"]:
        lines.append(f"<i>{e(row['reason'])}</i>")
    if row["side"] == "BUY" and row["status"] in ("filled", "dry"):
        cap = float(cfg("copy_daily_usd"))
        lines.append(f"Today: {brief.money(spent_today(row['mode']))} of {brief.money(cap)}" + (" (simulated)" if dry else ""))
    return "\n".join(lines)


async def _tell(row: dict[str, Any], t: dict[str, Any], whale_name: str) -> None:
    if not cfg("copy_telegram") or not brief.configured():
        return
    try:
        await brief.send_html(card(row, whale_name), ("Open market", _url(t)))
    except Exception as e:
        _log(f"Telegram alert not delivered: {e}", "warn")


def _fails(n: int | None = None) -> int:
    if n is not None:
        db.kv_set(K("copy_fail_streak"), n)
        return n
    return int(db.kv_get(K("copy_fail_streak"), 0))


async def go_live() -> dict[str, Any]:
    """Switch the current CopyBot to real money: read the real Polymarket balance first, start the graph afresh.

    Refused (RuntimeError) without a private key or when Polymarket does not tell the balance. Does not turn the bot on.
    """
    if not str(cfg("polymarket_private_key")).strip():
        raise RuntimeError(f"{label()} has no Polymarket private key: add it in Settings > {label()} first")
    revision = config.epochs[bot()]
    usd = await read_live_cash(fresh=True)
    if usd is None:
        raise RuntimeError("could not read the Polymarket balance: check the key with Test connection, the bot stays in dry run")
    if revision != config.epochs[bot()]:
        raise RuntimeError("Settings changed during balance check")
    config.set_many({ckey("copy_mode"): "live"})
    db.kv_set(K("copy_live_since"), db.now())
    db.kv_set(K("copy_fail_streak"), 0)
    snapshot(force=True)
    _log(f"{label()} switched to LIVE (real money), Polymarket balance ${usd:,.2f}", "warn")
    return {"cash": usd}


def go_dry() -> None:
    config.set_many({ckey("copy_mode"): "dry_run"})
    _log(f"{label()} switched back to dry run")


async def stop(why: str) -> None:
    """Kill switch: switch copying off and say so."""
    config.set_many({ckey("copy_enabled"): False})
    _log(f"{label()} stopped: {why}", "warn")
    if brief.configured():
        try:
            await brief.send_html(f"⛔ <b>{label()} stopped</b>\n{html.escape(why)}\nTurn it back on in Settings > {label()}.")
        except Exception:
            pass


OWN = ("manual:", "exit:", "settle:")   # ledger rows the bot or you made, not a copied whale trade


def _own(uid: Any) -> bool:
    return str(uid or "").startswith(OWN)


def lot(token_id: str, m: str | None = None) -> dict[str, Any]:
    """The bot's position in one outcome since it was last flat: where it began in the ledger, when the whale's
    first copied buy was made, how much is held, and what was bought from and sold after which wallet."""
    m = m or mode()
    start_id, first_ts, running = 0, None, 0.0
    bought: dict[str, float] = {}
    sold: dict[str, float] = {}
    paid: dict[str, float] = {}
    for r in db.all("SELECT id, side, wallet, shares, usd, whale_uid, whale_ts, ts FROM copy_trades WHERE token_id=? AND mode=? AND "
                    + DONE + " ORDER BY id", (token_id, m)):
        w = r["wallet"].lower()
        if r["side"] == "BUY":
            if running <= 0.01:
                start_id, first_ts, running, bought, sold, paid = r["id"], r["whale_ts"] or r["ts"], 0.0, {}, {}, {}
            running += r["shares"]
            bought[w] = bought.get(w, 0.0) + r["shares"]
            paid[w] = paid.get(w, 0.0) + (r["usd"] or 0.0)
        else:
            running -= r["shares"]
            if not _own(r["whale_uid"]):
                sold[w] = sold.get(w, 0.0) + r["shares"]
    return {"start_id": start_id, "first_ts": first_ts, "held": max(0.0, round(running, 6)), "bought": bought, "sold": sold,
            "paid": paid}


def _mine(l: dict[str, Any], wallet: str) -> float:
    """How much of the position belongs to the copy of one wallet."""
    part = {w: max(0.0, b - l["sold"].get(w, 0.0)) for w, b in l["bought"].items()}
    total = sum(part.values())
    return l["held"] * part.get(wallet.lower(), 0.0) / total if total > 0 else 0.0


def _stake(l: dict[str, Any], wallet: str) -> float:
    """Dollars you still have in the position from copying one wallet: what was paid for the shares still held."""
    sh = l["bought"].get(wallet.lower(), 0.0)
    return _mine(l, wallet) * l["paid"].get(wallet.lower(), 0.0) / sh if sh > 0 else 0.0


async def whale_stake(t: dict[str, Any], l: dict[str, Any]) -> float:
    """Dollars the whale has in this outcome now, this buy included: what it paid for the shares it still holds.
    Polymarket's list of its positions says so, whenever the position was built. That list can be one fill
    behind, or not answer at all; then what the bot itself saw the whale buy and sell here is added up."""
    m, wallet, tok, this = mode(), t["wallet"], t["token_id"], float(t["usd"])
    since, oldest = l["start_id"], 0
    if l["held"] <= 0.01:   # nothing held: count the whale's recent buys since the last time you were in it
        last = db.one("SELECT MAX(id) AS id FROM copy_trades WHERE token_id=? AND mode=? AND " + DONE, (tok, m))
        since, oldest = (last["id"] or 0) + 1, t["ts"] - SEEN_BACK
    seen = this
    for r in db.all("SELECT side, whale_usd, whale_uid, reason FROM copy_trades WHERE token_id=? AND mode=? AND wallet=? AND id>=? AND whale_ts>=?",
                    (tok, m, wallet, since, oldest)):
        if (r["reason"] or "").startswith("too late"):
            continue
        if not _own(r["whale_uid"]) and not str(r["whale_uid"]).endswith(":cover"):
            seen += (r["whale_usd"] or 0.0) * (1 if r["side"] == "BUY" else -1)
    seen = max(this, seen)
    try:
        pos, _ = await asyncio.wait_for(open_positions(wallet, str(t["condition_id"])), 8)
        shares, avg = pos.get(tok, (0.0, None))
        listed = shares * avg if avg else 0.0
    except Exception:
        listed = 0.0
    if listed <= 0:
        return seen
    return max(this, listed, min(seen, listed + this))   # the list may not show this buy yet, never more than that


BONUS_AFTER = (4, 6, 8)   # Denis's "double dollar rule": more in-game buys than each of these adds a dollar


async def ingame_buys(t: dict[str, Any]) -> int:
    """How many times the whale has bought this outcome since the game began, this buy included (0 if this buy is
    not in-game or the market has no game start). Counted as the list under a position shows them: one order
    fills in many pieces, so buys within the same minute are one buy."""
    tm = _times(str(t["condition_id"]))
    if phase(t["ts"], tm["start_ts"], tm["start_kind"]) != "live":
        return 0
    minutes = {t["ts"] // 60}
    for r in db.all("SELECT whale_ts, whale_uid FROM copy_trades WHERE token_id=? AND mode=? AND wallet=? AND side='BUY' AND whale_ts>=?",
                    (t["token_id"], mode(), t["wallet"], tm["start_ts"])):
        if not _own(r["whale_uid"]):
            minutes.add(r["whale_ts"] // 60)
    try:   # Polymarket's own list also has the buys from before the wallet was added
        v2p, v1p = _market(str(t["condition_id"]), user=t["wallet"], limit=500)
        for x in (norm(r, t["wallet"]) for r in await asyncio.wait_for(_api("/v2/trades", "/trades", v2p, v1_params=v1p), 8)):
            if x and x["side"] == "BUY" and x["token_id"] == t["token_id"] and tm["start_ts"] <= x["ts"] <= t["ts"]:
                minutes.add(x["ts"] // 60)
    except Exception:
        pass   # then what the bot itself saw has to do
    return len(minutes)


def _whale_moved(token_id: str, wallet: str, side: str, l: dict[str, Any]) -> float:
    """Shares the whale bought or sold in this outcome since your position began, as far as the bot saw
    (copied, skipped and failed rows alike)."""
    total = 0.0
    for r in db.all("SELECT whale_usd, whale_price, whale_uid, whale_ts FROM copy_trades WHERE token_id=? AND mode=? AND wallet=? AND side=? "
                    "AND id>=? AND whale_price>0", (token_id, mode(), wallet, side, l["start_id"])):
        if not _own(r["whale_uid"]) and (r["whale_ts"] or 0) >= (l["first_ts"] or 0):
            total += (r["whale_usd"] or 0) / r["whale_price"]
    return total


def other_side(t: dict[str, Any]) -> dict[str, Any] | None:
    """The opposite outcome of the same market, if the bot holds it from this wallet."""
    for r in db.all("SELECT token_id, MAX(outcome) AS outcome FROM copy_trades WHERE mode=? AND lower(condition_id)=? AND token_id<>? AND "
                    + DONE + " GROUP BY token_id", (mode(), str(t["condition_id"]).lower(), t["token_id"])):
        l = lot(r["token_id"])
        if l["held"] > 0.01 and _mine(l, t["wallet"]) > 0.01:
            return {"token_id": r["token_id"], "outcome": r["outcome"], "lot": l}
    return None


def _now_price(token_id: str) -> float | None:
    p = db.one("SELECT price FROM copy_prices WHERE token_id=? AND closed=0", (token_id,))
    return float(p["price"]) if p and p["price"] is not None else None


async def handle(t: dict[str, Any], tr: Trader, whale_name: str, sell_only: bool = False) -> dict[str, Any]:
    """Decide on one new whale trade and act. Returns the row written to copy_trades."""
    async with _busy():
        if isinstance(tr,Guarded):tr.check()
        return await _handle(t, tr, whale_name, sell_only)


QUEUE_GRACE = 60        # a trade seen in time is still copied if its turn came up to this much later


async def _handle(t: dict[str, Any], tr: Trader, whale_name: str, sell_only: bool) -> dict[str, Any]:
    m = mode()
    t = dict(t, _mode=m)
    age, limit = db.now() - t["ts"], int(cfg("copy_max_age_s"))
    # Late or not is decided at the moment the bot saw the trade: waiting its turn behind other trades of the
    # same look must not turn a trade seen in time into a late one.
    late = int(t.get("seen_ts") or db.now()) - t["ts"] > limit or age > limit + QUEUE_GRACE
    if t["side"] == "BUY":
        result = await _buy(t, tr, age, late, sell_only)
    else:
        result = await _sell(t, tr, age, late)
    if result.get("retryable") and t["side"]=="SELL" and isinstance(tr,Guarded) and not tr.manual:
        raise ConnectionError(result["error"])
    if "skip" in result:
        return _record(result.get("as", t), "skipped", result["skip"])
    t = dict(result.pop("as", t), _mode=m)   # a buy of the other side is booked as a sale of yours
    if not result.get("ok"):
        row = _record(t, "failed", result.get("error") or "order refused", result)
        if result.get("uncertain") or result.get("definite") or result.get("blocked") or result.get("retryable"):
            return row
        if "not_filled" not in row["reason"] and "unmatched" not in row["reason"]:
            if _fails(_fails() + 1) >= FAIL_LIMIT:
                await _tell(row, t, whale_name)
                await stop(f"{FAIL_LIMIT} orders in a row failed. Last: {row['reason']}")
                raise Stopped(row["reason"])
        return row
    _fails(0)
    if is_live(m) and live_cash() is not None:
        moved = float(result.get("usd") or 0)
        db.kv_set(K("copy_live_cash"), {"usd": round(live_cash() + (moved if t["side"] == "SELL" else -moved), 2), "ts": db.now()})
    row = _record(t, "dry" if not is_live(m) else "filled", result.get("reason", ""), result)
    if result.get("residual"):
        last = db.one("SELECT MAX(id) AS id FROM copy_trades")["id"]
        _pending[m, t["token_id"], t["wallet"]] = (t, last, db.now()+60, getattr(tr, "revision", config.epochs[bot()]), result["residual"])
    snapshot(m, force=True)
    return row


LATE_OK = 600           # with "copy late buys" ticked, a buy seen up to this late is still made if the price held


def _ago(s: int) -> str:
    return f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


def _why_late(t: dict[str, Any]) -> str:
    """Who was late: Polymarket's feed (the bot looked after the trade and it was not listed yet) or the bot itself."""
    seen, prev = int(t.get("seen_ts") or db.now()), t.get("prev_look")
    if not prev:
        return "CopyBot had only just started looking at this wallet"
    if prev - t["ts"] >= 2:
        return (f"Polymarket's feed listed it late: the bot looked {_ago(seen - prev)} earlier, "
                f"{_ago(prev - t['ts'])} after the trade, and it was not listed yet")
    return f"The bot's own look came late: the one before it was {_ago(seen - prev)} earlier"


async def price_now(t: dict[str, Any]) -> float | None:
    """What this outcome costs now (None = Polymarket did not say, or the market is closed)."""
    try:
        r = await asyncio.wait_for(net.get(f"{GAMMA}/markets", params=[("condition_ids", str(t["condition_id"]).lower())] + _now_only(), retries=0), 6)
        rows = r.json()
        for m in (rows if isinstance(rows, list) else unwrap(rows)):
            px = market_prices(m).get(t["token_id"]) if isinstance(m, dict) else None
            if px and not px[1] and 0 < px[0] < 1:
                return px[0]
    except Exception:
        pass
    return None


async def _buy(t: dict[str, Any], tr: Trader, age: int, late: bool, sell_only: bool) -> dict[str, Any]:
    slip = float(cfg("copy_slippage"))
    # The whale buying the other side of a market you hold from it is the whale getting out: the two sides
    # cancel. Sell yours by the same share instead of holding both (which also could be refused as too expensive).
    opp = other_side(t) if cfg("copy_sells") else None
    if opp:
        hedge = await _hedge(t, tr, opp, age, late, slip)
        if hedge is not None:
            return hedge
    if sell_only:
        return {"skip": "this wallet was removed from CopyBot: only its sells are still followed"}
    ref, late_note = t["price"], ""
    if late:   # a late buy is never chased, unless you ticked that it may be while the price is still there
        why = f"too late: the whale traded {_ago(age)} ago. {_why_late(t)}"
        if not cfg("copy_late_ok") or age > LATE_OK:
            return {"skip": why}
        now_px = await price_now(t)
        if now_px is None:
            return {"skip": why + ". The price now could not be read, so it was not bought late"}
        if now_px > t["price"] + slip:
            return {"skip": why + f". The price has moved from {t['price'] * 100:.1f}¢ to {now_px * 100:.1f}¢, past your worst price"}
        ref, late_note = now_px, f"seen {_ago(age)} late, bought because the price is still {now_px * 100:.1f}¢"
    pattern = str(cfg("copy_exclude_regex")).strip()
    try:
        if pattern and re.search(pattern, t["title"] or ""):
            return {"skip": "market matches the ignore pattern"}
    except re.error:
        pass
    if is_blocked(t["token_id"], t["condition_id"]):
        return {"skip": "you sold this by hand, so CopyBot does not buy it again"}
    if max(ref, t["price"]) > float(cfg("copy_max_price")):
        return {"skip": f"price {t['price'] * 100:.0f}¢ is above the {float(cfg('copy_max_price')) * 100:.0f}¢ cap"}
    max_days = int(cfg("copy_max_days"))
    if max_days > 0:
        end = await market_end(t["condition_id"])
        if end and end - db.now() > max_days * 86400:
            when = datetime.fromtimestamp(end, timezone.utc).strftime("%-d %b %Y")
            return {"skip": f"market ends in {(end - db.now()) // 86400} days ({when}), over your {max_days}-day limit"}
    least, cap, note = float(cfg("copy_min_whale_usd")), float(cfg("copy_max_bet_usd")), ""
    if cfg("copy_sizing") == "fixed":
        if t["usd"] < least:
            return {"skip": f"whale bet {brief.money(t['usd'])} is under the minimum to copy"}
        usd = min(size_usd(t["usd"]), cap)
    else:
        # Your bet is a percent of everything the whale has in this outcome, not of this one fill: a whale builds
        # a position in many pieces, and each of its buys tops yours up to that percent.
        l = lot(t["token_id"])
        whole = await whale_stake(t, l)
        if whole < least:
            return {"skip": f"the whale has {brief.money(whole)} in this outcome, under the minimum to copy"}
        base, bonus, buys = size_usd(whole), 0, 0
        if cfg("copy_accumulate"):
            base = math.floor(whole * float(cfg("copy_pct")) / 100 + 1e-8)
            if not base:
                return {"skip": "waiting for accumulated stake to reach $1"}
        if cfg("copy_ingame_bonus"):
            buys = await ingame_buys(t)
            bonus = sum(1 for n in BONUS_AFTER if buys > n)
        want, have = min(base + bonus, cap), _stake(l, t["wallet"])
        note = (f"{float(cfg('copy_pct')):g}% of the whale's {brief.money(whole)} in this outcome is {brief.money(base)}"
                + (f", plus ${bonus} for its {buys} in-game buys" if bonus else "")
                + (f", capped at {brief.money(cap)} a bet" if base + bonus > cap else ""))
        usd = math.floor(want - have + 0.05)
        if usd < MIN_ORDER_USD:
            return {"skip": f"nothing to add: {note} and you have {brief.money(have)} in it"}
        if have >= 0.01:
            note += f", you had {brief.money(have)}"
    # Лимит относится к исходу целиком, включая покупки по другим кошелькам.
    holdings = basis(mode())
    available = cap - holdings.get(t["token_id"], (0., 0., 0.))[1]
    event_cap = float(cfg("copy_event_cap"))
    if event_cap:
        if not t.get("event_slug"):
            return {"skip": "event cap: missing event id"}
        tokens = db.all("SELECT DISTINCT token_id FROM copy_trades WHERE mode=? AND event_slug=?", (mode(), t["event_slug"]))
        available = min(available, event_cap - sum(holdings.get(x["token_id"], (0, 0))[1] for x in tokens))
    if available < 1 - 1e-8:
        return {"skip": "outcome or event cap reached"}
    usd = min(usd, math.floor(available + 1e-8))
    left = float(cfg("copy_daily_usd")) - spent_today()
    if left < MIN_ORDER_USD:
        return {"skip": "daily limit reached"}
    usd = math.floor(min(usd, left))
    cash = portfolio()["cash"]   # dry run: the pretend balance; live: Polymarket cash as last read (None = unknown)
    if cash is None and isinstance(getattr(tr, "inner", tr), LiveTrader):
        return {"skip": "unknown live balance: check connection"}
    if cash is not None and cash < usd:
        if cash < MIN_ORDER_USD:
            return {"skip": f"not enough {'dry-run ' if not is_live() else ''}balance: {brief.money(cash)} left"}
        usd = math.floor(cash)
    bound = min(float(cfg("copy_max_price")), t["price"] + slip, 0.99)
    if bound < 0.01:
        return {"skip": "limit below supported cent precision"}
    result = await tr.buy(t["token_id"], usd, bound, ref)
    note = "; ".join(x for x in (note, late_note) if x)
    if note and result.get("ok"):
        result["reason"] = "; ".join(filter(None, (note, result.get("reason"))))
    return result


async def _hedge(t: dict[str, Any], tr: Trader, opp: dict[str, Any], age: int, late: bool, slip: float) -> dict[str, Any] | None:
    """The whale bought the other side of a market you hold: sell the matching share of your side.
    None = could not tell how much of its position that covers, so the buy is treated like any other."""
    try:
        pos, complete = await open_positions(t["wallet"], str(t["condition_id"]))
    except Exception:
        return None
    theirs = pos.get(opp["token_id"], (0.0, None))[0] if opp["token_id"] in pos or complete else None
    if theirs is None:
        return None
    frac = 1.0 if theirs <= 0 else min(1.0, t["size"] / theirs)
    mine = min(opp["lot"]["held"], _mine(opp["lot"], t["wallet"]))
    if is_live():
        real = await tr.shares(opp["token_id"])
        if real is not None:
            mine = min(mine, real)
    if mine <= 0.01:
        return None
    ref = _now_price(opp["token_id"]) if late or t["price"] >= 1 else None
    ref = ref if ref is not None else max(0.01, round(1 - t["price"], 4))   # the two sides of a market add up to $1
    qty = mine if frac >= 0.95 else round(mine * frac, 2)
    if qty * ref < MIN_ORDER_USD:
        if frac >= 0.5 or mine * ref < MIN_ORDER_USD:
            qty = mine
        else:
            return None   # too small a cover to act on
    sale = {**t, "uid": t["uid"] + ":cover", "side": "SELL", "token_id": opp["token_id"], "outcome": opp["outcome"],
            "price": ref, "usd": t["size"] * ref}
    result = await tr.sell(opp["token_id"], qty, max(0.01, ref - slip), ref)
    result["as"] = sale
    if result.get("ok"):
        result["reason"] = (f"whale bought the other side ({t['outcome']}), covering {frac:.0%} of its position: "
                            "sold your side by the same share instead of holding both")
    return result


async def _sell(t: dict[str, Any], tr: Trader, age: int, late: bool) -> dict[str, Any]:
    slip = float(cfg("copy_slippage"))
    if not cfg("copy_sells"):
        return {"skip": "copying sells is off"}
    l = lot(t["token_id"])
    held = l["held"]
    if is_live():
        real = await tr.shares(t["token_id"])
        if real is not None:
            held = min(held, real)
    if held <= 0.01:
        return {"skip": "you hold none of this from the bot"}
    if l["first_ts"] and t["ts"] < l["first_ts"]:
        return {"skip": "the whale made this sale before your position was opened"}
    mine = min(held, _mine(l, t["wallet"]))
    if mine <= 0.01:
        return {"skip": "your position here was copied from another wallet, not this one"}
    left_after = await whale_left(t["wallet"], t)
    # Sell down to the share of its stake the whale still has, counting every sale of it seen since your
    # position began. A sale that was too small, failed or came late is made up for by the next one.
    sold = _whale_moved(t["token_id"], t["wallet"], "SELL", l) + t["size"]
    if left_after is None:   # Polymarket did not say what the whale still holds: go by the buys the bot saw
        seen = _whale_moved(t["token_id"], t["wallet"], "BUY", l)
        left_after_est = max(0.0, seen - sold)
        remain = left_after_est / (left_after_est + sold) if seen > 0 else 0.0
        frac = 1.0 if seen <= 0 else min(1.0, t["size"] / max(left_after_est + t["size"], 1e-9))
    else:
        remain = left_after / max(left_after + sold, 1e-9)
        frac = t["size"] / max(t["size"] + left_after, 1e-9)
    target = l["bought"].get(t["wallet"].lower(), 0.0) * remain
    qty = mine if frac >= 0.95 or remain <= 0.05 else min(mine, round(max(0.0, mine - target), 2))
    if qty <= 0.01:
        return {"skip": f"whale sold {frac:.0%}; your share of that was already sold"}
    ref = t["price"]
    if late:   # the whale's price is old news: sell at what the market pays now
        ref = _now_price(t["token_id"]) or ref
    if qty * ref < MIN_ORDER_USD:
        if remain <= 0.5 or mine * ref < MIN_ORDER_USD or (mine - qty) * ref < MIN_ORDER_USD:
            qty = mine  # too small to split: follow the whale's direction with all of it
        else:
            return {"skip": f"whale sold {frac:.0%}; your share of that is under $1, so it goes with the whale's next sale"}
    floor = max(0.01, min(t["price"], ref) - slip)
    result = await tr.sell(t["token_id"], qty, floor, ref)
    if result.get("ok"):
        paper_note = result.get("reason")
        result["reason"] = f"whale sold {frac:.0%} of their position" + (
            f"; seen {age // 60} min late, sold at the current price" if late else "")
        if paper_note:
            result["reason"] += "; " + paper_note
        remaining = qty - float(result["shares"])
        if remaining >= 0.01:
            result["reason"] += f"; partial FAK: {remaining:.2f} shares unfilled"
            if left_after is not None:
                result["residual"] = (remaining, floor, ref, left_after)
    return result


# Повторяем один раз только подтверждённый остаток. После смены настроек,
# нового движения, перезапуска или таймаута старое намерение не исполняем.
_pending = {}


async def retry_partial(tr, m, revision, wallets, keys):
    for key, job in list(_pending.items()):
        if key[0] != m or key not in keys:
            continue
        t, last_id, expires, rev, (qty, floor, ref, expected) = job
        tok, wallet = t["token_id"], t["wallet"]
        _pending.pop(key, None)
        if revision != rev or wallet not in wallets or db.now() > expires or not cfg("copy_sells"):
            continue
        async with _busy():
            try:
                pos, complete = await open_positions(wallet, t["condition_id"], check=True)
                if not complete or abs(pos.get(tok, (0., None))[0] - expected) > 0.01:
                    continue
                real = await tr.shares(tok) if is_live(m) else None
            except Exception:
                _log("Partial sale: could not verify balances, review position", "warn")
                continue
            latest = db.one("SELECT MAX(id) AS id FROM copy_trades WHERE mode=? AND token_id=?", (m, tok))
            if latest["id"] != last_id or db.now() > expires:
                continue
            current = lot(tok, m)
            if is_live(m) and (real is None or abs(real-current["held"]) > 0.01):
                _log("Partial sale: account balance differs, review position", "warn")
                continue
            qty = math.floor(100 * min(qty, _mine(current, wallet)) + 1e-6)/100
            if qty < 0.01 or qty * ref < MIN_ORDER_USD:
                continue
            result = await tr.sell(tok, qty, floor, ref)
            sale = dict(t, uid=f"residual:{last_id}", usd=0., ts=db.now())
            status = ("filled" if is_live(m) else "dry") if result.get("ok") else "failed"
            reason = result.get("error") or f"FAK retry: sold {result['shares']:.2f} of {qty:.2f}"
            row = _record(sale, status, reason, result)
            if result.get("ok") and is_live(m) and live_cash() is not None:
                db.kv_set(K("copy_live_cash"), {"usd": round(live_cash()+result["usd"], 2), "ts": db.now()})
            snapshot(m, force=True)
            _later(_tell(row, sale, wallet[:10]))



# --- following a whale out when no sale was seen ------------------------------------------------

SEEN_BACK = 6 * 3600  # with no position of yours, the whale's own buys this far back count toward the size of a new one
LATE_SHOWN = 1800    # a buy seen too late to copy is still listed as skipped, unless it is older than this
EXIT_GRACE = 300     # after a copied buy, Polymarket's list of the whale's positions may not show it yet
EXIT_CONFIRM = 45    # the whale must be seen out twice, at least this far apart
EXIT_TRIES = 5       # sell attempts per position before it is left to you
EXIT_EVERY = 30      # how often positions are checked for a whale that left


_proven: dict[str, int] = {}   # wallet -> when the one-market question was last shown to work for it


async def _question_works(wallet: str, seen: dict[str, Any]) -> bool:
    """Ask about a market where the wallet is known to hold an outcome you hold too. Only if that comes back
    right can an empty answer about another market be believed. Remembered for ten minutes."""
    if db.now() - _proven.get(wallet, 0) < 600:
        return True
    for tok, row in (seen.get("pos") or {}).items():
        if not row or row[0] < 0.1:
            continue
        c = db.one("SELECT MAX(condition_id) AS cond FROM copy_trades WHERE token_id=?", (tok,))
        if not c or not c["cond"]:
            continue
        here, _ = await asyncio.wait_for(open_positions(wallet, str(c["cond"]), check=True), 15)
        if here.get(tok, (0.0, None))[0] >= 0.1:
            _proven[wallet] = db.now()
            return True
        return False
    return False   # nothing to test it with


async def _whale_gone(wallet: str, cond: str, token_id: str) -> bool | None:
    """True = Polymarket shows that the wallet holds none of this outcome. None = cannot be told for sure.
    Needs three things: the last regular look at everything the wallet holds listed other positions but not
    this one (an empty list may be a hiccup); the question about one market is shown to work for this wallet;
    and a fresh question about this market agrees."""
    seen = db.kv_get(K(f"copy_whale_pos:{wallet}"))
    if not isinstance(seen, dict) or db.now() - int(seen.get("ts") or 0) > 2 * WHALE_POS_EVERY or not seen.get("n"):
        return None
    row = (seen.get("pos") or {}).get(token_id)
    if row and row[0] >= 0.1:
        return False
    try:
        if not await _question_works(wallet, seen):
            return None
        here, _ = await asyncio.wait_for(open_positions(wallet, cond, check=True), 15)
    except Exception:
        return None
    return here.get(token_id, (0.0, None))[0] < 0.1


async def follow_exits(force: bool = False) -> list[dict[str, Any]]:
    """Positions the copied wallet no longer holds, though no sale of it was copied (a sale the feed never
    showed or that failed, shares merged with the other side, moved or paid out): sell them at the current price."""
    if not cfg("copy_sells") or not cfg("copy_follow_exit"):
        return []
    if not force and db.now() - int(db.kv_get(K("copy_exit_ts"), 0)) < EXIT_EVERY:
        return []
    db.kv_set(K("copy_exit_ts"), db.now())
    revision = config.epochs[bot()]
    m, out, tr, asked = mode(), [], None, 0
    for x in portfolio(m)["held"]:
        tok, key = x["token_id"], K(f"copy_exit:{x['token_id']}")
        seen = db.kv_get(key) or {}
        tries = int(seen.get("tries") or 0)
        row = db.one("SELECT MAX(ts) AS ts, MAX(condition_id) AS cond FROM copy_trades WHERE token_id=? AND mode=? AND side='BUY' AND " + DONE, (tok, m))
        closed = db.one("SELECT closed FROM copy_prices WHERE token_id=?", (tok,))
        if (not x["whales"] or not x["priced"] or db.now() - int(x["price_ts"] or 0) > 120   # no fresh price: nothing to sell at
                or not 0.02 < x["price"] < 0.98 or (closed and closed["closed"])   # decided markets settle by themselves
                or any(w["state"] == "in" for w in x["whales"]) or db.now() - int(row["ts"] or 0) < EXIT_GRACE or tries >= EXIT_TRIES or asked >= 10):
            if seen.get("ts") and any(w["state"] == "in" for w in x["whales"]):
                db.kv_set(key, {})   # the whale is in after all: forget the sighting
            continue
        asked += 1
        gone = [await _whale_gone(w["wallet"], str(row["cond"]), tok) for w in x["whales"]]
        if not all(g is True for g in gone):
            if seen.get("ts") and any(g is False for g in gone):
                db.kv_set(key, {})
            continue
        if not seen.get("ts"):
            db.kv_set(key, {"ts": db.now(), "tries": 0})   # first sighting: look once more before acting
            continue
        if db.now() - int(seen["ts"]) < EXIT_CONFIRM:
            continue
        tr = tr or await trader()
        async with _busy():
            if revision != config.epochs[bot()] or not cfg("copy_enabled"):
                return out
            sold = await _exit(x, Guarded(tr, revision), m, row, seen, tries)
        if sold is None:
            continue
        out.append(sold)
        _log(f"{sold['status']}: SELL {sold['title'][:60]} ({sold['reason']})", "error" if sold["status"] == "failed" else "info")
        if cfg("copy_telegram") and brief.configured():
            try:
                await brief.send_html(card(sold, ", ".join(w["name"] for w in x["whales"])), ("Open market", _url(sold)))
            except Exception as e:
                _log(f"Telegram alert not delivered: {e}", "warn")
    return out


async def _exit(x: dict[str, Any], tr: Trader, m: str, row: Any, seen: dict[str, Any], tries: int) -> dict[str, Any] | None:
    """Sell one position its whale left. Runs alone on this CopyBot's books: what is held is read here, not before."""
    tok, key = x["token_id"], K(f"copy_exit:{x['token_id']}")
    last = db.one("SELECT MAX(ts) AS ts FROM copy_trades WHERE token_id=? AND mode=? AND side='BUY' AND " + DONE, (tok, m))
    if db.now() - int(last["ts"] or 0) < EXIT_GRACE:
        return None   # a buy of it was copied while the whale was being asked about: it is in again
    qty = lot(tok, m)["held"]
    if is_live(m):
        real = await tr.shares(tok)
        if real is not None:
            qty = min(qty, real)
    if qty <= 0.01:
        return None
    px = x["price"]
    t = {"_mode": m, "wallet": x["whales"][0]["wallet"], "uid": f"exit:{tok}:{db.now()}", "side": "SELL", "token_id": tok, "condition_id": row["cond"],
         "outcome": x["outcome"], "title": x["title"], "slug": "", "event_slug": x["url"].rsplit("/", 1)[-1] if x["url"] else "",
         "usd": 0.0, "price": px, "ts": db.now()}
    who = ", ".join(w["name"] for w in x["whales"])
    result = await tr.sell(tok, qty, max(0.01, px - float(cfg("copy_slippage"))), px)
    if result.get("ok"):
        if is_live(m) and live_cash() is not None:
            db.kv_set(K("copy_live_cash"), {"usd": round(live_cash() + float(result.get("usd") or 0), 2), "ts": db.now()})
        sold = _record(t, "dry" if not is_live(m) else "filled", f"{who} no longer holds this and no sale of it was copied "
                       "(a missed or failed sale, or the shares were merged, moved or paid out): sold at the current price", result)
        db.kv_set(key, {})
        snapshot(force=True)
    else:
        sold = _record(t, "failed", f"{who} no longer holds this; selling yours failed: " + (result.get("error") or "order refused"), result)
        db.kv_set(key, {"ts": seen["ts"], "tries": tries + 1})

    return sold


_retries: dict[str, int] = {}   # sells whose handling broke, by trade id: tried again at the next look, a few times


def unwinding() -> list[tuple[str, str]]:
    """Wallets you removed from CopyBot while the bot still holds positions copied from them: their sells are
    still followed (their buys are not), or those positions would be held until the market ends."""
    follow, who = {w for _, w in follow_list()}, names()
    return [(db.kv_get(K(f"copy_name:{w}")) or who.get(w, w[:8]), w) for w in _open_by_wallet(mode()) if w not in follow]


SLOW_LOOK = 30          # a look that took longer than this is written to the log, with how long it took
UPKEEP_WAIT = 240       # prices, exits and the balance of one CopyBot may take this long before they are given up on
_upkeeps: dict[int, asyncio.Task[Any]] = {}


class ReviewDecision(Exception):
    """Лимит изменился во время ожидания, ордер ещё не отправлен."""


def reviews():
    return db.kv_get(K("copy_review"), {})


def hold_review(tok, side, result, requested):
    pending = reviews()
    pending[tok] = dict(
        side=side,
        requested=requested,
        ts=db.now(),
        ref=secrets.token_hex(12),
        order_id=result.get("order_id", ""),
        reason=result.get("error", "")[:250],
    )
    db.kv_set(K("copy_review"), pending)
    _log(f"{side} {tok}: unconfirmed; new entries paused. Check account.", "error")
    if result.get("order_id"):
        _later(_check_soon())


REVIEW_SOON = (8, 20, 45)    # seconds between the first questions about an order Polymarket had not settled yet
REVIEW_LATE = 3600           # an order older than this is asked about only every REVIEW_SLOW seconds
REVIEW_SLOW = 600
ORDER_ID = re.compile(r"0x[0-9a-fA-F]{64}")


async def _check_soon() -> None:
    """Sports markets hold an order for some seconds and answer "delayed" at first: ask again shortly after."""
    for wait in REVIEW_SOON:
        await asyncio.sleep(wait)
        if not reviews():
            return
        await check_reviews(force=True)


async def _order_outcome(client: Any, job: dict[str, Any], tok: str, *, require_order=False) -> tuple[bool | None, float, float, str]:
    """What became of one order, read from Polymarket: (filled, shares, usd, note). filled None = not certain yet.

    Only certainty changes the ledger: a fill needs trades of this very order, all of them settled and adding up
    to what the order says was matched. "Not filled" needs the order itself to say it ended with nothing matched.
    An order Polymarket does not know proves nothing (the account's key may have changed since)."""
    from polymarket import errors as sdk

    oid = str(job["order_id"]).lower()
    order = None
    try:
        order = await client.get_order(order_id=job["order_id"])
    except sdk.RequestRejectedError as exc:
        if getattr(exc, "status", None) != 404:
            raise
    if require_order and order is None:
        return None, 0.0, 0.0, "order unavailable"
    fills: dict[str, tuple[str, float, float]] = {}
    pages = client.list_account_trades(token_id=tok, after=str(int(job["ts"]) - 120))
    async for page in pages:
        for t in page.items:
            if str(t.taker_order_id).lower() != oid:
                continue
            # each maker's own price; a maker on the other outcome paid 1 - price of ours
            made = [(float(m.matched_amount), float(m.price) if str(m.asset_id) == tok else 1 - float(m.price)) for m in t.maker_orders]
            size = float(t.size)
            exact = made and abs(sum(q for q, _ in made) - size) < 0.01
            fills[t.id] = (str(t.status).upper(), size, sum(q * p for q, p in made) if exact else size * float(t.price))
    good = [f for f in fills.values() if f[0] == "CONFIRMED"]
    if any(f[0] not in ("CONFIRMED", "FAILED") for f in fills.values()):
        return None, 0.0, 0.0, "matched, the payment is still settling"
    state = str(order.status).upper() if order is not None else ""
    matched = float(order.size_matched) if order is not None else None
    ended = "CANCEL" in state or "INVALID" in state or "MATCHED" in state   # MATCHED also covers UNMATCHED
    old = db.now() - int(job["ts"]) > REVIEW_SLOW
    if fills:
        total = sum(f[1] for f in fills.values())
        if (ended and abs(total - matched) < 0.02) or (order is None and old):
            shares, usd = sum(f[1] for f in good), sum(f[2] for f in good)
            return (True, round(shares, 4), round(usd, 4), "filled") if good else (False, 0.0, 0.0, "the trade failed to settle")
        return None, 0.0, 0.0, "trades found, but not all of them yet"
    if order is None:
        return None, 0.0, 0.0, "Polymarket does not know this order and lists no trade of it"
    if matched:
        return None, 0.0, 0.0, "matched, waiting for its trades"
    if "CANCEL" in state or "INVALID" in state or ("UNMATCHED" in state and old):
        return False, 0.0, 0.0, "ended with nothing bought or sold"
    return None, 0.0, 0.0, f"Polymarket still says: {state.lower() or 'no status'}"


def _review_note(tok: str, ref: str, note: str) -> None:
    pending = reviews()
    if pending.get(tok, {}).get("ref") == ref:
        pending[tok].update(checked=db.now(), note=note[:200])
        db.kv_set(K("copy_review"), pending)


async def check_reviews(force: bool = False) -> int:
    """Ask Polymarket about this CopyBot's unconfirmed orders and settle the ones it is certain about.
    Reads only: no order is placed or cancelled. Works in dry run too. Returns how many were settled."""
    done = 0
    for tok, job in list(reviews().items()):
        wait = REVIEW_SLOW if db.now() - int(job["ts"]) > REVIEW_LATE else 0
        if not force and db.now() - int(job.get("checked") or 0) < wait:
            continue
        if not ORDER_ID.fullmatch(str(job.get("order_id") or "")):
            _review_note(tok, job["ref"], "the answer was lost before Polymarket gave the order a number: check it by hand")
            continue
        try:
            filled, shares, usd, note = await asyncio.wait_for(_order_outcome(await live_client(), job, tok), 30)
        except Exception as e:
            _review_note(tok, job["ref"], f"could not ask Polymarket: {type(e).__name__}")
            continue
        if filled is None:
            _review_note(tok, job["ref"], note)
            continue
        try:
            async with _busy():
                reconcile(tok, job["ref"], filled, shares, usd, by="Checked with Polymarket")
        except ValueError as e:   # settled by hand meanwhile, or the numbers do not fit the order
            _review_note(tok, job["ref"], f"{note}, but not written to the ledger: {e}")
            continue
        done += 1
        what = f"{shares:g} shares for ${usd:.2f}" if filled else note
        _log(f"{job['side']} {str(job.get('title') or tok)[:60]}: unconfirmed order settled ({what})")
        if cfg("copy_telegram") and brief.configured():
            _later(brief.send_html(f"🔎 <b>{label()}: real {job['side']} order cleared up</b>\n<b>{html.escape(str(job.get('title') or 'market'))}</b>\n"
                                   f"{'It went through: ' if filled else 'It did not go through: '}{html.escape(what)}"))
    return done


def reconcile(tok, ref, filled, shares=0.0, usd=0.0, by="Manually verified"):
    """Только после сверки пользователем. Изменяем журнал, не создаём заявку."""
    pending = reviews()
    job = pending.get(tok)
    if not job or job["ref"] != ref or not job.get("row_id"):
        raise ValueError("Review has changed, reload the dashboard")
    if not isinstance(filled, bool):
        raise ValueError("Confirm order state")
    mode_id = book("live")
    if filled:
        if not (0 < shares < 1e12 and 0 < usd <= shares * 1.10):
            raise ValueError("Check shares and amount")
        if job["side"] == "SELL" and shares > min(job["requested"], held_shares(tok, mode_id)) + 0.0001:
            raise ValueError("Sale exceeds requested or recorded shares")
        if job["side"] == "BUY" and usd > job["requested"] * 1.1 + 0.01:
            raise ValueError("Purchase exceeds request")
    elif shares or usd:
        raise ValueError("Nonzero amount")
    db.run("SAVEPOINT review_fill")
    try:
        cur = db.conn().execute(
            """UPDATE copy_trades SET status=?,shares=?,usd=?,price=?,reason=?
            WHERE id=? AND mode=? AND token_id=? AND side=? AND status='failed'""",
            (
                "filled" if filled else "failed",
                shares,
                usd,
                usd / shares if filled else None,
                by + ": " + ("filled" if filled else "not executed") + " · " + job["reason"],
                job["row_id"],
                mode_id,
                tok,
                job["side"],
            ),
        )
        if cur.rowcount != 1:
            raise ValueError("Ledger mismatch")
        del pending[tok]
        db.kv_set(K("copy_review"), pending)
        db.kv_set(K("copy_live_cash"), {})
        db.run("RELEASE review_fill")
    except Exception:
        db.run("ROLLBACK TO review_fill")
        db.run("RELEASE review_fill")
        raise


class Guarded:
    """Последняя проверка перед вызовом клиента. Уже отправленную заявку отменить нельзя."""

    def __init__(self, inner, revision):
        self.inner, self.revision = inner, revision
        self.decision = config.decisions[bot()]
        self.live = is_live() or isinstance(inner, LiveTrader)
        self.uids = []
        self.manual = False

    def check(self):
        if (
            self.revision != config.epochs[bot()]
            or (not self.manual and not cfg("copy_enabled"))
            or bot() not in bots()
        ):
            raise Stopped("CopyBot stopped or settings changed")
        if self.decision != config.decisions[bot()]:
            raise ReviewDecision()

    async def buy(self, *args):
        self.check()
        return await self._send(self.inner.buy, args)

    async def sell(self, *args):
        self.check()
        return await self._send(self.inner.sell, args)

    async def _send(self, call, args):
        side = "BUY" if call == self.inner.buy else "SELL"
        tok = args[0]
        pending = reviews() if self.live else {}
        if pending and (side == "BUY" or tok in pending):
            return {"ok": False, "blocked": True, "error": "Check unconfirmed order in CopyBot before continuing"}
        if self.live and db.now() < db.kv_get(K("copy_backoff"), 0):
            return {"ok": False, "retryable": True, "error": "Rate limit cooldown"}

        def before_post():
            if not self.manual:
                self.check()
            elif self.revision != config.epochs[bot()] or self.decision != config.decisions[bot()]:
                raise ReviewDecision()
            # Метка относится только к конкретной попытке, не ко всей очереди.
            for uid in self.uids:
                db.mark_seen(_seen(), uid)

        try:
            if isinstance(self.inner, LiveTrader):
                self.inner.before_post = before_post
            else:
                before_post()
            result = await call(*args)
        except (Stopped, ReviewDecision):
            raise
        except Exception as exc:
            if not isinstance(self.inner, LiveTrader):
                raise
            result = order_error(exc, False)
        finally:
            if isinstance(self.inner, LiveTrader):
                self.inner.before_post = None
        if result.get("uncertain") and self.live:
            hold_review(tok, side, result, args[1])
        return result

    async def shares(self, token_id):
        return await self.inner.shares(token_id)


async def run_once() -> str | None:
    """One look for every CopyBot that is switched on. One bot failing does not stop the others.

    Built so that nothing makes a look late: every wallet's feed is asked for at the same moment, the CopyBots
    work side by side (CopyBot 2 does not wait for CopyBot 1), and prices, exits and the balance are kept up
    beside the looks instead of between them."""
    global _feed, _pos
    on = [n for n in bots() if config.get(numbered("copy_enabled", n))]
    if not on:
        return "every CopyBot is off"
    revisions = dict(config.epochs)
    began = time.monotonic()
    plans: dict[int, tuple[list[tuple[str, str]], list[tuple[str, str]]]] = {}
    for n in on:
        with use(n):
            plans[n] = (follow_list(), unwinding())

    async def one(n: int) -> str:
        with use(n):   # a task has its own copy of the context: this CopyBot stays this task's
            follow, gone = plans[n]
            if not follow and not gone:
                return f"waiting: add a wallet to copy in Settings > {label()}"
            if revisions[n] != config.epochs[n]:
                return "settings changed before feed processing"
            return await _copy(follow, gone)

    _feed, _pos = {}, {}
    try:
        await read_feeds(sorted({w for follow, gone in plans.values() for _, w in follow + gone}))
        got = await asyncio.gather(*(one(n) for n in on), return_exceptions=True)
    finally:
        _feed = _pos = None   # questions still out are left to finish: somebody may be waiting for one
        _start_upkeep(on)   # beside the looks: reading prices must never make a copy late
    notes, errors = [], []
    for n, note in zip(on, got):
        if isinstance(note, (net.Blocked, asyncio.CancelledError)):
            raise note
        if isinstance(note, BaseException):
            errors.append(note)
            note = f"{type(note).__name__}: {note}"[:200]
        notes.append(note if on == [1] else f"{label(n)}: {note}")
    took = time.monotonic() - began
    if took > SLOW_LOOK:
        db.log(NAME, f"this look took {took:.0f} s: trades made meanwhile are seen that much later", "warn")
    if errors and len(errors) == len(on):
        raise errors[0]
    return " | ".join(notes)


def _start_upkeep(on: list[int]) -> None:
    async def keep_up() -> None:
        try:
            await asyncio.wait_for(upkeep(), UPKEEP_WAIT)
        except Exception as e:
            _log(f"prices and exits not kept up: {type(e).__name__}: {e}"[:300], "warn")

    for n in on:
        if n in _upkeeps and not _upkeeps[n].done():
            continue   # the one before is still at it
        with use(n):
            _upkeeps[n] = _later(keep_up())   # each CopyBot's own, so one stuck answer holds up nobody else


async def _copy(follow: list[tuple[str, str]], gone: list[tuple[str, str]]) -> str:
    revision, ledger = config.epochs[bot()], mode()
    old_pending = dict(_pending)
    tr: Trader | None = None
    done, down = 0, []
    max_age = int(cfg("copy_max_age_s"))
    work: list[tuple[str, bool, list[dict[str, Any]]]] = []
    # First every wallet's new trades are sorted out, then they are acted on: so the questions each one needs
    # answered (game times, what the whale holds) can all be asked at once, ahead of their turn.
    for name, wallet, sell_only in [(n, w, False) for n, w in follow] + [(n, w, True) for n, w in gone]:
        try:
            trades = await whale_trades(wallet)
        except net.Blocked:
            raise
        except Exception as e:  # one wallet's feed failing must not stop the others
            down.append(f"{name}: {type(e).__name__}: {e}"[:200])
            continue
        seen_ts, prev_look = db.now(), _looked.get((bot(), wallet))
        _looked[(bot(), wallet)] = seen_ts
        base_key = K(f"copy_baseline:{wallet}")
        if not db.kv_get(base_key):
            # First look at this wallet: everything it did before now is history, not something to copy.
            for t in trades:
                db.mark_seen(_seen(), t["uid"])
            db.kv_set(base_key, db.now())
            _log(f"now copying {name} ({wallet[:10]}…), {kind()} mode")
            continue
        late, fresh = 0, []
        for t in trades:
            if db.is_seen(_seen(), t["uid"]):
                continue
            old = db.now() - t["ts"] > max_age
            if t["side"] == "BUY":
                if cfg("copy_sells") and other_side(t):
                    fresh.append(t)  # buying the other side of what you hold is the whale getting out, however late
                elif sell_only:
                    db.mark_seen(_seen(), t["uid"])
                    continue
                elif old:
                    late += 1  # made while copying was off or the feed lagged: never chase it
                    if db.now() - t["ts"] <= LATE_SHOWN:
                        fresh.append(t)  # not bought, but written down as skipped so the list says why
                    else:
                        db.mark_seen(_seen(), t["uid"])
                else:
                    fresh.append(t)
            elif cfg("copy_sells") and held_shares(t["token_id"]) > 0.01:
                fresh.append(t)  # a sell of what you hold is followed however late, and until it has been dealt with
            elif old:
                db.mark_seen(_seen(), t["uid"])
            else:
                fresh.append(t)  # nothing to sell: written down as skipped, so the list says why
        if late:
            _log(f"{name}: {late} trade(s) older than {max_age} s not copied", "warn")
        todo = merge(fresh, int(cfg("copy_group_s")), seen_ts - max_age)
        for t in todo:
            t["seen_ts"], t["prev_look"] = seen_ts, prev_look
        if todo:
            work.append((name, sell_only, todo))
    conds = sorted({str(t["condition_id"]).lower() for _, _, todo in work for t in todo})
    for _, _, todo in work:
        for t in todo:
            _ask_ahead(t["wallet"], str(t["condition_id"]))
    if conds:  # game start times, for the "mid-game" mark and the end-date limit (one request, remembered)
        try:
            await asyncio.wait_for(whales._lookup_times(conds), 8)
        except Exception:
            pass
    for name, sell_only, todo in work:
        for t in todo:
            uids = t.get("uids") or [t["uid"]]
            try:
                if revision != config.epochs[bot()] or not cfg("copy_enabled"):
                    raise Stopped("Stopped or mode/account changed; queued order not submitted")
                if tr is None:
                    tr = Guarded(await trader(), revision)
                tr.uids = uids if t["side"] == "BUY" else []
                for attempt in range(2):
                    tr.decision = config.decisions[bot()]
                    try:
                        tr.check()
                        row = await handle(t, tr, name, sell_only)
                        break
                    except ReviewDecision:
                        if attempt:
                            row = _record(dict(t, _mode=ledger), "skipped", "Limits changed twice during evaluation")
            except Stopped as exc:
                # При аварийной остановке текущий отказ уже записан. Остальные видны в истории.
                failed = db.one(
                    "SELECT 1 FROM copy_trades WHERE mode=? AND whale_uid=? AND status='failed'", (ledger, t["uid"])
                )
                if failed:
                    for uid in uids:
                        db.mark_seen(_seen(), uid)
                    for _, _, items in work:
                        for waiting in items:
                            ids = waiting.get("uids") or [waiting["uid"]]
                            if not any(db.is_seen(_seen(), u) for u in ids):
                                _record(dict(waiting, _mode=ledger), "skipped", "Queue stopped after failures")
                                for u in ids:
                                    db.mark_seen(_seen(), u)
                    raise
                row = _record(dict(t, _mode=ledger), "skipped", str(exc))
            except Exception as e:
                why = f"{type(e).__name__}: {e}"[:200]
                rk = f"{bot()}:{uids[0]}"
                tries = _retries[rk] = _retries.get(rk, 0) + 1
                if t["side"] == "SELL" and tries < 5 and not all(db.is_seen(_seen(), u) for u in uids):
                    _log(f"SELL {t['title'][:60]} could not be handled ({why}): trying again at the next look", "warn")
                    continue
                row = _record(dict(t, _mode=ledger), "failed", why)
            for u in uids:
                db.mark_seen(_seen(), u)
            _retries.pop(f"{bot()}:{uids[0]}", None)
            done += 1
            if row["status"] != "skipped" or cfg("copy_tell_skips"):
                _later(_tell(row, t, name))  # Telegram takes a second a message: the next trade does not wait for it
            what = ", ".join(
                x for x in (brief.money(row["usd"]) if row["status"] in ("filled", "dry") else "", row["reason"]) if x
            )
            _log(
                f"{row['status']}: {row['side']} {row['title'][:60]} ({what})",
                "error" if row["status"] == "failed" else "info",
            )
    if any(key[0] == ledger for key in _pending) and config.epochs[bot()] == revision and not down:
        # В этом же цикле повтор запрещён: бирже нужно время для обновления баланса.
        pending_at_start = [k for k in old_pending if _pending.get(k) is old_pending[k]]
        if pending_at_start:
            tr = tr or Guarded(await trader(), revision)
            tr.uids = []
            tr.decision = config.decisions[bot()]
            await retry_partial(tr, ledger, revision, {w for _, w in follow + gone}, pending_at_start)
    for line in down:
        _log(f"trade feed not read for {line}", "warn")
    if down and len(down) == len(follow) + len(gone):
        raise RuntimeError("Polymarket's trade feed could not be read: " + down[0])
    spent = spent_today()
    return f"{kind()} · {len(follow)} wallet(s) · {done} new trade(s) · spent {brief.money(spent)} today" + (
        f" · {len(down)} wallet feed(s) not read" if down else ""
    )


# --- dashboard --------------------------------------------------------------------------------

def phase(ts: int, start_ts: int | None, start_kind: str | None) -> str:
    """When a trade was made relative to the game: 'before', 'live' (mid-game) or '' when there is no game start."""
    if not start_ts or start_kind not in ("game", "event"):
        return ""   # start_kind 'market' is only the day the market was listed
    return "live" if ts >= start_ts else "before"


def names() -> dict[str, str]:
    out = {r["wallet"]: r["name"] for r in db.all("SELECT wallet, name FROM whale_wallets")}
    out.update({w: n for n, w in follow_list()})
    return out


def _times(cond: str) -> dict[str, Any]:
    r = db.one("SELECT start_ts, start_kind, end_ts FROM market_times WHERE condition_id=?", (str(cond).lower(),))
    return dict(r) if r else {"start_ts": None, "start_kind": None, "end_ts": None}


async def detail(trade_id: int) -> dict[str, Any] | None:
    """Everything behind one row: which wallet, all it bought and sold in this market and when, and whether
    it traded while the game was on. Read from Polymarket; if that fails, from what the bot itself saw."""
    row = db.one("SELECT * FROM copy_trades WHERE id=?", (trade_id,))
    if row is None:
        return None
    wallet, cond = row["wallet"], str(row["condition_id"] or "").lower()
    try:
        await asyncio.wait_for(whales._lookup_times([cond]), 8)
    except Exception:
        pass
    tm = _times(cond)
    source = "polymarket"
    try:
        v2p, v1p = _market(cond, user=wallet, limit=500)
        rows = await _api("/v2/trades", "/trades", v2p, v1_params=v1p)
        trades = [t for t in (norm(r, wallet) for r in rows) if t and str(t["condition_id"]).lower() == cond]
    except Exception:
        trades = []
    if not trades:   # Polymarket did not answer (or lists nothing): the bot's own record of this wallet in this market
        source = "desk"
        trades = [{"ts": r["whale_ts"], "side": r["side"], "outcome": r["outcome"], "price": r["whale_price"] or 0,
                   "usd": r["whale_usd"] or 0, "size": (r["whale_usd"] or 0) / r["whale_price"] if r["whale_price"] else 0,
                   "token_id": r["token_id"]}
                  for r in db.all("SELECT * FROM copy_trades WHERE wallet=? AND condition_id=? AND mode=? AND side IN ('BUY','SELL')",
                                  (wallet, row["condition_id"], row["mode"]))]
    # one order fills in many pieces: show it as one line per minute, side and outcome
    groups: dict[tuple[int, str, str], dict[str, Any]] = {}
    for t in sorted(trades, key=lambda t: t["ts"]):
        g = groups.setdefault((t["ts"] // 60, t["side"], t["outcome"]), {"ts": t["ts"], "side": t["side"], "outcome": t["outcome"],
                                                                         "shares": 0.0, "usd": 0.0, "fills": 0})
        g["shares"] += t["size"]
        g["usd"] += t["usd"]
        g["fills"] += 1
    moves = []
    for g in groups.values():
        moves.append({**g, "shares": round(g["shares"], 2), "usd": round(g["usd"], 2),
                      "price": round(g["usd"] / g["shares"], 4) if g["shares"] else None,
                      "phase": phase(g["ts"], tm["start_ts"], tm["start_kind"]),
                      "this": g["side"] == row["side"] and g["outcome"] == row["outcome"] and abs(g["ts"] - (row["whale_ts"] or 0)) < 90})
    mine = [m for m in moves if m["outcome"] == row["outcome"]]
    b_sh, b_usd = sum(m["shares"] for m in mine if m["side"] == "BUY"), sum(m["usd"] for m in mine if m["side"] == "BUY")
    s_sh, s_usd = sum(m["shares"] for m in mine if m["side"] == "SELL"), sum(m["usd"] for m in mine if m["side"] == "SELL")
    return {"id": trade_id, "wallet": wallet, "name": names().get(wallet, wallet[:8]), "source": source,
            "market": {"title": row["title"], "outcome": row["outcome"], **tm},
            "moves": moves[-60:], "more": max(0, len(moves) - 60),
            "summary": {"bought_shares": round(b_sh, 2), "bought_usd": round(b_usd, 2), "avg_buy": round(b_usd / b_sh, 4) if b_sh else None,
                        "sold_shares": round(s_sh, 2), "sold_usd": round(s_usd, 2), "avg_sell": round(s_usd / s_sh, 4) if s_sh else None,
                        "sold_pct": round(100 * min(1.0, s_sh / b_sh)) if b_sh else None,
                        "sold_mid_game": any(m["side"] == "SELL" and m["phase"] == "live" for m in mine),
                        "sold_before_game": any(m["side"] == "SELL" and m["phase"] == "before" for m in mine),
                        "bought_mid_game": any(m["side"] == "BUY" and m["phase"] == "live" for m in mine)},
            "lag_s": (row["ts"] - row["whale_ts"]) if row["whale_ts"] and row["side"] != "REDEEM" else None}


async def _whale_in(wallet: str, cond: str, token_id: str, ledger: list[Any]) -> dict[str, Any]:
    """One wallet's own trades in one outcome: from Polymarket, else from what the bot saw of it."""
    source, partial, trades = "polymarket", False, []
    try:
        v2p, v1p = _market(cond, user=wallet, limit=500)
        rows = await asyncio.wait_for(_api("/v2/trades", "/trades", v2p, v1_params=v1p), 10)
        partial = len(rows) >= 500
        trades = [t for t in (norm(r, wallet) for r in rows) if t and t["token_id"] == token_id]
    except Exception:
        pass
    if not trades:
        source, partial = "desk", False
        trades = [{"ts": r["whale_ts"] or r["ts"], "side": r["side"], "price": r["whale_price"] or 0, "usd": r["whale_usd"] or 0,
                   "size": (r["whale_usd"] or 0) / r["whale_price"] if r["whale_price"] else 0} for r in ledger if r["wallet"] == wallet]
    held = avg = None   # what Polymarket lists for the wallet right now: trades do not show merges, payouts or transfers
    try:
        pos, complete = await asyncio.wait_for(open_positions(wallet, cond), 10)
        if token_id in pos:
            held, avg = pos[token_id]
        elif complete:
            held = 0.0
    except Exception:
        seen = db.kv_get(K(f"copy_whale_pos:{wallet}"))   # not reachable just now: the last regular look, if it is recent
        if isinstance(seen, dict) and db.now() - int(seen.get("ts") or 0) < WHALE_POS_STALE:
            row = (seen.get("pos") or {}).get(token_id)
            held, avg = (float(row[0]), row[1]) if row else (0.0 if seen.get("complete") else None, None)
    return {"source": source, "partial": partial, "trades": sorted(trades, key=lambda t: t["ts"]), "held": held, "avg": avg}


async def position_detail(token_id: str) -> dict[str, Any] | None:
    """Behind one open position: which copied wallets are in it, at what price and when they entered,
    what they sold, and what the bet is worth to them now."""
    m = mode()
    ledger = db.all("SELECT * FROM copy_trades WHERE token_id=? AND mode=? AND side IN ('BUY','SELL') AND whale_uid NOT LIKE 'manual:%' ORDER BY id",
                    (token_id, m))
    if not ledger:
        return None
    cond = str(ledger[0]["condition_id"] or "").lower()
    try:
        await asyncio.wait_for(whales._lookup_times([cond]), 8)
    except Exception:
        pass
    tm, who = _times(cond), names()
    p = db.one("SELECT price, ts FROM copy_prices WHERE token_id=?", (token_id,))
    px = float(p["price"]) if p and p["price"] is not None else None
    wallets_in = list(dict.fromkeys(r["wallet"] for r in ledger if r["side"] == "BUY"))[:6]
    got = await asyncio.gather(*(_whale_in(w, cond, token_id, ledger) for w in wallets_in))
    out = []
    for wallet, g in zip(wallets_in, got):
        buys, sells = [t for t in g["trades"] if t["side"] == "BUY"], [t for t in g["trades"] if t["side"] == "SELL"]
        b_sh, b_usd = sum(t["size"] for t in buys), sum(t["usd"] for t in buys)
        s_sh, s_usd = sum(t["size"] for t in sells), sum(t["usd"] for t in sells)
        avg = (g["avg"] if g["partial"] else None) or (b_usd / b_sh if b_sh else None) or g["avg"]
        left = g["held"] if g["held"] is not None else max(0.0, b_sh - s_sh)
        # Shares can leave a wallet without a sale: merged with the other side, paid out, or moved. Then trades alone mislead.
        off_book = not g["partial"] and g["held"] is not None and abs(g["held"] - max(0.0, b_sh - s_sh)) > max(1.0, 0.02 * b_sh)
        if g["partial"]:   # only the open part can be told for sure
            pnl = left * (px - avg) if px is not None and avg and g["held"] is not None else None
            basis = left * avg if avg else 0.0
        elif off_book:
            pnl, basis = None, 0.0
        else:
            pnl = s_usd + left * px - b_usd if px is not None and b_usd else None
            basis = b_usd
        groups: dict[tuple[int, str], dict[str, Any]] = {}
        for t in g["trades"]:   # one order fills in many pieces: one line per minute and side
            x = groups.setdefault((t["ts"] // 60, t["side"]), {"ts": t["ts"], "side": t["side"], "shares": 0.0, "usd": 0.0})
            x["shares"] += t["size"]
            x["usd"] += t["usd"]
        moves = [{**x, "shares": round(x["shares"], 2), "usd": round(x["usd"], 2), "price": round(x["usd"] / x["shares"], 4) if x["shares"] else None,
                  "phase": phase(x["ts"], tm["start_ts"], tm["start_kind"])} for x in groups.values()]
        mine = [r for r in ledger if r["wallet"] == wallet and r["side"] == "BUY" and r["status"] in ("filled", "dry")]
        my_usd, my_sh = sum(r["usd"] for r in mine), sum(r["shares"] for r in mine)
        out.append({"wallet": wallet, "name": who.get(wallet, wallet[:8]), "source": g["source"], "partial": g["partial"], "copied": bool(mine),
                    "bought_shares": round(b_sh, 2), "bought_usd": round(b_usd, 2), "avg_buy": round(avg, 4) if avg else None,
                    "first_ts": buys[0]["ts"] if buys else None, "last_ts": buys[-1]["ts"] if buys else None,
                    "sold_shares": round(s_sh, 2), "sold_usd": round(s_usd, 2), "avg_sell": round(s_usd / s_sh, 4) if s_sh else None,
                    "sold_pct": round(100 * min(1.0, s_sh / b_sh)) if b_sh and not g["partial"] else None,
                    "left_shares": round(left, 2), "holds_now": None if g["held"] is None else round(g["held"], 2), "off_book": off_book,
                    "pnl": None if pnl is None else round(pnl, 2),
                    "pnl_pct": round(100 * pnl / basis, 1) if pnl is not None and basis > 0 else None,
                    "moves": moves[-8:], "more": max(0, len(moves) - 8),
                    "you_usd": round(my_usd, 2), "you_price": round(my_usd / my_sh, 4) if my_sh else None,
                    "you_ts": mine[0]["ts"] if mine else None})
    return {"token_id": token_id, "title": ledger[0]["title"], "outcome": ledger[0]["outcome"], "price": px,
            "price_ts": p["ts"] if p else None, "market": tm, "whales": out}


def view(limit: int = 50) -> dict[str, Any]:
    m = mode()
    who = names()
    kind = "live" if is_live(m) else "dry"   # what the dashboard is told; the ledger's own name for it differs per bot
    rows = [dict(r) for r in db.all("SELECT t.*, mt.start_ts, mt.start_kind FROM copy_trades t LEFT JOIN market_times mt "
                                    "ON mt.condition_id = lower(t.condition_id) WHERE t.mode IN (?,?) ORDER BY t.id DESC LIMIT ?",
                                    (book("dry"), book("live"), max(1, min(limit, 300))))]
    for r in rows:
        r["mode"] = "live" if is_live(r["mode"]) else "dry"
        r["whale_name"] = who.get(r["wallet"], r["wallet"][:8])
        r["phase"] = "" if r["side"] == "REDEEM" else phase(r["whale_ts"] or r["ts"], r.pop("start_ts"), r.pop("start_kind"))
    p = portfolio(m)
    p["mode"] = kind
    held = p.pop("held")
    made = by_wallet(m)
    return {"review": reviews(), "bot": bot(), "label": label(), "bots": summary(), "own_account": own_account(),
            "enabled": bool(cfg("copy_enabled")), "mode": kind,
            "wallets": [{"name": n, "wallet": w, "stats": made.get(w)} for n, w in follow_list()],
            "key_set": bool(str(cfg("polymarket_private_key")).strip()),
            "spent_today": round(spent_today(m), 2), "daily_cap": float(cfg("copy_daily_usd")),
            "max_bet": float(cfg("copy_max_bet_usd")), "sizing": cfg("copy_sizing"),
            "pct": float(cfg("copy_pct")), "fixed_usd": float(cfg("copy_fixed_usd")),
            "ingame_bonus": bool(cfg("copy_ingame_bonus")) and cfg("copy_sizing") != "fixed",
            "fail_streak": _fails(), "trades": rows, "held": held, "portfolio": p, "history": history(m),
            "dry_balance": float(cfg("copy_dry_balance")),
            "unwinding": [{"name": n, "wallet": w, "open": len(_open_by_wallet(m).get(w, ()))} for n, w in unwinding()],
            "blocked": blocked(), "interval_s": int(cfg("copy_interval_s")), "price_interval_s": int(cfg("copy_price_interval_s"))}


def summary() -> list[dict[str, Any]]:
    """Every CopyBot in short: for the tabs, and to ask which one a wallet should go to."""
    out = []
    for n in bots():
        with use(n):
            out.append({"bot": n, "label": label(), "enabled": bool(cfg("copy_enabled")), "live": is_live(),
                        "own_account": own_account(), "wallets": [{"name": name, "wallet": w} for name, w in follow_list()]})
    return out


def add_wallet(wallet: str, name: str = "") -> list[tuple[str, str]]:
    wallet = wallet.lower()
    cur = follow_list()
    if wallet not in [w for _, w in cur]:
        cur.append(((name or wallet[:8]).replace("=", " ").replace(",", " ")[:40], wallet))
    config.set_many({ckey("copy_wallets"): ", ".join(f"{n}={w}" for n, w in cur)})
    return cur


def remove_wallet(wallet: str) -> list[tuple[str, str]]:
    for n, w in follow_list():
        if w == wallet.lower():
            db.kv_set(K(f"copy_name:{w}"), n)   # its sells are still followed while positions copied from it are open
    cur = [(n, w) for n, w in follow_list() if w != wallet.lower()]
    config.set_many({ckey("copy_wallets"): ", ".join(f"{n}={w}" for n, w in cur)})
    return cur


WALLET_KIND = {"POLY_PROXY": "Polymarket wallet of an email sign-in", "GNOSIS_SAFE": "Polymarket wallet of a browser-wallet sign-in",
               "DEPOSIT_WALLET": "Polymarket deposit wallet", "EOA": "the key's own address, not a Polymarket wallet"}


async def candidates(key: str) -> list[dict[str, Any]]:
    """Every wallet this private key can trade from, whether it exists, and the cash in it.

    A Polymarket account keeps its money in a smart wallet derived from the key (which kind depends on
    how and when the account was made), not at the key's own address. Reading the wrong one shows $0.
    """
    from eth_account import Account
    from polymarket import AsyncSecureClient
    from polymarket._internal import wallet as w
    from polymarket._internal.actions.relayer.deployed import fetch_deployed
    from polymarket._internal.environment import get_environment_config
    from polymarket.clients._transport import AsyncTransport
    from polymarket.environments import PRODUCTION
    from polymarket.models.clob.relayer import RelayerTransactionType as T

    cfg = get_environment_config(PRODUCTION)
    signer, d = Account.from_key(key).address, get_environment_config(PRODUCTION).wallet_derivation
    found = [("POLY_PROXY", w.derive_proxy_wallet_address(signer, d), T.PROXY),
             ("GNOSIS_SAFE", w.derive_safe_wallet_address(signer, d), T.SAFE),
             ("DEPOSIT_WALLET", w.derive_uups_deposit_wallet_address(signer, d), T.WALLET),
             ("DEPOSIT_WALLET", w.derive_beacon_deposit_wallet_address(signer, d), T.WALLET),
             ("EOA", signer, None)]
    out: list[dict[str, Any]] = []
    relayer = AsyncTransport(base_url=cfg.relayer_url)
    creds = None
    try:
        for kind, addr, rtype in found:
            row: dict[str, Any] = {"type": kind, "wallet": addr.lower(), "exists": True, "balance_usd": None}
            out.append(row)
            try:
                if rtype is not None and not await fetch_deployed(relayer, address=addr, type=rtype):
                    row["exists"] = False   # never ask the SDK for it: it would create an empty deposit wallet
                    continue
                c = await AsyncSecureClient.create(private_key=key, wallet=addr, credentials=creds)
                try:
                    creds = creds or c.credentials
                    row["balance_usd"] = round(int((await c.get_balance_allowance(asset_type="COLLATERAL")).balance) / 1e6, 2)
                finally:
                    await c.close()
            except Exception as e:
                row["error"] = f"{type(e).__name__}: {e}"[:200]
    finally:
        await relayer.close()
    return out


def pick_wallet(cands: list[dict[str, Any]], configured: str) -> tuple[dict[str, Any] | None, str]:
    """Which wallet to trade from, and a sentence for the person when that is not the one in Settings."""
    configured = configured.lower()
    mine = next((c for c in cands if c["wallet"] == configured), None)
    funded = sorted((c for c in cands if (c["balance_usd"] or 0) > 0), key=lambda c: -c["balance_usd"])
    usable = [c for c in cands if c["exists"] and c["type"] != "EOA" and c["balance_usd"] is not None]
    best = funded[0] if funded else None
    if mine and ((mine["balance_usd"] or 0) > 0 or not best) and (mine["type"] != "EOA" or not usable):
        return mine, ""
    target = best or (usable[0] if usable else None)
    if target is None:
        return mine, ("" if mine else "The wallet address in Settings does not belong to this private key, and the key has no "
                      "Polymarket wallet yet. Check that the key is from the account that holds your money.")
    if not configured:
        return target, f"Found your {WALLET_KIND[target['type']]} and saved its address in Settings."
    if mine is None:
        why = "does not belong to this private key"
    elif mine["type"] == "EOA":
        why = "is the key's own address (the one shown with the Relayer API key), where Polymarket keeps no money"
    else:
        why = "holds no cash"
    return target, (f"The wallet address in Settings ({configured[:6]}…{configured[-4:]}) {why}. Switched to your "
                    f"{WALLET_KIND[target['type']]}, {target['wallet'][:6]}…{target['wallet'][-4:]}, and saved it.")


async def self_test() -> dict[str, Any]:
    """Can this Umbrel trade? Polymarket's own geoblock answer, then sign in, find the wallet that holds
    the cash (saving it in Settings when the field was blank or wrong) and read the balance."""
    out: dict[str, Any] = {"mode": "live" if is_live() else "dry", "bot": bot(), "own_account": own_account()}
    try:
        g = (await net.get(GEOBLOCK_URL, retries=0)).json()
        out["geo"] = {k: g.get(k) for k in ("blocked", "country", "region")}
    except Exception as e:
        out["geo_error"] = f"could not reach polymarket.com ({type(e).__name__}): your internet provider may block it"
    key = str(cfg("polymarket_private_key")).strip()
    if not key:
        out.update(ok=False, error=f"no Polymarket private key in Settings > {label()} yet. The Relayer API key alone can't "
                                   "sign orders or read your cash.")
        return out
    configured = str(cfg("polymarket_wallet")).strip().lower()
    try:
        cands = await candidates(key)
    except Exception as e:
        cands = []
        out["scan_error"] = f"{type(e).__name__}: {e}"[:200]
    if cands and all("error" in c for c in cands):  # Polymarket did not answer at all: that says nothing about the wallets
        out["scan_error"], cands = cands[0]["error"], []
    out["wallets"] = [c for c in cands if c["exists"]]
    chosen, note = pick_wallet(cands, configured) if cands else (None, "")
    if chosen and chosen["wallet"] != configured:
        config.set_many({ckey("polymarket_wallet"): chosen["wallet"]})
        _log(f"Polymarket wallet set to {chosen['wallet']} ({chosen['type']})")
    if note:
        out["note"] = note
    if chosen and chosen["balance_usd"] is not None:
        out.update(ok=True, wallet=chosen["wallet"], wallet_type=chosen["type"], balance_usd=chosen["balance_usd"])
        return out
    try:  # the scan could not tell: fall back to whatever Settings says
        c = await live_client()
        b = await c.get_balance_allowance(asset_type="COLLATERAL")
        out["balance_usd"] = round(int(b.balance) / 1e6, 2)
        out["wallet"] = str(getattr(c, "wallet", "") or cfg("polymarket_wallet"))
        out["wallet_type"] = str(getattr(c, "wallet_type", ""))
        out["ok"] = True
    except Exception as e:
        out["ok"] = False
        out["error"] = f"{type(e).__name__}: {e}"[:400]
    return out
