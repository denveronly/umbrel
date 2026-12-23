"""«Загальна економіка»: дохід усіх об'єктів («База» + «Офіс») по компаніях-отримувачах, їхні витрати й заробіток.

Дохід — ті самі суми, що у вкладці «Економіка» кожного об'єкта (economics.month_totals), згруповані за компанією.
Компанії в кожному об'єкті свої: однакові зводимо в одну секцію за ЄДРПОУ, а якщо його немає — за назвою.
Витрати (зарплата, податки…) вносяться вручну по місяцях і лежать у базі «База» (company_expenses).
"""
import math
import re
from datetime import date

from flask import Blueprint, abort, flash, g, make_response, redirect, render_template, request, url_for

import auth
import calc
import economics
import i18n
from audit import log
from banks import party_key
from db import MAIN_SITE, SITES, current_site, get_db, using_site
from i18n import _

bp = Blueprint("economics_all", __name__)

CATEGORIES = ("Зарплата", "Податки", "Електроенергія", "Вода", "Вивіз сміття", "Охорона", "Ремонт", "Обслуговування", "Банк")
UTIL_COOKIE = "overall_util"


def rent_sites():
    """Об'єкти з орендарями (без «Дому» і «Страхолісся»)."""
    return [s for s, v in SITES.items() if v.get("kind") != "home"]


def allowed():
    """Зведення показує всі об'єкти одразу, тож потрібен доступ до кожного з них."""
    return auth.can("economics") and all(auth.site_ok(s) for s in rent_sites())


def has_expenses(company_id):
    """Чи є витрати в компанії поточного об'єкта (видаляти її не можна: id дістанеться новій)."""
    site = current_site()
    with using_site(MAIN_SITE):
        return get_db().execute("SELECT 1 FROM company_expenses WHERE site=? AND company_id=? LIMIT 1",
                                (site, company_id)).fetchone() is not None


# ---------------- секції ----------------

class Groups:
    """Секції: компанії всіх об'єктів, зведені за ЄДРПОУ / назвою."""

    def __init__(self):
        self.items, self.by_ref = [], {}

    def add(self, site, c):
        code, key = re.sub(r"\D", "", c["edrpou"] or ""), party_key(c["name"])
        grp = next((x for x in self.items if code and code in x["codes"]), None) or \
            next((x for x in self.items if key and key in x["keys"] and not (code and x["codes"])), None)
        if not grp:
            grp = self._new(c["name"])
        grp["refs"].append(f"{site}:{c['id']}")
        grp["keys"].add(key)
        grp["codes"].update({code} if code else ())
        grp["active"] = grp["active"] or bool(c["active"])
        self.by_ref[(site, c["id"])] = grp

    def _new(self, name):
        grp = {"name": name, "refs": [], "keys": set(), "codes": set(), "active": False, "none": False}
        self.items.append(grp)
        return grp

    def find(self, site, cid, name=None):
        """Секція компанії; видалена компанія — за збереженою назвою; без компанії — «Компания не указана»."""
        if (site, cid) in self.by_ref:
            return self.by_ref[(site, cid)]
        if name:
            key = party_key(name)
            grp = next((x for x in self.items if key in x["keys"]), None)
            if not grp:
                grp = self._new(name)
                grp["keys"].add(key)
            return grp
        grp = next((x for x in self.items if x["none"]), None)
        if not grp:
            grp = self._new(_("Компания не указана"))
            grp["none"] = True
        return grp


def _load_groups():
    groups = Groups()
    for site in rent_sites():
        with using_site(site):
            for c in get_db().execute("SELECT id, name, edrpou, active FROM companies ORDER BY id").fetchall():
                groups.add(site, c)
    return groups


def collect(periods, cur, with_util=True):
    """Дохід, витрати й заробіток кожної секції по місяцях."""
    groups = _load_groups()
    cells = {}                                       # (id секції, місяць) -> суми
    estimated = set()

    def cell(grp, p):
        return cells.setdefault((id(grp), p), {"income": 0.0, "rent": 0.0, "util": 0.0, "vat": 0.0, "expense": 0.0,
                                               "sites": {}, "expenses": []})
    for site in rent_sites():
        with using_site(site):
            for p in periods:
                t = economics.month_totals(p, cur, detail=True)
                if t["estimated"]:
                    estimated.add(p)
                for it in t["items"]:
                    c = cell(groups.find(site, it["company_id"], it["company_name"]), p)
                    amount = it["total"] if with_util else it["rent"]
                    c["income"] += amount
                    c["rent"] += it["rent"]
                    c["util"] += it["util"]
                    c["vat"] += it["vat"] if with_util else it["rent_vat"]
                    c["sites"][site] = c["sites"].get(site, 0) + amount
    with using_site(MAIN_SITE):
        rows = get_db().execute("SELECT * FROM company_expenses WHERE period BETWEEN ? AND ? ORDER BY id",
                                (periods[0], periods[-1])).fetchall()
    for r in rows:
        if r["period"] in periods:
            c = cell(groups.find(r["site"], r["company_id"], r["company_name"]), r["period"])
            c["expense"] += r["amount"]
            c["expenses"].append(dict(r))
    out = []
    for grp in groups.items:
        months = [cell(grp, p) for p in periods]
        if not (grp["active"] or any(m["income"] or m["expense"] for m in months)):
            continue
        for m in months:
            for k in ("income", "rent", "util", "vat", "expense"):
                m[k] = calc.r2(m[k])
            m["profit"] = calc.r2(m["income"] - m["expense"])
        out.append({**grp, "months": months})
    out.sort(key=lambda x: (x["none"], party_key(x["name"])))
    return out, estimated


def change(now, before):
    """Зміна до попереднього місяця: (різниця, %); % немає, якщо один із місяців збитковий або порожній."""
    return calc.r2(now - before), ((now / before - 1) * 100 if before > 0 and now >= 0 else None)


# ---------------- сторінка ----------------

def _back(period):
    return redirect(url_for("economics_all.page", m=period, months=request.form.get("months", 12, type=int)))


def _period(value):
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value or ""):
        abort(400)
    return value


@bp.before_request
def _guard():
    if g.get("user") and not allowed():
        abort(403, _("Нет доступа. Права выдаёт администратор в Настройки → Пользователи."))


@bp.route("/economics/all")
def page():
    today = date.today()
    cur = f"{today.year}-{today.month:02d}"
    last = calc.next_period(cur)                     # акти на наступний місяць готують наперед
    n = request.args.get("months", 12, type=int)
    n = n if n in (6, 12, 24, 36) else 12
    m = request.args.get("m") or ""
    sel = m if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", m) and "2000-01" <= m <= last else cur
    util = request.args.get("util")
    util = util if util in ("0", "1") else request.cookies.get(UTIL_COOKIE, "1")
    with_util = util != "0"

    periods = economics.last_months(max(cur, sel), n)
    while periods[0] > sel:
        periods.insert(0, calc.prev_period(periods[0]))
    # ще один місяць перед періодом — щоб було з чим порівняти перший
    sections, estimated = collect([calc.prev_period(periods[0])] + periods, cur, with_util)
    totals = []
    for i, p in enumerate(periods, 1):
        t = {k: calc.r2(sum(s["months"][i][k] for s in sections)) for k in ("income", "rent", "util", "vat", "expense", "profit")}
        before = calc.r2(sum(s["months"][i - 1]["profit"] for s in sections))
        t["diff"], t["pct"] = change(t["profit"], before)
        t.update(period=p, label=i18n.period_label_ui(p), estimated=p in estimated, has_prev=bool(before),
                 cells=[s["months"][i]["profit"] for s in sections])
        totals.append(t)
    si = periods.index(sel) + 1
    for s in sections:
        s["cur"], s["prev"] = s["months"][si], s["months"][si - 1]
        s["diff"], s["pct"] = change(s["cur"]["profit"], s["prev"]["profit"])
        s["sum"] = calc.r2(sum(x["profit"] for x in s["months"][1:]))
    with using_site(MAIN_SITE):
        rate, _rd = economics.rate_on(min(date(int(sel[:4]), int(sel[5:]), 1), today))
        used = [r["category"] for r in get_db().execute(
            "SELECT category FROM company_expenses GROUP BY category ORDER BY COUNT(*) DESC, category LIMIT 40")]
    cats = used + [c for c in CATEGORIES if c not in used]
    sums = {k: calc.r2(sum(t[k] for t in totals)) for k in ("income", "expense", "profit")}
    resp = make_response(render_template(
        "economics_all.html", tab="overall", sections=sections, rows=totals, sel=totals[si - 1], sums=sums, months=n,
        with_util=with_util, rate=rate, cats=cats, to_copy=_copy_rows(sel),
        sel_prev=calc.prev_period(sel), sel_next=calc.next_period(sel) if sel < last else None, cur=cur,
        prev_label=i18n.period_label_ui(calc.prev_period(sel)), site_names={s: _(SITES[s]["name"]) for s in rent_sites()},
        chart={"labels": [t["label"] for t in totals], "est": [t["estimated"] for t in totals],
               **{k: [t[k] for t in totals] for k in ("income", "expense", "profit")}}))
    if request.args.get("util") in ("0", "1"):
        resp.set_cookie(UTIL_COOKIE, util, max_age=31536000, samesite="Lax")
    return resp


# ---------------- витрати ----------------

def _form_values():
    """(стаття, сума, примітка) з форми або None з повідомленням про помилку."""
    cat = (request.form.get("category") or "").strip()[:60]
    raw = re.sub(r"\s", "", request.form.get("amount") or "").replace(",", ".")
    try:
        amount = calc.r2(float(raw))
    except (ValueError, ArithmeticError):
        amount = 0
    if not cat or not math.isfinite(amount) or amount <= 0:
        flash(_("Укажите статью затрат и сумму больше нуля"))
        return None
    return cat, amount, (request.form.get("note") or "").strip()[:200] or None


@bp.route("/economics/all/expense", methods=["POST"])
def expense_add():
    period = _period(request.form.get("period"))
    site, _sep, cid = (request.form.get("ref") or "").partition(":")
    if site not in rent_sites() or not cid.isdigit():
        abort(400)
    with using_site(site):
        company = get_db().execute("SELECT name FROM companies WHERE id=?", (int(cid),)).fetchone()
    if not company:
        abort(404)
    vals = _form_values()
    if vals:
        with using_site(MAIN_SITE):
            get_db().execute("INSERT INTO company_expenses(site, company_id, company_name, period, category, amount, note, username) "
                             "VALUES (?,?,?,?,?,?,?,?)", (site, int(cid), company["name"], period, *vals, g.user["username"]))
            get_db().commit()
            log("Затраты добавлены", f"{company['name']}, {period}: {vals[0]} {vals[1]}")
    return _back(period)


@bp.route("/economics/all/expense/<int:eid>", methods=["POST"])
def expense_edit(eid):
    with using_site(MAIN_SITE):
        db = get_db()
        r = db.execute("SELECT * FROM company_expenses WHERE id=?", (eid,)).fetchone()
        if not r:
            abort(404)
        what = f"{r['company_name']}, {r['period']}: {r['category']} {r['amount']}"
        if request.form.get("delete"):
            db.execute("DELETE FROM company_expenses WHERE id=?", (eid,))
            db.commit()
            log("Затраты удалены", what)
        else:
            vals = _form_values()
            if vals:
                db.execute("UPDATE company_expenses SET category=?, amount=?, note=? WHERE id=?", (*vals, eid))
                db.commit()
                log("Затраты изменены", f"{what} → {vals[0]} {vals[1]}")
    return _back(r["period"])


def _copy_rows(period):
    """Витрати минулого місяця, статей яких у цьому місяці в тієї ж компанії ще немає."""
    with using_site(MAIN_SITE):
        db = get_db()
        have = {(r["site"], r["company_id"], r["category"]) for r in
                db.execute("SELECT site, company_id, category FROM company_expenses WHERE period=?", (period,))}
        return [r for r in db.execute("SELECT * FROM company_expenses WHERE period=? ORDER BY id", (calc.prev_period(period),))
                if (r["site"], r["company_id"], r["category"]) not in have]


@bp.route("/economics/all/copy", methods=["POST"])
def expense_copy():
    period = _period(request.form.get("period"))
    rows = _copy_rows(period)
    with using_site(MAIN_SITE):
        db = get_db()
        for r in rows:
            db.execute("INSERT INTO company_expenses(site, company_id, company_name, period, category, amount, note, username) "
                       "VALUES (?,?,?,?,?,?,?,?)", (r["site"], r["company_id"], r["company_name"], period, r["category"],
                                                    r["amount"], r["note"], g.user["username"]))
        db.commit()
        log("Затраты скопированы с прошлого месяца", f"{period}: {len(rows)}")
    flash(_("Скопировано затрат: {n}").format(n=len(rows)))
    return _back(period)


def init_app(app):
    app.register_blueprint(bp)
    app.jinja_env.globals["overall_ok"] = allowed
