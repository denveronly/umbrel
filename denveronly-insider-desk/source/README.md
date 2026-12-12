# Insider Desk

Five small desks in one Docker container that read public filings and market
data around the clock, throw away almost all of it, and ping Discord about the
little that is left. The judgement calls are made by **Claude Code running
headless on your own Claude subscription**: no API key, no paid data feed.

| Desk | What it reads | What survives |
|---|---|---|
| **Form 4 Watch** | Every new SEC Form 4 (EDGAR, every 5 min) | Open-market cash purchases (code P) of $250K+. Grants, option exercises, gifts, sales, 10b5-1 plan trades and amendments are dropped. |
| **Congress Radar** | House Clerk and Senate eFD periodic transaction reports | Purchases with a ticker, at or above the size floor |
| **Whale Tracker** | The top 50 Polymarket wallets by profit | 3+ of them buying the same outcome inside 15 minutes |
| **Convergence** | Everything the three desks kept | A score out of 100. Below 80 it stays on the dashboard and nobody is pinged. |
| **Brief** | Signals at 80+ | A five-line Discord message: who, size, entry price, why, official link. Plus a daily digest. |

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
3. **Discord webhook.** In Discord: Server Settings → Integrations → Webhooks →
   New Webhook → Copy URL. Press **Test Discord**.

Without a token everything still works on rule-based scoring only. Without a
webhook signals are scored and shown but nothing is sent.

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

A lone purchase, however large, tops out around 50 to 60. Reaching 80 takes
convergence: several insiders, or an insider plus a member, or a member whose
committee oversees the company. That is the point of the threshold. Lower
`Alert threshold` in Settings if you want more pings.

If Claude judges a "purchase" to be noise (for example shares taken in an
offering) the signal is kept on the dashboard, marked, and never alerted.

## Liked signals

Press **👍 Like** on any signal to mark it positive. Every signal is indexed by who
made the move: the insider's SEC CIK, the member's bioguide id, or each Polymarket
wallet in a whale cluster. When the same insider, member or wallet shows up in a
later signal, it is linked back to the one you liked and marked "↻ repeat by a liked
insider/wallet" in the list.

The **Liked signals** card shows the result: how many you liked, how many came back
(the hit rate), how many later moves there were, and the price move since the liked
signal where a later public price exists (a later Form 4 purchase price for the same
ticker, or a later top-wallet trade on the same Polymarket outcome; Congress reports
carry no price). Later moves Claude called noise are not counted. Marks never change
the score or the alerts.

## Settings

Everything can be changed in the dashboard. Each setting can also be given as
an environment variable (upper-case name); a value saved in the dashboard wins.

| Variable | Default | Meaning |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | | Subscription token from `claude setup-token` |
| `CLAUDE_MODEL` | `sonnet` | Claude Code model alias or full name |
| `CLAUDE_DAILY_CAP` | `150` | Maximum Claude calls per UTC day |
| `AI_MODE` | `all` | `all`, `contenders` (only signals that could still reach the threshold) or `off` |
| `DISCORD_WEBHOOK_URL` | | Where alerts go |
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

Container-only variables: `DASH_PASSWORD` (basic-auth password for the
dashboard), `TZ`, `PORT` (default 8787), `DATA_DIR` (default `/data`).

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

- The token and webhook URL are stored in `/data/insider-desk.db` (file mode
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
