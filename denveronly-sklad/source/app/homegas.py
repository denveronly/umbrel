"""Об'єкти типу «дім» (Дім, Страхолісся): облік газу — кілька лічильників, показники на кінець місяця,
витрата, ціна за м³ (діє з місяця й далі), сума. Показники можна брати з Home Assistant (ціль «g:<id>»).

У кожного лічильника — особовий рахунок і старт обліку: місяць, показник і баланс на початок цього місяця
(+ переплата / − борг). Далі баланс = стартовий − нараховано (витрата × ціна) + оплачено (вписується по місяцях)."""
import re

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

import calc
from audit import log
from db import get_db
from i18n import _

bp = Blueprint("gas", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS gas_meters (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, serial TEXT, initial REAL, sort INTEGER DEFAULT 100,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS gas_readings (
    meter_id INTEGER NOT NULL REFERENCES gas_meters(id) ON DELETE CASCADE,
    period TEXT NOT NULL, value REAL,
    PRIMARY KEY (meter_id, period)
);
CREATE TABLE IF NOT EXISTS gas_tariff (
    from_period TEXT PRIMARY KEY, price REAL
);
CREATE TABLE IF NOT EXISTS gas_payments (
    meter_id INTEGER NOT NULL REFERENCES gas_meters(id) ON DELETE CASCADE,
    period TEXT NOT NULL, amount REAL,
    PRIMARY KEY (meter_id, period)
);
"""
# нові колонки лічильника: особовий рахунок і старт обліку (місяць, баланс на його початок)
METER_COLS = {"account_no": "TEXT", "start_period": "TEXT", "start_balance": "REAL",
              "grm_account": "TEXT"}          # особовий рахунок за розподіл газу (оператор ГРМ — Газмережі тощо)
# куди передавати показники: з 28.11.2026 Нафтогаз їх не приймає — лише оператор ГРМ (для Газмереж)
GRM_LINKS = (("Газмережі — личный кабинет", "https://grmu.com.ua/"),
             ("Telegram-бот @mygrmu_bot", "https://t.me/mygrmu_bot"),
             ("Приложение «Куб»", "https://kub.energy/download"))
# лічильники, що створюються один раз в об'єкті (номери, показники й баланс користувач вписує сам)
DEFAULT_METERS = {"strakh": ("Дім", "Баня", "Гостьовий")}


def ensure_schema():
    from db import current_site
    db = get_db()
    db.executescript(SCHEMA)
    have = {r[1] for r in db.execute("PRAGMA table_info(gas_meters)")}
    for col, typ in METER_COLS.items():
        if col not in have:
            db.execute(f"ALTER TABLE gas_meters ADD COLUMN {col} {typ}")
    site = current_site()
    if site in DEFAULT_METERS and not db.execute("SELECT 1 FROM settings WHERE key='gas_meters_seeded'").fetchone():
        if not db.execute("SELECT 1 FROM gas_meters").fetchone():
            for i, name in enumerate(DEFAULT_METERS[site], 1):
                db.execute("INSERT INTO gas_meters(name, sort) VALUES (?,?)", (name, i * 10))
        db.execute("INSERT INTO settings(key, value) VALUES ('gas_meters_seeded', '1')")
    db.commit()


def _num(v):
    v = str(v or "").strip().replace(",", ".").replace(" ", "").replace(" ", "")
    return float(v) if v else None


def price_for(period, db=None):
    db = db or get_db()
    r = db.execute("SELECT * FROM gas_tariff WHERE from_period<=? ORDER BY from_period DESC LIMIT 1", (period,)).fetchone()
    return (r["price"], r["from_period"]) if r else (None, None)


def meters(db=None):
    ensure_schema()
    return (db or get_db()).execute("SELECT * FROM gas_meters WHERE active=1 ORDER BY sort, id").fetchall()


def write_reading(meter_id, period, value):
    """З HA: показник лічильника за місяць, лише в порожню клітинку."""
    if value is None:
        return False
    ensure_schema()
    db = get_db()
    r = db.execute("SELECT value FROM gas_readings WHERE meter_id=? AND period=?", (meter_id, period)).fetchone()
    if r and r["value"] is not None:
        return False
    db.execute("INSERT INTO gas_readings(meter_id, period, value) VALUES (?,?,?) "
               "ON CONFLICT(meter_id, period) DO UPDATE SET value=excluded.value", (meter_id, period, value))
    db.commit()
    return True


def balances(ms, db=None):
    """{meter_id: {"balance", "accrued", "paid", "from"}} — баланс від старту обліку до сьогодні (за всі місяці
    з показниками, не лише показані). Без стартового балансу й місяця — None. + переплата, − борг."""
    db = db or get_db()
    out = {}
    for m in ms:
        if m["start_balance"] is None or not m["start_period"]:
            out[m["id"]] = None
            continue
        sp = m["start_period"]
        rd = db.execute("SELECT period, value FROM gas_readings WHERE meter_id=? AND value IS NOT NULL ORDER BY period",
                        (m["id"],)).fetchall()
        prev, accrued = m["initial"], 0.0
        for r in rd:
            if r["period"] < sp:
                if m["initial"] is None:    # без стартового показника база — останній показник до старту
                    prev = r["value"]
                continue
            if prev is not None:
                price, _f = price_for(r["period"], db)
                accrued += (r["value"] - prev) * (price or 0)
            prev = r["value"]
        paid = db.execute("SELECT COALESCE(SUM(amount), 0) FROM gas_payments WHERE meter_id=? AND period>=?",
                          (m["id"], sp)).fetchone()[0]
        out[m["id"]] = {"balance": calc.r2(m["start_balance"] - accrued + paid), "accrued": calc.r2(accrued),
                        "paid": calc.r2(paid), "from": sp}
    return out


def naftogaz_balances(db=None):
    """Баланс з кабінету Нафтогазу по прив'язаних лічильниках (якщо інтеграцію налаштовано)."""
    db = db or get_db()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ng_accounts'").fetchone():
        return {}
    return {r["gas_meter_id"]: r for r in db.execute(
        "SELECT gas_meter_id, balance, checked_at FROM ng_accounts WHERE gas_meter_id IS NOT NULL AND balance IS NOT NULL")}


def naftogaz_bills(db=None):
    """Дані кабінету Нафтогазу по місяцях для прив'язаних лічильників: {(meter_id, period): рядок ng_bills}."""
    db = db or get_db()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ng_bills'").fetchone():
        return {}
    return {(r["gas_meter_id"], r["period"]): r for r in db.execute(
        "SELECT a.gas_meter_id, b.* FROM ng_bills b JOIN ng_accounts a ON a.id=b.acc_id WHERE a.gas_meter_id IS NOT NULL")}


def linked_meters(db=None):
    """Лічильники, до яких прив'язано особовий рахунок у кабінеті Нафтогазу."""
    db = db or get_db()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='ng_accounts'").fetchone():
        return set()
    return {r[0] for r in db.execute("SELECT gas_meter_id FROM ng_accounts WHERE gas_meter_id IS NOT NULL")}


def latest_readings(ms, db=None):
    """Для передачі оператору ГРМ: останній вписаний показник кожного лічильника (місяць, значення)."""
    db = db or get_db()
    out = []
    for m in ms:
        r = db.execute("SELECT period, value FROM gas_readings WHERE meter_id=? AND value IS NOT NULL "
                       "ORDER BY period DESC LIMIT 1", (m["id"],)).fetchone()
        out.append({"m": m, "period": r["period"] if r else None, "value": r["value"] if r else None})
    return out


def prev_reading(m, period, db=None):
    """Показник, від якого рахується витрата місяця: попередній показник; з місяця старту обліку —
    стартовий показник замість старіших записів."""
    db = db or get_db()
    sp, ini = m["start_period"], m["initial"]
    if sp and ini is not None and period >= sp:
        r = db.execute("SELECT value FROM gas_readings WHERE meter_id=? AND period<? AND period>=? AND value IS NOT NULL "
                       "ORDER BY period DESC LIMIT 1", (m["id"], period, sp)).fetchone()
        return r["value"] if r else ini
    prev = last_before(m["id"], period, db)
    if sp and period < sp:              # місяці до старту обліку: лише від справжнього попереднього показника
        return prev
    return prev if prev is not None else ini


def last_before(meter_id, period, db=None):
    db = db or get_db()
    r = db.execute("SELECT value FROM gas_readings WHERE meter_id=? AND period<? AND value IS NOT NULL "
                   "ORDER BY period DESC LIMIT 1", (meter_id, period)).fetchone()
    return r["value"] if r else None


@bp.route("/gas", methods=["GET", "POST"])
def page():
    from app import this_month
    ensure_schema()
    db = get_db()
    if request.method == "POST":
        f = request.form
        act = f.get("action", "save")
        if act == "tariff":
            per = f.get("from_period") or this_month()
            if not re.fullmatch(r"\d{4}-\d{2}", per):
                abort(400)
            try:
                pr = _num(f.get("price"))
            except ValueError:
                flash(_("Неверное число"))
                return redirect(url_for("gas.page"))
            db.execute("INSERT INTO gas_tariff(from_period, price) VALUES (?,?) "
                       "ON CONFLICT(from_period) DO UPDATE SET price=excluded.price", (per, pr))
            log("Цена газа изменена", f"с {calc.period_label(per)}: {pr}")
            flash(_("Тариф сохранён"))
        elif act == "meter":
            mid = f.get("meter_id", type=int)
            name = (f.get("name") or "").strip()
            try:
                ini = _num(f.get("initial"))
                sbal = _num(f.get("start_balance"))
            except ValueError:
                flash(_("Неверное число"))
                return redirect(url_for("gas.page"))
            sp = f.get("start_period") or None
            if sp and not re.fullmatch(r"\d{4}-\d{2}", sp):
                abort(400)
            extra = ((f.get("account_no") or "").strip(), sp, sbal, (f.get("grm_account") or "").strip() or None)
            if f.get("delete") and mid:
                db.execute("UPDATE gas_meters SET active=0 WHERE id=?", (mid,))
                log("Газовый счётчик отключён", name)
            elif mid:
                db.execute("UPDATE gas_meters SET name=?, serial=?, initial=?, sort=?, account_no=?, start_period=?, "
                           "start_balance=?, grm_account=? WHERE id=?",
                           (name or "—", (f.get("serial") or "").strip(), ini, f.get("sort", type=int) or 100) + extra + (mid,))
                log("Газовый счётчик изменён", name)
            elif name:
                db.execute("INSERT INTO gas_meters(name, serial, initial, sort, account_no, start_period, start_balance, "
                           "grm_account) VALUES (?,?,?,?,?,?,?,?)",
                           (name, (f.get("serial") or "").strip(), ini, f.get("sort", type=int) or 100) + extra)
                log("Газовый счётчик добавлен", name)
            flash(_("Сохранено"))
        else:
            n = 0
            for k, v in f.items():
                m = re.fullmatch(r"(v|p)_(\d+)_(\d{4}-\d{2})", k)
                if not m:
                    continue
                kind, mid, per = m.group(1), int(m.group(2)), m.group(3)
                try:
                    val = _num(v)
                except ValueError:
                    flash(_("Неверное число") + f": {v}")
                    continue
                if kind == "p":                                  # оплата за місяць
                    old = db.execute("SELECT amount FROM gas_payments WHERE meter_id=? AND period=?", (mid, per)).fetchone()
                    if (old["amount"] if old else None) == val:
                        continue
                    if val is None:
                        db.execute("DELETE FROM gas_payments WHERE meter_id=? AND period=?", (mid, per))
                    else:
                        db.execute("INSERT INTO gas_payments(meter_id, period, amount) VALUES (?,?,?) "
                                   "ON CONFLICT(meter_id, period) DO UPDATE SET amount=excluded.amount", (mid, per, val))
                    n += 1
                    continue
                old = db.execute("SELECT value FROM gas_readings WHERE meter_id=? AND period=?", (mid, per)).fetchone()
                if (old["value"] if old else None) == val:
                    continue
                if val is None:
                    db.execute("DELETE FROM gas_readings WHERE meter_id=? AND period=?", (mid, per))
                else:
                    db.execute("INSERT INTO gas_readings(meter_id, period, value) VALUES (?,?,?) "
                               "ON CONFLICT(meter_id, period) DO UPDATE SET value=excluded.value", (mid, per, val))
                n += 1
            if n:
                log("Показания газа сохранены", str(n))
            flash(_("Сохранено") + f": {n}")
        db.commit()
        return redirect(url_for("gas.page", months=request.args.get("months", 12)))

    months = request.args.get("months", 12, type=int)
    months = months if months in (6, 12, 24, 36) else 12
    periods, p = [], this_month()
    for _i in range(months):
        periods.append(p)
        p = calc.prev_period(p)
    ms = meters(db)
    vals = {(r["meter_id"], r["period"]): r["value"] for r in db.execute("SELECT * FROM gas_readings")}
    pays = {(r["meter_id"], r["period"]): r["amount"] for r in db.execute("SELECT * FROM gas_payments")}
    ngb, ngm = naftogaz_bills(db), linked_meters(db)
    rows = []
    for per in periods:
        price, _f = price_for(per, db)
        cells, tot, paid = [], None, None
        for m in ms:
            v = vals.get((m["id"], per))
            prev = prev_reading(m, per, db)
            cons = calc.r2(v - prev) if v is not None and prev is not None else None
            if cons is not None:
                tot = calc.r2((tot or 0) + cons)
            pay = pays.get((m["id"], per))
            if pay is not None:
                paid = calc.r2((paid or 0) + pay)
            cells.append({"m": m, "v": v, "cons": cons, "pay": pay, "ng": ngb.get((m["id"], per)),
                          "sum": calc.r2(cons * price) if cons is not None and price is not None else None})
        rows.append({"period": per, "cells": cells, "total": tot, "price": price, "paid": paid,
                     "sum": calc.r2(tot * price) if tot is not None and price is not None else None})
    year = [r for r in rows if r["period"][:4] == periods[0][:4]]
    tariffs = db.execute("SELECT * FROM gas_tariff ORDER BY from_period DESC").fetchall()
    cur_price, cur_from = price_for(this_month(), db)
    return render_template("home_gas.html", ms=ms, rows=rows, months=months, cur=this_month(), tariffs=tariffs,
                           cur_price=cur_price, cur_from=cur_from, bal=balances(ms, db), ngbal=naftogaz_balances(db),
                           ngm=ngm, latest=latest_readings(ms, db), grm_links=GRM_LINKS,
                           year={"y": periods[0][:4], "m3": calc.r2(sum(r["total"] or 0 for r in year)),
                                 "sum": calc.r2(sum(r["sum"] or 0 for r in year))},
                           last=next((r for r in rows if r["sum"] is not None), None))


def init_app(app):
    app.register_blueprint(bp)
