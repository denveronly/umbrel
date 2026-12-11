"""Who sits on which committee, from the public-domain unitedstates/congress-legislators dataset.

Used to give Claude the facts for one judgement: does a member who bought a stock sit on a
committee with jurisdiction over that company's business?
"""
from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from typing import Any

from . import config, db, net

BASE = "https://raw.githubusercontent.com/unitedstates/congress-legislators/gh-pages/"
FILES = ("legislators-current.json", "committees-current.json", "committee-membership-current.json")
MAX_AGE = 7 * 86400

_cache: dict[str, Any] = {}


def _dir() -> str:
    d = os.path.join(config.DATA_DIR, "cache")
    os.makedirs(d, exist_ok=True)
    return d


async def refresh(force: bool = False) -> None:
    stamp = db.kv_get("committees_ts", 0)
    have_all = all(os.path.exists(os.path.join(_dir(), f)) for f in FILES)
    if have_all and not force and time.time() - stamp < MAX_AGE:
        return
    for f in FILES:
        r = await net.get(BASE + f)
        json.loads(r.content)  # refuse to cache something that isn't JSON
        tmp = os.path.join(_dir(), f + ".tmp")
        with open(tmp, "wb") as fh:
            fh.write(r.content)
        os.replace(tmp, os.path.join(_dir(), f))
    db.kv_set("committees_ts", int(time.time()))
    _cache.clear()


def _load(name: str) -> Any:
    if name not in _cache:
        path = os.path.join(_dir(), name)
        if not os.path.exists(path):
            return None
        with open(path, "rb") as fh:
            _cache[name] = json.load(fh)
    return _cache[name]


def _norm(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = re.sub(r"\b(jr|sr|ii|iii|iv|hon|mr|mrs|ms|dr)\b\.?", " ", s.lower())
    return re.sub(r"[^a-z ]+", " ", s).strip()


def find_member(first: str | None, last: str | None, chamber: str, state: str | None = None) -> dict[str, Any] | None:
    """Match a filer to a sitting member. Returns None rather than guess when it is ambiguous."""
    people = _load("legislators-current.json")
    if not people or not last:
        return None
    want = "sen" if chamber == "senate" else "rep"
    last_n, first_n = _norm(last), _norm(first)
    state = (state or "")[:2].upper() or None
    hits = []
    for p in people:
        term = p["terms"][-1]
        if term.get("type") != want:
            continue
        names = {_norm(p["name"].get("last"))}
        full = _norm(p["name"].get("official_full"))
        if last_n not in names and not (last_n and full.endswith(last_n)):
            continue
        if state and term.get("state") != state:
            continue
        hits.append(p)
    if len(hits) > 1 and first_n:
        tok = first_n.split()[0] if first_n.split() else ""
        narrowed = [p for p in hits if tok and (
            _norm(p["name"].get("first")).startswith(tok[:3])
            or _norm(p["name"].get("nickname")).startswith(tok[:3])
            or tok in _norm(p["name"].get("official_full")).split())]
        hits = narrowed or hits
    if len(hits) != 1:
        return None
    p, term = hits[0], hits[0]["terms"][-1]
    return {"bioguide": p["id"]["bioguide"], "name": p["name"].get("official_full") or f"{first} {last}",
            "state": term.get("state"), "district": term.get("district"), "party": term.get("party")}


def committees_of(bioguide: str | None) -> list[dict[str, str]]:
    """Committees (and subcommittees) a member sits on, with the committee's stated jurisdiction."""
    membership, committees = _load("committee-membership-current.json"), _load("committees-current.json")
    if not bioguide or not membership or not committees:
        return []
    names: dict[str, dict[str, str]] = {}
    for c in committees:
        cid = c.get("thomas_id")
        names[cid] = {"name": c.get("name", cid), "jurisdiction": " ".join((c.get("jurisdiction") or "").split())[:400]}
        for s in c.get("subcommittees") or []:
            names[f"{cid}{s.get('thomas_id')}"] = {"name": f"{c.get('name', cid)} / {s.get('name')}", "jurisdiction": ""}
    out = []
    for cid, members in membership.items():
        for m in members:
            if m.get("bioguide") == bioguide:
                info = names.get(cid, {"name": cid, "jurisdiction": ""})
                item = {"name": info["name"]}
                if m.get("title"):
                    item["title"] = m["title"]
                if info["jurisdiction"]:
                    item["jurisdiction"] = info["jurisdiction"]
                out.append(item)
    return sorted(out, key=lambda x: x["name"])
