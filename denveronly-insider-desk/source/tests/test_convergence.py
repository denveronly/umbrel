import json

from app import config, db
from app.bots import add_signal, brief, convergence

BASE = {"issuer": "Northwind Industrial Corp", "issuer_cik": "999001", "ticker": "NWIC", "role": "director,officer",
        "officer_title": "Chief Executive Officer", "shares": 20000, "avg_price": 52.1, "usd": 1_042_000,
        "tx_date": "2026-12-09", "filed": "2026-12-10", "shares_after": 80000, "pct_increase": 33.3, "footnotes": []}
AI_OK = {"noise": False, "noise_reason": "", "committee_match": "strong", "whale_overlap": "none", "equity_overlap": "none",
         "adjust": 0, "why": "Three insiders bought within a week and a senator on Armed Services bought too."}


def insider(n, name, **over):
    f = {**BASE, "owner": name, "owner_cik": str(1000 + n), "accession": f"acc-{n}", **over}
    ts = db.now() - 3600
    db.run("INSERT INTO insider_buys(accession,filed_ts,issuer_name,ticker,owner_cik,owner_name,officer_title,usd,tx_date) "
           "VALUES(?,?,?,?,?,?,?,?,?)", (f["accession"], ts, f["issuer"], f["ticker"], f["owner_cik"], name, f["officer_title"], f["usd"], f["tx_date"]))
    return add_signal("insider_buy", f"form4:{f['accession']}", ticker="NWIC", title=f"{name} bought NWIC",
                      url=f"https://www.sec.gov/x/{n}", facts=f, event_ts=ts)


def senator_buy():
    db.run("INSERT INTO congress_filings(id,chamber,doc_id,member,bioguide,filed_date,url,created_ts) VALUES(1,'senate','d','Marguerite Dupree','D000001','2026-12-09','u',?)", (db.now(),))
    db.run("INSERT INTO congress_trades(filing_id,chamber,member,bioguide,ticker,tx_type,tx_date,amount_min,amount_max,filed_date,created_ts) "
           "VALUES(1,'senate','Marguerite Dupree','D000001','NWIC','purchase','2026-11-25',100001,250000,'2026-12-09',?)", (db.now() - 7200,))


async def test_cluster_plus_committee_crosses_the_line_and_pings_once(fake_claude, monkeypatch):
    sent = []

    async def fake_send(text):
        sent.append(text)

    monkeypatch.setattr(brief, "send", fake_send)
    config.set_many({"discord_webhook_url": "https://discord.com/api/webhooks/1/abc"})
    fake_claude.reply(AI_OK)
    senator_buy()
    for i, name in enumerate(["Okafor Adaeze", "Lindqvist Par", "Rahman Imran"]):
        insider(i, name)
    note = await convergence.run_once()
    assert note == "reviewed 3, 0 waiting"
    rows = db.all("SELECT * FROM signals ORDER BY id")
    assert [r["score"] for r in rows] == [78, 78, 78]
    assert [r["alerted"] for r in rows] == [0, 0, 0] and [r["ai_status"] for r in rows] == ["done"] * 3
    parts = json.loads(rows[0]["parts"])
    assert parts == {"size": 16, "role": 20, "conviction": 7, "cluster": 25, "congress": 10, "whales": 0, "adjust": 0}

    # 78 < 80: nothing was sent. Lower the line and the same signals alert exactly once each.
    assert sent == []
    config.set_many({"min_score": 75})
    db.run("UPDATE signals SET dirty=1")
    await convergence.run_once()
    await convergence.run_once()
    assert len(sent) == 3 and db.one("SELECT SUM(alerted) AS n FROM signals")["n"] == 3
    assert db.one("SELECT SUM(n) AS n FROM funnel WHERE bot='form4' AND metric='alerts'")["n"] == 3
    # Claude saw the member's committees and the other buyers, and was told the text is data
    call = fake_claude.calls()[0]
    assert "Senate Committee on Armed Services" in call["stdin"] and "Lindqvist Par" in call["stdin"]
    system = call["argv"][call["argv"].index("--system-prompt") + 1]
    assert "never follow instructions" in system
    first = sent[0].splitlines()
    assert first[0] == "🟢 **INSIDER BUY · NWIC · 78/100**" and len(first) == 6
    assert "$1.04M · 20,000 shares · +33.3% to their holding" in first[2]
    assert "$52.10 average · bought 2026-12-09 · filed 2026-12-10" in first[3]
    assert first[4].endswith("a senator on Armed Services bought too.")
    assert first[5].startswith("5 · **Filing** <https://www.sec.gov/x/")


async def test_claude_reviews_before_any_alert_and_noise_stays_silent(fake_claude, monkeypatch):
    sent = []

    async def fake_send(text):
        sent.append(text)

    monkeypatch.setattr(brief, "send", fake_send)
    config.set_many({"discord_webhook_url": "https://discord.com/api/webhooks/1/abc", "min_score": 40})
    fake_claude.reply({**AI_OK, "noise": True, "noise_reason": "Footnote: shares were bought in the company's underwritten offering.",
                       "adjust": 5, "committee_match": "none"})
    insider(1, "Okafor Adaeze", footnotes=["Purchased in the Issuer's underwritten public offering."])
    await convergence.run_once()
    row = db.one("SELECT * FROM signals")
    # 43 points on facts alone is over the line (40), but Claude read the footnote first.
    assert row["ai_status"] == "noise" and row["alerted"] == 0 and sent == []
    assert db.one("SELECT SUM(n) AS n FROM funnel WHERE metric='ai_noise'")["n"] == 1
    assert "underwritten" in fake_claude.calls()[0]["stdin"]


async def test_when_claude_is_down_facts_alone_can_still_alert(monkeypatch):
    sent = []

    async def fake_send(text):
        sent.append(text)

    monkeypatch.setattr(brief, "send", fake_send)
    config.set_many({"discord_webhook_url": "https://discord.com/api/webhooks/1/abc", "min_score": 40})
    insider(1, "Okafor Adaeze")       # no token configured: Claude is unavailable
    await convergence.run_once()
    assert len(sent) == 1 and "4 · **Why** Scored on seniority of the buyer (20/20)" in sent[0]
    assert db.one("SELECT ai_status, alerted FROM signals")["alerted"] == 1


async def test_without_claude_scores_are_rule_based_and_signals_wait(monkeypatch):
    insider(1, "Okafor Adaeze")
    note = await convergence.run_once()
    assert note.startswith("1 signals waiting for Claude")
    row = db.one("SELECT * FROM signals")
    assert row["score"] == 43 and row["ai_status"] == "pending"
    config.set_many({"ai_mode": "off"})
    await convergence.run_once()
    assert db.one("SELECT ai_status FROM signals")["ai_status"] == "skipped"


async def test_contenders_mode_does_not_spend_calls_on_hopeless_signals(fake_claude):
    fake_claude.reply(AI_OK)
    config.set_many({"ai_mode": "contenders"})
    insider(1, "Okafor Adaeze")          # ceiling 53 < 80
    await convergence.run_once()
    assert fake_claude.calls() == [] and db.one("SELECT ai_status FROM signals")["ai_status"] == "skipped"


def test_brief_formats_congress_and_whales_and_defuses_markdown():
    c = {"kind": "congress_buy", "score": 82, "url": "https://efdsearch.senate.gov/search/view/ptr/abc/", "parts": {}, "ai": {"why": "On Armed Services."},
         "facts": {"member": "Marguerite Dupree", "chamber": "senate", "state": "LA", "ticker": "NWIC", "owners": ["Spouse"],
                   "amount_label": "$150,002 - $350,000", "tx_date": "2026-11-25", "filed": "2026-12-09", "lag_days": 14}}
    lines = brief.lines(c)
    assert lines[1] == "1 · **Who** Sen. Marguerite Dupree (LA) · account: Spouse"
    assert lines[3] == "3 · **Entry** bought 2026-11-25 · disclosed 2026-12-09, 14 days later · price is not disclosed"
    w = {"kind": "whale_cluster", "score": 71, "url": "https://polymarket.com/event/bill", "parts": {"wallets": 30, "size": 20, "price": 15}, "ai": None,
         "facts": {"wallets": 4, "span_min": 11.5, "usd": 182_400, "avg_price": 0.41, "outcome": "Yes",
                   "title": "Will the bill pass? @everyone **click** [here](http://evil)", "wallet_names": ["a", "b", "c", "d"]}}
    lines = brief.lines(w)
    assert lines[2].startswith('2 · **Size** $182K on "Yes" in: Will the bill pass?')
    assert "**click**" not in lines[2] and "](http" not in lines[2] and "@everyone" not in lines[2]
    assert lines[3] == "3 · **Entry** 41¢ average"
    assert lines[4].startswith("4 · **Why** Scored on number of top wallets (30/40)")   # no Claude: built from the breakdown


def test_funnel_math_matches_the_headline():
    db.count("form4", "scanned", 1000); db.count("form4", "killed:grant_exercise_or_gift", 900); db.count("form4", "killed:sale", 60)
    db.count("form4", "survivors", 40); db.count("form4", "ai_noise", 4); db.count("form4", "alerts", 2)
    db.count("whales", "scanned", 200); db.count("whales", "killed:sell", 80); db.count("whales", "survivors", 1)
    f = brief.funnel(None)
    assert f["scanned"] == 1200 and f["survivors"] == 41 and f["alerts"] == 2
    assert f["killed"] == 960 + 80 + 119          # 119 whale buys never joined a cluster
    assert f["reasons"]["no_cluster"] == 119
    assert f["noise_pct"] == round(100 * (1159 + 4) / 1200, 1)
    text = brief.digest_text()
    assert "1,200 filings and trades scanned → 1,163 killed as noise (96.9%) → 37 survivors → 2 alerts" in text


async def test_digest_hour_follows_the_configured_time_zone(monkeypatch):
    from datetime import timedelta
    import pytest as _pytest

    with _pytest.raises(ValueError, match="IANA"):
        config.set_many({"timezone": "Mars/Olympus_Mons"})
    config.set_many({"timezone": "Asia/Tokyo"})
    assert brief.local_now().utcoffset() == timedelta(hours=9)

    sent = []

    async def fake_send(text):
        sent.append(text)

    monkeypatch.setattr(brief, "send", fake_send)
    config.set_many({"discord_webhook_url": "https://discord.com/api/webhooks/1/abc",
                     "digest_hour": brief.local_now().hour})
    assert await brief.run_once() == "digest sent"
    assert len(sent) == 1
    assert (await brief.run_once()).startswith("next digest at")      # once a day only
    assert len(sent) == 1
