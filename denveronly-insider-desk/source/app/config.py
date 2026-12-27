"""Settings: defaults < environment variables < values saved from the dashboard.

Umbrel apps have no UI for environment variables, so everything a person needs
to change is editable on the dashboard's Settings panel and stored in SQLite.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, replace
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
          "midnight: dark portfolio overview. classic: the original single-page dashboard. The page reloads when you save.",
          choices=("new", "classic", "midnight")),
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
    Field("crypto_result_hours", 72, "int", "Judge crypto signals after (hours)", "Results",
          "A Hyperliquid bet or exchange flow is right if the coin moved its way this many hours later: up for a long "
          "or coins leaving an exchange, down for a short or coins sent to one.", lo=1, hi=2160),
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
    Field("senate_source", "auto", "choice", "Where Senate trades come from", "Congress Radar",
          "auto: the official Senate eFD site, and when it refuses the app (its bot wall answers some home "
          "connections with HTTP 403), the free Bargo mirror of the same reports (bargo.ai, keyless, "
          "about 30 requests a day). efd: the Senate site only. mirror: Bargo only.",
          choices=("auto", "efd", "mirror")),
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
    Field("rank_enabled", True, "bool", "Rank wallets on the Polymarket tab", "Whale Tracker",
          "Reads the newest 1,000 bets of every followed, copied and looked-up wallet for win rate, ROI and "
          "what copying it would have made."),
    Field("rank_interval_s", 21600, "int", "Re-rank wallets every (seconds)", "Whale Tracker", lo=1800, hi=604800),
    # --- Auto-copy --------------------------------------------------------
    Field("copy_enabled", False, "bool", "CopyBot on", "CopyBot",
          "Copies every new buy and sell of the wallets below with your own money (or pretends to, in dry run). "
          "Off by default. Stop all copying on the CopyBot tab switches this off at once."),
    Field("copy_bots", 1, "int", "Number of CopyBots", "CopyBot",
          "1 to 3. Every extra CopyBot gets its own tab, wallets, settings, balance and graph, and trades from a Polymarket "
          "account of its own or from this one's. New ones start switched off and in dry run. Lowering the number stops "
          "the extra ones; their trades are kept and come back when you raise it again.", lo=1, hi=3),
    Field("copy_mode", "dry_run", "choice", "Mode", "CopyBot",
          "dry_run: nothing is sent to Polymarket; simulation uses public book depth and estimated fees so you can see what "
          "would happen. live: real orders with real money from your Polymarket account.",
          choices=("dry_run", "live")),
    Field("copy_dry_balance", 100, "float", "Dry-run starting balance (USD)", "CopyBot",
          "Pretend money for dry run. Simulated buys spend it, sells and won markets pay into it, and the CopyBot tab "
          "shows how it grows or shrinks. Buys stop when it runs out.", lo=1, hi=100000000),
    Field("copy_wallets", "", "str", "Wallets to copy", "CopyBot",
          "Name=0xaddress pairs, comma separated, or press Copy this wallet on a wallet's profile. Only trades made "
          "after a wallet is added are copied. If the wallet then adds to a bet it already had, your bet is sized from all "
          "it has in that outcome."),
    Field("copy_sizing", "percent", "choice", "Size of your bet", "CopyBot",
          "percent: a percent (below) of everything the whale has in that outcome. A whale often builds a bet in many "
          "pieces: each of its buys tops yours up to that percent, so the pieces add up and none is rounded up to $1 on "
          "its own. fixed: the same dollar amount for every buy of the whale. Either way rounded up to whole dollars, "
          "at least $1 (Polymarket's smallest order).",
          choices=("percent", "fixed")),
    Field("copy_pct", 0.01, "float", "Percent of the whale's bet", "CopyBot",
          "0.01 means 0.01%: a $1.7M bet becomes $170, $170K becomes $17, $17K becomes $2 (rounded up). "
          "Bigger bets: 0.1 turns $74K into $75, 1 into $745.",
          lo=0.0001, hi=100),
    Field("copy_fixed_usd", 5, "float", "Fixed amount per buy (USD)", "CopyBot", "Used when sizing is fixed.",
          lo=1, hi=100000),
    Field("copy_group_s", 2, "int", "Split order window in seconds", "CopyBot",
          "Combine adjacent same-side fills for one outcome within this window, in one poll. Zero requires a common transaction.",lo=0,hi=5),
    Field("copy_accumulate", False, "bool", "Wait for a full dollar before buying", "CopyBot",
          "Percent sizing only. Round the target down and wait for further buys instead of rounding small positions up."),
    Field("copy_event_cap", 0, "float", "Open cost limit per event (USD)", "CopyBot",
          "Across outcomes of this bot sharing the event slug. Zero disables this extra cap.", lo=0, hi=1000000),
    Field("copy_ingame_bonus", False, "bool", "Double dollar rule: extra dollars when the whale keeps buying in-game", "CopyBot",
          "When the whale has bought the same outcome more than 4 times after the game started, your bet gets $1 on top "
          "of the percent; more than 6 times, $2; more than 8 times, $3. Buys within the same minute count as one, as "
          "in the list under a position. Percent sizing only, inside your per-bet and daily limits, and only in markets "
          "that have a game start time."),
    Field("copy_max_bet_usd", 200, "float", "Most to put into one bet (USD)", "CopyBot",
          "Open cost cap per outcome across wallets within this bot, including fixed orders.", lo=1, hi=1000000),
    Field("copy_daily_usd", 500, "float", "Most to spend per day (USD)", "CopyBot",
          "Total of copied buys since midnight UTC. Further buys are skipped until tomorrow; sells still copy.",
          lo=1, hi=10000000),
    Field("copy_min_whale_usd", 100, "float", "Ignore whale bets under (USD)", "CopyBot",
          "Counted on everything the whale has in the outcome (with fixed sizing: on each buy).", lo=0),
    Field("copy_max_price", 0.95, "float", "Never buy above (price, 0-1)", "CopyBot",
          "0.95 = 95¢. Near-certain outcomes pay little and are often the whale parking cash.", lo=0.05, hi=0.99),
    Field("copy_slippage", 0.03, "float", "Worst price vs the whale's (0-1)", "CopyBot",
          "0.03 = you pay at most 3¢ more per share than the whale did (sell at most 3¢ less). Whatever can't fill "
          "inside that is cancelled, never left as an open order.", lo=0.0, hi=0.5),
    Field("copy_max_days", 30, "int", "Don't buy markets ending more than (days) away", "CopyBot",
          "Skips the whale's long bets (an election next year, a season winner) so your money isn't locked for months. "
          "30 = only markets due to end within a month. 0 = no limit. Sells are always copied. If Polymarket gives no "
          "end date for a market, the buy is copied.", lo=0, hi=3650),
    Field("copy_max_age_s", 120, "int", "Don't copy trades older than (seconds)", "CopyBot",
          "If the app was down or Polymarket's feed lagged, older trades are skipped instead of chased. Each skipped "
          "one says in the list who was late: Polymarket's feed or the bot.", lo=20, hi=3600),
    Field("copy_late_ok", False, "bool", "Still copy a late buy if the price has not moved", "CopyBot",
          "When Polymarket shows a whale's buy later than the limit above, the bot reads the price now. If it is still "
          "inside your worst price (the whale's price plus the setting above), the buy is made, up to 10 minutes late; "
          "if the price has run away, it is skipped as before. Off = a late buy is never made."),
    Field("copy_sells", True, "bool", "Copy sells too", "CopyBot",
          "When the whale sells part of a position mid-game, sell the same share of what the bot bought for you. "
          "It never sells positions you opened yourself."),
    Field("copy_follow_exit", True, "bool", "Sell when the copied wallet no longer holds the position", "CopyBot",
          "Once a minute the bot reads what each copied wallet holds. If a wallet is out of a position you still hold "
          "and no sale of it was copied (a missed or failed sale, shares merged with the other side, moved or paid out), "
          "the bot sells yours at the current price. Checked twice, never within 5 minutes of a buy, never in a decided market."),
    Field("copy_exclude_regex", "", "str", "Don't buy in markets matching (regex)", "CopyBot",
          "For example (?i)up or down to skip 15-minute coin-flip markets."),
    Field("copy_telegram", True, "bool", "Telegram message for every copied trade", "CopyBot"),
    Field("copy_tell_skips", False, "bool", "Also tell me about skipped trades", "CopyBot"),
    Field("copy_interval_s", 10, "int", "Look for new whale trades every (seconds)", "CopyBot",
          "One request per copied wallet each time. Polymarket allows 200 trade requests per 10 seconds, so 10 seconds "
          "is far inside the limit even with dozens of wallets.", lo=5, hi=600),
    Field("copy_price_interval_s", 10, "int", "Re-read prices of your open bets every (seconds)", "CopyBot",
          "Keeps the balance, profit and graph current. One request per 20 open markets each time (Polymarket allows 300 "
          "per 10 seconds). Your real cash in live mode is re-read once a minute.", lo=5, hi=3600),
    Field("polymarket_private_key", "", "secret", "Polymarket private key", "CopyBot",
          "Only needed for live mode: 64 hex characters, it signs your orders. Signed up with email: while signed in to "
          "Polymarket open reveal.magic.link/polymarket and press Export Private Key. Signed up with MetaMask or another "
          "wallet: export that wallet's key. Not the Relayer API key (that one has dashes and goes below). Stored only in this app's database on your Umbrel and used only to "
          "sign orders. Use a separate account holding only what you are willing to let the bot spend."),
    Field("polymarket_wallet", "", "str", "Polymarket wallet address", "CopyBot",
          "Leave blank and press Test connection: the app finds the wallet that holds your cash and fills this in. "
          "It is the address on your Polymarket profile and deposit page, not the address shown with the Relayer API key."),
    Field("polymarket_relayer_key", "", "secret", "Relayer API key (optional)", "CopyBot",
          "From polymarket.com > Settings > API keys > Relayer (looks like 01a2706b-4c80-...). Not a replacement for "
          "the private key: orders are still signed with the key above. It lets the app set up your wallet and token "
          "approvals without paying gas."),
    Field("polymarket_relayer_address", "", "str", "Relayer key address (optional)", "CopyBot",
          "The Address shown next to that Relayer API key."),
    # --- PredictBOT --------------------------------------------------------
    Field("predict_pause_entries", False, "bool", "Пауза новых входов", "PredictBOT",
          "Блокирует новые ставки PredictBOT. Если бот включён, сопровождение и выходы продолжаются."),
    Field("predict_enabled", False, "bool", "PredictBOT on", "PredictBOT",
          "LIVE sends real orders. Turning off the bot stops automatic entries and exits. Use the separate pause to keep exits running."),
    Field("predict_mode", "dry_run", "choice", "Mode", "PredictBOT",
          "dry_run: pretend money only. live: real orders from the Polymarket account of the CopyBot chosen below, "
          "inside the bet size, per-bet maximum and daily loss stop. Best switched on the PredictBOT tab: it reads the "
          "real balance first and starts the live graph afresh.", choices=("dry_run", "live")),
    Field("predict_account", 1, "int", "Live: trade from the Polymarket account of CopyBot", "PredictBOT",
          "1, 2 or 3: the account (private key and wallet) set in that CopyBot's settings. Its cash is shared with that "
          "CopyBot.", lo=1, hi=3),
    Field("predict_dry_balance", 100, "float", "Dry-run starting balance (USD)", "PredictBOT", lo=1, hi=100000000),
    Field("predict_more_wallets", True, "bool", "Watch more wallets: top of 12 leaderboards", "PredictBOT",
          "Besides the Whale Tracker's top 50, rate the top wallets by profit this week, this month and all time, overall "
          "and in sports, politics and crypto (a few hundred wallets, re-read twice a day), and follow the buys of the "
          "proven ones. They also show on the Polymarket tab."),
    Field("predict_min_wallets", 2, "int", "Proven wallets that must agree", "PredictBOT",
          "How many proven wallets must have bought the same outcome inside the window below.", lo=2, hi=10),
    Field("predict_min_score", 60, "int", "Only bet at a score of at least", "PredictBOT",
          "Out of 100: agreement 35, the wallets' record 25, how big they bet 15, before or in-play 10, a fresh "
          "wallet on the same side 5, price close to the wallets' average in either direction 10.", lo=0, hi=100),
    Field("predict_bet_pct", 2, "float", "Bet size (percent of the balance)", "PredictBOT",
          "2 = 2% of the balance at the threshold score, up to twice that at a score of 100.", lo=0.1, hi=25),
    Field("predict_max_bet_usd", 50, "float", "Most for one bet (USD)", "PredictBOT", lo=1, hi=1000000),
    Field("predict_daily_loss_pct", 5, "float", "Daily loss stop (percent)", "PredictBOT",
          "No new bets for the rest of the day (UTC) once the balance is this much below where the day began. 0 = off.",
          lo=0, hi=100),
    Field("predict_window_h", 6, "int", "Agreement window (hours)", "PredictBOT",
          "The wallets' buys must fall inside this many hours of each other's.", lo=1, hi=72),
    Field("predict_min_usd", 500, "float", "Each wallet bought at least (USD)", "PredictBOT",
          "A wallet counts only if it put at least this much into the outcome.", lo=0),
    Field("predict_min_resolved", 20, "int", "Proven: resolved bets at least", "PredictBOT",
          "A wallet is proven when it has at least this many resolved bets, the ROI below, and is not losing money this month.",
          lo=5, hi=1000),
    Field("predict_min_roi", 3, "float", "Proven: ROI at least (percent)", "PredictBOT", lo=-100, hi=1000),
    Field("predict_max_buys_day", 300, "int", "Ignore wallets buying more than (times a day)", "PredictBOT",
          "Wallets that buy thousands of times a day are trading bots or market makers: their buys say little about "
          "who wins. 0 = count every wallet.", lo=0, hi=100000),
    Field("predict_max_price", 0.85, "float", "Never bet above (price, 0-1)", "PredictBOT",
          "Near-certain outcomes pay little and one upset wipes out many wins.", lo=0.05, hi=0.99),
    Field("predict_min_price", 0.05, "float", "Never bet below (price, 0-1)", "PredictBOT", lo=0.01, hi=0.9),
    Field("predict_max_move", 0.05, "float", "Skip if the price ran up more than (0-1)", "PredictBOT",
          "0.05 = 5¢ above what the wallets paid on average: the edge is gone.", lo=0, hi=0.5),
    Field("predict_max_drop", 0.15, "float", "Skip if the price fell more than (0-1)", "PredictBOT",
          "0.15 = 15¢ below what the wallets paid: in-play that usually means the game turned against them. 0 = off.",
          lo=0, hi=1),
    Field("predict_max_per_event", 2, "int", "Most open bets on one event", "PredictBOT",
          "Markets of one event (every \"Bitcoin in December\" price line, both sides of a match) win or lose together. "
          "0 = no limit.", lo=0, hi=50),
    Field("predict_max_days", 30, "int", "Skip markets ending more than (days) away", "PredictBOT", "0 = no limit.", lo=0, hi=3650),
    Field("predict_follow_exit", True, "bool", "Sell when most of the bet's wallets have sold", "PredictBOT",
          "Every 5 minutes PredictBOT asks Polymarket what the wallets behind each open bet still hold. When more than "
          "half of them have sold (hold under a quarter of the most they were seen holding), it sells the whole bet "
          "at the price now, after a second check 45 s later. Off: every bet is held until the market ends."),
    Field("predict_telegram", True, "bool", "Telegram message for every PredictBOT bet", "PredictBOT"),
    Field("predict_interval_s", 60, "int", "Look every (seconds)", "PredictBOT",
          "The Whale Tracker reads the top wallets every 3 minutes; looking more often than that changes little.", lo=15, hi=3600),
    # --- Hyperliquid --------------------------------------------------------
    Field("hl_enabled", True, "bool", "Hyperliquid Whales (BTC, NEAR futures)", "Hyperliquid Whales",
          "Follows the most profitable Hyperliquid traders this month. Their positions are public, so the desk "
          "sees when one opens or adds to a big long or short."),
    Field("hl_coins", "BTC,NEAR", "str", "Coins to watch", "Hyperliquid Whales",
          "Hyperliquid tickers, comma separated (BTC, NEAR, ETH, SOL...)."),
    Field("hl_top_n", 40, "int", "Traders to follow (top by monthly profit)", "Hyperliquid Whales", lo=5, hi=100),
    Field("hl_min_account", 1000000, "int", "Only traders with an account of at least (USD)", "Hyperliquid Whales",
          "Skips small accounts that topped the board with one lucky trade.", lo=0),
    Field("hl_min_usd_btc", 1000000, "int", "Minimum new bet in BTC or ETH (USD)", "Hyperliquid Whales", lo=0),
    Field("hl_min_usd_other", 100000, "int", "Minimum new bet in other coins (USD)", "Hyperliquid Whales",
          "NEAR and other smaller coins: a tenth of the Bitcoin floor by default.", lo=0),
    Field("hl_min_wallets", 1, "int", "Traders needed for a signal", "Hyperliquid Whales",
          "1 = one big bet is enough; more traders on the same side score higher.", lo=1, hi=10),
    Field("hl_window_min", 60, "int", "Same-side window (minutes)", "Hyperliquid Whales", lo=1, hi=360),
    Field("hl_extra_wallets", "", "str", "Also follow these wallets", "Hyperliquid Whales",
          "Name=0xaddress pairs, comma separated (for example a trader you saw on Hyperdash)."),
    Field("hl_interval_s", 120, "int", "Poll every (seconds)", "Hyperliquid Whales", lo=30, hi=86400),
    Field("hl_api", "https://api.hyperliquid.xyz", "str", "Hyperliquid API base URL", "Hyperliquid Whales"),
    Field("hl_leaderboard_url", "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard", "str",
          "Hyperliquid leaderboard URL", "Hyperliquid Whales"),
    # --- Exchange flows -----------------------------------------------------
    Field("chain_enabled", True, "bool", "Exchange Flows (BTC, NEAR on chain)", "Exchange Flows",
          "Big transfers into an exchange wallet (usually to sell) or out of one (usually to hold)."),
    Field("btc_watch",
          "Binance cold=34xp4vRoCGJym3xR7yCVPFHoCNxv4Twseo, Binance=bc1qm34lsc65zpw79lxes69zkqmk6ee3ewf0j77s3h, "
          "Bitfinex cold=bc1qgdjqv0av3q56jvd82tkdjpy7gdp9ut8tlqmgrpmv24sq90ecnvqqjwvw97",
          "str", "Bitcoin exchange wallets", "Exchange Flows",
          "Name=address pairs, comma separated. The first word of the name is the exchange: moves between "
          "two wallets of the same exchange are ignored. Defaults are wallets widely attributed to Binance and Bitfinex."),
    Field("near_watch", "", "str", "NEAR exchange accounts", "Exchange Flows",
          "Name=account pairs, comma separated (for example Binance=<account id>). NearBlocks shows which accounts "
          "belong to exchanges on its account pages. Empty = NEAR flows off."),
    Field("chain_min_usd", 5000000, "int", "Minimum Bitcoin transfer (USD)", "Exchange Flows",
          "NEAR uses a tenth of this.", lo=0),
    Field("chain_interval_s", 600, "int", "Poll every (seconds)", "Exchange Flows",
          "NearBlocks' free plan allows 6 calls a minute.", lo=120, hi=86400),
    Field("mempool_api", "https://mempool.space/api", "str", "mempool API base URL", "Exchange Flows",
          "To use the mempool app on your own Umbrel instead, put its address here, e.g. http://umbrel.local:3006/api."),
    Field("nearblocks_api", "https://api.nearblocks.io", "str", "NearBlocks API base URL", "Exchange Flows"),
    Field("nearblocks_key", "", "secret", "NearBlocks API key (optional)", "Exchange Flows",
          "Not needed for the free plan."),
]


def _more_copybots() -> list[Field]:
    """CopyBot 2 and 3 have every CopyBot setting again under their own names (copy_pct -> copy2_pct), in their own
    group. Only how often to look and the number of bots are shared. A blank private key = CopyBot 1's account."""
    out = []
    for n in (2, 3):
        for f in FIELDS:
            if f.group != "CopyBot" or f.key in ("copy_bots", "copy_interval_s", "copy_price_interval_s"):
                continue
            head, _, tail = f.key.partition("_")
            text = f.help.replace("Settings > CopyBot", f"Settings > CopyBot {n}")
            if f.key == "polymarket_private_key":
                text = (f"Leave blank and CopyBot {n} trades from CopyBot 1's Polymarket account (the three fields below are then "
                        f"not used). Fill it in to give CopyBot {n} an account of its own. " + text)
            out.append(replace(f, key=f"{head}{n}_{tail}", group=f"CopyBot {n}", help=text,
                               label=f.label.replace("CopyBot on", f"CopyBot {n} on")))
    return out


FIELDS += _more_copybots()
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
        if not math.isfinite(v):
            raise ValueError(f"{f.key}: must be finite")
    else:
        if f.key == "claude_code_oauth_token":
            return clean_token(raw)
        if f.key == "telegram_bot_token":
            return clean_telegram_token(raw)
        if f.key == "telegram_chat_id":
            return clean_telegram_chat(raw)
        base = re.sub(r"^(copy|polymarket)[2-9]_", r"\1_", f.key)   # CopyBot 2 and 3 have the same settings under their own names
        if base in ("polymarket_private_key", "polymarket_wallet", "copy_wallets", "polymarket_relayer_key",
                    "polymarket_relayer_address"):
            from . import copytrade
            return {"polymarket_private_key": copytrade.clean_key, "polymarket_wallet": copytrade.clean_address,
                    "polymarket_relayer_key": copytrade.clean_relayer_key,
                    "polymarket_relayer_address": copytrade.clean_address,
                    "copy_wallets": copytrade.clean_follow}[base](raw)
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


# Обновление настроек отменяет устаревшие решения, даже если режим успели вернуть.
epochs = {1: 0, 2: 0, 3: 0}
decisions = dict(epochs)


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
    for key, value in todo:
        match = re.match(r"^(copy|polymarket)([23]?)_(.*)", key)
        if not match or get(key) == value:
            continue
        family, num, field = match.groups()
        targets = {int(num or 1)}
        if key == "copy_bots":
            targets = {i for i in (2, 3) if i > min(get(key), value or 1)}
        elif family == "polymarket" and not num:
            targets.update(i for i in (2, 3) if not get(f"polymarket{i}_private_key"))
        for n in targets:
            if family == "polymarket" or field in ("enabled", "mode", "wallets", "bots"):
                epochs[n] += 1
            if field not in ("telegram", "tell_skips", "price_interval_s", "interval_s"):
                decisions[n] += 1
    for key, v in todo:
        if v is None:
            db.run("DELETE FROM settings WHERE key=?", (key,))
        else:
            db.run(
                "INSERT INTO settings(key,value) VALUES(?,?) " "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(v)),
            )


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
