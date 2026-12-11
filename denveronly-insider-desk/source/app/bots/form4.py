"""FORM 4 WATCH: every Form 4 as SEC EDGAR publishes it, keeping only real open-market cash buys.

A Form 4 is filed for every insider transaction: option exercises, tax withholding, gifts,
stock grants, planned sales. Almost none of it is an insider choosing to spend their own
money. The one that is: transaction code P (open-market or private purchase), acquired,
outside a 10b5-1 plan, above a size that matters. Everything else is killed here, in code,
before any model is involved.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from defusedxml import ElementTree as ET

from .. import config, db, net
from . import add_signal, norm_ticker

NAME = "form4"
FEED = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4&owner=only"
        "&count=100&start={start}&output=atom")
ATOM = "{http://www.w3.org/2005/Atom}"


@dataclass
class Entry:
    accession: str
    form: str
    index_url: str
    updated: str

    @property
    def txt_url(self) -> str:
        return re.sub(r"-index\.html?$", ".txt", self.index_url)


@dataclass
class Tx:
    code: str
    acquired: bool
    shares: float
    price: float
    date: str
    security: str
    shares_after: float | None
    direct: bool
    footnote_ids: list[str] = field(default_factory=list)


@dataclass
class Form4:
    doc_type: str
    issuer_cik: str
    issuer_name: str
    ticker: str
    owners: list[dict[str, Any]]
    plan_10b5_1: bool
    txs: list[Tx]
    footnotes: dict[str, str]
    remarks: str


def parse_feed(xml: str) -> list[Entry]:
    root = ET.fromstring(xml)
    out: dict[str, Entry] = {}
    for e in root.iter(f"{ATOM}entry"):
        ident = e.findtext(f"{ATOM}id") or ""
        m = re.search(r"accession-number=([\d-]+)", ident)
        link = e.find(f"{ATOM}link")
        cat = e.find(f"{ATOM}category")
        if not m or link is None:
            continue
        # Each filing is listed once per party (issuer, each reporting owner): keep one.
        out.setdefault(m.group(1), Entry(
            accession=m.group(1), form=(cat.get("term") if cat is not None else "") or "",
            index_url=link.get("href") or "", updated=e.findtext(f"{ATOM}updated") or ""))
    return list(out.values())


def extract_ownership_xml(submission: str) -> str | None:
    """Pull the ownership document out of an EDGAR full-text submission (.txt)."""
    for m in re.finditer(r"<XML>\s*(.*?)\s*</XML>", submission, re.S | re.I):
        if "<ownershipDocument" in m.group(1):
            return m.group(1)
    if "<ownershipDocument" in submission:  # already bare XML
        start = submission.find("<?xml")
        return submission[start if start >= 0 else submission.find("<ownershipDocument"):]
    return None


def _txt(node, path: str) -> str:
    v = node.findtext(path) if node is not None else None
    return (v or "").strip()


def _num(node, path: str) -> float | None:
    s = _txt(node, path).replace(",", "").replace("$", "")
    try:
        return float(s)
    except ValueError:
        return None


def _flag(node, path: str) -> bool:
    return _txt(node, path).lower() in ("1", "true")


def parse_form4(xml: str) -> Form4:
    root = ET.fromstring(xml)
    owners = []
    for o in root.findall("reportingOwner"):
        rel = o.find("reportingOwnerRelationship")
        roles = [name for name, tag in (("director", "isDirector"), ("officer", "isOfficer"),
                                        ("ten_percent", "isTenPercentOwner"), ("other", "isOther"))
                 if _flag(rel, tag)]
        owners.append({
            "cik": _txt(o, "reportingOwnerId/rptOwnerCik"),
            "name": _txt(o, "reportingOwnerId/rptOwnerName"),
            "roles": roles,
            "title": _txt(rel, "officerTitle") or _txt(rel, "otherText"),
        })
    txs = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        txs.append(Tx(
            code=_txt(t, "transactionCoding/transactionCode").upper(),
            acquired=_txt(t, "transactionAmounts/transactionAcquiredDisposedCode/value").upper() == "A",
            shares=_num(t, "transactionAmounts/transactionShares/value") or 0.0,
            price=_num(t, "transactionAmounts/transactionPricePerShare/value") or 0.0,
            date=_txt(t, "transactionDate/value")[:10],
            security=_txt(t, "securityTitle/value"),
            shares_after=_num(t, "postTransactionAmounts/sharesOwnedFollowingTransaction/value"),
            direct=_txt(t, "ownershipNature/directOrIndirectOwnership/value").upper() != "I",
            footnote_ids=[f.get("id") for f in t.iter("footnoteId") if f.get("id")],
        ))
    return Form4(
        doc_type=_txt(root, "documentType"),
        issuer_cik=_txt(root, "issuer/issuerCik").lstrip("0"),
        issuer_name=_txt(root, "issuer/issuerName"),
        ticker=norm_ticker(_txt(root, "issuer/issuerTradingSymbol")) or "",
        owners=owners,
        plan_10b5_1=_flag(root, "aff10b5One"),
        txs=txs,
        footnotes={f.get("id"): " ".join((f.text or "").split()) for f in root.findall("footnotes/footnote")},
        remarks=" ".join(_txt(root, "remarks").split()),
    )


def evaluate(f: Form4, min_usd: float) -> tuple[str | None, dict[str, Any]]:
    """(kill_reason, facts). kill_reason is None for a keeper."""
    if f.doc_type and f.doc_type != "4":
        return "amendment", {}
    buys = [t for t in f.txs if t.code == "P" and t.acquired and t.shares > 0]
    if not buys:
        codes = {t.code for t in f.txs}
        if not f.txs:
            return "derivative_or_holdings_only", {}
        if codes & {"S"}:
            return "sale", {}
        if codes & {"A", "M", "F", "G", "X", "C"}:
            return "grant_exercise_or_gift", {}
        return "no_open_market_buy", {}
    if f.plan_10b5_1:
        return "10b5_1_plan", {}
    shares = sum(t.shares for t in buys)
    usd = sum(t.shares * t.price for t in buys)
    if usd <= 0:
        return "no_price_reported", {}
    if usd < min_usd:
        return "below_minimum", {}

    # How much did this grow the insider's own position? Use the largest post-trade
    # holding line among the buys (per ownership form) as the "after" figure.
    after = max((t.shares_after for t in buys if t.shares_after), default=None)
    pct = None
    if after:
        before = after - shares
        pct = 100.0 if before <= 0 else round(shares / before * 100, 1)
    owner = f.owners[0] if f.owners else {"cik": "", "name": "Unknown", "roles": [], "title": ""}
    roles = sorted({r for o in f.owners for r in o["roles"]})
    note_ids = {i for t in buys for i in t.footnote_ids}
    notes = [f.footnotes[i] for i in sorted(note_ids) if i in f.footnotes]
    if f.remarks:
        notes.append(f"Remarks: {f.remarks}")
    return None, {
        "issuer": f.issuer_name, "issuer_cik": f.issuer_cik, "ticker": f.ticker or None,
        "owner": " / ".join(o["name"] for o in f.owners) or "Unknown", "owner_cik": owner["cik"],
        "role": ",".join(roles), "officer_title": next((o["title"] for o in f.owners if o["title"]), ""),
        "shares": round(shares, 2), "avg_price": round(usd / shares, 4), "usd": round(usd, 2),
        "tx_date": max(t.date for t in buys), "first_tx_date": min(t.date for t in buys),
        "n_trades": len(buys), "shares_after": after, "pct_increase": pct,
        "indirect": not all(t.direct for t in buys),
        "security": buys[0].security, "footnotes": notes[:8],
    }


def _ts(iso: str) -> int:
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except ValueError:
        return db.now()


async def run_once() -> str | None:
    contact = str(config.get("sec_contact")).strip()
    if not contact:
        return "waiting: add your SEC contact e-mail in Settings (EDGAR rejects anonymous clients)"
    headers = {"User-Agent": f"InsiderDesk {contact}", "Accept-Encoding": "gzip, deflate"}
    min_usd = float(config.get("form4_min_usd"))
    first_run = not db.has_seen_any(NAME)
    pages = 1 if first_run else int(config.get("form4_max_pages"))

    found: dict[str, Entry] = {}  # a filing can straddle two pages: key by accession
    for page in range(pages):
        r = await net.get(FEED.format(start=page * 100), headers=headers)
        entries = parse_feed(r.text)
        new = [e for e in entries if not db.is_seen(NAME, e.accession)]
        for e in new:
            found.setdefault(e.accession, e)
        if len(new) < len(entries) or len(entries) < 40:
            break  # reached filings we already processed
    fresh = list(found.values())

    kept = 0
    for e in reversed(fresh):  # oldest first
        if e.form not in ("4", "4/A"):
            db.mark_seen(NAME, e.accession)
            continue
        try:
            r = await net.get(e.txt_url, headers=headers)
            xml = extract_ownership_xml(r.text)
            if not xml:
                raise ValueError("no ownership document in submission")
            form = parse_form4(xml)
            reason, facts = evaluate(form, min_usd)
        except net.Blocked:
            raise
        except Exception as ex:  # one bad filing must not stop the scan
            db.mark_seen(NAME, e.accession)
            db.count(NAME, "scanned")
            db.count(NAME, "killed:unreadable")
            db.log(NAME, f"{e.accession}: {type(ex).__name__}: {ex}", "warn")
            continue
        db.mark_seen(NAME, e.accession)
        db.count(NAME, "scanned")
        if reason:
            db.count(NAME, f"killed:{reason}")
            continue
        kept += 1
        db.count(NAME, "survivors")
        facts.update(accession=e.accession, filed=e.updated[:10])
        filed_ts = _ts(e.updated)
        db.run(
            "INSERT OR IGNORE INTO insider_buys(accession,filed_ts,issuer_cik,issuer_name,ticker,owner_cik,"
            "owner_name,role,officer_title,shares,avg_price,usd,tx_date,shares_after,pct_increase,footnotes,url) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (e.accession, filed_ts, facts["issuer_cik"], facts["issuer"], facts["ticker"], facts["owner_cik"],
             facts["owner"], facts["role"], facts["officer_title"], facts["shares"], facts["avg_price"],
             facts["usd"], facts["tx_date"], facts["shares_after"], facts["pct_increase"],
             json.dumps(facts["footnotes"]), e.index_url))
        add_signal("insider_buy", f"form4:{e.accession}", ticker=facts["ticker"],
                   title=f"{facts['owner']} bought ${facts['usd']:,.0f} of {facts['ticker'] or facts['issuer']}",
                   url=e.index_url, facts=facts, event_ts=filed_ts)
        db.log(NAME, f"KEPT {facts['ticker'] or facts['issuer']}: {facts['owner']} "
                     f"${facts['usd']:,.0f} @ {facts['avg_price']:.2f}")
    return f"{len(fresh)} new filings, {kept} open-market buys kept"
