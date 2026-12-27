"""SQLite storage. One connection, used only from the event-loop thread."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any, Iterable

_conn: sqlite3.Connection | None = None
_path: str | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- Everything we have already looked at, so nothing is processed twice.
CREATE TABLE IF NOT EXISTS seen (
  source TEXT NOT NULL, id TEXT NOT NULL, ts INTEGER NOT NULL,
  PRIMARY KEY (source, id)
);

-- Per-hour counters (UTC, "YYYY-MM-DD HH") behind the "scanned -> killed -> survivors -> alerts" funnel.
CREATE TABLE IF NOT EXISTS funnel (
  bucket TEXT NOT NULL, bot TEXT NOT NULL, metric TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (bucket, bot, metric)
);

CREATE TABLE IF NOT EXISTS insider_buys (
  id INTEGER PRIMARY KEY, accession TEXT UNIQUE NOT NULL, filed_ts INTEGER NOT NULL,
  issuer_cik TEXT, issuer_name TEXT, ticker TEXT,
  owner_cik TEXT, owner_name TEXT, role TEXT, officer_title TEXT,
  shares REAL, avg_price REAL, usd REAL, tx_date TEXT,
  shares_after REAL, pct_increase REAL, footnotes TEXT, url TEXT
);
CREATE INDEX IF NOT EXISTS insider_buys_ticker ON insider_buys(ticker, filed_ts);

CREATE TABLE IF NOT EXISTS congress_filings (
  id INTEGER PRIMARY KEY, chamber TEXT NOT NULL, doc_id TEXT NOT NULL,
  member TEXT, state TEXT, bioguide TEXT, filed_date TEXT, url TEXT,
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | parsed | paper | failed
  attempts INTEGER NOT NULL DEFAULT 0, created_ts INTEGER NOT NULL,
  UNIQUE (chamber, doc_id)
);

CREATE TABLE IF NOT EXISTS congress_trades (
  id INTEGER PRIMARY KEY, filing_id INTEGER NOT NULL REFERENCES congress_filings(id),
  chamber TEXT, member TEXT, bioguide TEXT, owner TEXT, asset TEXT, ticker TEXT, asset_type TEXT,
  tx_type TEXT, tx_date TEXT, amount_min REAL, amount_max REAL, description TEXT,
  filed_date TEXT, url TEXT, created_ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS congress_trades_ticker ON congress_trades(ticker, created_ts);

CREATE TABLE IF NOT EXISTS whale_wallets (
  wallet TEXT PRIMARY KEY, name TEXT, pnl REAL, vol REAL, rank INTEGER, refreshed_ts INTEGER
);

CREATE TABLE IF NOT EXISTS whale_trades (
  id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, wallet TEXT NOT NULL,
  condition_id TEXT NOT NULL, outcome TEXT, outcome_index INTEGER, size REAL, price REAL, usd REAL, ts INTEGER NOT NULL,
  title TEXT, slug TEXT, event_slug TEXT
);
CREATE INDEX IF NOT EXISTS whale_trades_ts ON whale_trades(ts);

-- Hyperliquid: followed perp traders, their last seen positions, and the big bets they added.
CREATE TABLE IF NOT EXISTS hl_traders (
  wallet TEXT PRIMARY KEY, name TEXT, account REAL, pnl REAL, rank INTEGER, refreshed_ts INTEGER
);
CREATE TABLE IF NOT EXISTS hl_positions (
  wallet TEXT NOT NULL, coin TEXT NOT NULL, szi REAL, entry REAL, value REAL, lev REAL, ts INTEGER,
  PRIMARY KEY (wallet, coin)
);
CREATE TABLE IF NOT EXISTS hl_moves (
  id INTEGER PRIMARY KEY, wallet TEXT NOT NULL, coin TEXT NOT NULL, side TEXT NOT NULL, action TEXT,
  usd REAL, size REAL, px REAL, entry REAL, lev REAL, position_usd REAL, ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS hl_moves_ts ON hl_moves(ts);

-- One row per thing worth a human's attention after the hard filters.
CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, ref TEXT UNIQUE NOT NULL,
  ticker TEXT, title TEXT, url TEXT, facts TEXT NOT NULL,
  parts TEXT NOT NULL DEFAULT '{}', score INTEGER NOT NULL DEFAULT 0,
  ai_status TEXT NOT NULL DEFAULT 'pending',  -- pending | done | skipped | noise
  ai TEXT, alerted INTEGER NOT NULL DEFAULT 0, dirty INTEGER NOT NULL DEFAULT 0,
  event_ts INTEGER NOT NULL, created_ts INTEGER NOT NULL,
  result TEXT NOT NULL DEFAULT 'pending',  -- pending | right | wrong | na  (see bots/results.py)
  result_ts INTEGER, result_detail TEXT, result_checked_ts INTEGER
);
CREATE INDEX IF NOT EXISTS signals_created ON signals(created_ts);
CREATE INDEX IF NOT EXISTS signals_ticker ON signals(ticker, event_ts);

-- Who made each move (SEC CIK, bioguide id, Polymarket wallet), so later moves by the same actor can be found.
CREATE TABLE IF NOT EXISTS signal_actors (
  signal_id INTEGER NOT NULL, actor TEXT NOT NULL, PRIMARY KEY (signal_id, actor)
);
CREATE INDEX IF NOT EXISTS signal_actors_actor ON signal_actors(actor);

-- Signals you marked as positive. last_price* keeps the newest later price seen, since its source gets pruned.
CREATE TABLE IF NOT EXISTS marks (
  signal_id INTEGER PRIMARY KEY, ts INTEGER NOT NULL,
  last_price REAL, last_price_ts INTEGER, last_price_src TEXT
);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, bot TEXT NOT NULL, level TEXT NOT NULL, msg TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bot_state (
  bot TEXT PRIMARY KEY, last_run_ts INTEGER, last_ok_ts INTEGER, last_error TEXT,
  runs INTEGER NOT NULL DEFAULT 0, note TEXT
);

CREATE TABLE IF NOT EXISTS ai_usage (day TEXT PRIMARY KEY, calls INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0);

CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- Signed-in browsers (app/auth.py): only a hash of each cookie is kept.
CREATE TABLE IF NOT EXISTS auth_sessions (
  token_hash TEXT PRIMARY KEY, created_ts INTEGER NOT NULL, seen_ts INTEGER NOT NULL, agent TEXT
);

-- Deep analyze: Claude's web research and odds for one signal, on request (app/deep.py).
CREATE TABLE IF NOT EXISTS deep (
  signal_id INTEGER PRIMARY KEY, status TEXT NOT NULL,  -- running | done | error
  ts INTEGER NOT NULL, data TEXT, error TEXT
);

-- Auto-copy: every whale trade the copy desk acted on or skipped (app/copytrade.py).
CREATE TABLE IF NOT EXISTS copy_trades (
  id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, mode TEXT NOT NULL,
  wallet TEXT NOT NULL, whale_uid TEXT NOT NULL, side TEXT NOT NULL,
  token_id TEXT, condition_id TEXT, outcome TEXT, title TEXT, slug TEXT, event_slug TEXT,
  whale_usd REAL, whale_price REAL, whale_ts INTEGER,
  usd REAL NOT NULL DEFAULT 0, shares REAL NOT NULL DEFAULT 0, price REAL,
  status TEXT NOT NULL, reason TEXT, order_id TEXT
);
CREATE INDEX IF NOT EXISTS copy_trades_token ON copy_trades(token_id, mode);

-- CopyBot: latest price of every outcome the bot holds (Gamma), and its balance over time.
CREATE TABLE IF NOT EXISTS copy_prices (
  token_id TEXT PRIMARY KEY, condition_id TEXT, price REAL, closed INTEGER NOT NULL DEFAULT 0, ts INTEGER NOT NULL
);
-- Outcomes sold by hand on the CopyBot tab: the bot never buys them again. (copy_blocked is the list before 1.11.4,
-- which blocked the whole market; its rows are moved into copy_block when the app starts.)
CREATE TABLE IF NOT EXISTS copy_blocked (condition_id TEXT PRIMARY KEY, title TEXT, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS copy_block (
  token_id TEXT PRIMARY KEY, condition_id TEXT, title TEXT, outcome TEXT, ts INTEGER NOT NULL
);
-- Since 1.12.0 there can be more than one CopyBot: the list is kept per bot (copy_block's rows move here at start).
CREATE TABLE IF NOT EXISTS copy_blocks (
  bot INTEGER NOT NULL, token_id TEXT NOT NULL, condition_id TEXT, title TEXT, outcome TEXT, ts INTEGER NOT NULL,
  PRIMARY KEY (bot, token_id)
);
CREATE TABLE IF NOT EXISTS copy_equity (
  id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, mode TEXT NOT NULL,
  equity REAL NOT NULL, cash REAL, positions REAL NOT NULL, pnl REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS copy_equity_mode ON copy_equity(mode, ts);

-- PredictBOT (app/predict.py): resolved bets of the ranked wallets (for the backtest), every outcome it scored,
-- its simulated trades, the prices of what it holds, and its balance over time. Dry run only.
CREATE TABLE IF NOT EXISTS ai_trials (
  sid INTEGER NOT NULL, mode TEXT NOT NULL, score INTEGER, voters INTEGER, source TEXT,
  entry REAL, cost REAL, qty REAL, PRIMARY KEY(sid,mode)
);
CREATE INDEX IF NOT EXISTS ai_entries ON ai_trials(mode,sid) WHERE cost>0;
CREATE TABLE IF NOT EXISTS predict_history (
  wallet TEXT NOT NULL, condition_id TEXT NOT NULL, outcome TEXT NOT NULL, cost REAL, pnl REAL, avg_price REAL, exit_price REAL,
  ts INTEGER, state TEXT, title TEXT, slug TEXT, event_slug TEXT, category TEXT, PRIMARY KEY (wallet, condition_id, outcome)
);
CREATE INDEX IF NOT EXISTS predict_history_cond ON predict_history(condition_id);
-- PredictBOT's wider pool (top of several leaderboards), buys of proven wallets the Whale Tracker does not follow
-- (same shape as whale_trades), and what each rated wallet still holds (from the Wallet Ranker).
CREATE TABLE IF NOT EXISTS predict_pool (wallet TEXT PRIMARY KEY, name TEXT, boards TEXT, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS predict_buys (
  id INTEGER PRIMARY KEY, uid TEXT UNIQUE NOT NULL, wallet TEXT NOT NULL,
  condition_id TEXT NOT NULL, outcome TEXT, outcome_index INTEGER, size REAL, price REAL, usd REAL, ts INTEGER NOT NULL,
  title TEXT, slug TEXT, event_slug TEXT
);
CREATE INDEX IF NOT EXISTS predict_buys_ts ON predict_buys(ts);
CREATE TABLE IF NOT EXISTS predict_open (
  wallet TEXT NOT NULL, condition_id TEXT NOT NULL, outcome TEXT NOT NULL, cost REAL, avg_price REAL, ts INTEGER NOT NULL,
  PRIMARY KEY (wallet, condition_id, outcome)
);
CREATE INDEX IF NOT EXISTS predict_open_cond ON predict_open(condition_id);
CREATE TABLE IF NOT EXISTS predict_picks (
  id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, ts INTEGER NOT NULL, updated_ts INTEGER NOT NULL,
  condition_id TEXT, outcome TEXT, token_id TEXT, title TEXT, slug TEXT, event_slug TEXT,
  wallets TEXT, against INTEGER, whale_price REAL, price REAL, first_ts INTEGER,
  score INTEGER, parts TEXT, reasons TEXT, decision TEXT, why TEXT
);
CREATE TABLE IF NOT EXISTS predict_trades (
  id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, pick_id INTEGER, side TEXT NOT NULL,
  token_id TEXT, condition_id TEXT, outcome TEXT, title TEXT, slug TEXT, event_slug TEXT,
  usd REAL NOT NULL DEFAULT 0, shares REAL NOT NULL DEFAULT 0, price REAL, score INTEGER, reason TEXT
);
CREATE TABLE IF NOT EXISTS predict_prices (
  token_id TEXT PRIMARY KEY, condition_id TEXT, price REAL, closed INTEGER NOT NULL DEFAULT 0, ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS predict_equity (
  id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, equity REAL NOT NULL, cash REAL, positions REAL NOT NULL, pnl REAL NOT NULL
);

-- When a Polymarket market's game or event starts and ends (Gamma API), for the WHEN row.
CREATE TABLE IF NOT EXISTS market_times (
  condition_id TEXT PRIMARY KEY, start_ts INTEGER, start_kind TEXT, end_ts INTEGER, checked_ts INTEGER NOT NULL
);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    global _conn
    if path is None:
        data_dir = os.environ.get("DATA_DIR", "/data")
        os.umask(0o077)  # the database (and its WAL) hold the Claude token and bot token
        os.makedirs(data_dir, exist_ok=True)
        path = os.path.join(data_dir, "insider-desk.db")
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    if path != ":memory:":
        try:
            os.chmod(path, 0o600)  # holds the Claude token and bot token
        except OSError:
            pass
    _conn = conn
    global _path
    _path = None if path == ":memory:" else path
    return conn


def path() -> str | None:
    """The database file (None for an in-memory one): a thread that needs to read on its own opens it again."""
    return _path


# Columns added after a table first shipped: (table, column, definition).
_ADDED = [
    ("signals", "result", "TEXT NOT NULL DEFAULT 'pending'"),
    ("signals", "result_ts", "INTEGER"),
    ("signals", "result_detail", "TEXT"),
    ("signals", "result_checked_ts", "INTEGER"),
    ("whale_trades", "outcome_index", "INTEGER"),
    ("predict_trades", "mode", "TEXT NOT NULL DEFAULT 'dry'"),   # 1.14.0: live PredictBOT
    ("predict_trades", "order_id", "TEXT"),
    ("predict_trades", "rule_run", "INTEGER"),  # only automatic entries from 1.19.1 onward
    ("predict_equity", "mode", "TEXT NOT NULL DEFAULT 'dry'"),
]


def _migrate(c: sqlite3.Connection) -> None:
    for table, col, definition in _ADDED:
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
    c.execute("CREATE INDEX IF NOT EXISTS signals_result ON signals(result)")
    # Before 1.11.4 a Sell by hand blocked the whole market. Now it blocks the outcome that was sold: the block
    # moves to the outcome(s) of that market that were sold by hand. A market with no such sale on record keeps
    # its old whole-market block.
    for b in c.execute("SELECT condition_id, title, ts FROM copy_blocked").fetchall():
        sold = c.execute("SELECT token_id, MAX(outcome) AS outcome FROM copy_trades WHERE lower(condition_id)=? AND side='SELL' "
                         "AND whale_uid LIKE 'manual:%' GROUP BY token_id", (b["condition_id"],)).fetchall()
        for r in sold:
            c.execute("INSERT OR IGNORE INTO copy_block(token_id,condition_id,title,outcome,ts) VALUES(?,?,?,?,?)",
                      (r["token_id"], b["condition_id"], b["title"], r["outcome"], b["ts"]))
        if sold:
            c.execute("DELETE FROM copy_blocked WHERE condition_id=?", (b["condition_id"],))
    c.execute("INSERT OR IGNORE INTO copy_blocks(bot,token_id,condition_id,title,outcome,ts) "
              "SELECT 1, token_id, condition_id, title, outcome, ts FROM copy_block")
    c.execute("DELETE FROM copy_block")


def conn() -> sqlite3.Connection:
    if _conn is None:
        return connect()
    return _conn


def run(sql: str, params: Iterable[Any] = ()) -> int:
    cur = conn().execute(sql, tuple(params))
    return cur.lastrowid or 0


def all(sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:  # noqa: A001
    return conn().execute(sql, tuple(params)).fetchall()


def one(sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
    return conn().execute(sql, tuple(params)).fetchone()


# --- helpers ---------------------------------------------------------------

def now() -> int:
    return int(time.time())


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def bucket(hours_ago: float = 0) -> str:
    return datetime.fromtimestamp(time.time() - hours_ago * 3600, timezone.utc).strftime("%Y-%m-%d %H")


def mark_seen(source: str, id_: str) -> bool:
    """True if this is the first time we see it."""
    cur = conn().execute("INSERT OR IGNORE INTO seen(source,id,ts) VALUES(?,?,?)", (source, id_, now()))
    return cur.rowcount == 1


def is_seen(source: str, id_: str) -> bool:
    return one("SELECT 1 AS x FROM seen WHERE source=? AND id=?", (source, id_)) is not None


def has_seen_any(source: str) -> bool:
    return one("SELECT 1 AS x FROM seen WHERE source=? LIMIT 1", (source,)) is not None


def count(bot: str, metric: str, n: int = 1) -> None:
    if n:
        run("INSERT INTO funnel(bucket,bot,metric,n) VALUES(?,?,?,?) "
            "ON CONFLICT(bucket,bot,metric) DO UPDATE SET n=n+excluded.n", (bucket(), bot, metric, n))


def log(bot: str, msg: str, level: str = "info") -> None:
    run("INSERT INTO events(ts,bot,level,msg) VALUES(?,?,?,?)", (now(), bot, level, msg[:500]))
    print(f"{level.upper():5} {bot}: {msg[:500]}", flush=True)  # also visible in `docker logs`
    run("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - 2000")


def kv_get(key: str, default: Any = None) -> Any:
    row = one("SELECT value FROM kv WHERE key=?", (key,))
    return json.loads(row["value"]) if row else default


def kv_set(key: str, value: Any) -> None:
    run("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)))


def prune(days: int = 120) -> None:
    cutoff = now() - days * 86400
    run("DELETE FROM seen WHERE ts < ?", (cutoff,))
    run("DELETE FROM whale_trades WHERE ts < ?", (now() - 14 * 86400,))
    # CopyBot's balance chart: after a week one point an hour is enough.
    run("DELETE FROM copy_equity WHERE ts < ? AND id NOT IN (SELECT MIN(id) FROM copy_equity GROUP BY mode, ts / 3600)",
        (now() - 7 * 86400,))
    run("DELETE FROM hl_moves WHERE ts < ?", (now() - 14 * 86400,))
    run("DELETE FROM predict_equity WHERE ts < ? AND id NOT IN (SELECT MIN(id) FROM predict_equity GROUP BY ts / 3600)",
        (now() - 7 * 86400,))
    run("DELETE FROM predict_picks WHERE decision NOT IN ('bet','pending') AND updated_ts < ?", (now() - 14 * 86400,))
