"""«Загальна економіка»: дохід усіх об'єктів («База» + «Офіс») по компаніях-отримувачах, їхні витрати й заробіток.

Дохід — ті самі суми, що у вкладці «Економіка» кожного об'єкта (economics.month_totals), згруповані за компанією.
Компанії в кожному об'єкті свої: однакові зводимо в одну секцію за ЄДРПОУ, а якщо його немає — за назвою.
Витрати: внесені вручну по місяцях (company_expenses) і автоматичні — рахунки YASNO об'єктів та податок компанії
у % від доходу (company_tax). Усе, що вноситься тут, лежить у базі «База».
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
from db import MAIN_SITE, SITES, current_site, get_db, set_setting, settings, using_site
from i18n import _

bp = Blueprint("economics_all", __name__)

CATEGORIES = ("Зарплата", "Податки", "Електроенергія", "Вода", "Вивіз сміття", "Охорона", "Ремонт", "Обслуговування", "Банк")
UTIL_COOKIE = "overall_util"
TAX_BASES = {"all": "весь доход без ПДВ", "rent": "только аренда без ПДВ"}
YASNO_KEY = "overall_yasno_"                          # + об'єкт -> "об'єкт:id" компанії, що платить за рахунками YASNO
YASNO_PAYER = {"base": "вангард"}                     # поки не вибрано: на кого виписані рахунки кабінету «Бази»


def rent_sites():
    """Об'єкти з орендарями (без «Дому» і «Страхолісся»)."""
    return [s for s, v in SITES.items() if v.get("kind") != "home"]


def allowed():
    """Зведення показує всі об'єкти одразу, тож потрібен доступ до кожного з них."""
    return auth.can("economics") and all(auth.site_ok(s) for s in rent_sites())


def in_use(company_id):
    """Чи є в компанії поточного об'єкта витрати, податок або рахунки YASNO (видаляти її не можна: id дістанеться новій)."""
    site = current_site()
    with using_site(MAIN_SITE):
        s = settings()
        return any(s.get(YASNO_KEY + x) == f"{site}:{company_id}" for x in rent_sites()) or any(
            get_db().execute(f"SELECT 1 FROM {t} WHERE site=? AND company_id=? LIMIT 1", (site, company_id)).fetchone()
            for t in ("company_expenses", "company_tax"))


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


def _yasno_payer(groups, site, conf):
    """Секція, на яку лягають рахунки YASNO об'єкта: вибрана на сторінці; інакше — типова; інакше — «не указана»."""
    psite, _sep, cid = (conf.get(YASNO_KEY + site) or "").partition(":")
    if cid.isdigit() and (psite, int(cid)) in groups.by_ref:
        return groups.by_ref[(psite, int(cid))]
    word = YASNO_PAYER.get(site)
    return next((x for x in groups.items if word and any(word in k for k in x["keys"])), None) or groups.find(site, None)


def _bill_period(b, shift):
    """Місяць витрат рахунку YASNO.

    «52792018/10/1» — рахунок за 10-й місяць. Дата формування («Жовтень 2026») для цього не годиться: рахунок формують
    то в середині місяця, то на початку наступного, тож в одному місяці їх буває два, а в іншому — жодного.
    shift — комунальні в актах за попередній місяць: тоді й рахунок за жовтень іде у витрати листопада, поруч із доходом
    за ту саму електрику. Номер іншого вигляду — місяць формування, як у вкладці YASNO.
    """
    formed = b["period"] or (b["received"] or "")[:7]
    m = re.match(r"\d{5,}/(0?[1-9]|1[0-2])/", b["number"] or "")
    if not m or not formed:
        return formed or None
    y, fm = map(int, formed.split("-"))
    diff = (fm - int(m.group(1)) + 5) % 12 - 5       # рік — найближчий до дати формування (грудневий приходить у січні)
    n = y * 12 + fm - 1 - diff
    p = f"{n // 12}-{n % 12 + 1:02d}"
    return calc.next_period(p) if shift else p


def _yasno_bills(picks):
    """Рахунки YASNO поточного об'єкта: [{…, month — у якому місяці враховано (None — ні в якому)}].

    picks — {місяць: номер}, вибрані вручну: у такому місяці рахується лише вибраний рахунок, а сам він — більше ніде.
    Планові (авансові) самі не підставляються, але вибрати їх можна.
    """
    shift = settings().get("util_shift", "1") == "1"
    chosen = {n: p for p, n in picks.items() if n}
    out = []
    for r in get_db().execute("SELECT number, planned, period, received, kwh, amount FROM yasno_bills "
                              "ORDER BY COALESCE(received, period, '') DESC, number DESC").fetchall():
        b = dict(r)
        b["auto"] = None if b["planned"] else _bill_period(b, shift)
        b["month"] = chosen.get(b["number"]) or (b["auto"] if b["auto"] not in picks else None)
        out.append(b)
    return out


def _tax_rule(rules, period):
    """Ставка, що діє в місяці; для місяців до першої ставки — перша (як тарифи в «Домі»)."""
    past = [r for r in rules if r["from_period"] <= period]
    return past[-1] if past else (rules[0] if rules else None)


def collect(periods, cur, with_util=True):
    """Дохід, витрати й заробіток кожної секції по місяцях."""
    groups = _load_groups()
    cells = {}                                       # (id секції, місяць) -> суми
    estimated = set()

    def cell(grp, p):
        return cells.setdefault((id(grp), p), {"income": 0.0, "rent": 0.0, "util": 0.0, "vat": 0.0, "expense": 0.0,
                                               "rent_vat": 0.0, "yasno": 0.0, "tax": 0.0, "rule": None,
                                               "sites": {}, "expenses": [], "bills": [], "tenants": []})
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
                    c["rent_vat"] += it["rent_vat"]
                    c["sites"][site] = c["sites"].get(site, 0) + amount
                    if amount:
                        c["tenants"].append({"site": site, "id": it["tenant_id"], "name": it["name"], "amount": amount,
                                             "act_id": it["act_id"], "number": it["number"], "final": it["src"] == "final"})
    with using_site(MAIN_SITE):
        rows = get_db().execute("SELECT * FROM company_expenses WHERE period BETWEEN ? AND ? ORDER BY id",
                                (periods[0], periods[-1])).fetchall()
        taxes = get_db().execute("SELECT * FROM company_tax ORDER BY from_period, rowid").fetchall()
        conf = settings()
        picks = {}
        for r in get_db().execute("SELECT * FROM company_yasno").fetchall():
            picks.setdefault(r["site"], {})[r["period"]] = r["number"]
    if with_util:                                    # лише оренда — без комунальних з обох боків: і доходу, і рахунків YASNO
        for site in rent_sites():
            with using_site(site):
                bills = _yasno_bills(picks.get(site, {}))
            if not bills:
                continue
            payer = _yasno_payer(groups, site, conf)
            for p in periods:
                now = [b for b in bills if b["month"] == p]
                amount = sum(b["amount"] or 0 for b in now)
                c = cell(payer, p)
                c["bills"].append({"site": site, "amount": amount, "kwh": sum(b["kwh"] or 0 for b in now), "found": bool(now),
                                   "all": bills, "pick": picks.get(site, {}).get(p), "numbers": [b["number"] for b in now]})
                c["yasno"] += amount
                c["expense"] += amount
    for r in rows:
        if r["period"] in periods:
            c = cell(groups.find(r["site"], r["company_id"], r["company_name"]), r["period"])
            c["expense"] += r["amount"]
            c["expenses"].append(dict(r))
    rules = {}
    for r in taxes:
        rules.setdefault(id(groups.find(r["site"], r["company_id"], r["company_name"])), []).append(r)
    out = []
    for grp in groups.items:
        months = [cell(grp, p) for p in periods]
        for p, m in zip(periods, months):
            rule = m["rule"] = _tax_rule(rules.get(id(grp), []), p)
            if rule and rule["rate"]:
                net = m["income"] - m["vat"] if rule["base"] == "all" else m["rent"] - m["rent_vat"]
                m["tax"] = calc.r2(net * rule["rate"] / 100)
                m["expense"] += m["tax"]
        if not (grp["active"] or any(m["income"] or m["expense"] for m in months)):
            continue
        for m in months:
            m["tenants"].sort(key=lambda x: -x["amount"])
            for k in ("income", "rent", "util", "vat", "expense", "yasno"):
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
        t = {k: calc.r2(sum(s["months"][i][k] for s in sections)) for k in ("income", "rent", "util", "vat", "expense", "yasno", "tax", "profit")}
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
        with_util=with_util, tax_bases=TAX_BASES, rate=rate, cats=cats, to_copy=_copy_rows(sel),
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


# ---------------- автоматичні витрати: податок і YASNO ----------------

def _group_of(ref):
    site, _sep, cid = (ref or "").partition(":")
    grp = _load_groups().by_ref.get((site, int(cid))) if cid.isdigit() else None
    if not grp:
        abort(400)
    return site, int(cid), grp


@bp.route("/economics/all/tax", methods=["POST"])
def tax_save():
    """Ставка податку компанії — з вибраного місяця і далі; 0 — податку немає."""
    period = _period(request.form.get("period"))
    site, cid, grp = _group_of(request.form.get("ref"))
    base = request.form.get("base") if request.form.get("base") in TAX_BASES else "all"
    try:
        rate = float(re.sub(r"[\s%]", "", request.form.get("rate") or "").replace(",", "."))
    except ValueError:
        rate = -1
    if not 0 <= rate <= 100:
        flash(_("Укажите ставку налога от 0 до 100 %"))
        return _back(period)
    with using_site(MAIN_SITE):
        db = get_db()
        for ref in grp["refs"]:                      # у зведеній секції — одна ставка на місяць
            rsite, _sep, rid = ref.partition(":")
            db.execute("DELETE FROM company_tax WHERE site=? AND company_id=? AND from_period=?", (rsite, int(rid), period))
        db.execute("INSERT INTO company_tax(site, company_id, company_name, from_period, rate, base) VALUES (?,?,?,?,?,?)",
                   (site, cid, grp["name"], period, rate, base))
        db.commit()
        log("Налог компании изменён", f"{grp['name']}: {rate:g}% ({base}) с {period}")
    return _back(period)


@bp.route("/economics/all/yasno", methods=["POST"])
def yasno_payer():
    """На яку компанію записувати рахунки YASNO об'єкта і який рахунок рахувати за вибраний місяць."""
    period = _period(request.form.get("period"))
    site = request.form.get("site")
    if site not in rent_sites():
        abort(400)
    psite, cid, grp = _group_of(request.form.get("ref"))
    bill = request.form.get("bill")                  # auto | none | номер рахунку
    if bill not in (None, "auto", "none"):
        with using_site(site):
            if not get_db().execute("SELECT 1 FROM yasno_bills WHERE number=?", (bill,)).fetchone():
                abort(400)
    with using_site(MAIN_SITE):
        db = get_db()
        if settings().get(YASNO_KEY + site) != f"{psite}:{cid}":
            set_setting(YASNO_KEY + site, f"{psite}:{cid}")
            log("Компания для счетов YASNO изменена", f"{SITES[site]['name']}: {grp['name']}")
        old = db.execute("SELECT number FROM company_yasno WHERE site=? AND period=?", (site, period)).fetchone()
        new = {None: old["number"] if old else None, "auto": None, "none": ""}.get(bill, bill)
        if new != (old["number"] if old else None):
            # один рахунок — в одному місяці: якщо його вибрали в іншому, той місяць знову рахується автоматично
            db.execute("DELETE FROM company_yasno WHERE site=? AND (period=? OR (number=? AND number<>''))", (site, period, new))
            if new is not None:
                db.execute("INSERT INTO company_yasno(site, period, number) VALUES (?,?,?)", (site, period, new))
            log("Счёт YASNO за месяц выбран", f"{SITES[site]['name']}, {period}: "
                + ("автоматически" if new is None else f"№{new}" if new else "без счёта"))
        db.commit()
    return _back(period)


def init_app(app):
    app.register_blueprint(bp)
    app.jinja_env.globals["overall_ok"] = allowed
