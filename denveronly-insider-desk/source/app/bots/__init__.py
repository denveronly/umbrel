"""The five desks. Each module exposes `async def run_once() -> str | None` (a one-line status note)."""
from __future__ import annotations

import json
import re
from typing import Any

from .. import db, marks

_NOT_A_TICKER = {"", "--", "N/A", "NA", "NONE", "NULL", "N.A."}


def norm_ticker(raw: str | None) -> str | None:
    """One spelling per ticker so Form 4s and congressional reports can be matched (BRK-B == BRK.B)."""
    t = (raw or "").strip().upper().lstrip("$")
    if t in _NOT_A_TICKER:
        return None
    t = re.sub(r"[\s/-]+", ".", t).strip(".")
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.]{0,7}", t) or t in _NOT_A_TICKER:
        return None
    return t


def add_signal(kind: str, ref: str, *, ticker: str | None, title: str, url: str,
               facts: dict[str, Any], event_ts: int) -> int | None:
    """Insert a signal, or refresh its facts if it already exists. Returns the id when new."""
    row = db.one("SELECT id FROM signals WHERE ref=?", (ref,))
    if row:
        db.run("UPDATE signals SET facts=?, title=? WHERE id=?", (json.dumps(facts), title, row["id"]))
        marks.index(row["id"], kind, facts)  # a whale cluster may have gained wallets
        return None
    new_id = db.run(
        "INSERT INTO signals(kind,ref,ticker,title,url,facts,event_ts,created_ts) VALUES(?,?,?,?,?,?,?,?)",
        (kind, ref, ticker, title, url, json.dumps(facts), event_ts, db.now()))
    marks.index(new_id, kind, facts)
    if ticker:
        # Another buyer in the same ticker changes the cluster score of the earlier ones.
        db.run("UPDATE signals SET dirty=1 WHERE ticker=? AND id<>? AND event_ts>?",
               (ticker, new_id, event_ts - 60 * 86400))
    return new_id
