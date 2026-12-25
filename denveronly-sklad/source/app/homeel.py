"""Об'єкт «Дім»: облік електроенергії за двозонним тарифом (день / ніч) по місяцях.

Показники лічильника (зона «день» і «ніч») на кінець місяця -> витрата кожної зони, ціна зони з тарифу,
що діє з місяця (переходить на наступні) -> сума. Показники можна вносити вручну або з Home Assistant
(сенсори «день» / «ніч» прив'язуються в Показники → HA).

Ступінчастий тариф (напр. «для електроопалення»): ціни day/night — до ліміту кВт·год на місяць, day2/night2 —
понад ліміт. Ліміт ділиться між зонами пропорційно до їхньої витрати (як у прикладах розрахунку до постанови
НКРЕКП №220). heating_only — пільга лише в опалювальний сезон (жовтень–квітень), поза ним — ціни понад ліміт.
"""
import re

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

import calc
from audit import log
from db import get_db
from i18n import _

bp = Blueprint("home", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS home_el (
    period TEXT PRIMARY KEY,          -- YYYY-MM; показники на кінець місяця
    day REAL, night REAL,
    taken TEXT
);
CREATE TABLE IF NOT EXISTS home_tariff (
    from_period TEXT PRIMARY KEY,     -- діє з місяця і далі
    day REAL, night REAL
);
CREATE TABLE IF NOT EXISTS home_pay (
    period TEXT PRIMARY KEY,          -- оплата за місяць (рахунок цього місяця)
    paid REAL, paid_date TEXT
);
"""


TARIFF_COLS = {"limit_kwh": "REAL", "day2": "REAL", "night2": "REAL", "heating_only": "INTEGER DEFAULT 0"}
HEATING_MONTHS = (10, 11, 12, 1, 2, 3, 4)
# тариф «Для електроопалення» з 01.10.2026 — це тариф «Страхолісся», записується туди один раз.
# Версія 1.73.0 помилково записала його в «Дім»; _fix_heating() повертає «Дому» його звичайний тариф.
HEATING_2026 = {"from_period": "2026-10", "day": 2.64, "night": 1.32, "limit_kwh": 2000, "day2": 4.32, "night2": 2.16,
                "heating_only": 1}
HOME_2026 = {"day": 4.90, "night": 2.45}


def ensure_schema():
    from db import current_site
    db = get_db()
    db.executescript(SCHEMA)
    have = {r[1] for r in db.execute("PRAGMA table_info(home_tariff)")}
    for col, typ in TARIFF_COLS.items():
        if col not in have:
            db.execute(f"ALTER TABLE home_tariff ADD COLUMN {col} {typ}")
    _fix_heating(db, current_site())
    db.commit()


def _fix_heating(db, site):
    """Один раз на об'єкт: прибрати пільговий тариф з «Дому» і записати його в «Страхолісся».
    Те, що вже виправлено вручну, не змінюється."""
    if site not in ("home", "strakh"):
        return
    # INSERT OR IGNORE — щоб два одночасні запити не виконали перенесення двічі
    if not db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('el_heating_moved', '1')").rowcount:
        return
    t = HEATING_2026
    start = t["from_period"]
    rows = db.execute("SELECT * FROM home_tariff WHERE from_period>=? ORDER BY from_period", (start,)).fetchall()
    if site == "home":
        for r in rows:
            wrong_price = (r["day"], r["night"]) == (t["day"], t["night"])
            if not r["limit_kwh"] and not wrong_price:
                continue
            # жовтень — ціни «Дому»; у пізніших місяцях власні ціни лишаються, прибирається тільки ліміт
            use_home = wrong_price or r["from_period"] == start
            d, n = (HOME_2026["day"], HOME_2026["night"]) if use_home else (r["day"], r["night"])
            db.execute("UPDATE home_tariff SET day=?, night=?, limit_kwh=NULL, day2=NULL, night2=NULL, heating_only=0 "
                       "WHERE from_period=?", (d, n, r["from_period"]))
            log("Тариф дома изменён", f"с {calc.period_label(r['from_period'])}: день {d}, ночь {n}, без лимита "
                f"(было: день {r['day']}, ночь {r['night']}, лимит {r['limit_kwh']})", commit=False)
    elif not any(r["limit_kwh"] for r in rows):
        old = next((r for r in rows if r["from_period"] == start), None)
        db.execute("INSERT INTO home_tariff(from_period, day, night, limit_kwh, day2, night2, heating_only) "
                   "VALUES (:from_period, :day, :night, :limit_kwh, :day2, :night2, :heating_only) "
                   "ON CONFLICT(from_period) DO UPDATE SET day=excluded.day, night=excluded.night, "
                   "limit_kwh=excluded.limit_kwh, day2=excluded.day2, night2=excluded.night2, "
                   "heating_only=excluded.heating_only", t)
        log("Тариф дома изменён", f"с {calc.period_label(start)}: день {t['day']}, ночь {t['night']}; "
            f"до {t['limit_kwh']} кВт·ч, сверх — день {t['day2']}, ночь {t['night2']}"
            + (f" (было: день {old['day']}, ночь {old['night']})" if old else ""), commit=False)


def tariff_row(period, db=None):
    db = db or get_db()
    return db.execute("SELECT * FROM home_tariff WHERE from_period<=? ORDER BY from_period DESC LIMIT 1", (period,)).fetchone() \
        or db.execute("SELECT * FROM home_tariff ORDER BY from_period LIMIT 1").fetchone()


def shown_prices(t, period):
    """Ціни дня/ночі, що показуються в місяці: поза опалювальним сезоном пільгового тарифу — ціни понад ліміт."""
    if not t:
        return None, None
    if t["limit_kwh"] and t["day2"] is not None and t["heating_only"] and int(period[5:7]) not in HEATING_MONTHS:
        return t["day2"], (t["night2"] if t["night2"] is not None else t["day2"])
    return t["day"], t["night"]


def zone_costs(cd, cn, t, period):
    """Сума дня й ночі за місяць з урахуванням ліміту. -> (sd, sn, over_kwh, low)
    over_kwh — скільки понад ліміт; low — чи діє пільгова (до ліміту) ціна цього місяця."""
    if not t:
        return None, None, None, False
    pd, pn = t["day"], t["night"]
    lim, pd2, pn2 = t["limit_kwh"], t["day2"], t["night2"]
    if not lim or pd2 is None:                                   # звичайний тариф
        sd = calc.r2(cd * pd) if cd is not None and pd is not None else None
        sn = calc.r2(cn * pn) if cn is not None and pn is not None else None
        return sd, sn, None, False
    pn2 = pn2 if pn2 is not None else pd2
    if t["heating_only"] and int(period[5:7]) not in HEATING_MONTHS:   # поза опалювальним сезоном — без пільги
        sd = calc.r2(cd * pd2) if cd is not None else None
        sn = calc.r2(cn * pn2) if cn is not None else None
        return sd, sn, None, False
    total = (cd or 0) + (cn or 0)
    share = min(1.0, lim / total) if total > 0 else 1.0          # частка пільгового обсягу, однакова для обох зон
    sd = calc.r2(cd * share * pd + cd * (1 - share) * pd2) if cd is not None and pd is not None else None
    sn = calc.r2(cn * share * pn + cn * (1 - share) * pn2) if cn is not None and pn is not None else None
    return sd, sn, calc.r2(max(0.0, total - lim)), True


def _num(v):
    v = str(v or "").strip().replace(",", ".").replace(" ", "").replace(" ", "")
    if not v:
        return None
    return float(v)


def tariff_for(period, db=None):
    """Тариф місяця: свій або той, що діяв у попередньому місяці (переходить далі).
    Для місяців раніше за перший тариф — перший відомий, щоб не було порожніх сум."""
    db = db or get_db()
    r = db.execute("SELECT * FROM home_tariff WHERE from_period<=? ORDER BY from_period DESC LIMIT 1", (period,)).fetchone() \
        or db.execute("SELECT * FROM home_tariff ORDER BY from_period LIMIT 1").fetchone()
    return (r["day"], r["night"], r["from_period"]) if r else (None, None, None)


def write_reading(period, zone, value):
    """З HA: показник зони за місяць, лише в порожню клітинку. -> True, якщо вписано."""
    if zone not in ("day", "night") or value is None:
        return False
    ensure_schema()
    db = get_db()
    r = db.execute("SELECT * FROM home_el WHERE period=?", (period,)).fetchone()
    if r and r[zone] is not None:
        return False
    if r:
        db.execute(f"UPDATE home_el SET {zone}=? WHERE period=?", (value, period))
    else:
        db.execute(f"INSERT INTO home_el(period, {zone}) VALUES (?,?)", (period, value))
    db.commit()
    return True


def rows_for(periods):
    """Рядки таблиці (новіші зверху): показники, витрата, ціни, сума."""
    db = get_db()
    data = {r["period"]: r for r in db.execute("SELECT * FROM home_el")}
    pays = {r["period"]: r for r in db.execute("SELECT * FROM home_pay")}
    own = {r["from_period"] for r in db.execute("SELECT from_period FROM home_tariff")}
    allp = sorted(data)
    out = []
    for p in periods:
        r = data.get(p)
        prev = [x for x in allp if x < p]

        def last(zone):
            for x in reversed(prev):
                if data[x][zone] is not None:
                    return data[x][zone]
            return None
        cd = cn = None
        if r and r["day"] is not None and last("day") is not None:
            cd = calc.r2(r["day"] - last("day"))
        if r and r["night"] is not None and last("night") is not None:
            cn = calc.r2(r["night"] - last("night"))
        t = tariff_row(p, db)
        pd, pn = shown_prices(t, p)
        sd, sn, over, low = zone_costs(cd, cn, t, p)
        out.append({"over": over, "tiered": bool(t and t["limit_kwh"]), "low": low,
                    "limit": t["limit_kwh"] if t else None,"period": p, "day": r["day"] if r else None, "night": r["night"] if r else None,
                    "taken": r["taken"] if r else None, "cd": cd, "cn": cn,
                    "total_kwh": calc.r2((cd or 0) + (cn or 0)) if cd is not None or cn is not None else None,
                    "pd": pd, "pn": pn, "sd": sd, "sn": sn, "own_tariff": p in own,
                    "paid": pays[p]["paid"] if p in pays else None, "paid_date": pays[p]["paid_date"] if p in pays else None,
                    "sum": calc.r2((sd or 0) + (sn or 0)) if sd is not None or sn is not None else None})
    # борг наростаючим підсумком (нарахування − оплати) — від найстарішого місяця з даними
    first = min([x for x in list(data) + list(pays)] or [None]) if (data or pays) else None
    bal, cur = 0.0, first
    debt = {}
    last_p = max(periods) if periods else None
    while cur and last_p and cur <= last_p:
        row = next((o for o in out if o["period"] == cur), None)
        if row is None:                       # місяць поза показаним періодом — рахуємо сам
            row = rows_for_one(cur, data, pays, db)
        bal = calc.r2(bal + (row["sum"] or 0) - (row["paid"] or 0))
        debt[cur] = bal
        cur = calc.next_period(cur)
    for o in out:
        o["debt"] = debt.get(o["period"])
    return out


def rows_for_one(p, data, pays, db):
    """Нарахування й оплата одного місяця (для боргу за місяці поза таблицею)."""
    allp = sorted(data)
    prev = [x for x in allp if x < p]

    def last(zone):
        for x in reversed(prev):
            if data[x][zone] is not None:
                return data[x][zone]
        return None
    r = data.get(p)
    cd = (r["day"] - last("day")) if r and r["day"] is not None and last("day") is not None else None
    cn = (r["night"] - last("night")) if r and r["night"] is not None and last("night") is not None else None
    sd, sn, _o, _l = zone_costs(cd, cn, tariff_row(p, db), p)
    tot = None if sd is None and sn is None else (sd or 0) + (sn or 0)
    return {"sum": calc.r2(tot) if tot is not None else None, "paid": pays[p]["paid"] if p in pays else None}


@bp.route("/home", methods=["GET", "POST"])
def page():
    from app import this_month
    ensure_schema()
    db = get_db()
    if request.method == "POST":
        f = request.form
        if f.get("action") == "tariff":
            per = f.get("from_period") or this_month()
            if not re.fullmatch(r"\d{4}-\d{2}", per):
                abort(400)
            try:
                d, n = _num(f.get("t_day")), _num(f.get("t_night"))
                lim, d2, n2 = _num(f.get("t_limit")), _num(f.get("t_day2")), _num(f.get("t_night2"))
            except ValueError:
                flash(_("Неверное число"))
                return redirect(url_for("home.page"))
            if lim and d2 is None:
                flash(_("Укажите цену дня сверх лимита"))
                return redirect(url_for("home.page"))
            ho = 1 if (lim and f.get("t_heating")) else 0
            db.execute("INSERT INTO home_tariff(from_period, day, night, limit_kwh, day2, night2, heating_only) "
                       "VALUES (?,?,?,?,?,?,?) ON CONFLICT(from_period) DO UPDATE SET day=excluded.day, "
                       "night=excluded.night, limit_kwh=excluded.limit_kwh, day2=excluded.day2, night2=excluded.night2, "
                       "heating_only=excluded.heating_only",
                       (per, d, n, lim or None, d2 if lim else None, n2 if lim else None, ho))
            db.commit()
            log("Тариф дома изменён", f"с {calc.period_label(per)}: день {d}, ночь {n}"
                + (f"; до {lim:g} кВт·ч, сверх — день {d2}, ночь {n2}{', октябрь–апрель' if ho else ''}" if lim else ""))
            flash(_("Тариф сохранён"))
            return redirect(url_for("home.page"))
        n = 0
        # ціни по місяцях: якщо відрізняється від тієї, що діяла б (попередній місяць), — тариф з цього місяця
        for per in sorted({m.group(2) for k in f for m in [re.fullmatch(r"p(d|n)_(\d{4}-\d{2})", k)] if m}):
            try:
                nd, nn = _num(f.get(f"pd_{per}")), _num(f.get(f"pn_{per}"))
            except ValueError:
                flash(_("Неверное число"))
                continue
            cd, cn = shown_prices(tariff_row(per, db), per)     # порівнюємо з тим, що було показано в клітинці
            if (nd, nn) == (cd, cn) or (nd is None and nn is None):
                continue
            prev_t = tariff_row(per, db)
            db.execute("INSERT INTO home_tariff(from_period, day, night, limit_kwh, day2, night2, heating_only) "
                       "VALUES (?,?,?,?,?,?,?) ON CONFLICT(from_period) DO UPDATE SET day=excluded.day, night=excluded.night",
                       (per, nd if nd is not None else cd, nn if nn is not None else cn,
                        prev_t["limit_kwh"] if prev_t else None, prev_t["day2"] if prev_t else None,
                        prev_t["night2"] if prev_t else None, prev_t["heating_only"] if prev_t else 0))
            log("Тариф дома изменён", f"с {calc.period_label(per)}: день {nd}, ночь {nn}")
            n += 1
        # оплати
        from db import to_iso
        for per in sorted({m.group(1) for k in f for m in [re.fullmatch(r"paid_(\d{4}-\d{2})", k)] if m}):
            try:
                pv = _num(f.get(f"paid_{per}"))
            except ValueError:
                flash(_("Неверное число") + f": {f.get(f'paid_{per}')}")
                continue
            pdt = (f.get(f"pdate_{per}") or "").strip()
            pdt = to_iso(pdt) if pdt else None
            old = db.execute("SELECT * FROM home_pay WHERE period=?", (per,)).fetchone()
            if old and (old["paid"], old["paid_date"]) == (pv, pdt):
                continue
            if pv is None and pdt is None:
                if old:
                    db.execute("DELETE FROM home_pay WHERE period=?", (per,))
                    n += 1
                continue
            db.execute("INSERT INTO home_pay(period, paid, paid_date) VALUES (?,?,?) "
                       "ON CONFLICT(period) DO UPDATE SET paid=excluded.paid, paid_date=excluded.paid_date", (per, pv, pdt))
            log("Оплата электроэнергии дома", f"{calc.period_label(per)}: {pv}")
            n += 1
        for k, v in f.items():
            m = re.fullmatch(r"(day|night|taken)_(\d{4}-\d{2})", k)
            if not m:
                continue
            zone, per = m.groups()
            if zone == "taken":
                from db import to_iso
                val = to_iso(v) if v.strip() else None
            else:
                try:
                    val = _num(v)
                except ValueError:
                    flash(_("Неверное число") + f": {v}")
                    continue
            r = db.execute("SELECT * FROM home_el WHERE period=?", (per,)).fetchone()
            if r and r[zone] == val:
                continue
            if r:
                db.execute(f"UPDATE home_el SET {zone}=? WHERE period=?", (val, per))
            elif val is not None:
                db.execute(f"INSERT INTO home_el(period, {zone}) VALUES (?,?)", (per, val))
            else:
                continue
            n += 1
        db.execute("DELETE FROM home_el WHERE day IS NULL AND night IS NULL AND taken IS NULL")
        db.commit()
        if n:
            log("Показания дома сохранены", str(n))
        flash(_("Сохранено") + f": {n}")
        return redirect(url_for("home.page", months=request.args.get("months", 12)))
    months = request.args.get("months", 12, type=int)
    months = months if months in (6, 12, 24, 36) else 12
    periods, p = [], this_month()
    for _i in range(months):
        periods.append(p)
        p = calc.prev_period(p)
    rows = rows_for(periods)
    year = [r for r in rows if r["period"][:4] == periods[0][:4]]
    tariffs = db.execute("SELECT * FROM home_tariff ORDER BY from_period DESC").fetchall()
    td, tn, tf = tariff_for(this_month(), db)
    tcur = tariff_row(this_month(), db)
    last = next((r for r in rows if r["sum"] is not None), None)
    debt_now = next((r["debt"] for r in rows if r["debt"] is not None), None)
    return render_template("home_el.html", rows=rows, months=months, tariffs=tariffs, td=td, tn=tn, tf=tf,
                           last=last, cur=this_month(), debt_now=debt_now, tcur=tcur,
                           year={"kwh": calc.r2(sum(r["total_kwh"] or 0 for r in year)),
                                 "sum": calc.r2(sum(r["sum"] or 0 for r in year)),
                                 "day": calc.r2(sum(r["cd"] or 0 for r in year)),
                                 "night": calc.r2(sum(r["cn"] or 0 for r in year)), "y": periods[0][:4]})


def init_app(app):
    app.register_blueprint(bp)
