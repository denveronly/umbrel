"""Settings: defaults < environment variables < values saved from the dashboard.

Umbrel apps have no UI for environment variables, so everything a person needs
to change is editable on the dashboard's Settings panel and stored in SQLite.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from . import db

DATA_DIR = os.environ.get("DATA_DIR", "/data")


@dataclass(frozen=True)
class Field:
    key: str
    default: Any
    kind: str  # str | int | float | bool | secret | choice
    label: str
    group: str
    help: str = ""
    choices: tuple[str, ...] = ()
    lo: float | None = None
    hi: float | None = None

    @property
    def env(self) -> str:
        return self.key.upper()


FIELDS: list[Field] = [
    # --- Interface --------------------------------------------------------
    Field("ui", "new", "choice", "Dashboard design", "Interface",
          "new: the signal desk (list on the left, the open signal on the right; Liked and System as tabs). "
          "classic: the original single-page dashboard. The page reloads when you save.",
          choices=("new", "classic")),
    # --- Claude -----------------------------------------------------------
    Field("claude_code_oauth_token", "", "secret", "Claude subscription token", "Claude",
          "Run `claude setup-token` in a terminal (a shell command, not inside a Claude chat) and paste "
          "the token it prints: one string starting with sk-ant-oat01-. Line breaks and spaces picked "
          "up from a narrow terminal are removed for you. Valid for one year. Uses your Pro/Max "
          "subscription, not API billing."),
    Field("claude_model", "sonnet", "str", "Model", "Claude",
          "A Claude Code model alias (haiku, sonnet, opus) or a full model name."),
    Field("claude_daily_cap", 150, "int", "Max Claude calls per day", "Claude",
          "Protects your subscription limits. Resets at midnight UTC.", lo=0, hi=5000),
    Field("ai_mode", "all", "choice", "When to ask Claude", "Claude",
          "all: review every filing that survives the hard filters. contenders: only when the score "
          "could still reach the alert threshold. off: rule-based scoring only.",
          choices=("all", "contenders", "off")),
    # --- Alerts -----------------------------------------------------------
    Field("telegram_bot_token", "", "secret", "Telegram bot token", "Alerts",
          "In Telegram, open @BotFather, send /newbot, and paste the token it gives you "
          "(it looks like 123456789:AAE...)."),
    Field("telegram_chat_id", "", "str", "Telegram chat id", "Alerts",
          "Where alerts go. Leave blank and press Test Telegram, then send your bot any message within "
          "25 seconds: the chat id is found and saved. Or type it yourself: message @userinfobot in "
          "Telegram and paste the Id it replies with (a group's id starts with -100)."),
    Field("min_score", 80, "int", "Alert threshold (0-100)", "Alerts",
          "Signals scoring below this are kept on the dashboard but never pinged.", lo=0, hi=100),
    Field("digest_enabled", True, "bool", "Send a daily digest", "Alerts"),
    Field("digest_hour", 7, "int", "Digest hour (0-23)", "Alerts", lo=0, hi=23),
    Field("timezone", "", "str", "Time zone", "Alerts",
          "IANA name such as America/New_York, used for the digest hour. Blank = the container's "
          "TZ setting (UTC unless you changed it)."),
    # --- Results ----------------------------------------------------------
    Field("result_days", 30, "int", "Judge stock signals after (days)", "Results",
          "A stock signal is marked right (green) if the price is higher this many days after the filing "
          "became public, wrong (red) if not. Whale clusters are judged when the market resolves.",
          lo=1, hi=365),
    # --- Form 4 -----------------------------------------------------------
    Field("form4_enabled", True, "bool", "Form 4 Watch", "Form 4 Watch"),
    Field("sec_contact", "", "str", "SEC contact e-mail", "Form 4 Watch",
          "SEC EDGAR requires automated clients to identify themselves with a contact address. "
          "It is sent only to sec.gov, in the User-Agent header."),
    Field("form4_min_usd", 250000, "int", "Minimum open-market buy (USD)", "Form 4 Watch", lo=0),
    Field("form4_interval_s", 300, "int", "Poll every (seconds)", "Form 4 Watch", lo=60, hi=86400),
    Field("form4_max_pages", 5, "int", "Feed pages per poll (100 entries each)", "Form 4 Watch", lo=1, hi=20),
    # --- Congress ---------------------------------------------------------
    Field("congress_enabled", True, "bool", "Congress Radar (House)", "Congress Radar"),
    Field("senate_enabled", True, "bool", "Congress Radar (Senate)", "Congress Radar",
          "The Senate eFD site makes visitors accept a use agreement (no commercial use, no credit "
          "rating, no solicitation). Enabling this accepts it on your behalf."),
    Field("congress_min_usd", 15001, "int", "Minimum disclosed amount (USD, low end of range)",
          "Congress Radar", lo=0),
    Field("congress_interval_s", 900, "int", "Poll every (seconds)", "Congress Radar", lo=300, hi=86400),
    Field("congress_backfill_days", 3, "int", "On first run, look back (days)", "Congress Radar", lo=0, hi=60),
    # --- Whales -----------------------------------------------------------
    Field("whales_enabled", True, "bool", "Whale Tracker (Polymarket)", "Whale Tracker"),
    Field("whale_top_n", 50, "int", "Wallets to follow (top by profit)", "Whale Tracker", lo=5, hi=50),
    Field("whale_period", "MONTH", "choice", "Leaderboard period", "Whale Tracker",
          choices=("DAY", "WEEK", "MONTH", "ALL")),
    Field("whale_min_wallets", 3, "int", "Wallets needed for a cluster", "Whale Tracker", lo=2, hi=20),
    Field("whale_window_min", 15, "int", "Cluster window (minutes)", "Whale Tracker", lo=1, hi=240),
    Field("whale_min_usd", 1000, "int", "Minimum buy per wallet (USD)", "Whale Tracker", lo=0),
    Field("whale_max_price", 0.95, "float", "Ignore buys priced above", "Whale Tracker",
          "Buys at 95c+ are usually cash parking, not information.", lo=0.5, hi=1.0),
    Field("whale_exclude_regex", r"(?i)\bup or down\b", "str", "Ignore markets matching (regex)",
          "Whale Tracker", "Short-interval coin-flip markets are bot noise."),
    Field("whales_interval_s", 180, "int", "Poll every (seconds)", "Whale Tracker", lo=60, hi=86400),
    Field("polymarket_api", "https://data-api.polymarket.com", "str", "Polymarket Data API base URL",
          "Whale Tracker"),
]

BY_KEY: dict[str, Field] = {f.key: f for f in FIELDS}


_TG_TOKEN = re.compile(r"\d{5,12}:[A-Za-z0-9_-]{30,}")
_TG_CHAT = re.compile(r"-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{4,31}")


def clean_telegram_token(raw: Any) -> str:
    v = re.sub(r"\s+", "", str(raw)).strip("'\"`")
    v = re.sub(r"^(?:https://api\.telegram\.org/)?bot(?=\d)", "", v)  # pasted with the "bot" prefix or as a URL
    v = v.split("/")[0]
    if v and not _TG_TOKEN.fullmatch(v):
        raise ValueError("That is not a Telegram bot token. Paste the token @BotFather gave you: digits, a colon, "
                         "then a long string (123456789:AAE...).")
    return v


def clean_telegram_chat(raw: Any) -> str:
    v = re.sub(r"\s+", "", str(raw))
    if v and not _TG_CHAT.fullmatch(v):
        raise ValueError("telegram_chat_id: use the number Test Telegram finds (groups start with -100), "
                         "or @channelname for a public channel")
    return v


_TOKEN_OK = re.compile(r"sk-ant-oat\d\d-[A-Za-z0-9_\-]{20,}")


def clean_token(raw: Any) -> str:
    """Tidy a pasted subscription token, or explain what is wrong with it.

    A token copied from a narrow terminal (a phone, a tmux pane) arrives wrapped: with line
    breaks or spaces inside. Claude Code then answers "Not logged in", which helps nobody,
    so the breaks are removed here.
    """
    v = str(raw).strip().strip("'\"`")
    i = v.find("sk-ant-")
    if i > 0:
        v = v[i:]  # e.g. a pasted "export CLAUDE_CODE_OAUTH_TOKEN=sk-ant-..."
    v = re.sub(r"\s+", "", v).rstrip("'\"`")
    if not v:
        return ""
    if v.startswith("sk-ant-api"):
        raise ValueError("That is an API key (sk-ant-api...), not a subscription token. Run `claude setup-token` "
                         "and paste the token that starts with sk-ant-oat01-.")
    if not v.startswith("sk-ant-oat"):
        raise ValueError("That is not a subscription token. Paste the token `claude setup-token` prints at the "
                         "end, starting with sk-ant-oat01- (not the sign-in code shown in the browser).")
    if not _TOKEN_OK.fullmatch(v):
        raise ValueError("The token has extra text or is cut short. Paste only the token: one string starting "
                         "with sk-ant-oat01-, with nothing before or after it.")
    return v


def _coerce(f: Field, raw: Any) -> Any:
    if f.kind == "bool":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    if f.kind == "int":
        v: Any = int(float(raw))
    elif f.kind == "float":
        v = float(raw)
    else:
        if f.key == "claude_code_oauth_token":
            return clean_token(raw)
        if f.key == "telegram_bot_token":
            return clean_telegram_token(raw)
        if f.key == "telegram_chat_id":
            return clean_telegram_chat(raw)
        v = str(raw).strip()
        if f.kind == "choice" and v not in f.choices:
            raise ValueError(f"{f.key}: must be one of {', '.join(f.choices)}")
        if f.key == "timezone" and v:
            try:
                ZoneInfo(v)
            except Exception:
                raise ValueError("timezone: not a known IANA time zone (example: America/New_York)") from None
        return v
    if f.lo is not None and v < f.lo:
        raise ValueError(f"{f.key}: must be at least {f.lo:g}")
    if f.hi is not None and v > f.hi:
        raise ValueError(f"{f.key}: must be at most {f.hi:g}")
    return v


def get(key: str) -> Any:
    f = BY_KEY[key]
    row = db.one("SELECT value FROM settings WHERE key=?", (key,))
    if row is not None:
        try:
            return _coerce(f, json.loads(row["value"]))
        except (ValueError, TypeError):
            pass
    env = os.environ.get(f.env)
    if env not in (None, ""):
        try:
            return _coerce(f, env)
        except (ValueError, TypeError):
            pass
    return f.default


def source(key: str) -> str:
    if db.one("SELECT 1 AS x FROM settings WHERE key=?", (key,)):
        return "dashboard"
    if os.environ.get(BY_KEY[key].env) not in (None, ""):
        return "environment"
    return "default"


def set_many(values: dict[str, Any]) -> None:
    """Validate everything first, then write. Empty secret = leave unchanged; None = clear."""
    todo: list[tuple[str, Any]] = []
    for key, raw in values.items():
        f = BY_KEY.get(key)
        if f is None:
            raise ValueError(f"unknown setting: {key}")
        if raw is None:
            todo.append((key, None))
            continue
        if f.kind == "secret" and str(raw).strip() == "":
            continue
        todo.append((key, _coerce(f, raw)))
    for key, v in todo:
        if v is None:
            db.run("DELETE FROM settings WHERE key=?", (key,))
        else:
            db.run("INSERT INTO settings(key,value) VALUES(?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(v)))


def public() -> list[dict[str, Any]]:
    """Settings for the dashboard. Secrets are never sent back, only whether one is set."""
    out = []
    for f in FIELDS:
        v = get(f.key)
        item: dict[str, Any] = {
            "key": f.key, "label": f.label, "group": f.group, "help": f.help,
            "kind": f.kind, "source": source(f.key),
        }
        if f.choices:
            item["choices"] = list(f.choices)
        if f.kind == "secret":
            item["is_set"] = bool(v)
            item["hint"] = f"…{v[-4:]}, {len(v)} characters" if v and len(v) >= 12 else ""
        else:
            item["value"] = v
        out.append(item)
    return out
