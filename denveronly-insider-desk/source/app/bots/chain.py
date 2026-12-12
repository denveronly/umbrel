"""EXCHANGE FLOWS: big Bitcoin and NEAR transfers into and out of exchange wallets.

Coins sent to an exchange are usually about to be sold; coins pulled off one are usually
being kept. This desk watches the exchange wallets listed in Settings and fires when a
single transfer to or from one of them clears the size floor.

  Bitcoin: mempool.space's public Esplora API, or the mempool app on your own Umbrel
           (Settings > Exchange Flows > mempool API).
  NEAR:    the NearBlocks API (free plan: 6 calls a minute, so poll every few minutes).

Noise killed here: unconfirmed transactions, transfers below the floor, and an exchange
moving coins between its own listed wallets. Wallets already on file when a watched address
is first read are the baseline, not news.

Exchange wallets aren't labelled on chain. The Bitcoin defaults are addresses widely
attributed to Binance and Bitfinex; NEAR has none by default. Add your own in Settings as
`Name=address` pairs (NearBlocks and mempool.space show labels on their own pages).
"""
from __future__ import annotations

import re
from typing import Any

from .. import config, db, net
from . import add_signal
from .hyper import mids, scale

NAME = "chain"
SAT = 1e8
YOCTO = 1e24
PER_ADDRESS = 50
CHAINS = {"btc": "BTC", "near": "NEAR"}


def _f(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def watchlist(raw: str) -> dict[str, str]:
    """'Binance cold=34xp..., Bitfinex=bc1q...' -> {address: exchange name}. The name is the text before the last '='."""
    out = {}
    for item in re.split(r"[,;\n]+", str(raw or "")):
        name, _, addr = item.strip().rpartition("=")
        addr = addr.strip()
        if addr and re.fullmatch(r"[A-Za-z0-9._-]{2,100}", addr):
            out[addr] = (name.strip() or addr[:10])[:40]
    return out


def exchange_of(name: str) -> str:
    """'Binance cold' and 'Binance hot 2' are both Binance, so moves between them are internal."""
    return (name.split() or [name])[0].lower()


def btc_flow(tx: dict[str, Any], watched: dict[str, str]) -> dict[str, Any] | None:
    """One Esplora transaction seen from the watched exchange wallets: coins in, or out, or None."""
    if not (tx.get("status") or {}).get("confirmed"):
        return None
    ins = [(str((v.get("prevout") or {}).get("scriptpubkey_address") or ""), _f((v.get("prevout") or {}).get("value")))
           for v in tx.get("vin") or [] if isinstance(v, dict)]
    outs = [(str(v.get("scriptpubkey_address") or ""), _f(v.get("value"))) for v in tx.get("vout") or [] if isinstance(v, dict)]
    return _flow(ins, outs, watched, divisor=SAT, txid=str(tx.get("txid") or ""),
                 ts=int(_f((tx.get("status") or {}).get("block_time"))))


def near_flow(tx: dict[str, Any], watched: dict[str, str]) -> dict[str, Any] | None:
    """One NearBlocks transaction: only plain NEAR transfers count."""
    outcome = tx.get("outcomes") or {}
    if isinstance(outcome, dict) and outcome.get("status") is False:
        return None
    deposit = sum(_f(a.get("deposit")) for a in tx.get("actions") or []
                  if isinstance(a, dict) and str(a.get("action") or "").upper() == "TRANSFER")
    if deposit <= 0:
        return None
    sender = str(tx.get("predecessor_account_id") or tx.get("signer_account_id") or "")
    receiver = str(tx.get("receiver_account_id") or "")
    block = tx.get("block") if isinstance(tx.get("block"), dict) else {}
    ts = _f(tx.get("block_timestamp") or block.get("block_timestamp"))
    return _flow([(sender, deposit)], [(receiver, deposit)], watched, divisor=YOCTO,
                 txid=str(tx.get("transaction_hash") or tx.get("hash") or ""), ts=int(ts / 1e9 if ts > 1e12 else ts))


def _flow(ins: list[tuple[str, float]], outs: list[tuple[str, float]], watched: dict[str, str], *,
          divisor: float, txid: str, ts: int) -> dict[str, Any] | None:
    if not txid or not ts:
        return None
    best = None
    for ex in {exchange_of(n) for n in watched.values()}:
        mine = {a for a, n in watched.items() if exchange_of(n) == ex}
        got = sum(v for a, v in outs if a in mine)
        sent = sum(v for a, v in ins if a in mine)
        net_ = got - sent
        if net_ == 0:
            continue
        direction = "in" if net_ > 0 else "out"
        others = [a for a, _ in (ins if direction == "in" else outs) if a and a not in mine]
        if not others or all(a in watched for a in others):
            continue  # moved between its own wallets, or between listed exchanges
        label = next((watched[a] for a, _ in (outs if direction == "in" else ins) if a in mine), ex)
        flow = {"txid": txid, "ts": ts, "exchange": label.split()[0], "wallet_label": label,
                "direction": direction, "amount": round(abs(net_) / divisor, 4),
                "counterparties": list(dict.fromkeys(others))[:5]}
        if best is None or flow["amount"] > best["amount"]:
            best = flow
    return best


# --- the desk --------------------------------------------------------------------

async def _btc_txs(addr: str) -> list[dict[str, Any]]:
    base = str(config.get("mempool_api")).rstrip("/")
    r = await net.get(f"{base}/address/{addr}/txs", retries=1)
    rows = r.json()
    return [x for x in rows if isinstance(x, dict)] if isinstance(rows, list) else []


async def _near_txs(account: str) -> list[dict[str, Any]]:
    base = str(config.get("nearblocks_api")).rstrip("/")
    key = str(config.get("nearblocks_key")).strip()
    headers = {"Authorization": f"Bearer {key}"} if key else None
    r = await net.get(f"{base}/v1/account/{account}/txns", params={"per_page": 25, "order": "desc"},
                      headers=headers, retries=1)
    payload = r.json()
    rows = (payload.get("txns") or payload.get("data") or []) if isinstance(payload, dict) else payload
    return [x for x in rows or [] if isinstance(x, dict)]


async def _scan(chain: str, watched: dict[str, str], fetch, parse, price: float) -> tuple[int, int, int]:
    coin = CHAINS[chain]
    floor = float(config.get("chain_min_usd")) * scale(coin)
    baselined = set(db.kv_get(f"chain_baselined_{chain}", []))
    made = failures = 0
    for addr in watched:
        try:
            txs = await fetch(addr)
        except net.Blocked:
            raise
        except Exception as e:
            failures += 1
            db.log(NAME, f"could not read {watched[addr]} ({addr[:14]}…): {e}", "warn")
            continue
        first = addr not in baselined
        for tx in txs:
            flow = parse(tx, watched)
            if not flow or not db.mark_seen(f"flow_{chain}", f"{flow['txid']}:{flow['exchange']}") or first:
                continue
            db.count(NAME, "scanned")
            usd = flow["amount"] * price
            if usd < floor:
                db.count(NAME, "killed:small_transfer")
                continue
            if db.now() - flow["ts"] > 2 * 86400:
                db.count(NAME, "killed:stale")
                continue
            facts = {**flow, "chain": chain, "coin": coin, "usd": round(usd, 2), "price": price}
            into = "into" if flow["direction"] == "in" else "out of"
            title = f"{_amount(flow['amount'], coin)} ({_money(usd)}) moved {into} {flow['exchange']}"
            url = (f"https://mempool.space/tx/{flow['txid']}" if chain == "btc"
                   else f"https://nearblocks.io/txns/{flow['txid']}")
            if add_signal("exchange_flow", f"flow:{chain}:{flow['txid']}:{flow['exchange'].lower()}", ticker=None,
                          title=title, url=url, facts=facts, event_ts=flow["ts"]):
                made += 1
                db.count(NAME, "survivors")
                db.log(NAME, title)
        baselined.add(addr)
    db.kv_set(f"chain_baselined_{chain}", sorted(baselined))
    return len(watched), made, failures


async def run_once() -> str | None:
    btc, near = watchlist(config.get("btc_watch")), watchlist(config.get("near_watch"))
    if not btc and not near:
        return "waiting: add exchange wallets in Settings > Exchange Flows"
    px = await mids()
    notes, total_fail, total = [], 0, 0
    if btc:
        n, made, fail = await _scan("btc", btc, _btc_txs, btc_flow, px.get("BTC", 0))
        notes.append(f"BTC: {n} wallets, {made} new")
        total_fail, total = total_fail + fail, total + n
    if near:
        n, made, fail = await _scan("near", near, _near_txs, near_flow, px.get("NEAR", 0))
        notes.append(f"NEAR: {n} accounts, {made} new")
        total_fail, total = total_fail + fail, total + n
    if total and total_fail == total:
        raise RuntimeError("could not read any watched exchange wallet")
    return "; ".join(notes) + (f" ({total_fail} unreadable)" if total_fail else "")


def _amount(x: float, coin: str) -> str:
    return f"{x:,.0f} {coin}" if x >= 100 else f"{x:,.2f} {coin}"


def _money(usd: float) -> str:
    if usd >= 1e6:
        return f"${usd / 1e6:.1f}M"
    return f"${usd / 1e3:.0f}K"

