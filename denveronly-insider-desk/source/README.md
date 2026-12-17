> **Local build 1.18.0** — See RELEASE_RU.md before deployment. Historical notes below describe older releases.

# Insider Desk

Small desks in one Docker container that read public filings and market
data around the clock, throw away almost all of it, and ping you on Telegram
about the little that is left. The judgement calls are made by **Claude Code running
headless on your own Claude subscription**: no API key, no paid data feed.

| Desk | What it reads | What survives |
|---|---|---|
| **Form 4 Watch** | Every new SEC Form 4 (EDGAR, every 5 min) | Open-market cash purchases (code P) of $250K+. Grants, option exercises, gifts, sales, 10b5-1 plan trades and amendments are dropped. |
| **Congress Radar** | House Clerk and Senate eFD periodic transaction reports | Purchases with a ticker, at or above the size floor |
| **Whale Tracker** | The top 50 Polymarket wallets by profit | 3+ of them buying the same outcome inside 15 minutes |
| **Hyperliquid Whales** | Open positions of the top 40 Hyperliquid futures traders by monthly profit (plus wallets you add) | A new or bigger BTC long or short of $1M+, or $100K+ in NEAR and other coins |
| **Exchange Flows** | Exchange wallets you list: Bitcoin via mempool.space (or your own Umbrel mempool app), NEAR via NearBlocks | One transfer into or out of an exchange of $5M+ in BTC, $500K+ in NEAR |
| **Convergence** | Everything the other desks kept | A score out of 100. Below 80 it stays on the dashboard and nobody is pinged. |
| **Brief** | Signals at 80+ | A five-line Telegram message: who, size, entry price, why, official link. Plus a daily digest. |
| **Results** | Every signal, later | Green light if it was right, red if it was wrong (see below). |

The dashboard shows the whole funnel (scanned → killed → survivors → alerts),
why things were killed, every surviving signal with its score breakdown, and
what Claude said about it.

## Read this first

- **It is an alerting and research tool. It never places a trade.**
- **These filings are late by design.** A Form 4 is due two business days after
  the trade. A congressional report is due up to 45 days after. By the time
  anything here pings, the market has usually seen it. Academic work on
  insider purchases finds at best a modest edge over months, not a multiple
  overnight.
  Screenshots of "$100 into $864 by morning" are marketing, not a result this
  or any filing monitor will reproduce.
- Nothing here is financial advice. Check every alert against the linked filing.

## How Claude is used

Plain Python does the polling, parsing and hard filtering, so no Claude usage
is spent on the 95%+ that is obviously noise. Claude is asked only where
reading comprehension matters:

- Is this "purchase" really one? (footnotes: offerings, private placements,
  plan trades the checkbox missed)
- Does the member's committee have jurisdiction over this company?
- Does a prediction-market cluster relate to a company with recent filings?
- Transcribing House PTR PDFs (including scanned ones) into rows.
- The one-sentence "why" in the brief.

Claude answers with a fixed JSON schema of enums, and each enum maps to fixed
points, so it cannot invent a score. It runs with no tools at all (one
exception: the Read tool, confined to a temp folder holding a single scanned
PDF). Filing text is passed as data and the prompts tell it to ignore
instructions found inside filings.

Calls are made with `claude -p` using the `CLAUDE_CODE_OAUTH_TOKEN` from
`claude setup-token`. The app removes `ANTHROPIC_API_KEY` and friends from the
child process so nothing can fall through to API billing. A daily call cap
(default 150) protects your subscription limits; when Claude is unavailable the
desks keep collecting and reviews resume later. Use your own subscription for
your own instance.

## Install on Umbrel

### From the app store (normal way)

This app lives in the `denveronly/umbrel` community app store. In Umbrel open
App Store → ⋯ → Community App Stores, add `https://github.com/denveronly/umbrel`
if it is not there yet, and install **Insider Desk**. It opens on port 60088
behind Umbrel's own login.

The image `ghcr.io/denveronly/insider-desk` is built by GitHub Actions
(`.github/workflows/insider-desk-image.yml`) from this `source` folder whenever
it changes on `main`. The first time the image is published, open the package
on GitHub and set its visibility to **public**, otherwise Umbrel cannot pull it.

Releasing a new version: bump `source/VERSION` and `__version__` in
`source/app/__init__.py`, wait for the image build, then update the image tag in
`../docker-compose.yml` and `version` in `../umbrel-app.yml`.

### Standalone (without the app store)

Runs beside your Umbrel apps as a plain Docker container, built on the box:

```sh
ssh umbrel@umbrel.local
git clone https://github.com/denveronly/umbrel && cd umbrel/denveronly-insider-desk/source
cp .env.example .env          # optional; settings can be made in the dashboard instead
sudo docker compose up -d --build
```

Open `http://umbrel.local:8791`. This route has no Umbrel login in front of it,
so set `DASH_PASSWORD` in `.env` if other people share your network. Settings,
history and the token live in `./data`; keep that folder when you update.

## Login

Every page and API route needs a sign-in (`/login`, user `admin` and the password chosen
at install). Change the user name and password in Settings > Login; only a salted scrypt
hash is stored, and changing it signs out every other browser. Sessions last 30 days
(HttpOnly cookie). Ten wrong passwords in five minutes pause logins for the rest of those
five minutes. Set `DESK_LOGIN=off` to turn the portal off (for example behind another login).
Locked out? Delete the `login` row from the `kv` table in `data/insider-desk.db` to go back to the
install password.

## First run (three things)

Open the dashboard and click **Settings**. The checklist at the top of the page
shows what is still missing.

1. **Claude subscription token.** In a terminal where Claude Code is installed
   run `claude setup-token`. It is a shell command: typing it inside a Claude
   chat does nothing. No such machine? The app's own container has it:
   `sudo docker exec -it -u 1000 denveronly-insider-desk_app_1 claude setup-token`.
   Open the link it prints, approve, and paste the token it shows (it starts
   with `sk-ant-oat01-`) into Settings. On a narrow terminal the token wraps
   over several lines; select all of it, the app removes the line breaks. It
   is valid for a year. Press **Test Claude**.
2. **SEC contact e-mail.** The SEC requires automated clients to identify
   themselves. The address is sent only to sec.gov, in the User-Agent header.
3. **Telegram bot.** In Telegram, open @BotFather, send `/newbot`, pick a name,
   and paste the token it gives you into Settings. Leave the chat id blank,
   press **Test Telegram**, then send your bot any message within 25 seconds:
   the app finds the chat, saves its id and sends a test. If it says it got no
   message, it names the bot it listened as (check it is the bot you wrote to).
   You can also type the chat id yourself: message @userinfobot in Telegram and
   paste the Id it replies with. A bot that already feeds another app (webhook
   or another poller) can't be shared: make a new one for Insider Desk.

Without a token everything still works on rule-based scoring only. Without a
Telegram bot signals are scored and shown but nothing is sent.

## The score

Every signal starts from facts, then Claude can add the parts only it can judge.

**Insider buy** (Form 4): size 25 · seniority of the buyer 20 · conviction
(how much it grew their holding) 10 · other insiders buying the same stock 25 ·
a member of Congress buying it too 10 · related whale activity 5 · Claude's
adjustment −15 to +5.

**Congress buy**: size 25 · how fresh the disclosure is 15 · committee
jurisdiction 25 · other members buying 20 · insiders buying 10 · related whale
activity 5.

**Whale cluster**: number of wallets 40 · dollars 25 · entry price (cheap
outcomes score higher than near-certain ones) 15 · link to a listed company
with recent filings 15 · Claude's adjustment −15 to +5.

Every kind also gets **★ Liked before +5** (shown in yellow) when you liked an
earlier move by the same insider, member or wallet. The total is capped at 100.

A lone purchase, however large, tops out around 50 to 60. Reaching 80 takes
convergence: several insiders, or an insider plus a member, or a member whose
committee oversees the company. That is the point of the threshold. Lower
`Alert threshold` in Settings if you want more pings.

If Claude judges a "purchase" to be noise (for example shares taken in an
offering) the signal is kept on the dashboard, marked, and never alerted.

## Wallet track record

Every wallet in a whale cluster's **Who** row is a button: it opens that wallet's
Polymarket track record. **🔎 Wallets** in the top bar looks up any wallet by its
0x address or Polymarket name, or lists the wallets the Whale Tracker follows.

The record is built from the wallet's public positions (Polymarket Data API) and
cached for 15 minutes: resolved bets, win rate, profit and ROI, the last 30 days,
the same split by kind of market (esports, sports, politics, economy, crypto,
culture; guessed from market titles), the last 20 results, biggest win and loss,
open bets, and how this desk's own whale signals with the wallet turned out. When
opened from a signal, the kind of market of that signal is highlighted, so a
politics whale betting on Counter-Strike stands out. A bet counts as resolved when
it was sold or redeemed or its market settled; unredeemed losers count as losses.

## CopyBot: auto-copy a wallet (real money, off by default)

Pick a Polymarket wallet (🔎 Wallets, then **Copy this wallet**) and the Copy desk copies its
new buys and its mid-game sells with your own Polymarket account, about 10 to 30 seconds after
the whale (that is how quickly trades show up on Polymarket's public feed).

* **More than one CopyBot**: "＋ Add a CopyBot" on the CopyBot tab (or Settings > CopyBot > Number of CopyBots, up to 3)
  adds CopyBot 2 and 3, each with a tab of its own. Every CopyBot has its own wallets to copy, its own settings (size,
  limits, dry run or live, on or off), its own balance, graph, trades and "sold by you" list, and its own kill switch.
  A new one starts switched off, in dry run. It trades from CopyBot 1's Polymarket account until you give it a
  private key of its own in its settings; two CopyBots on one account share the cash but each sells only what it
  bought itself. "Copy this wallet" on a wallet's profile asks which CopyBot the wallet goes to. Lowering the number
  stops the extra CopyBots and keeps their trades. How often to look for trades and re-read prices is shared.
* **Size**: by default 0.01% of everything the whale has in the outcome, rounded up to whole dollars ($1.7M
  becomes $170, $170K becomes $17, $17K becomes $2). A whale often builds a bet in many pieces: each of its buys
  tops yours up to that percent, so the pieces add up (a $168 piece of a $74K bet makes yours $8, not $1). The
  whale's total comes from Polymarket's list of its positions, so pieces bought before you added the wallet count
  once it buys again; if that list does not answer, the pieces the bot saw are added up. Change the percent, or
  switch to a fixed amount per buy, in Settings > CopyBot. Every buy in the list says how its size was worked
  out, and every buy that was not copied (too late, too small, sold by you) says why.
* **Speed**: every 10 seconds (Settings > CopyBot) the bot asks Polymarket for the trades of all copied wallets at the
  same moment. Polymarket's network keeps the answer to each address for 5 minutes, so every question carries a
  number of its own and gets the list as it is now (until 1.12.2 the bot was often handed a list minutes old, and
  the same went for the prices of open bets). All CopyBots act side by side: CopyBot 2 does not wait for CopyBot 1. Prices, the check whether a
  whale left, the balance and Telegram messages are done beside the looking, never between two looks. A buy that
  Polymarket shows later than 2 minutes after it was made is not bought and is listed as "too late", with who was
  late: "Polymarket's feed listed it late" (the bot looked after the trade and it was not there yet) or "the bot's
  own look came late". **Still copy a late buy if the price has not moved** (a tick, off by default) buys it anyway,
  up to 10 minutes late, when the price now is still inside the whale's price plus your worst-price setting; in
  dry run it is booked at the price now, not the whale's.
* **Double dollar rule** (a tick in Settings > CopyBot, off by default): when the whale has bought the same outcome
  more than 4 times after the game started, your bet gets $1 on top of the percent; more than 6 times, $2; more
  than 8 times, $3. Buys within the same minute count as one. Percent sizing only, inside the per-bet and daily
  limits, and only in markets that have a game start time.
* **Balance, profit, ROI**: the CopyBot tab shows a balance, the profit so far, ROI on the money bet and a
  graph of the balance over time. In dry run the balance is pretend money you set (default $100, "Start dry
  run over" resets it); in live mode it is your real Polymarket cash plus the bot's open bets. Open bets count
  at the current Polymarket price, re-read every 10 seconds; a market that ends pays $1 a share or nothing.
* **Results per wallet**: every wallet under "Wallets being copied" shows the profit and ROI of the bets copied from
  it, and opens (▸) to bets won, money bet, trades copied and skipped, and its latest bets. These are your results
  from copying it, not the wallet's own.
* **Who is behind a position**: every open position opens (▸) to the copied wallet that entered it: its average
  entry price, size and time, what it has sold, and what the bet has made or lost for it at the current price.
* **Is the whale still in**: once a minute CopyBot reads what each copied wallet holds. A position the wallet no
  longer holds is marked "whale is out"; the opened position says how many shares the wallet has now.
* **Getting out with the whale**, whatever way it leaves:
  * a sell is followed however late it shows up, and is tried again if handling it broke (a buy is tried once only);
  * you are sold down to the share of its stake the whale still has, so a sale that was too small, failed or missed
    is made up for by the next one;
  * the whale buying the other side of a market you hold from it counts as the whale selling: yours is sold by the
    same share instead of both sides being held;
  * if the wallet no longer holds a position and no sale of it was copied (missed or failed sale, shares merged, moved
    or paid out), yours is sold at the current price. This needs Polymarket to say so twice, a fresh price, 5 minutes
    since your last buy there, and an undecided market; switch it off with "Sell when the copied wallet no longer
    holds the position";
  * a wallet you remove is still watched for sells until the positions copied from it are closed.
* **Sells**: when the whale sells part of a position, the bot sells the same share of what *it*
  bought for you. It never touches positions you opened yourself.
* **Sell by hand**: every open position has a **Sell** button. The first click reads the price again and shows what
  the sale brings and its profit or loss; the second click sells all of that position, at the latest price in dry run
  or with a real market order in live mode. If the price fell by more than your slippage setting since you confirmed,
  nothing is sold and it says so. CopyBot will not buy that outcome again, even if the whale buys more ("Allow again"
  in the list under the positions undoes that); the other outcome of the same market can still be copied. Selling a winner moves its profit from "open bets" to "closed"; the
  total does not change.
  **↻ Refresh** re-reads the prices at once.
* **Safety**: off and in dry-run mode by default (dry run estimates fills from public CLOB depth and fees);
  per-bet and daily caps; never buys above 95¢; skips markets that end more than 30 days away; never pays more than the whale's price plus 3¢
  (unfilled remainder is cancelled); trades older than 2 minutes are not chased (unless you tick that they may be while the price holds); a Telegram
  message for every copied or failed trade; **Stop all copying** on the CopyBot tab; it switches
  itself off after 3 order failures in a row.
* **Live mode** needs your Polymarket private key (64 hex characters; email accounts export it at reveal.magic.link/polymarket) and wallet address in Settings. A Relayer API key from Polymarket is optional and does not replace the private key. They are kept
  only in this app's database on your Umbrel and used only to sign orders, through Polymarket's
  official SDK. Use an account that holds only what you are willing to let the bot spend.
* **💵 Switch to real money** on each CopyBot's tab (1.14.0) reads the real Polymarket balance first (refused, and the
  bot stays in dry run, when it can't be read) and starts the balance graph afresh from it; **Back to dry run** returns.
  **▶ Start** turns a bot on in whichever mode it is in. Each CopyBot is dry or live on its own.
* Press **Test connection** before going live: it asks Polymarket whether your connection may
  trade and shows your cash balance. Polymarket blocks some countries and regions, and some
  internet providers block Polymarket (Ukraine has since January 2026).

## PredictBOT: bet only where proven wallets agree

Copying one wallet copies its ups and downs. PredictBOT (its own tab) waits until several **proven** wallets buy the
same outcome within a few hours, scores that outcome out of 100 and bets only above a threshold. Dry run (pretend
money) by default.

* **Real money** (1.14.0): **💵 Switch to real money** on the tab reads the Polymarket balance of the account chosen in
  Settings > PredictBOT (a CopyBot's account, shared with that CopyBot) and starts a new graph from it. Live bets are
  market orders that never pay more than the price plus the run-up limit, in whole dollars, kept in their own ledger
  apart from the dry run. A market whose order failed is left alone for 3 hours; 3 failed orders in a row switch
  PredictBOT off, and the tab says why. Price limits are sent in whole cents (1.14.1: Polymarket refused
  limits like 30.1¢ with "must conform to tick size 0.01", which switched PredictBOT off on its first live night). Won markets must be claimed on polymarket.com (the app only books the payout).

* **Proven wallet**: at least 30 resolved bets, ROI of 5% or more, and not losing money this month (from the Wallet
  Ranker on the Polymarket tab). All adjustable in Settings > PredictBOT.
* **Score**: agreement 35 (how many proven wallets; each one on the other side costs 10), their record 25, how big they
  bet next to their usual bet 15, bought before the start or in-play 10, a fresh wallet with few bets putting $5K+ on
  the same side 5, price not run up since they bought 10. Each scored outcome opens (▸) to show the parts and reasons.
* **Bet**: 2% of the dry-run balance at the threshold score, up to 4% at 100, at most $50, paying 1¢ over the price
  shown, held until the market ends. Skipped when the price ran more than 5¢ above what the wallets paid, above 85¢ or
  under 5¢, ending more than 30 days away, or after the balance fell 5% in the day (daily loss stop, UTC).
* **Backtest**: the Wallet Ranker keeps the resolved bets it reads; the tab replays the last 60 days with your rule and
  a grid of others ("Use this rule" switches to one). A rough guide: the wallets are today's top list, Polymarket does
  not say when a wallet bought (each bet counts at the wallets' average price plus 2¢), and a wallet's record only uses
  bets that ended at least a day earlier.
* **Wallets** (since 1.13.1): besides the Whale Tracker's top 50, PredictBOT rates the top wallets of 12 leaderboards
  (week, month, all time; overall, sports, politics, crypto) and reads the buys of the proven ones itself. A wallet
  that still holds the same outcome counts toward agreement too, as long as at least one proven wallet bought it in
  the window. Proven by default: 20+ resolved bets and ROI 3%+ (1.13.0 had 30 and 5%, which left 7 wallets and no overlap).
* The backtest runs in a separate process and the Ranker writes each wallet's bets in one go (1.13.2): in 1.13.1 both
  ran inside the web server and froze the page while a few hundred wallets were rated.
* Wallets that buy more than 300 times a day (trading bots, market makers) count neither for nor against an outcome
  (Settings > PredictBOT). 1.13.3 also fixed the wider pool's buys being misread on older installs, so they never counted.
* At most 2 open bets per event (every "Bitcoin in December" price line wins or loses together), and no bet when the
  price fell more than 15¢ below what the wallets paid (in-play, the game has likely turned). Both in Settings (1.13.4).
* **Follows the wallets out** (1.15.0): every 5 minutes PredictBOT asks Polymarket what the wallets behind each open
  bet still hold. When more than half of them have sold (hold under a quarter of the most they were seen holding), it
  sells the whole bet at the price now, after a second check 45 s later; in live a real sale no lower than the price
  minus the run-up limit. Not in the first 10 minutes after the bet, not when the price is under 2¢ or over 98¢, and
  nothing is sold when any of the wallets can't be read. Bets placed before 1.15.0 are followed too. Settings >
  PredictBOT, "Sell when most of the bet's wallets have sold" (on by default).
* **Your own bets** (1.16.0): the Decision column says bet or skip (the reason shows on hover and in the opened row).
  **Bet…** on a skipped outcome opens a small form: your amount, at the price now (live: a real order, two clicks).
  It is linked to that outcome's wallets, so it is sold when most of them sell, like PredictBOT's own bets.
* Needs the Whale Tracker (its feed of the top wallets' buys) and the Wallet Ranker switched on.

## Liked signals

Press **👍 Like** on any signal to mark it positive. Every signal is indexed by who
made the move: the insider's SEC CIK, the member's bioguide id, or each Polymarket
wallet in a whale cluster. When the same insider, member or wallet shows up in a
later signal, it is linked back to the one you liked: the new signal gets a yellow
**★ Liked before** badge, a yellow row worth +5 points in its score breakdown, a
note naming the signal you liked, and a "Liked before" line in its Telegram alert.

The **Liked signals** card shows the result: how many you liked, how many came back
(the hit rate), how many later moves there were, and the price move since the liked
signal where a later public price exists (a later Form 4 purchase price for the same
ticker, or a later top-wallet trade on the same Polymarket outcome; Congress reports
carry no price). Later moves Claude called noise are not counted. Liking or unliking
re-scores the later moves within a minute; Claude never sees your likes.

## Results: was the signal right?

The **Results** desk checks every signal after the fact and puts a light on it:
**green** if it was right, **red** if it was wrong, **no light** while it is still open.

- **Insider and Congress buys** are judged on price after `Judge stock signals after`
  days (30 by default). The entry is the close of the first trading day that ended
  after the filing became public (a Form 4's filing time; Congress reports give
  only a date, so the next close). The exit is the close that many days later.
  Right means the stock was higher. Closes are split- and dividend-adjusted daily
  prices from Yahoo Finance's public chart endpoint (unofficial; if it stops
  answering the desk shows an error and simply tries again an hour later).
- **Whale clusters** are judged when the Polymarket market resolves: right if the
  outcome the wallets bought won.
- **Hyperliquid bets and exchange flows** are judged `Judge crypto signals after` hours
  later (72 by default) on Hyperliquid's hourly closes: a long, or coins taken off an
  exchange, is right if the coin rose; a short, or coins sent to an exchange, if it fell.
- Signals with no ticker, no price history or a 50-50 resolution get no light.

The Signals card shows the track record: the share that were right overall and for
signals at or above the alert line. The daily digest includes it too.

## Crypto desks

**Hyperliquid Whales.** Hyperliquid runs on its own chain, so every account's positions are
public. The desk downloads the leaderboard every 12 hours, follows the most profitable traders
with an account of $1M+, and reads their positions every two minutes. The positions a trader
already held when first seen are the baseline; after that, opening, adding to or flipping a
position in a watched coin above the floor is a move. Moves on the same coin and side inside an
hour form one signal, scored on how many traders (30), the dollars (25, NEAR on a tenth of the
Bitcoin steps), the best trader's rank (25) and exchange flows pointing the same way (15).

**Exchange Flows.** Exchange wallets aren't labelled on chain, so the desk watches the wallets in
Settings (`Name=address`, comma separated; the first word of the name is the exchange). The
Bitcoin defaults are wallets widely attributed to Binance and Bitfinex; NEAR has none by default,
add the accounts you trust. Transfers between two wallets of the same exchange are ignored. Scored
on size (40), other big transfers the same way that day (25) and Hyperliquid whales betting the
same way (30). A lone flow tops out around 45, so it pings only when something agrees with it.

## Settings

Everything can be changed in the dashboard. Each setting can also be given as
an environment variable (upper-case name); a value saved in the dashboard wins.

| Variable | Default | Meaning |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | | Subscription token from `claude setup-token` |
| `CLAUDE_MODEL` | `sonnet` | Claude Code model alias or full name |
| `CLAUDE_DAILY_CAP` | `150` | Maximum Claude calls per UTC day |
| `AI_MODE` | `all` | `all`, `contenders` (only signals that could still reach the threshold) or `off` |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | | Where alerts go (bot token from @BotFather; Test Telegram finds the chat id) |
| `RESULT_DAYS` | `30` | Days after which a stock signal is judged right or wrong |
| `MIN_SCORE` | `80` | Alert threshold |
| `DIGEST_ENABLED` / `DIGEST_HOUR` / `TIMEZONE` | `true` / `7` / container TZ | Daily digest |
| `SEC_CONTACT` | | Contact e-mail for EDGAR's User-Agent rule |
| `FORM4_MIN_USD` | `250000` | Minimum open-market purchase |
| `FORM4_INTERVAL_S` / `FORM4_MAX_PAGES` | `300` / `5` | Polling |
| `CONGRESS_ENABLED` / `SENATE_ENABLED` | `true` / `true` | House and Senate separately |
| `CONGRESS_MIN_USD` | `15001` | Low end of the disclosed range |
| `CONGRESS_INTERVAL_S` / `CONGRESS_BACKFILL_DAYS` | `900` / `3` | Polling, first-run look-back |
| `WHALE_TOP_N` / `WHALE_PERIOD` | `50` / `MONTH` | Which wallets to follow |
| `WHALE_MIN_WALLETS` / `WHALE_WINDOW_MIN` | `3` / `15` | What counts as a cluster |
| `WHALE_MIN_USD` / `WHALE_MAX_PRICE` | `1000` / `0.95` | Ignore dust and near-certain outcomes |
| `WHALE_EXCLUDE_REGEX` | `(?i)\bup or down\b` | Skip short-fuse coin-flip markets |
| `WHALES_INTERVAL_S` / `POLYMARKET_API` | `180` / `https://data-api.polymarket.com` | Polling, API base |

Container-only variables: `DESK_LOGIN` (`off` turns the login portal off),
`DASH_PASSWORD` (extra basic-auth password for the dashboard), `TZ`, `PORT` (default 8787), `DATA_DIR` (default `/data`).

## Known limits

- **Senate eFD** sits behind a bot wall that often refuses automated clients.
  The desk identifies itself honestly, does not try to get around the wall, and
  backs off (30 minutes doubling to 12 hours) when refused. Expect the Senate
  side to be patchy; the House side does not have this problem. Switch it off
  with `SENATE_ENABLED=false` if it only produces warnings. The eFD site's use
  agreement restricts commercial use of the data.
- **Polymarket's Data API** has been moving from v1 to v2. The desk tries v2,
  falls back to v1 and accepts both field spellings, but if the leaderboard or
  trades shape changes again the Whale Tracker will report an error on the
  dashboard rather than guess.
- **House PTRs are PDFs.** Text PDFs are read with `pdftotext` and transcribed
  by Claude; scanned ones are read by Claude directly. Hand-written filings can
  be misread, so the brief always links the original.
- Congressional amounts are ranges by law and no price is disclosed.
- The daily cap counts calls, not tokens. The dashboard header shows how many
  were used today; switch `AI_MODE` to `contenders` to spend fewer.

## Security notes

- The Claude token and Telegram bot token are stored in `/data/insider-desk.db` (file mode
  600, container user uid 1000) and are never returned by the API; the
  dashboard shows only the last four characters.
- The container runs as an unprivileged user and needs no extra capabilities.
- Changing settings requires a custom request header that browsers do not send
  cross-site, so another web page open in your browser cannot reconfigure the app.
- Treat the dashboard as private: use Umbrel's login (app store install) or
  `DASH_PASSWORD` (standalone), and do not expose the port to the internet.

## Development

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q

# run the dashboard locally without the desks polling
DATA_DIR=./data DESK_NO_BOTS=1 uvicorn app.main:app --port 8787
```

Layout: `app/bots/` holds one module per desk, `app/llm.py` is the only place
that talks to Claude, `app/scoring.py` is the rubric, `app/web/index.html` is
the dashboard. The Claude Code version is pinned in the `Dockerfile`; run the
**Test Claude** button after bumping it.
