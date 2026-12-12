import json

from app import committees, config, db
from app.bots import congress
from conftest import fixture


def test_amounts_and_dates():
    assert congress.parse_amount("$1,001 - $15,000") == (1001, 15000)
    assert congress.parse_amount("$1,000,001 - $5,000,000") == (1_000_001, 5_000_000)
    assert congress.parse_amount("Over $50,000,000") == (50_000_001, None)
    assert congress.parse_amount("--") == (None, None)
    assert congress.iso_date("12/9/2026") == "2026-12-09"
    assert congress.iso_date("2026-12-09") == "2026-12-09"
    assert congress.iso_date("n/a") is None


def test_house_index_keeps_only_ptrs():
    rows = congress.parse_house_index(fixture("house_index.xml", "rb"))
    assert [(r["doc_id"], r["last"], r["state_dst"], r["filed"]) for r in rows] == [
        ("20031122", "Castellanos", "TX23", "2026-12-09"), ("20029001", "Brandt", "WA07", "2026-03-02")]


def test_senate_search_rows():
    rows = congress.parse_senate_search(json.loads(fixture("senate_search.json")))
    assert len(rows) == 2
    assert rows[0] == {"first": "Marguerite", "last": "Dupree", "paper": False, "filed": "2026-12-09",
                       "path": "/search/view/ptr/4f1c2a9e-7b1d-4c55-9d0e-0a6f1b2c3d4e/",
                       "doc_id": "4f1c2a9e-7b1d-4c55-9d0e-0a6f1b2c3d4e"}
    assert rows[1]["paper"] is True


def test_senate_ptr_table():
    rows = congress.parse_senate_ptr(fixture("senate_ptr.html"))
    assert len(rows) == 5
    assert rows[0] == {"owner": "Spouse", "asset": "Northwind Industrial Corp", "ticker": "NWIC", "asset_type": "stock",
                       "tx_type": "purchase", "tx_date": "2026-11-24", "amount_min": 100001, "amount_max": 250000,
                       "description": "--"}
    assert [r["tx_type"] for r in rows] == ["purchase", "purchase", "sale", "purchase", "purchase"]


def test_member_matching_refuses_to_guess():
    assert committees.find_member("Marguerite", "Dupree", "senate")["bioguide"] == "D000001"
    assert committees.find_member("Rafael", "Castellanos", "house", "TX")["bioguide"] == "C000002"
    assert committees.find_member("Rafael", "Castellanos", "house")["bioguide"] == "C000002"   # first name settles it
    assert committees.find_member("A.", "Smith", "house", "NY") is None                         # Ann or Andrew: ambiguous
    assert committees.find_member("Nobody", "Here", "senate") is None
    names = [c["name"] for c in committees.committees_of("D000001")]
    assert names == ["Senate Committee on Armed Services", "Senate Committee on Armed Services / Seapower"]
    assert "common defense" in committees.committees_of("D000001")[0]["jurisdiction"]


def test_ingest_makes_signals_only_for_real_stock_purchases():
    filing = congress._new_filing("senate", "abc", "Marguerite", "Dupree", "", "2026-12-09",
                                  "https://efdsearch.senate.gov/search/view/ptr/abc/")
    assert filing["bioguide"] == "D000001" and filing["state"] == "LA"
    made = congress.ingest(filing, congress.parse_senate_ptr(fixture("senate_ptr.html")))
    assert made == 1
    sig = db.one("SELECT * FROM signals")
    f = json.loads(sig["facts"])
    assert sig["ticker"] == "NWIC" and sig["kind"] == "congress_buy"
    # two purchase rows of the same ticker are combined; the range ends are summed
    assert (f["amount_min"], f["amount_max"], f["n_trades"]) == (150002, 350000, 2)
    assert f["amount_label"] == "$150,002 - $350,000"
    assert f["tx_date"] == "2026-11-25" and f["lag_days"] == 14 and f["owners"] == ["Spouse"]
    counts = {r["metric"]: r["n"] for r in db.all("SELECT metric, SUM(n) AS n FROM funnel WHERE bot=\'congress\' GROUP BY metric")}
    assert counts == {"scanned": 5, "survivors": 2, "killed:sale_or_exchange": 1,
                      "killed:not_a_listed_security": 1, "killed:below_minimum": 1}
    assert db.one("SELECT COUNT(*) AS n FROM congress_trades")["n"] == 5  # every row is still stored
    assert db.one("SELECT ticker FROM congress_trades WHERE asset LIKE 'Berkshire%'")["ticker"] == "BRK.B"


async def test_house_report_is_read_by_claude(fake_claude, monkeypatch):
    from app import net
    fake_claude.reply({"readable": True, "transactions": [
        {"owner": "Self", "asset": "Northwind Industrial Corp", "ticker": "NWIC", "asset_type": "stock",
         "tx_type": "purchase", "tx_date": "2026-12-01", "amount_min": 15001, "amount_max": 50000, "description": None}]})

    class R:
        content = b"%PDF-1.4 fake"
        status_code = 200
        headers = {}

    async def fake_get(url, **kw):
        return R()

    async def fake_text(path):
        return "Filing ID #20031122 PERIODIC TRANSACTION REPORT\n" + "Northwind Industrial Corp (NWIC) [ST] P 12/01/2026 12/05/2026 $15,001 - $50,000\n" * 5

    monkeypatch.setattr(net, "get", fake_get)
    monkeypatch.setattr(congress, "_pdf_text", fake_text)
    congress._new_filing("house", "20031122", "Rafael", "Castellanos", "TX", "2026-12-09", "https://x/20031122.pdf")
    assert await congress._process_house() == 1
    assert db.one("SELECT status FROM congress_filings")["status"] == "parsed"
    sig = db.one("SELECT * FROM signals")
    assert sig["ticker"] == "NWIC" and json.loads(sig["facts"])["lag_days"] == 8
    call = fake_claude.calls()[0]
    assert "<report>" in call["stdin"] and "PERIODIC TRANSACTION REPORT" in call["stdin"]


async def test_house_reports_wait_when_claude_is_not_connected(monkeypatch):
    congress._new_filing("house", "20031122", "Rafael", "Castellanos", "TX", "2026-12-09", "https://x/20031122.pdf")
    assert await congress._process_house() == 0
    assert db.one("SELECT status, attempts FROM congress_filings")["status"] == "pending"


def test_senate_pause_is_lifted_by_a_new_version(monkeypatch):
    from app import db
    db.kv_set("senate_blocked_until", db.now() + 3600)
    db.kv_set("senate_blocked_version", congress.__version__)
    assert congress.senate_paused()
    monkeypatch.setattr(congress, "__version__", "9.9.9")
    assert not congress.senate_paused()


async def test_senate_requests_look_like_a_browser(monkeypatch):
    from app import net
    seen = []

    async def fake_request(method, url, *, cli=None, **kw):
        seen.append(cli.headers["User-Agent"])
        raise net.Blocked(403, url, "stop here")
    monkeypatch.setattr(net, "request", fake_request)
    await congress._poll_senate()
    assert seen and seen[0].startswith("Mozilla/5.0") and congress.senate_paused()
