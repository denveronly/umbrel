"""CopyBot 1.17. Бумажные сделки по доступной глубине публичного стакана."""

import asyncio
import math
import re
from . import net, db

HOST = "https://clob.polymarket.com"


def sweep(levels, buy, amount, bound, rate, exponent):
    # Для покупки amount включает модельную комиссию. Для продажи это акции.
    if not (0 <= rate <= 1 and 0 <= exponent <= 10 and 0 < bound < 1):
        raise ValueError("invalid fee or price")
    levels = sorted(
        ((float(x["price"]), float(x["size"])) for x in levels), reverse=not buy
    )
    left, shares, gross, fees = amount, 0.0, 0.0, 0.0
    for price, size in levels:
        if not (0 < price < 1 and 0 <= size < math.inf):
            raise ValueError("invalid book")
        if (buy and price > bound) or (not buy and price < bound):
            break
        fee = rate * (price * (1 - price)) ** exponent
        qty = min(size, left / (price + fee) if buy else left)
        shares += qty
        gross += qty * price
        fees += qty * fee
        left -= qty * (price + fee) if buy else qty
        if left < 1e-8:
            break
    if shares < 1e-6 or (not buy and gross <= fees):
        return {"ok": False, "error": "not_filled: no liquidity within limit"}
    return dict(
        ok=True,
        shares=round(shares, 6),
        usd=round(gross + (fees if buy else -fees), 6),
        price=round(gross / shares, 6),
        order_id="",
        fee=fees,
        reason=f"paper CLOB, estimated fee ${fees:.5f}"
        + (", partial" if left > 1e-6 else ""),
    )


class BookTrader:
    async def _quote(self, token, buy, amount, bound):
        book = (
            await net.get(HOST + "/book", params={"token_id": token}, retries=0)
        ).json()
        cond = book["market"]
        if str(book["asset_id"]) != token or not re.fullmatch(
            r"0x[0-9a-fA-F]{64}", cond
        ):
            raise ValueError("book mismatch")
        data = (await net.get(HOST + "/clob-markets/" + cond, retries=0)).json()
        if not data or not isinstance(data, dict) or not ("t" in data or "fd" in data):
            raise ValueError("missing market metadata")
        if abs(db.now() - float(book["timestamp"]) / 1000) > 30:
            raise ValueError("stale order book")
        fd = data.get("fd")
        rate, exp = (0.0, 0.0) if fd is None else (float(fd["r"]), float(fd["e"]))
        return sweep(book["asks" if buy else "bids"], buy, amount, bound, rate, exp)

    async def _fill(self, *args):
        try:
            return await asyncio.wait_for(self._quote(*args), 5)
        except Exception as exc:
            # При отсутствии котировки нельзя рисовать исполнение по цене кита.
            return {
                "ok": False,
                "error": f"not_filled: paper quote unavailable ({type(exc).__name__}: {exc})"[
                    :220
                ],
            }

    async def buy(self, token_id, usd, max_price, ref_price):
        return await self._fill(
            token_id, True, usd, math.floor(round(max_price * 100, 6)) / 100
        )

    async def sell(self, token_id, shares, min_price, ref_price):
        return await self._fill(
            token_id,
            False,
            math.floor(shares * 100 + 1e-6) / 100,
            math.ceil(round(min_price * 100, 6)) / 100,
        )

    async def shares(self, token_id):
        return None
