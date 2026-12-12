import json
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app import config, db, marks, net
from app.bots import add_signal, brief, convergence, results

NY = ZoneInfo("America/New_York")
DAY = 86400


def ny(d: date, hh: int, mm: int = 0) -> int:
    return int(datetime.combine(d, time(hh, mm), NY).timestamp())


def chart(points: list[tuple[date, float]]) -> dict:
    """A v8 chart response: bars stamped at the 09:30 New York open."""
    return {"chart": {"result": [{"timestamp": [ny(d, 9, 30) for d, _ in points],
                                  "indicators": {"quote": [{"close": [p * 2 for _, p in points]}],
                                                 "adjclose": [{"adjclose": [p for _, p in points]}]}}], "error": None}}


def weekdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_daily_closes_prefer_adjusted_and_skip_gaps():
    days = weekdays(date(2026, 11, 2), 3)
    payload = chart([(days[0], 10.0), (days[1], 11.0), (days[2], 12.0)])
    payload["chart"]["result"][0]["indicators"]["adjclose"][0]["adjclose"][1] = None
    assert results.daily_closes(payload) == [(days[0], 10.0), (days[2], 12.0)]
    assert results.daily_closes({"chart": {"result": None, "error": {"code": "Not Found"}}}) == []


def test_entry_is_the_first_close_after_the_filing_was_public():
    days = weekdays(date(2026, 11, 2), 40)   # Mon 2 Nov onwards
    closes = [(d, 100.0 + i) for i, d in enumerate(days)]
    # filed during market hours on Monday: Monday's close counts
    v = results.judge_stock(closes, ny(days[0], 11), 30)
    assert v["entry_date"] == "2026-11-02" and v["entry"] == 100.0
    assert v["exit_date"] == "2026-12-02" and v["result"] == "right" and v["move_pct"] > 0
    # filed after the close: Tuesday's close is the first you could get
    assert results.judge_stock(closes, ny(days[0], 17, 30), 30)["entry_date"] == "2026-11-03"
    # falling price is wrong
    down = [(d, 100.0 - i) for i, d in enumerate(days)]
    assert results.judge_stock(down, ny(days[0], 11), 30)["result"] == "wrong"
    # exit day not reached yet
    assert results.judge_stock(closes[:10], ny(days[0], 11), 30) is None


def test_congress_reports_count_from_the_end_of_the_filing_day():
    ts = results.public_ts("congress_buy", {"filed": "2026-11-02"}, 0)
    assert datetime.fromtimestamp(ts, NY).strftime("%Y-%m-%d %H:%M") == "2026-11-02 23:59"
    assert results.public_ts("insider_buy", {"filed": "2026-11-02"}, 12345) == 12345
    assert results.yahoo_symbol("BRK.B") == "BRK-B"


def test_whale_resolution():
    assert results.winning_index({"status": "resolved", "payouts": [1000000, 0]}) == 0
    assert results.winning_index({"status": "resolved", "payouts": ["0", "1000000"]}) == 1
    assert results.winning_index({"status": "resolved", "payouts": [500000, 500000]}) is None
    assert results.winning_index({"status": "proposed", "payouts": [1000000, 0]}) is None
    assert results.outcome_index({"outcome_index": 1, "outcome": "Yes"}) == 1
    assert results.outcome_index({"outcome": "No"}) == 1 and results.outcome_index({"outcome": "Trump"}) is None


class R:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


async def test_the_desk_judges_stocks_and_whales(monkeypatch):
    start = date.today() - timedelta(days=60)
    days = weekdays(start, 60)
    filed = ny(days[0], 11)
    up = add_signal("insider_buy", "form4:a", ticker="NWIC", title="CEO bought NWIC", url="https://sec.gov/a",
                    facts={"owner_cik": "1", "filed": days[0].isoformat()}, event_ts=filed)
    down = add_signal("congress_buy", "congress:b", ticker="BRK.B", title="Rep. X bought BRK.B", url="https://h/b",
                      facts={"bioguide": "X1", "filed": days[0].isoformat()}, event_ts=filed)
    gone = add_signal("insider_buy", "form4:c", ticker="GONE", title="bought GONE", url="https://sec.gov/c",
                      facts={"owner_cik": "2"}, event_ts=filed)
    fresh = add_signal("insider_buy", "form4:d", ticker="NWIC", title="new", url="https://sec.gov/d",
                       facts={"owner_cik": "3"}, event_ts=db.now() - DAY)
    won = add_signal("whale_cluster", "whale:1", ticker=None, title="won", url="https://polymarket.com",
                     facts={"condition_id": "0xAA", "outcome": "No", "outcome_index": 1, "wallet_usd": {}}, event_ts=filed)
    lost = add_signal("whale_cluster", "whale:2", ticker=None, title="lost", url="https://polymarket.com",
                      facts={"condition_id": "0xbb", "outcome": "Yes", "wallet_usd": {}}, event_ts=filed)
    open_ = add_signal("whale_cluster", "whale:3", ticker=None, title="open", url="https://polymarket.com",
                       facts={"condition_id": "0xcc", "outcome": "Yes", "wallet_usd": {}}, event_ts=filed)
    seen = []

    async def fake_get(url, **kw):
        seen.append((url, kw.get("params"), kw.get("headers")))
        if "NWIC" in url:
            return R(chart([(d, 50.0 + i) for i, d in enumerate(days)]))
        if "BRK-B" in url:
            return R(chart([(d, 400.0 - i) for i, d in enumerate(days)]))
        if "GONE" in url:
            raise net.HttpError(404, url, '{"chart":{"error":{"code":"Not Found"}}}')
        if url.endswith("/v2/resolutions"):
            assert kw["params"]["condition"] == "0xAA,0xbb,0xcc"
            return R({"data": [{"condition_id": "0xaa", "status": "resolved", "payouts": [0, 1000000]},
                               {"condition_id": "0xbb", "status": "resolved", "payouts": [0, 1000000]},
                               {"condition_id": "0xcc", "status": "proposed", "payouts": None}]})
        raise AssertionError(url)

    monkeypatch.setattr(net, "get", fake_get)
    note = await results.run_once()
    assert note == "stocks: 2 judged; whales: 2 resolved; crypto: 0 judged"
    got = {r["id"]: r for r in db.all("SELECT id, result, result_detail FROM signals")}
    assert got[up]["result"] == "right" and got[down]["result"] == "wrong" and got[gone]["result"] == "na"
    assert got[fresh]["result"] == "pending" and got[open_]["result"] == "pending"
    assert got[won]["result"] == "right" and got[lost]["result"] == "wrong"
    d = json.loads(got[up]["result_detail"])
    assert d["entry_date"] == days[0].isoformat() and d["days"] == 30 and d["move_pct"] > 0
    # Congress: date only, so the entry is the next day's close
    assert json.loads(got[down]["result_detail"])["entry_date"] == days[1].isoformat()
    assert all("Mozilla" in h["User-Agent"] for u, p, h in seen if "yahoo" in u)

    s = results.summary(80)
    assert s["all"] == {"right": 2, "wrong": 2, "pending": 2, "hit_rate": 50}
    # nothing is asked twice in a row
    seen.clear()
    assert await results.run_once() == "stocks: 0 judged; whales: 0 resolved; crypto: 0 judged" and seen == []
    assert "Track record: 50% right" in brief.digest_text()


async def test_liked_before_adds_five_names_the_like_and_reaches_the_alert(fake_claude, monkeypatch):
    sent = []

    async def fake_send(text, button=None):
        sent.append(text)

    monkeypatch.setattr(brief, "send_html", fake_send)
    config.set_many({"ai_mode": "off", "telegram_bot_token": "123456789:AAE" + "x" * 32, "telegram_chat_id": "1"})
    first = add_signal("insider_buy", "form4:1", ticker="NWIC", title="Jane Doe bought NWIC", url="https://sec.gov/1",
                       facts={"owner": "Jane Doe", "owner_cik": "0001234", "usd": 300000, "role": "director"},
                       event_ts=db.now() - 20 * DAY)
    later = add_signal("insider_buy", "form4:2", ticker="ACME", title="Jane Doe bought ACME", url="https://sec.gov/2",
                       facts={"owner": "Jane Doe", "owner_cik": "1234", "usd": 300000, "role": "director"},
                       event_ts=db.now() - DAY)
    other = add_signal("insider_buy", "form4:3", ticker="ACME", title="John Roe bought ACME", url="https://sec.gov/3",
                       facts={"owner": "John Roe", "owner_cik": "999", "usd": 300000, "role": "director"},
                       event_ts=db.now() - DAY)
    await convergence.run_once()
    score = lambda i: db.one("SELECT score, parts FROM signals WHERE id=?", (i,))  # noqa: E731
    before = score(later)["score"]
    assert json.loads(score(later)["parts"])["liked"] == 0

    assert marks.mark(first)
    await convergence.run_once()
    assert json.loads(score(later)["parts"])["liked"] == 5 and score(later)["score"] == before + 5
    assert json.loads(score(other)["parts"])["liked"] == 0 and json.loads(score(first)["parts"])["liked"] == 0
    sig = dict(db.one("SELECT * FROM signals WHERE id=?", (later,)))
    assert brief.lines(sig)[-1].startswith("⭐ **Liked before** you liked an earlier move by this insider")

    # crossing the line because of the like sends the alert, with the Liked before line in it
    config.set_many({"min_score": before + 5})
    db.run("UPDATE signals SET dirty=1 WHERE id=?", (later,))
    await convergence.run_once()
    assert len(sent) == 1 and "Liked before" in sent[0]

    marks.unmark(first)
    await convergence.run_once()
    assert json.loads(score(later)["parts"])["liked"] == 0
