from app.bots import form4
from conftest import fixture


def keep(name, min_usd=250_000):
    xml = form4.extract_ownership_xml(fixture(name))
    return form4.evaluate(form4.parse_form4(xml), min_usd)


def test_feed_lists_each_filing_once():
    entries = form4.parse_feed(fixture("edgar_atom.xml"))
    assert [e.accession for e in entries] == ["0001234567-26-000123", "0001234567-26-000124", "0001234567-26-000125"]
    assert [e.form for e in entries] == ["4", "4", "4/A"]
    assert entries[0].txt_url == "https://www.sec.gov/Archives/edgar/data/1888001/000123456726000123/0001234567-26-000123.txt"


def test_ceo_open_market_buy_is_kept_with_exact_numbers():
    reason, f = keep("form4_buy.txt")
    assert reason is None
    assert f["ticker"] == "NWIC" and f["owner"] == "Okafor Adaeze"
    assert f["officer_title"] == "Chief Executive Officer" and f["role"] == "director,officer"
    assert f["shares"] == 20000
    assert f["usd"] == 12000 * 52.00 + 8000 * 52.25 == 1_042_000
    assert f["avg_price"] == 52.1
    assert f["tx_date"] == "2026-12-09" and f["first_tx_date"] == "2026-12-08"
    assert f["shares_after"] == 80000 and f["pct_increase"] == round(20000 / 60000 * 100, 1)
    assert "weighted average" in f["footnotes"][0]


def test_noise_is_killed_with_a_reason():
    assert keep("form4_grant.xml")[0] == "grant_exercise_or_gift"
    assert keep("form4_sale.xml")[0] == "sale"
    assert keep("form4_small.xml")[0] == "below_minimum"      # $41,100
    assert keep("form4_plan.xml")[0] == "10b5_1_plan"
    assert keep("form4_amend.xml")[0] == "amendment"


def test_threshold_is_configurable_and_new_position_is_100_percent():
    reason, f = keep("form4_director_buy.xml", min_usd=400_000)
    assert reason is None and f["usd"] == 411_000
    assert f["pct_increase"] == 100.0  # owned nothing before
    assert keep("form4_director_buy.xml", min_usd=500_000)[0] == "below_minimum"


async def test_run_once_end_to_end(monkeypatch):
    """Feed -> fetch each filing -> filter -> store, with the network replaced by fixtures."""
    from app import config, db, net
    config.set_many({"sec_contact": "ops@example.org"})
    seen_headers = []

    class R:
        def __init__(self, text): self.text = text

    async def fake_get(url, headers=None, **kw):
        seen_headers.append(headers)
        if "getcurrent" in url:
            return R(fixture("edgar_atom.xml"))
        if "000123.txt" in url:
            return R(fixture("form4_buy.txt"))
        if "000124.txt" in url:
            return R(fixture("form4_grant.xml"))
        return R(fixture("form4_amend.xml"))

    monkeypatch.setattr(net, "get", fake_get)
    note = await form4.run_once()
    assert note == "3 new filings, 1 open-market buys kept"
    assert all(h["User-Agent"] == "InsiderDesk ops@example.org" for h in seen_headers)
    sig = db.one("SELECT * FROM signals")
    assert sig["kind"] == "insider_buy" and sig["ticker"] == "NWIC" and sig["ref"] == "form4:0001234567-26-000123"
    counts = {r["metric"]: r["n"] for r in db.all("SELECT metric, SUM(n) AS n FROM funnel WHERE bot=\'form4\' GROUP BY metric")}
    assert counts == {"scanned": 3, "survivors": 1, "killed:grant_exercise_or_gift": 1, "killed:amendment": 1}
    # second pass: nothing new, nothing double counted
    assert (await form4.run_once()).startswith("0 new filings")
    assert db.one("SELECT COUNT(*) AS n FROM signals")["n"] == 1


async def test_waits_for_contact_instead_of_hitting_sec_anonymously(monkeypatch):
    from app import net

    async def boom(*a, **k):
        raise AssertionError("must not call the network without a contact")

    monkeypatch.setattr(net, "get", boom)
    assert (await form4.run_once()).startswith("waiting")
