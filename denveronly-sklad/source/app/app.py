import json
import os
import re
from datetime import date
from functools import wraps

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request,
                   send_file, send_from_directory, url_for)

import auth
import calc
import documents
from db import (DATA_DIR, PAYMENT_TYPES, SERVICE_MODES, categories, close_db, companies, get_db, init_db,
                price_for, services, set_setting, settings, uploads_dir)
import audit
import i18n
import backup
import ai
import economics
import overall
import photos
import tenant_files
import diag
import lines
import sheet
import boroda
import yasno
import bas
import guard
import ha
import whatsapp
import homeel
import homegas
import hbot
import naftogaz
import isp
import notes
import banks
from audit import log
from i18n import _

app = Flask(__name__)
app.teardown_appcontext(close_db)
init_db()
auth.init_app(app)
i18n.init_app(app)
backup.init_app(app)
audit.init_app(app)
photos.init_app(app)
tenant_files.init_app(app)
diag.init_app(app)
economics.init_app(app)
overall.init_app(app)
ai.init_app(app)
lines.init_app(app)
yasno.init_app(app)
bas.init_app(app)
guard.init_app(app)
ha.init_app(app)
whatsapp.init_app(app)
homeel.init_app(app)
homegas.init_app(app)
hbot.init_app(app)
naftogaz.init_app(app)
isp.init_app(app)
notes.init_app(app)
banks.init_app(app)
sheet.init_app(app)
boroda.init_app(app)


@app.template_filter("dmy")
def dmy(x):
    """2026-10-22 -> 22.10.2026."""
    from db import to_iso
    iso = to_iso(x)
    return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}" if iso else (x or "")


@app.template_filter("span")
def span(a, b=None):
    """Тривалість оренди між датами: «2 р. 3 міс.» / «5 міс.» / «12 дн.»."""
    from db import to_iso
    i1, i2 = to_iso(a), (to_iso(b) if b else date.today().isoformat())
    if not i1 or not i2:
        return ""
    d1, d2 = date.fromisoformat(i1), date.fromisoformat(i2)
    if d2 < d1:
        return ""
    m = (d2.year - d1.year) * 12 + d2.month - d1.month - (1 if d2.day < d1.day else 0)
    if m <= 0:
        return f"{(d2 - d1).days} {_('дн.')}" if d2 > d1 else ""
    y, m = divmod(m, 12)
    return " ".join(p for p in (f"{y} {_('г.')}" if y else "", f"{m} {_('мес.')}" if m else "") if p)


@app.template_filter("kwh")
def kwh_filter(x):
    """кВт·год без десятих: 3650,85 -> 3 651."""
    return calc.fmt_num(calc.kwh_round(x)) if x is not None and x != "" else ""


@app.template_filter("fromjson")
def fromjson_filter(s):
    try:
        return json.loads(s) if s else []
    except ValueError:
        return []


@app.template_filter("plain")
def plain(x):
    """Число для поля ввода: 1250.0 -> 1250, 9.10 -> 9.1, None -> ''."""
    if x is None or x == "":
        return ""
    return f"{float(x):.4f}".rstrip("0").rstrip(".")


# розділи, на які можна повернутись після перемикання об'єкта (картки конкретних записів — ні: в іншого об'єкта свої id)
SITE_SECTIONS = ("/isp", "/banks", "/notes", "/", "/home", "/gas", "/journal", "/naftogaz", "/ha", "/tenants", "/readings", "/services", "/lines", "/acts", "/economics", "/warehouses", "/ai",
                 "/logs", "/settings", "/companies", "/users")


@app.route("/site/<sid>")
def switch_site(sid):
    from db import SITE_COOKIE, SITES
    if sid not in SITES:
        abort(404)
    if not auth.site_ok(sid):
        abort(403)
    nxt = request.args.get("next") or "/"
    sec = "/" + nxt.split("?")[0].strip("/").split("/")[0]
    sec = sec if sec in SITE_SECTIONS else "/"
    if SITES[sid].get("kind") == "home":             # «Дім» — лише електрика, HA і налаштування
        sec = sec if sec in ("/home", "/gas", "/journal", "/naftogaz", "/ha", "/notes", "/settings", "/logs", "/users") else "/home"
    elif sec in ("/home", "/gas", "/journal", "/naftogaz"):
        sec = "/"
    resp = redirect(sec + ("?view=" + request.args["view"] if sec == "/tenants" and request.args.get("view") else ""))
    resp.set_cookie(SITE_COOKIE, sid, max_age=31536000, samesite="Lax")
    return resp


@app.errorhandler(500)
def server_error(e):
    """Помилка 500: деталі — у файл data/errors.log і журнал дій; адміністратору — текст помилки, щоб надіслати розробнику."""
    import traceback
    from datetime import datetime as _dt
    orig = getattr(e, "original_exception", None) or e
    tb = "".join(traceback.format_exception(type(orig), orig, orig.__traceback__))
    eid = _dt.now().strftime("%Y%m%d-%H%M%S")
    try:
        with open(os.path.join(DATA_DIR, "errors.log"), "a", encoding="utf-8") as f:
            f.write(f"\n===== {eid} {request.method} {request.full_path}\n{tb}")
        log("Ошибка сервера", f"{eid} {request.path}: {type(orig).__name__}: {orig}"[:480])
    except Exception:
        pass
    is_admin = bool(g.get("user")) and g.user["role"] == "admin"
    body = (f"<!doctype html><meta charset=utf-8><title>Помилка</title><body style='font-family:sans-serif;max-width:900px;margin:40px auto'>"
            f"<h2>Помилка сервера</h2><p>Код помилки: <b>{eid}</b>. Сторінка: <code>{request.path}</code></p>"
            "<p><a href='javascript:history.back()'>← Назад</a></p>")
    if is_admin:
        from markupsafe import escape
        body += ("<p>Скопіюйте текст нижче і надішліть розробнику:</p>"
                 f"<pre style='white-space:pre-wrap;background:#f4f4f4;padding:12px;font-size:12px'>{escape(tb[-6000:])}</pre>")
    return body, 500


@app.route("/lang/<code>")
def set_lang(code):
    """Мова інтерфейсу (cookie на рік); повертає на ту ж сторінку."""
    if code not in i18n.LANGS:
        abort(404)
    nxt = request.args.get("next") or "/"
    resp = redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")
    resp.set_cookie("lang", code, max_age=365 * 24 * 3600, samesite="Lax")
    return resp


@app.route("/favicon.ico")
def favicon():
    return app.send_static_file("favicon.ico")


def is_embed():
    """Сторінка відкрита у вікні поверх іншої (⚙ орендаря в Актах): без меню."""
    return request.args.get("embed") == "1" or (request.method == "POST" and request.form.get("_embed") == "1")


@app.after_request
def embed_and_frames(resp):
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")        # вбудовувати сторінки лише в наші ж
    if is_embed() and resp.status_code in (301, 302, 303) and resp.location and resp.location.startswith("/tenants/"):
        loc, _h, frag = resp.location.partition("#")
        resp.location = loc + ("&" if "?" in loc else "?") + "embed=1" + ("#" + frag if frag else "")
    return resp


@app.context_processor
def site_ctx():
    from db import SITES, current_site
    return {"SITES": SITES, "cur_site": current_site(), "site_name": _(SITES[current_site()]["name"]), "embed": is_embed()}


def app_version():
    """Версія з файлу VERSION (в образі — поруч з app.py, у вихідниках — на рівень вище)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "VERSION"), os.path.join(here, "..", "VERSION")):
        try:
            with open(p) as f:
                return f.read().strip()
        except OSError:
            continue
    return "?"


APP_VERSION = app_version()


@app.context_processor
def ctx():
    return {"SERVICE_MODES": SERVICE_MODES, "PAYMENT_TYPES": {k: _(v) for k, v in PAYMENT_TYPES.items()}, "money": calc.fmt_money, "APP_VERSION": APP_VERSION,
            "num": calc.fmt_num, "period_label": i18n.period_label_ui, "S": settings()}


def current_period():
    """По умолчанию — прошлый месяц (показания снимаются в начале следующего)."""
    t = date.today()
    return calc.prev_period(f"{t.year}-{t.month:02d}")


def acts_default_period():
    """Акти за замовчуванням — поточний місяць, а після N-го числа (Налаштування, за замовч. 20) — наступний:
    наприкінці місяця вже готують акти наперед."""
    t = date.today()
    try:
        day = int(settings().get("acts_next_day") or 20)
    except ValueError:
        day = 20
    p = f"{t.year}-{t.month:02d}"
    return calc.next_period(p) if 0 < day < 31 and t.day > day else p


def this_month():
    t = date.today()
    return f"{t.year}-{t.month:02d}"


def get_period(default=None):
    p = request.values.get("period") or default or current_period()
    if not re.fullmatch(r"\d{4}-\d{2}", p):
        abort(400)
    return p


def fnum(name, default=None):
    v = (request.form.get(name) or "").strip().replace(",", ".").replace(" ", "")
    if v == "":
        return default
    try:
        return float(v)
    except ValueError:
        abort(400, _("Некорректное число в поле") + f" {name}")


# ---------------- карта ----------------

@app.route("/")
def index():
    from db import SITES, current_site
    if SITES[current_site()].get("kind") == "home":
        return redirect(url_for("home.page"))
    s = settings()
    return render_template("map.html", plan=s.get("plan_image"),
                           plan_w=s.get("plan_w"), plan_h=s.get("plan_h"),
                           cats=[dict(c) for c in categories()])


@app.route("/api/warehouses")
def api_warehouses():
    db = get_db()
    s = settings()
    out = []
    for w in db.execute("SELECT w.*, t.name AS tenant_name, t.payment_type FROM warehouses w "
                        "LEFT JOIN tenants t ON t.id=w.tenant_id ORDER BY w.name COLLATE NOCASE"):
        d = dict(w)
        d["polygon"] = json.loads(w["polygon"]) if w["polygon"] else None
        d["price"] = calc.rent_price(w, w["payment_type"], s)
        d["photos"] = photos.photos_for(w["id"])
        prev = db.execute("SELECT tenant_name, rent, started, ended, contract_no, payment_type FROM warehouse_tenancy "
                          "WHERE warehouse_id=? ORDER BY COALESCE(ended, '') DESC, id DESC LIMIT 1", (w["id"],)).fetchone()
        d["prev"] = dict(prev) if prev else None
        out.append(d)
    return jsonify(out)


@app.route("/api/warehouses/<int:wid>/polygon", methods=["POST"])
def api_polygon(wid):
    poly = request.get_json(force=True).get("polygon")
    db = get_db()
    db.execute("UPDATE warehouses SET polygon=? WHERE id=?", (json.dumps(poly) if poly else None, wid))
    db.commit()
    return jsonify(ok=True)


def clean_text(v):
    """Вставлений текст: прибрати \r, зайві порожні рядки по краях; порожньо -> None."""
    v = (v or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return v[:20000] or None


@app.route("/api/warehouses/<int:wid>/description", methods=["POST"])
def api_description(wid):
    """Опис об'єкта з картки на мапі."""
    db = get_db()
    wh = db.execute("SELECT name FROM warehouses WHERE id=?", (wid,)).fetchone()
    if not wh:
        abort(404)
    form = not request.is_json                       # форма в блоці «Фото й опис» картки складу
    text = clean_text(request.form.get("description") if form else (request.get_json() or {}).get("description"))
    db.execute("UPDATE warehouses SET description=? WHERE id=?", (text, wid))
    log("Описание склада изменено", wh["name"], commit=False)
    db.commit()
    if form:
        flash(_("Описание сохранено"))
        return redirect(url_for("warehouse_edit", wid=wid) + "#photos")
    return jsonify(ok=True, description=text)


@app.route("/api/warehouses/<int:wid>/category", methods=["POST"])
def api_category(wid):
    """Підкатегорія складу з мапи: наявна (category_id) або нова (new_name — створюється)."""
    db = get_db()
    d = request.get_json(force=True) or {}
    w = db.execute("SELECT name FROM warehouses WHERE id=?", (wid,)).fetchone()
    if not w:
        abort(404)
    cid = d.get("category_id")
    name = (d.get("new_name") or "").strip()
    if name:
        row = db.execute("SELECT id FROM warehouse_categories WHERE lower(trim(name))=lower(?)", (name,)).fetchone()
        cid = row["id"] if row else db.execute(
            "INSERT INTO warehouse_categories(name, sort) VALUES (?, (SELECT COALESCE(MAX(sort), 0) + 10 "
            "FROM warehouse_categories))", (name,)).lastrowid
        if not row:
            log("Подкатегория добавлена", name, commit=False)
    elif cid not in (None, ""):
        cid = int(cid)
        if not db.execute("SELECT 1 FROM warehouse_categories WHERE id=?", (cid,)).fetchone():
            abort(400)
    else:
        cid = None
    db.execute("UPDATE warehouses SET category_id=? WHERE id=?", (cid, wid))
    db.commit()
    return jsonify(ok=True, category_id=cid, categories=[dict(c) for c in categories()])


@app.route("/uploads/<path:name>")
def uploads(name):
    return send_from_directory(uploads_dir(), name)


# ---------------- склады ----------------

def set_price(wid, new_price, kind="set"):
    """Записати нову ціну складу (за м²/міс) та зберегти зміну в історії (з % зміни)."""
    db = get_db()
    w = db.execute("SELECT w.price_m2, w.name, w.area, t.name AS tname, t.payment_type FROM warehouses w "
                   "LEFT JOIN tenants t ON t.id=w.tenant_id WHERE w.id=?", (wid,)).fetchone()
    old = w["price_m2"] if w else None
    if new_price is None or (old is not None and abs((old or 0) - new_price) < 1e-9):
        return False
    pct = round((new_price / old - 1) * 100, 2) if old else None
    db.execute("UPDATE warehouses SET price_m2=? WHERE id=?", (new_price, wid))
    db.execute("INSERT INTO price_history(warehouse_id, old_price, new_price, tenant_name, payment_type, kind, pct, area, "
               "username) VALUES (?,?,?,?,?,?,?,?,?)",
               (wid, old, new_price, w["tname"] if w else None, w["payment_type"] if w else None, kind, pct,
                w["area"] if w else None, g.user["username"] if g.get("user") else None))
    log("Повышение цены склада" if kind == "increase" else "Цена склада изменена",
        f"{w['name'] if w else wid}: {calc.fmt_money(old or 0)} → {calc.fmt_money(new_price)} грн/м²"
        + (f" ({pct:+.2f}%)" if pct is not None else ""), commit=False)
    return True


def remind_final_act(old_tid, um=None):
    """Після зміни/звільнення складу: нагадати сформувати колишньому орендарю акт за місяць виїзду (комунальні)."""
    if not old_tid:
        return
    db = get_db()
    t = db.execute("SELECT name FROM tenants WHERE id=?", (old_tid,)).fetchone()
    um = um or this_month()
    ap = calc.next_period(um) if settings().get("util_shift", "1") == "1" else um
    if t and not db.execute("SELECT 1 FROM acts WHERE tenant_id=? AND period=?", (old_tid, ap)).fetchone():
        flash(_("Не забудьте сформировать акт для «{t}» за {a} (коммунальные за {u}) во вкладке «Акты» — "
                "он посчитается по складам, которые были у арендатора в том месяце.").format(
            t=t["name"], a=calc.period_label(ap), u=calc.period_label(um)))


def form_price(prefix=""):
    """Ціна за м² з форми: або явно за м², або з суми за місяць ÷ площа."""
    rate = fnum(prefix + "price_m2")
    month = fnum(prefix + "price_month")
    area = fnum(prefix + "area_hint") or fnum(prefix + "area")
    if rate is None and month is not None and area:
        rate = round(month / area, 4)
    return rate

@app.route("/warehouses")
def warehouses():
    db = get_db()
    s = settings()
    rows = db.execute("SELECT w.*, t.name AS tenant_name, t.payment_type, c.name AS cat_name FROM warehouses w "
                      "LEFT JOIN tenants t ON t.id=w.tenant_id LEFT JOIN warehouse_categories c ON c.id=w.category_id "
                      "ORDER BY c.id IS NULL, c.sort, c.name, w.name").fetchall()
    items = [(w, calc.rent_price(w, w["payment_type"], s)) for w in rows]
    tot = {"area": sum(w["area"] for w in rows),
           "rented": sum(w["area"] for w in rows if w["tenant_id"])}
    return render_template("warehouses.html", items=items, tot=tot)


@app.route("/warehouses/new", methods=["GET", "POST"])
@app.route("/warehouses/<int:wid>", methods=["GET", "POST"])
def warehouse_edit(wid=None):
    db = get_db()
    wh = db.execute("SELECT * FROM warehouses WHERE id=?", (wid,)).fetchone() if wid else None
    if wid and not wh:
        abort(404)
    if request.method == "POST":
        if request.form.get("delete"):
            err = auth.check_pin(request.form.get("pin"))
            if err:
                flash(err)
                return redirect(url_for("warehouse_edit", wid=wid))
            photos.remove_warehouse_photos(wid)
            db.execute("DELETE FROM warehouses WHERE id=?", (wid,))
            db.commit()
            flash(_("Склад удалён"))
            return redirect(url_for("warehouses"))
        vals = (request.form["name"].strip(), fnum("area", 0), request.form.get("tenant_id") or None,
                request.form.get("color") if request.form.get("use_color") else None,
                request.form.get("note", "").strip(), request.form.get("category_id", type=int),
                fnum("adjacent_area"))
        if wh:
            db.execute("UPDATE warehouses SET name=?, area=?, tenant_id=?, color=?, note=?, category_id=?, "
                       "adjacent_area=? WHERE id=?", vals + (wid,))
            if wh["tenant_id"] and str(wh["tenant_id"]) != str(vals[2] or ""):
                remind_final_act(wh["tenant_id"])
        else:
            wid = db.execute("INSERT INTO warehouses(name, area, tenant_id, color, note, category_id, adjacent_area) "
                             "VALUES (?,?,?,?,?,?,?)", vals).lastrowid
        from db import to_iso
        since = to_iso(request.form.get("tenant_since")) or ""
        if since and vals[2]:                            # «Орендує з» — вручну (тригер ставить сьогоднішню дату)
            db.execute("UPDATE warehouses SET tenant_since=? WHERE id=?", (since, wid))
        set_price(wid, form_price())
        db.commit()
        flash(_("Сохранено"))
        return redirect(url_for("warehouse_edit", wid=wid))
    tenants = db.execute("SELECT id, name FROM tenants WHERE active=1 ORDER BY name").fetchall()
    meters = db.execute("SELECT m.*, s.name AS svc_name FROM meters m LEFT JOIN services s ON s.id=m.service_id "
                        "WHERE warehouse_id=? ORDER BY s.sort", (wid,)).fetchall() if wid else []
    pt = None
    if wh and wh["tenant_id"]:
        r = db.execute("SELECT payment_type FROM tenants WHERE id=?", (wh["tenant_id"],)).fetchone()
        pt = r["payment_type"] if r else None
    price = calc.rent_price(wh, pt) if wh else None
    history = db.execute("SELECT * FROM price_history WHERE warehouse_id=? ORDER BY id DESC LIMIT 30",
                         (wid,)).fetchall() if wid else []
    power_lines = db.execute("SELECT id, name FROM power_lines WHERE active=1 ORDER BY sort, id").fetchall()
    cur_tenant = db.execute("SELECT * FROM tenants WHERE id=?", (wh["tenant_id"],)).fetchone() \
        if wh and wh["tenant_id"] else None
    tenancy = db.execute("SELECT * FROM warehouse_tenancy WHERE warehouse_id=? ORDER BY COALESCE(ended, '') DESC, id DESC",
                         (wid,)).fetchall() if wid else []
    plans, before = [], (price["total"] if price else 0, wh["price_m2"] if wh else None)
    for pl in (calc.price_plans(wid, db) if wh else []):
        if pl["applied_at"]:
            continue
        p_ = calc.rent_price({**dict(wh), "price_m2": pl["price_m2"]}, pt)
        plans.append({"p": pl, "price": p_, "delta": calc.r2(p_["total"] - before[0]),
                      "pct": (pl["price_m2"] / before[1] - 1) * 100 if before[1] else None})
        before = (p_["total"], pl["price_m2"])     # наступне підвищення — від цієї ціни
    return render_template("warehouse_edit.html", wh=wh, tenants=tenants, meters=meters, price=price, pt=pt, plans=plans,
                           history=history, meter_services=[sv for sv in services() if sv["mode"] == "meter" or (sv["mode"] == "share" and sv["has_main"])], power_lines=power_lines,
                           cats=categories(), cur_tenant=cur_tenant, tenancy=tenancy, today=date.today().isoformat())


@app.route("/warehouses/<int:wid>/move_out", methods=["POST"])
def warehouse_move_out(wid):
    """«З'їхав» з картки складу: звільнити лише цей склад з датою виїзду; оренда за місяць виїзду — по днях.
    Якщо інших складів в орендаря не лишилось — він стає неактивним."""
    db = get_db()
    wh = db.execute("SELECT w.*, t.name AS tname FROM warehouses w JOIN tenants t ON t.id=w.tenant_id WHERE w.id=?",
                    (wid,)).fetchone()
    if not wh:
        abort(404)
    day = request.form.get("date", "")
    try:
        date.fromisoformat(day)
    except ValueError:
        flash(_("Укажите дату выезда"))
        return redirect(url_for("warehouse_edit", wid=wid))
    tid = wh["tenant_id"]
    last = db.execute("SELECT COALESCE(MAX(id), 0) FROM warehouse_tenancy").fetchone()[0]
    db.execute("UPDATE warehouses SET tenant_id=NULL WHERE id=?", (wid,))
    db.execute("UPDATE warehouse_tenancy SET ended=?, moved_out=1 WHERE id>? AND warehouse_id=?", (day, last, wid))
    left = db.execute("SELECT COUNT(*) FROM warehouses WHERE tenant_id=?", (tid,)).fetchone()[0]
    if not left:
        db.execute("UPDATE tenants SET active=0, moved_out=? WHERE id=?", (day, tid))
    log("Арендатор выехал", f"{wh['tname']}, {day}; освобождён: {wh['name']}", commit=False)
    db.commit()
    calc.reset_tenancy_cache()
    flash(_("Арендатор выехал, склады освобождены") + f": {wh['name']}"
          + ("" if left else " · " + _("других складов у арендатора нет — он помечен неактивным")))
    remind_final_act(tid, day[:7])
    return redirect(url_for("warehouse_edit", wid=wid))


@app.route("/tenancy/<int:hid>", methods=["POST"])
def tenancy_edit(hid):
    """Виправити запис історії оренди (дати, договір, сума) або видалити його."""
    db = get_db()
    h = db.execute("SELECT * FROM warehouse_tenancy WHERE id=?", (hid,)).fetchone()
    if not h:
        abort(404)
    from db import to_iso
    if request.form.get("delete"):
        db.execute("DELETE FROM warehouse_tenancy WHERE id=?", (hid,))
        log("Запись истории аренды удалена", f"{h['tenant_name']}: {h['started'] or '…'} — {h['ended'] or '…'}", commit=False)
        flash(_("Запись удалена"))
    else:
        rent = fnum("rent")
        db.execute("UPDATE warehouse_tenancy SET started=?, ended=?, contract_no=?, contract_date=?, rent=?, "
                   "price_m2=CASE WHEN ? IS NOT NULL AND area > 0 THEN ROUND(? / area, 4) ELSE price_m2 END, note=?, moved_out=? "
                   "WHERE id=?", (to_iso(request.form.get("started")), to_iso(request.form.get("ended")),
                                  request.form.get("contract_no", "").strip() or None,
                                  to_iso(request.form.get("contract_date")) or request.form.get("contract_date") or None, rent if rent is not None else h["rent"],
                                  rent, rent, request.form.get("note", "").strip() or None,
                                  1 if request.form.get("moved_out") else 0, hid))
        log("Запись истории аренды изменена", h["tenant_name"] or "", commit=False)
        flash(_("Сохранено"))
    db.commit()
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//")
                    else url_for("warehouse_edit", wid=h["warehouse_id"]) + "#tenancy")


@app.route("/warehouses/<int:wid>/raise", methods=["POST"])
def warehouse_raise(wid):
    """Підвищення ціни: на % або до нової ціни (за м² чи за місяць)."""
    db = get_db()
    wh = db.execute("SELECT * FROM warehouses WHERE id=?", (wid,)).fetchone()
    if not wh:
        abort(404)
    old = wh["price_m2"] or 0
    pct = fnum("raise_pct")
    new = fnum("raise_m2")
    month = fnum("raise_month")
    if new is None and month is not None and wh["area"]:
        new = round(month / wh["area"], 4)
    if new is None and pct is not None:
        new = round(old * (1 + pct / 100), 4)
    if not new or new <= 0:
        flash(_("Укажите процент или новую цену"))
    elif set_price(wid, new, kind="increase"):
        db.commit()
        p = (new / old - 1) * 100 if old else 0
        flash(_("Цена повышена") + f": {calc.fmt_money(old)} → {calc.fmt_money(new)} грн/м² ({p:+.2f}%)")
    return redirect(url_for("warehouse_edit", wid=wid) + "#price")


@app.route("/warehouses/<int:wid>/plan", methods=["POST"])
def price_plan_add(wid):
    """Запланувати підвищення: нова ціна (за м² або сума за місяць) з дати."""
    db = get_db()
    wh = db.execute("SELECT * FROM warehouses WHERE id=?", (wid,)).fetchone()
    if not wh:
        abort(404)
    from db import to_iso
    day = to_iso(request.form.get("plan_date"))
    new = _plan_price_from_form(wh, day) if day else None
    if not day or not new or new <= 0:
        flash(_("Укажите новую цену и дату"))
        return _plan_back(wid)
    db.execute("INSERT INTO price_plans(warehouse_id, from_date, price_m2, note, username) VALUES (?,?,?,?,?)",
               (wid, day, new, request.form.get("plan_note", "").strip() or None,
                g.user["username"] if g.get("user") else None))
    log("Запланировано повышение цены", f"{wh['name']}: с {day} — {calc.fmt_money(new)} грн/м²", commit=False)
    db.commit()
    flash(_("Повышение запланировано") + f": {day[8:10]}.{day[5:7]}.{day[:4]} — {calc.fmt_money(new * (wh['area'] or 0))} "
          + _("грн/мес"))
    apply_due_plans()
    return _plan_back(wid)


def _plan_back(wid):
    """Куди повернутись після дії з планом: у вкладку «План цін» Економіки (next) або в картку складу."""
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//")
                    else url_for("warehouse_edit", wid=wid) + "#price")


def _plan_base_price(wh, day, exclude_pid=None):
    """Ціна, від якої рахується підвищення з дати day: попередній незастосований план або поточна ціна."""
    r = get_db().execute("SELECT price_m2 FROM price_plans WHERE warehouse_id=? AND applied_at IS NULL AND from_date<? "
                         "AND id IS NOT ? ORDER BY from_date DESC, id DESC LIMIT 1",
                         (wh["id"], day, exclude_pid)).fetchone()
    return r["price_m2"] if r else wh["price_m2"]


def _plan_price_from_form(wh, day, exclude_pid=None):
    """Нова ціна за м² з форми: напряму (plan_m2), із суми за місяць (plan_month) або з відсотка (plan_pct)."""
    def by(k):
        v = fnum("plan_" + k)
        if v is None:
            return None
        if k == "m2":
            return v
        if k == "month":
            return round(v / wh["area"], 4) if wh["area"] else None
        base = _plan_base_price(wh, day, exclude_pid)       # pct — від ціни перед цим підвищенням
        return round(base * (1 + v / 100), 4) if base else None
    src = request.form.get("plan_src")                      # яке поле змінили останнім — воно головне
    order = [src] + [k for k in ("m2", "month", "pct") if k != src] if src in ("m2", "month", "pct") \
        else ["m2", "month", "pct"]
    for k in order:
        new = by(k)
        if new is not None:
            return new
    return None


@app.route("/plans/<int:pid>/edit", methods=["POST"])
def price_plan_edit(pid):
    """Змінити заплановане підвищення: дату, нову ціну (за м² / за місяць / у %) і заметку."""
    db = get_db()
    pl = db.execute("SELECT p.*, w.name, w.area, w.price_m2 AS cur_m2 FROM price_plans p "
                    "JOIN warehouses w ON w.id=p.warehouse_id WHERE p.id=? AND p.applied_at IS NULL", (pid,)).fetchone()
    if not pl:
        abort(404)
    from db import to_iso
    day = to_iso(request.form.get("plan_date")) or pl["from_date"]
    wh = {"id": pl["warehouse_id"], "area": pl["area"], "price_m2": pl["cur_m2"]}
    new = _plan_price_from_form(wh, day, exclude_pid=pid) or pl["price_m2"]
    if new <= 0:
        flash(_("Укажите новую цену и дату"))
        return _plan_back(pl["warehouse_id"])
    note = request.form.get("plan_note", "").strip() or None
    db.execute("UPDATE price_plans SET from_date=?, price_m2=?, note=? WHERE id=?", (day, new, note, pid))
    log("Плановое повышение изменено",
        f"{pl['name']}: с {pl['from_date']} — {calc.fmt_money(pl['price_m2'])} → с {day} — {calc.fmt_money(new)} грн/м²",
        commit=False)
    db.commit()
    flash(_("Плановое повышение изменено") + f": {pl['name']} — {day[8:10]}.{day[5:7]}.{day[:4]}, "
          + f"{calc.fmt_money(new * (pl['area'] or 0))} " + _("грн/мес"))
    apply_due_plans()
    return _plan_back(pl["warehouse_id"])


@app.route("/warehouses/<int:wid>/plan/<int:pid>/delete", methods=["POST"])
def price_plan_delete(wid, pid):
    db = get_db()
    pl = db.execute("SELECT p.*, w.name FROM price_plans p JOIN warehouses w ON w.id=p.warehouse_id "
                    "WHERE p.id=? AND p.warehouse_id=? AND p.applied_at IS NULL", (pid, wid)).fetchone()
    if not pl:
        abort(404)
    db.execute("DELETE FROM price_plans WHERE id=?", (pid,))
    log("Плановое повышение отменено", f"{pl['name']}: с {pl['from_date']} — {calc.fmt_money(pl['price_m2'])} грн/м²",
        commit=False)
    db.commit()
    flash(_("Плановое повышение отменено"))
    return _plan_back(wid)


def apply_due_plans():
    """Настала дата планового підвищення — нова ціна стає діючою (з записом в історію цін)."""
    db = get_db()
    try:
        due = db.execute("SELECT * FROM price_plans WHERE applied_at IS NULL AND from_date<=date('now','localtime') "
                         "ORDER BY from_date, id").fetchall()
    except Exception:  # noqa — таблиці ще немає
        return
    for pl in due:
        old = db.execute("SELECT price_m2 FROM warehouses WHERE id=?", (pl["warehouse_id"],)).fetchone()
        if old is None:
            continue
        set_price(pl["warehouse_id"], pl["price_m2"], kind="increase")
        db.execute("UPDATE price_plans SET applied_at=datetime('now','localtime'), old_price=? WHERE id=?",
                   (old["price_m2"], pl["id"]))
    if due:
        db.commit()
        calc.reset_tenancy_cache()


@app.before_request
def _apply_due_plans():
    if g.get("user") and request.endpoint not in (None, "static"):
        apply_due_plans()


@app.route("/warehouses/<int:wid>/price/<int:hid>/delete", methods=["POST"])
def price_delete(wid, hid):
    """Видалити запис з історії цін. Якщо це остання (діюча) ціна — склад повертається до попередньої."""
    db = get_db()
    h = db.execute("SELECT * FROM price_history WHERE id=? AND warehouse_id=?", (hid, wid)).fetchone()
    wh = db.execute("SELECT * FROM warehouses WHERE id=?", (wid,)).fetchone()
    if not h or not wh:
        abort(404)
    last = db.execute("SELECT id FROM price_history WHERE warehouse_id=? ORDER BY id DESC LIMIT 1", (wid,)).fetchone()
    db.execute("DELETE FROM price_history WHERE id=?", (hid,))
    msg = f"{wh['name']}: {calc.fmt_money(h['new_price'])} грн/м² ({(h['changed_at'] or '')[:16]})"
    if last and last["id"] == hid:
        db.execute("UPDATE warehouses SET price_m2=? WHERE id=?", (h["old_price"], wid))
        msg += " → " + (calc.fmt_money(h["old_price"]) if h["old_price"] is not None else "—")
        flash(_("Цена удалена, вернулась предыдущая") + (f": {calc.fmt_money(h['old_price'])} грн/м²"
                                                          if h["old_price"] is not None else ""))
    else:
        nxt = db.execute("SELECT id, new_price FROM price_history WHERE warehouse_id=? AND id>? ORDER BY id LIMIT 1",
                         (wid, hid)).fetchone()
        if nxt:   # склеїти ланцюжок: наступна зміна тепер рахується від попередньої ціни
            pct = round((nxt["new_price"] / h["old_price"] - 1) * 100, 2) if h["old_price"] else None
            db.execute("UPDATE price_history SET old_price=?, pct=? WHERE id=?", (h["old_price"], pct, nxt["id"]))
        flash(_("Запись удалена из истории цены"))
    log("Цена склада удалена", msg, commit=False)
    db.commit()
    return redirect(url_for("warehouse_edit", wid=wid) + "#price")


@app.route("/warehouses/<int:wid>/meters", methods=["POST"])
def meter_save(wid):
    db = get_db()
    mid = request.form.get("meter_id")
    if request.form.get("delete") and mid:
        err = auth.check_pin(request.form.get("pin"))
        if err:
            flash(err)
            return redirect(url_for("warehouse_edit", wid=wid) + "#meters")
        m_ = db.execute("SELECT serial FROM meters WHERE id=?", (mid,)).fetchone()
        db.execute("DELETE FROM meters WHERE id=? AND warehouse_id=?", (mid, wid))
        log("Счётчик удалён", f"склад {wid}" + (f", №{m_['serial']}" if m_ and m_["serial"] else ""), commit=False)
    elif mid:
        db.execute("UPDATE meters SET service_id=?, serial=?, coef=?, initial_value=?, active=?, line_id=?, "
                   "has_reactive=? WHERE id=? AND warehouse_id=?",
                   (request.form.get("service_id", type=int), request.form.get("serial", "").strip(), fnum("coef", 1),
                    fnum("initial_value", 0), 1 if request.form.get("active") else 0,
                    request.form.get("line_id", type=int), 1 if request.form.get("has_reactive") else 0, mid, wid))
    else:
        db.execute("INSERT INTO meters(warehouse_id, service_id, resource, serial, coef, initial_value, line_id, "
                   "has_reactive) VALUES (?,?,'svc',?,?,?,?,?)",
                   (wid, request.form.get("service_id", type=int), request.form.get("serial", "").strip(),
                    fnum("coef", 1), fnum("initial_value", 0), request.form.get("line_id", type=int),
                    1 if request.form.get("has_reactive") else 0))
    db.commit()
    flash(_("Счётчики обновлены"))
    return redirect(url_for("warehouse_edit", wid=wid) + "#meters")


# ---------------- контакты (арендаторы) ----------------

@app.route("/tenants")
def tenants():
    db = get_db()
    st = settings()
    q = request.args.get("q", "").strip()
    rows = db.execute(
        "SELECT t.*, c.name AS company_name, c.vat_payer FROM tenants t "
        "LEFT JOIN companies c ON c.id=t.company_id ORDER BY t.active DESC, t.name").fetchall()
    items = []
    for t in rows:
        contacts = db.execute("SELECT * FROM tenant_contacts WHERE tenant_id=? ORDER BY id", (t["id"],)).fetchall()
        whs = db.execute("SELECT * FROM warehouses WHERE tenant_id=? ORDER BY name", (t["id"],)).fetchall()
        rent = calc.r2(sum(calc.rent_price(w, t["payment_type"], st)["total"] for w in whs))
        hay = " ".join(str(x or "") for x in [t["name"], t["edrpou"], t["contract_no"], t["company_name"]]
                       + [f"{c['name']} {c['phone']}" for c in contacts] + [w["name"] for w in whs]).lower()
        if q and q.lower() not in hay:
            continue
        items.append({"t": t, "contacts": contacts, "whs": whs, "rent": rent})
    active = [it for it in items if it["t"]["active"]]
    gone = [it for it in items if not it["t"]["active"]]
    view = request.args.get("view") or request.cookies.get("tenants_view") or "sheet"
    view = view if view in ("sheet", "cards") else "sheet"
    cat = request.args.get("cat", "")
    groups, grand = sheet.build(q, cat) if view == "sheet" else ([], {})
    all_whs = db.execute("SELECT w.id, w.name, w.area, w.category_id, t.name AS tenant FROM warehouses w "
                         "LEFT JOIN tenants t ON t.id=w.tenant_id ORDER BY w.name COLLATE NOCASE").fetchall()
    resp = app.make_response(render_template("tenants.html", items=active, gone=gone, q=q, view=view, groups=groups,
                                             grand=grand, cats=categories(), all_whs=all_whs, cat=cat,
                                             tenant_names=[r["name"] for r in db.execute(
                                                 "SELECT name FROM tenants WHERE active=1 ORDER BY name COLLATE NOCASE")]))
    if request.args.get("view"):
        resp.set_cookie("tenants_view", view, max_age=31536000, samesite="Lax")
    return resp


TENANT_FIELDS = ["name", "legal_name", "edrpou", "ipn", "iban", "bank", "mfo", "address", "party_type", "passport_series", "passport_number",
                 "passport_issued", "contact", "director_position", "basis", "payment_type", "contract_no",
                 "contract_date", "contract_end", "deposit_date", "deposit_note", "activity", "note"]


@app.route("/tenants/<int:tid>/contract", methods=["POST"])
def tenant_add_contract(tid):
    """Ще один договір того ж орендаря: окрема картка зі своїми складами, частками й актами;
    реквізити в актах — з основної картки."""
    db = get_db()
    t = db.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    if not t:
        abort(404)
    root = db.execute("SELECT * FROM tenants WHERE id=?", (t["parent_id"],)).fetchone() if t["parent_id"] else t
    n = 1 + db.execute("SELECT COUNT(*) FROM tenants WHERE parent_id=?", (root["id"],)).fetchone()[0]
    cols = [f for f in TENANT_FIELDS if f not in ("contract_no", "contract_date", "contract_end", "deposit_date",
                                                  "deposit_note", "name", "legal_name", "note")]
    vals = [root[f] for f in cols]
    new = db.execute(f"INSERT INTO tenants({', '.join(cols)}, name, company_id, active, parent_id) "
                     f"VALUES ({', '.join('?' * len(cols))}, ?, ?, 1, ?)",
                     vals + [f"{root['name']} (договір {n + 1})", root["company_id"], root["id"]]).lastrowid
    db.commit()
    log("Добавлен договор арендатора", f"{root['name']}: договор {n + 1}")
    flash(_("Создана карточка ещё одного договора. Укажите № и дату договора, добавьте склады и доли услуг."))
    return redirect(url_for("tenant_edit", tid=new))


@app.route("/tenants/<int:tid>/move_out", methods=["POST"])
def tenant_move_out(tid):
    """Кнопка «З'їхав»: звільнити склади з датою виїзду; оренда за місяць виїзду — лише за дні до виїзду."""
    db = get_db()
    t = db.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()
    if not t:
        abort(404)
    day = request.form.get("date", "")
    try:
        date.fromisoformat(day)
    except ValueError:
        flash(_("Укажите дату выезда"))
        return redirect(url_for("tenant_edit", tid=tid))
    last = db.execute("SELECT COALESCE(MAX(id), 0) FROM warehouse_tenancy").fetchone()[0]
    freed = [r["name"] for r in db.execute("SELECT name FROM warehouses WHERE tenant_id=? ORDER BY name", (tid,))]
    db.execute("UPDATE warehouses SET tenant_id=NULL WHERE tenant_id=?", (tid,))
    # тригер історії ставить «по» = сьогодні — ставимо фактичну дату виїзду
    db.execute("UPDATE warehouse_tenancy SET ended=?, moved_out=1 WHERE id>? AND tenant_id=?", (day, last, tid))
    db.execute("UPDATE tenants SET active=0, moved_out=? WHERE id=?", (day, tid))
    log("Арендатор выехал", f"{t['name']}, {day}" + (f"; освобождены: {', '.join(freed)}" if freed else ""), commit=False)
    db.commit()
    calc.reset_tenancy_cache()
    flash(_("Арендатор выехал, склады освобождены") + (": " + ", ".join(freed) if freed else ""))
    if freed:
        remind_final_act(tid, day[:7])
    return redirect(url_for("tenant_edit", tid=tid))


@app.route("/tenants/new", methods=["GET", "POST"])
@app.route("/tenants/<int:tid>", methods=["GET", "POST"])
def tenant_edit(tid=None):
    db = get_db()
    t = db.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone() if tid else None
    if tid and not t:
        abort(404)
    if request.method == "POST":
        if request.form.get("delete"):
            db.execute("UPDATE warehouses SET tenant_id=NULL WHERE tenant_id=?", (tid,))   # спершу — щоб історія оренди зберегла назву
            if db.execute("SELECT 1 FROM acts WHERE tenant_id=?", (tid,)).fetchone():
                db.execute("UPDATE tenants SET active=0 WHERE id=?", (tid,))
                flash(_("У контакта есть акты — он помечен неактивным"))
            else:
                tenant_files.remove_tenant_files(tid)
                db.execute("DELETE FROM tenants WHERE id=?", (tid,))
                flash(_("Контакт удалён"))
            db.execute("UPDATE warehouses SET tenant_id=NULL WHERE tenant_id=?", (tid,))
            db.commit()
            return redirect(url_for("tenants"))
        vals = [request.form.get(f, "").strip() for f in TENANT_FIELDS]
        active = 1 if request.form.get("active") else 0
        vals += [request.form.get("company_id") or None, fnum("deposit_amount"), active]
        cols = TENANT_FIELDS + ["company_id", "deposit_amount", "active"]
        if t:
            db.execute(f"UPDATE tenants SET {', '.join(f + '=?' for f in cols)} WHERE id=?", vals + [tid])
            if t["active"] and not active:              # виїхав: звільняємо склади, фіксуємо дату
                freed = [r["name"] for r in db.execute("SELECT name FROM warehouses WHERE tenant_id=?", (tid,))]
                last = db.execute("SELECT COALESCE(MAX(id), 0) FROM warehouse_tenancy").fetchone()[0]
                db.execute("UPDATE warehouses SET tenant_id=NULL WHERE tenant_id=?", (tid,))
                db.execute("UPDATE warehouse_tenancy SET moved_out=1 WHERE id>? AND tenant_id=?", (last, tid))
                db.execute("UPDATE tenants SET moved_out=date('now','localtime') WHERE id=?", (tid,))
                log("Арендатор выехал", f"{t['name']}" + (f"; освобождены: {', '.join(freed)}" if freed else ""), commit=False)
                if freed:
                    flash(_("Арендатор выехал, склады освобождены") + ": " + ", ".join(freed))
                    remind_final_act(tid)
            elif not t["active"] and active:
                db.execute("UPDATE tenants SET moved_out=NULL WHERE id=?", (tid,))
        else:
            tid = db.execute(f"INSERT INTO tenants({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                             vals).lastrowid
            # склад і ціна оренди за місяць одразу при створенні
            new_wid = request.form.get("new_wid", type=int)
            if new_wid:
                db.execute("UPDATE warehouses SET tenant_id=? WHERE id=? AND tenant_id IS NULL", (tid, new_wid))
                month = fnum("new_rent_month")
                w = db.execute("SELECT area FROM warehouses WHERE id=?", (new_wid,)).fetchone()
                if month is not None and w and w["area"]:
                    set_price(new_wid, round(month / w["area"], 4))
            # контактные лица из формы создания
            if request.form.get("person_name") or request.form.get("person_phone"):
                db.execute("INSERT INTO tenant_contacts(tenant_id, name, position, phone, email) VALUES (?,?,?,?,?)",
                           (tid, request.form.get("person_name", "").strip(), request.form.get("person_position", "").strip(),
                            request.form.get("person_phone", "").strip(), request.form.get("person_email", "").strip()))
        db.commit()
        flash(_("Сохранено"))
        return redirect(url_for("tenant_edit", tid=tid))

    st = settings()
    parent = db.execute("SELECT id, name, legal_name FROM tenants WHERE id=?", (t["parent_id"],)).fetchone() if t and t["parent_id"] else None
    root_id = parent["id"] if parent else tid
    siblings = db.execute("SELECT id, name, contract_no, active FROM tenants WHERE (parent_id=? OR id=?) AND id<>? ORDER BY id",
                          (root_id, root_id, tid)).fetchall() if tid else []
    whs = db.execute("SELECT * FROM warehouses WHERE tenant_id=? ORDER BY name", (tid,)).fetchall() if tid else []
    pt = t["payment_type"] if t else None
    wh_items = [(w, calc.rent_price(w, pt, st)) for w in whs]
    free = db.execute("SELECT * FROM warehouses WHERE tenant_id IS NULL ORDER BY name").fetchall()
    free_prices = {w["id"]: calc.rent_price(w, None, st)["total"] for w in free}
    contacts = db.execute("SELECT * FROM tenant_contacts WHERE tenant_id=? ORDER BY id", (tid,)).fetchall() if tid else []
    acts = db.execute("SELECT * FROM acts WHERE tenant_id=? ORDER BY period DESC", (tid,)).fetchall() if tid else []
    tot = {"total": calc.r2(sum(p["total"] for _w, p in wh_items)), "vat": calc.r2(sum(p["vat"] for _w, p in wh_items))}
    subs = {r[0] for r in db.execute("SELECT service_id FROM tenant_services WHERE tenant_id=?", (tid,))} if tid else set()
    use_period = request.args.get("up") if re.fullmatch(r"\d{4}-\d{2}", request.args.get("up") or "") \
        else calc.util_period_for(acts_default_period())          # місяць споживання для актів, що зараз готуються
    usage = {r["service_id"]: r["qty"] for r in db.execute(
        "SELECT service_id, qty FROM service_usage WHERE tenant_id=? AND period=?", (tid, use_period))} if tid else {}
    all_svcs = [sv for sv in services() if sv["mode"] not in ("meter", "share")]
    carry = {sv["id"]: calc.amount_for(tid, sv["id"], use_period, db) for sv in all_svcs if sv["mode"] == "amount"} if tid else {}
    meter_svcs = db.execute("SELECT DISTINCT s.name FROM meters m JOIN services s ON s.id=m.service_id "
                            "JOIN warehouses w ON w.id=m.warehouse_id WHERE w.tenant_id=? AND m.active=1",
                            (tid,)).fetchall() if tid else []
    share_svcs = []
    if tid:
        cp = current_period()
        for sv in db.execute("SELECT * FROM services WHERE mode='share' AND active=1 ORDER BY sort, name").fetchall():
            last = db.execute("SELECT from_period FROM tenant_shares WHERE tenant_id=? AND service_id=? AND from_period<=? "
                              "ORDER BY from_period DESC LIMIT 1", (tid, sv["id"], cp)).fetchone()
            share_svcs.append({"s": sv, "pct": calc.tenant_share(tid, sv["id"], cp, db), "since": last["from_period"] if last else None,
                               "total": share_sum(sv["id"], cp)})
    tenancy = db.execute("SELECT h.*, w.name AS wh_name FROM warehouse_tenancy h LEFT JOIN warehouses w "
                         "ON w.id=h.warehouse_id WHERE h.tenant_id=? ORDER BY COALESCE(h.ended, '') DESC, h.id DESC",
                         (tid,)).fetchall() if tid else []
    nav_prev = nav_next = None
    if t:                                   # сусіди в тому ж порядку, що й список орендарів
        ids = db.execute("SELECT id, name FROM tenants ORDER BY active DESC, name").fetchall()
        pos = next((i for i, r in enumerate(ids) if r["id"] == t["id"]), None)
        if pos is not None:
            nav_prev = ids[pos - 1] if pos > 0 else None
            nav_next = ids[pos + 1] if pos + 1 < len(ids) else None
    return render_template("tenant_edit.html", t=t, parent=parent, siblings=siblings, nav_prev=nav_prev, nav_next=nav_next, usage=usage, carry=carry, use_period=use_period, wh_items=wh_items, free=free, contacts=contacts, acts=acts,
                           subs=subs, all_svcs=all_svcs, meter_svcs=meter_svcs, tenancy=tenancy, share_svcs=share_svcs,
                           cur_period=current_period(), today=date.today().isoformat(),
                           tot=tot, companies=companies(), vat=float(st["vat_rate"]), free_prices=free_prices)


@app.route("/tenants/<int:tid>/contacts", methods=["POST"])
def tenant_contacts(tid):
    db = get_db()
    cid = request.form.get("contact_id")
    vals = [request.form.get(f, "").strip() for f in ("name", "position", "phone", "email")]
    if request.form.get("delete") and cid:
        db.execute("DELETE FROM tenant_contacts WHERE id=? AND tenant_id=?", (cid, tid))
    elif cid:
        db.execute("UPDATE tenant_contacts SET name=?, position=?, phone=?, email=?, wa=? WHERE id=? AND tenant_id=?",
                   vals + [1 if request.form.get("wa") else 0, cid, tid])
    elif any(vals):
        db.execute("INSERT INTO tenant_contacts(tenant_id, name, position, phone, email, wa) VALUES (?,?,?,?,?,?)",
                   [tid] + vals + [1 if request.form.get("wa", "1") else 0])
    db.commit()
    return redirect(url_for("tenant_edit", tid=tid) + "#people")


@app.route("/tenants/<int:tid>/warehouses", methods=["POST"])
def tenant_warehouses(tid):
    """Цены по договору для каждого склада контакта + закрепить/открепить склад."""
    db = get_db()
    action = request.form.get("action")
    wid = request.form.get("wid", type=int)
    if request.form.get("detach"):
        action, wid = "detach", request.form.get("detach", type=int)
    if action == "attach" and wid:
        db.execute("UPDATE warehouses SET tenant_id=? WHERE id=? AND tenant_id IS NULL", (tid, wid))
        flash(_("Склад закреплён"))
    elif action == "detach" and wid:
        db.execute("UPDATE warehouses SET tenant_id=NULL WHERE id=? AND tenant_id=?", (wid, tid))
        flash(_("Склад откреплён и стал свободным"))
        remind_final_act(tid)
    elif action == "prices":
        for w in db.execute("SELECT id FROM warehouses WHERE tenant_id=?", (tid,)).fetchall():
            set_price(w["id"], form_price(f"w{w['id']}_"))
        flash(_("Цены сохранены"))
    db.commit()
    return redirect(url_for("tenant_edit", tid=tid) + "#prices")


@app.route("/tenants/<int:tid>/services", methods=["POST"])
def tenant_services(tid):
    db = get_db()
    db.execute("DELETE FROM tenant_services WHERE tenant_id=?", (tid,))
    on = {int(s) for s in request.form.getlist("service_id")}
    # суми / кількості за місяць прямо з картки (послуги «кількість» і «сума вручну»)
    per = request.form.get("use_period") or current_period()
    if re.fullmatch(r"\d{4}-\d{2}", per):
        for k, v in request.form.items():
            if not k.startswith("u_"):
                continue
            sid, val = int(k[2:]), fnum(k)
            if val:
                on.add(sid)                          # вписали суму — послуга підключається
                db.execute("INSERT INTO service_usage(tenant_id, service_id, period, qty) VALUES (?,?,?,?) "
                           "ON CONFLICT(tenant_id, service_id, period) DO UPDATE SET qty=excluded.qty", (tid, sid, per, val))
            else:
                db.execute("DELETE FROM service_usage WHERE tenant_id=? AND service_id=? AND period=?", (tid, sid, per))
    for sid in on:
        db.execute("INSERT INTO tenant_services(tenant_id, service_id) VALUES (?,?)", (tid, sid))
    db.commit()
    flash(_("Услуги сохранены"))
    return redirect(url_for("tenant_edit", tid=tid, up=per) + "#services")


# ---------------- компании-получатели ----------------

COMPANY_FIELDS = ["name", "legal_name", "edrpou", "ipn", "iban", "bank", "mfo", "address", "email", "signer", "signer_position", "basis",
                  "city", "act_prefix", "note"]


@app.route("/companies", methods=["GET", "POST"])
@auth.perm_required("settings")
def companies_page():
    db = get_db()
    if request.method == "POST":
        cid = request.form.get("cid", type=int)
        if request.form.get("action") == "numbering":       # шаблон номера акта
            fmt = (request.form.get("act_num_format") or calc.NUM_DEFAULT).strip()[:60]
            if not re.search(r"\{N+\}|\{ДОГ\}", fmt):
                flash(_("В шаблоне нужен счётчик {N}, {NN} или {NNN}"))
                return redirect(url_for("companies_page") + "#numbering")
            reset = request.form.get("act_num_reset") if request.form.get("act_num_reset") in ("month", "year", "never") else "month"
            start = str(max(1, request.form.get("act_num_start", 1, type=int) or 1))
            for k, v in (("act_num_format", fmt), ("act_num_reset", reset), ("act_num_start", start)):
                db.execute("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
            db.commit()
            log("Нумерация актов изменена", f"{fmt}, сброс: {reset}, с {start}")
            flash(_("Нумерация сохранена — новые номера будут по шаблону. Уже выданные номера не меняются."))
            return redirect(url_for("companies_page") + "#numbering")
        if request.form.get("delete") and cid:
            used = db.execute("SELECT COUNT(*) FROM tenants WHERE company_id=?", (cid,)).fetchone()[0]
            if used:
                flash(_("Компания используется в {n} договорах — сначала переназначьте их или отключите компанию").format(n=used))
            elif overall.in_use(cid):
                flash(_("По компании есть данные в «Общей экономике» (затраты, налог или счёт YASNO) — вместо удаления отключите её (снимите галочку «активна»)"))
            else:
                db.execute("DELETE FROM companies WHERE id=?", (cid,))
                flash(_("Компания удалена"))
        else:
            vals = [request.form.get(f, "").strip() for f in COMPANY_FIELDS]
            pts = ",".join(k for k in PAYMENT_TYPES if request.form.get(f"pt_{k}"))
            f = request.form
            contacts = [{"role": r.strip(), "name": n.strip(), "phone": ph.strip(), "email": em.strip()}
                        for r, n, ph, em in zip(f.getlist("cc_role"), f.getlist("cc_name"), f.getlist("cc_phone"), f.getlist("cc_email"))
                        if (r + n + ph + em).strip()]
            vals += [1 if request.form.get("vat_payer") else 0, 1 if request.form.get("active") else 0, pts,
                     json.dumps(contacts, ensure_ascii=False)]
            cols = COMPANY_FIELDS + ["vat_payer", "active", "pay_types", "contacts"]
            if not vals[0]:
                abort(400, _("Название обязательно"))
            if cid:
                db.execute(f"UPDATE companies SET {', '.join(c + '=?' for c in cols)} WHERE id=?", vals + [cid])
            else:
                db.execute(f"INSERT INTO companies({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
            flash(_("Компания сохранена"))
        db.commit()
        return redirect(url_for("companies_page"))
    rows = db.execute("SELECT c.*, (SELECT COUNT(*) FROM tenants t WHERE t.company_id=c.id AND t.active=1) AS used "
                      "FROM companies c ORDER BY c.active DESC, c.name").fetchall()
    fmt, reset, start = calc.num_format()
    per = acts_default_period()
    samples = [(r["name"], calc.format_act_number(fmt, r["act_prefix"] or "", per, start, "26/10")) for r in rows if r["active"]]
    return render_template("companies.html", rows=rows, num_fmt=fmt, num_reset=reset, num_start=start, num_samples=samples,
                           num_period=per, act_date_example=calc.act_date_short(acts_default_period()))


# ---------------- показания, цены месяца, услуги ----------------

@app.route("/readings", methods=["GET", "POST"])
def readings():
    db = get_db()
    period = get_period()
    if request.method == "POST":
        n_read = n_price = n_qty = 0
        for k, v in request.form.items():
            v = v.strip().replace(",", ".").replace(" ", "")
            if k.startswith("m_"):                                   # показание счётчика
                mid = int(k[2:])
                if v == "":
                    db.execute("DELETE FROM readings WHERE meter_id=? AND period=?", (mid, period))
                else:
                    db.execute("INSERT INTO readings(meter_id, period, value) VALUES (?,?,?) "
                               "ON CONFLICT(meter_id, period) DO UPDATE SET value=excluded.value",
                               (mid, period, float(v)))
                    n_read += 1
            elif k.startswith("p_"):                                 # цена услуги за месяц
                sid = int(k[2:])
                if v == "":
                    db.execute("DELETE FROM service_prices WHERE service_id=? AND period=?", (sid, period))
                else:
                    db.execute("INSERT INTO service_prices(service_id, period, price) VALUES (?,?,?) "
                               "ON CONFLICT(service_id, period) DO UPDATE SET price=excluded.price",
                               (sid, period, float(v)))
                    n_price += 1
            elif k.startswith("sm_"):                                # загальний лічильник послуги «частка» (вода)
                sid = int(k[3:])
                if v == "":
                    db.execute("DELETE FROM service_readings WHERE service_id=? AND period=?", (sid, period))
                else:
                    db.execute("INSERT INTO service_readings(service_id, period, value) VALUES (?,?,?) "
                               "ON CONFLICT(service_id, period) DO UPDATE SET value=excluded.value",
                               (sid, period, float(v)))
                    n_read += 1
            elif k.startswith("q_"):                                 # кол-во (вывозы мусора и т.п.)
                tid, sid = map(int, k[2:].split("_"))
                if v in ("", "0"):
                    db.execute("DELETE FROM service_usage WHERE tenant_id=? AND service_id=? AND period=?",
                               (tid, sid, period))
                else:
                    db.execute("INSERT INTO service_usage(tenant_id, service_id, period, qty) VALUES (?,?,?,?) "
                               "ON CONFLICT(tenant_id, service_id, period) DO UPDATE SET qty=excluded.qty",
                               (tid, sid, period, float(v)))
                    # вписали кількість орендарю без підключеної послуги — підключаємо, інакше в акт не піде
                    db.execute("INSERT OR IGNORE INTO tenant_services(tenant_id, service_id) VALUES (?,?)", (tid, sid))
                    n_qty += 1
        db.commit()
        log("Показания сохранены", f"{calc.period_label(period)}: показаний {n_read}, цен {n_price}, количеств {n_qty}")
        flash(_("Сохранено: показаний {a}, цен {b}, количеств {c}").format(a=n_read, b=n_price, c=n_qty))
        return redirect(url_for("readings", period=period))

    # цены месяца
    svcs = services()
    price_rows = []
    for sv in svcs:
        if sv["mode"] == "amount":                   # сума вносится кожному орендарю окремо — ціни немає
            continue
        own = db.execute("SELECT price FROM service_prices WHERE service_id=? AND period=?", (sv["id"], period)).fetchone()
        last, last_p = price_for(sv["id"], calc.prev_period(period))
        price_rows.append({"s": sv, "price": own["price"] if own else None, "last": last, "last_p": last_p})

    # счётчики
    meters = db.execute("SELECT m.*, w.name AS wh_name, t.name AS tenant_name, s.name AS svc_name, s.unit, s.mode AS svc_mode "
                        "FROM meters m JOIN warehouses w ON w.id=m.warehouse_id "
                        "JOIN services s ON s.id=m.service_id AND s.active=1 "
                        "LEFT JOIN tenants t ON t.id=w.tenant_id "
                        "WHERE m.active=1 ORDER BY w.name, s.sort").fetchall()
    rows = []
    for m in meters:
        prev, prev_p = calc.previous_value(m, period)
        cur = calc.current_value(m["id"], period)
        cons = (cur - prev) * (m["coef"] or 1) if cur is not None else None
        rows.append({"m": m, "prev": prev, "prev_p": prev_p, "cur": cur, "cons": cons})

    # загальні лічильники послуг «частка» (вода: загальний × ціна, ділиться за % орендарів)
    main_rows = []
    for sv in svcs:
        if sv["mode"] != "share" or not sv["has_main"]:
            continue
        cv, pv, pp, _coef = calc.main_values(sv, period, db)
        total, how, cons, _p = calc.share_total(sv, period, db)
        src = lines.resolve_src(sv["main_src"]) if sv["main_src"] else None
        main_rows.append({"s": sv, "cur": cv, "src": src[3] if src else None,
                          "prev": pv, "prev_p": pp,
                          "cons": cons, "total": total, "how": how, "sum_pct": share_sum(sv["id"], period)})

    # количества по договорам (услуги qty)
    qty_svcs = [sv for sv in svcs if sv["mode"] in ("qty", "amount")]
    tenants = db.execute("SELECT id, name FROM tenants WHERE active=1 ORDER BY name").fetchall()
    qty_rows = []
    for t in tenants:
        cells = []
        for sv in qty_svcs:
            sub = db.execute("SELECT 1 FROM tenant_services WHERE tenant_id=? AND service_id=?", (t["id"], sv["id"])).fetchone()
            u = db.execute("SELECT qty FROM service_usage WHERE tenant_id=? AND service_id=? AND period=?",
                           (t["id"], sv["id"], period)).fetchone()
            cells.append({"s": sv, "sub": bool(sub), "qty": u["qty"] if u else None,
                          "carry": calc.amount_for(t["id"], sv["id"], period, db) if sv["mode"] == "amount" else None})
        qty_rows.append({"t": t, "cells": cells})
    qty_rows.sort(key=lambda r: not any(c["sub"] for c in r["cells"]))      # спершу ті, кому послуга підключена

    ph_months = request.args.get("months", 12, type=int)
    ph_months = ph_months if ph_months in (6, 12, 24, 36) else 12
    return render_template("readings.html", period=period, rows=rows, price_rows=price_rows,
                           acts_period=calc.next_period(period) if settings().get("util_shift", "1") == "1" else period,
                           qty_svcs=qty_svcs, qty_rows=qty_rows, ph=price_history(max(period, this_month()), ph_months), ph_months=ph_months,
                           main_rows=main_rows,
                           prev_p=calc.prev_period(period), next_p=calc.next_period(period))


@app.route("/readings/services", methods=["GET", "POST"])
def service_readings_page():
    """«Послуги показники»: загальні лічильники й кількості послуг «частка» по місяцях — таблицею, як електричні."""
    db = get_db()
    if request.method == "POST":
        n = 0
        for k, v in request.form.items():
            mt = re.fullmatch(r"v_(\d+)_(\d{4}-\d{2})", k)
            if not mt:
                continue
            sid, per = int(mt.group(1)), mt.group(2)
            v = v.strip().replace(",", ".").replace(" ", "").replace("\u00a0", "")
            old = db.execute("SELECT value FROM service_readings WHERE service_id=? AND period=?", (sid, per)).fetchone()
            if v == "":
                if old:
                    db.execute("DELETE FROM service_readings WHERE service_id=? AND period=?", (sid, per))
                    n += 1
                continue
            try:
                fv = float(v)
            except ValueError:
                flash(_("Неверное число") + f": {v}")
                continue
            if not old or old["value"] != fv:
                db.execute("INSERT INTO service_readings(service_id, period, value) VALUES (?,?,?) "
                           "ON CONFLICT(service_id, period) DO UPDATE SET value=excluded.value", (sid, per, fv))
                n += 1
        db.commit()
        if n:
            log("Показания услуг сохранены", f"{n}")
        flash(_("Сохранено") + f": {n}")
        return redirect(url_for("service_readings_page", months=request.args.get("months", 12)))
    months = request.args.get("months", 12, type=int)
    months = months if months in (6, 12, 24, 36) else 12
    periods = []
    p = this_month()
    for _i in range(months):
        periods.append(p)
        p = calc.prev_period(p)
    svcs = [sv for sv in services() if sv["mode"] == "share" and sv["has_main"] and sv["active"]]
    cols = []
    for sv in svcs:
        src = lines.resolve_src(sv["main_src"]) if sv["main_src"] else None
        data = {}
        for per in periods:
            cv, pv, pp, coef = calc.main_values(sv, per, db)
            total, how, cons, price = calc.share_total(sv, per, db)
            data[per] = {"v": cv, "cons": cons, "sum": total}
        cols.append({"s": sv, "kind": "src" if src else ("qty" if sv["has_main"] == 2 else "meter"),
                     "src": src[3] if src else None, "data": data, "pct": share_sum(sv["id"], periods[0])})
    return render_template("service_readings.html", cols=cols, periods=periods, months=months, cur=this_month())


@app.route("/prices/cell", methods=["POST"])
def price_cell():
    """Ціна послуги за будь-який місяць прямо з таблиці «Ціни за місяцями». Порожнє — видалити ціну місяця."""
    d = request.get_json(silent=True) or {}
    try:
        sid = int(d.get("sid"))
    except (TypeError, ValueError):
        abort(400)
    per = str(d.get("period") or "")
    if not re.fullmatch(r"\d{4}-\d{2}", per):
        abort(400)
    db = get_db()
    sv = db.execute("SELECT name FROM services WHERE id=?", (sid,)).fetchone()
    if not sv:
        abort(404)
    v = str(d.get("value") or "").strip().replace(",", ".").replace(" ", "").replace("\u00a0", "")
    if v == "":
        db.execute("DELETE FROM service_prices WHERE service_id=? AND period=?", (sid, per))
        log("Цена услуги удалена", f"{sv['name']}, {calc.period_label(per)}", commit=False)
        price = None
    else:
        try:
            price = float(v)
        except ValueError:
            return jsonify(ok=False, error=_("Введите число")), 400
        if price < 0:
            return jsonify(ok=False, error=_("Введите число")), 400
        db.execute("INSERT INTO service_prices(service_id, period, price) VALUES (?,?,?) "
                   "ON CONFLICT(service_id, period) DO UPDATE SET price=excluded.price", (sid, per, price))
        log("Цена услуги изменена", f"{sv['name']}, {calc.period_label(per)}: {calc.fmt_money(price)}", commit=False)
    db.commit()
    return jsonify(ok=True, price=price)


def price_history(end, n=12):
    """Ціни всіх послуг за n місяців до end включно: [{s, cells: [{period, price, own, delta}]}], periods (старіші зліва)."""
    db = get_db()
    periods = []
    p = end
    for _i in range(n):
        periods.append(p)
        p = calc.prev_period(p)
    periods.reverse()
    out = []
    for sv in db.execute("SELECT * FROM services WHERE mode != 'amount' ORDER BY active DESC, sort, name").fetchall():
        own = {r["period"]: r["price"] for r in db.execute("SELECT period, price FROM service_prices WHERE service_id=?",
                                                              (sv["id"],))}
        before = db.execute("SELECT price FROM service_prices WHERE service_id=? AND period<? ORDER BY period DESC LIMIT 1",
                            (sv["id"], periods[0])).fetchone()
        last = before["price"] if before else None
        cells = []
        for per in periods:
            if per in own:
                price = own[per]
                delta = None if last is None or abs(price - last) < 1e-9 else (price - last)
                cells.append({"period": per, "price": price, "own": True, "delta": delta})
                last = price
            else:
                cells.append({"period": per, "price": last, "own": False, "delta": None})
        if any(c["price"] is not None for c in cells) or sv["active"]:
            out.append({"s": sv, "cells": cells})
    return out, periods


def share_sum(service_id, period):
    """Сума % активних орендарів у послузі «частка» на місяць (має бути 100)."""
    db = get_db()
    return calc.r2(sum(calc.tenant_share(t["id"], service_id, period, db)
                       for t in db.execute("SELECT id FROM tenants WHERE active=1").fetchall()))


@app.route("/tenants/<int:tid>/shares", methods=["POST"])
def tenant_shares(tid):
    """% орендаря в послугах «частка». Записується з місяця «діє з» і переходить на наступні місяці."""
    db = get_db()
    frm = request.form.get("from_period") or current_period()
    if not re.fullmatch(r"\d{4}-\d{2}", frm):
        abort(400)
    changed = []
    for sv in db.execute("SELECT id, name FROM services WHERE mode='share'").fetchall():
        v = fnum(f"share_{sv['id']}")
        v = 0 if v is None else v
        if v < 0 or v > 100:
            flash(_("Процент — от 0 до 100"))
            return redirect(url_for("tenant_edit", tid=tid) + "#shares")
        if abs(calc.tenant_share(tid, sv["id"], frm, db) - v) > 1e-9:
            db.execute("INSERT INTO tenant_shares(tenant_id, service_id, pct, from_period, username) VALUES (?,?,?,?,?) "
                       "ON CONFLICT(tenant_id, service_id, from_period) DO UPDATE SET pct=excluded.pct",
                       (tid, sv["id"], v, frm, g.user["username"] if g.get("user") else None))
            changed.append(f"{sv['name']} {calc.fmt_num(v)}%")
    db.commit()
    if changed:
        log("Доли услуг арендатора изменены", f"с {calc.period_label(frm)}: " + ", ".join(changed))
    flash(_("Доли сохранены") + (f" ({_('с')} {calc.period_label(frm)})" if changed else ""))
    return redirect(url_for("tenant_edit", tid=tid) + "#shares")


@app.route("/tenants/<int:tid>/share/<int:sid>", methods=["POST"])
def tenant_share_one(tid, sid):
    """Змінити % орендаря в одній послузі «частка» прямо з акта: діє з місяця from і на наступні."""
    db = get_db()
    d = request.get_json(silent=True) or {}
    frm = d.get("from") or ""
    try:
        v = float(str(d.get("pct", "")).replace(",", ".").strip())
    except ValueError:
        return jsonify(ok=False, error=_("Неверное число")), 400
    if not re.fullmatch(r"\d{4}-\d{2}", frm) or not 0 <= v <= 100:
        return jsonify(ok=False, error=_("Процент — от 0 до 100")), 400
    sv = db.execute("SELECT name FROM services WHERE id=? AND mode='share'", (sid,)).fetchone()
    t = db.execute("SELECT name FROM tenants WHERE id=?", (tid,)).fetchone()
    if not sv or not t:
        abort(404)
    db.execute("INSERT INTO tenant_shares(tenant_id, service_id, pct, from_period, username) VALUES (?,?,?,?,?) "
               "ON CONFLICT(tenant_id, service_id, from_period) DO UPDATE SET pct=excluded.pct",
               (tid, sid, v, frm, g.user["username"] if g.get("user") else None))
    db.commit()
    log("Доли услуг арендатора изменены", f"{t['name']}: {sv['name']} {calc.fmt_num(v)}% с {calc.period_label(frm)}")
    return jsonify(ok=True, total=share_sum(sid, frm))


@app.route("/services", methods=["GET", "POST"])
def services_page():
    db = get_db()
    if request.method == "POST":
        sid = request.form.get("sid", type=int)
        if request.form.get("delete") and sid:
            name = db.execute("SELECT name FROM services WHERE id=?", (sid,)).fetchone()
            used = db.execute("SELECT COUNT(*) FROM meters WHERE service_id=?", (sid,)).fetchone()[0]
            if used:
                flash(_("У услуги {n} счётчиков — сначала удалите их или просто выключите услугу").format(n=used))
            else:
                db.execute("DELETE FROM services WHERE id=?", (sid,))
                log("Услуга удалена", name["name"] if name else sid)
                flash(_("Услуга удалена"))
        else:
            mode = request.form.get("mode")
            if mode not in SERVICE_MODES:
                abort(400)
            vals = [request.form["name"].strip(), request.form.get("unit", "").strip() or "послуга", mode,
                    request.form.get("sort", type=int) or 100, 1 if request.form.get("active") else 0]
            if sid:
                db.execute("UPDATE services SET name=?, unit=?, mode=?, sort=?, active=? WHERE id=?", vals + [sid])
            else:
                sid = db.execute("INSERT INTO services(name, unit, mode, sort, active) VALUES (?,?,?,?,?)", vals).lastrowid
            if mode == "share":                       # загальний лічильник (напр. вода) — витрата × ціна = сума на розподіл
                msrc = request.form.get("main_src") or ""
                msrc = msrc if re.fullmatch(r"[lm]:\d+", msrc) else None
                db.execute("UPDATE services SET has_main=?, main_serial=?, main_coef=?, main_initial=?, main_src=? WHERE id=?",
                           (1 if msrc else (request.form.get("has_main", type=int) if request.form.get("has_main", type=int) in (1, 2) else 0),
                            request.form.get("main_serial", "").strip(),
                            fnum("main_coef", 1) or 1, fnum("main_initial", 0) or 0, msrc, sid))
                if request.form.get("subscribe_all") and mode not in ("meter", "share"):
                    db.execute("INSERT OR IGNORE INTO tenant_services(tenant_id, service_id) "
                               "SELECT id, ? FROM tenants WHERE active=1", (sid,))
            log("Услуга сохранена", vals[0])
            flash(_("Услуга сохранена"))
            # ціна одразу при додаванні (з вкладки «Показники»)
            first_price, first_period = fnum("first_price"), request.form.get("first_period", "")
            if first_price is not None and re.fullmatch(r"\d{4}-\d{2}", first_period):
                db.execute("INSERT INTO service_prices(service_id, period, price) VALUES (?,?,?) "
                           "ON CONFLICT(service_id, period) DO UPDATE SET price=excluded.price", (sid, first_period, first_price))
        db.commit()
        nxt = request.form.get("next") or ""
        return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("services_page"))
    rows = db.execute("SELECT s.*, (SELECT COUNT(*) FROM meters m WHERE m.service_id=s.id) AS meters, "
                      "(SELECT COUNT(*) FROM tenant_services ts WHERE ts.service_id=s.id) AS subs "
                      "FROM services s ORDER BY s.active DESC, s.sort, s.name").fetchall()
    cp = current_period()
    rows = [dict(r, share_sum=share_sum(r["id"], cp)) if r["mode"] == "share" else dict(r) for r in rows]
    # хто користується кожною послугою: підключені орендарі (кількість / м² / фіксовано) або % (частка)
    tenants_all = db.execute("SELECT t.id, t.name, t.payment_type, (SELECT COALESCE(SUM(w.area), 0) FROM warehouses w "
                             "WHERE w.tenant_id=t.id) AS area FROM tenants t WHERE t.active=1 ORDER BY t.name").fetchall()
    subs = {}
    for r_ in db.execute("SELECT tenant_id, service_id FROM tenant_services").fetchall():
        subs.setdefault(r_["service_id"], set()).add(r_["tenant_id"])
    for r in rows:
        r["subs_ids"] = subs.get(r["id"], set())
        if r["mode"] == "share":
            r["pcts"] = {t["id"]: calc.tenant_share(t["id"], r["id"], cp, db) for t in tenants_all}
    months = request.args.get("months", 12, type=int)
    months = months if months in (6, 12, 24, 36) else 12
    return render_template("services.html", rows=rows, ph=price_history(this_month(), months), months=months,
                           tenants_all=tenants_all, cur_period=cp, srcs=lines.src_options())


@app.route("/services/<int:sid>/tenants", methods=["POST"])
def service_tenants(sid):
    """Підключити послугу орендарям (галочки) або задати % для послуги «частка» — для всіх одразу."""
    db = get_db()
    sv = db.execute("SELECT * FROM services WHERE id=?", (sid,)).fetchone()
    if not sv:
        abort(404)
    active = [r["id"] for r in db.execute("SELECT id FROM tenants WHERE active=1").fetchall()]
    if sv["mode"] == "share":
        frm = request.form.get("from_period") or current_period()
        if not re.fullmatch(r"\d{4}-\d{2}", frm):
            abort(400)
        changed = 0
        for tid in active:
            v = fnum(f"pct_{tid}")
            v = 0 if v is None else v
            if not 0 <= v <= 100:
                flash(_("Процент — от 0 до 100"))
                return redirect(url_for("services_page") + f"#svc{sid}")
            if abs(calc.tenant_share(tid, sid, frm, db) - v) > 1e-9:
                db.execute("INSERT INTO tenant_shares(tenant_id, service_id, pct, from_period, username) VALUES (?,?,?,?,?) "
                           "ON CONFLICT(tenant_id, service_id, from_period) DO UPDATE SET pct=excluded.pct",
                           (tid, sid, v, frm, g.user["username"] if g.get("user") else None))
                changed += 1
        log("Доли услуги изменены", f"{sv['name']}, с {calc.period_label(frm)}: изменено {changed}", commit=False)
        flash(_("Доли сохранены") + f" ({_('с')} {calc.period_label(frm)})")
    else:
        on = {int(x) for x in request.form.getlist("tenant_id")}
        for tid in active:
            if tid in on:
                db.execute("INSERT OR IGNORE INTO tenant_services(tenant_id, service_id) VALUES (?,?)", (tid, sid))
            else:
                db.execute("DELETE FROM tenant_services WHERE tenant_id=? AND service_id=?", (tid, sid))
        log("Подключение услуги изменено", f"{sv['name']}: {len(on)} арендаторов", commit=False)
        flash(_("Услуги сохранены"))
    db.commit()
    nxt = request.form.get("next") or ""
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("services_page") + f"#svc{sid}")


# ---------------- акты ----------------

@app.route("/acts")
def acts():
    """Расчёт за месяц по каждой компании: что программа насчитала, перед формированием акта."""
    db = get_db()
    period = get_period(acts_default_period())
    tenants = calc.month_tenants(period, db)
    groups = {}
    for c in companies():
        groups[c["id"]] = {"c": c, "rows": [], "tot": {"net": 0, "vat": 0, "total": 0}, "by_pt": {}}
    groups[None] = {"c": None, "rows": [], "tot": {"net": 0, "vat": 0, "total": 0}, "by_pt": {}}
    wa_ready = whatsapp.ready()
    for t in tenants:
        act = db.execute("SELECT * FROM acts WHERE tenant_id=? AND period=?", (t["id"], period)).fetchone()
        lines, totals, warnings = calc.build_act(t["id"], period)
        if act and act["status"] == "final":                 # утверждённый — показываем зафиксированные цифры
            d = json.loads(act["data"])
            lines, totals, warnings = d["lines"], d["totals"], []
        g = groups.get(t["company_id"]) or groups[None]
        # з ПДВ — ціни й суми рядків показуємо одразу з ПДВ (як у PDF), підсумки — з ПДВ
        gl = documents._gross(lines, float(totals.get("vat_rate") or 0), totals["total"])
        rent_g = calc.r2(sum(x[1] for l, x in zip(lines, gl) if l.get("group") == "rent"))
        g["rows"].append({"t": t, "act": act, "lines": lines, "totals": totals, "warnings": warnings,
                          "wa": ["+" + r["phone"] for r in whatsapp.recipients(t["id"], db)] if wa_ready else [],
                          "adj": calc.util_adj(t["id"], calc.util_period_for(period), db),
                          "gl": gl, "rent_g": rent_g, "svc_g": calc.r2(sum(x[1] for x in gl) - rent_g),
                           "whs": calc.warehouses_of(t["id"], period, db),
                           "changed": bool(act and act["status"] == "draft" and abs(act["total"] - totals["total"]) > 0.005)})
        for k in g["tot"]:
            g["tot"][k] = calc.r2(g["tot"][k] + totals[k])
        g["by_pt"][t["payment_type"]] = calc.r2(g["by_pt"].get(t["payment_type"], 0) + totals["total"])
    groups = [g for g in groups.values() if g["rows"]]
    grand = calc.r2(sum(g["tot"]["total"] for g in groups))
    return render_template("acts.html", period=period, groups=groups, grand=grand, wa_ready=wa_ready,
                           wa_count=sum(1 for gr in groups for r in gr["rows"] if r.get("wa") and r["t"]["active"]),
                           util_period=calc.util_period_for(period),
                           prev_p=calc.prev_period(period), next_p=calc.next_period(period))


@app.route("/acts/make", methods=["POST"])
def act_make():
    """Сформировать (или пересчитать черновик) и сразу скачать акт."""
    import io
    period = get_period()
    tid = request.form.get("tenant_id", type=int)
    fmt = _fmt()
    aid, warnings = calc.save_act(tid, period, final=bool(request.form.get("final")))
    act = load_act(aid)
    log("Акт сформирован", f"№{act['number']} {act['data']['tenant']['name']} за {calc.period_label(period)}, "
        f"{calc.fmt_money(act['total'])} грн")
    return _send_act(act, fmt, part=_part())


@app.route("/tenants/<int:tid>/rent_merge", methods=["POST"])
def tenant_rent_merge(tid):
    """Оренда в акті: окремими рядками або одним рядком під назвою обраного приміщення."""
    db = get_db()
    wid = request.form.get("wid", type=int)
    name = (request.form.get("name") or "").strip()[:120]
    db.execute("UPDATE tenants SET rent_merge_wid=?, rent_merge_name=? WHERE id=?", (wid or None, name or None, tid))
    db.commit()
    log("Оренда в акте", f"{'одной строкой' if wid else 'отдельными строками'}: контакт {tid}")
    flash(_("Сохранено. Черновик акта пересчитается при следующем формировании."))
    period = request.form.get("period") or ""
    return redirect(url_for("acts", period=period) if re.fullmatch(r"\d{4}-\d{2}", period) else url_for("acts"))


@app.route("/tenants/<int:tid>/util_adj", methods=["POST"])
def tenant_util_adj(tid):
    """Знижка / індексація на комунальні орендаря: діє з місяця споживання цього акта й на наступні місяці."""
    db = get_db()
    period, kind = request.form.get("period") or "", request.form.get("kind") or ""
    t = db.execute("SELECT name FROM tenants WHERE id=?", (tid,)).fetchone()
    if not t:
        abort(404)
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period) or kind not in ("", "-", "+"):
        abort(400)
    back = redirect(url_for("acts", period=period))
    pct = 0
    if kind:
        try:
            pct = round(float((request.form.get("pct") or "").replace("%", "").replace(",", ".").strip()), 3)
        except ValueError:
            pct = 0
        if not 0 < pct <= (100 if kind == "-" else 1000):      # nan теж не пройде
            flash(_("Укажите процент больше нуля (скидка — не больше 100)"))
            return back
        pct = -pct if kind == "-" else pct
    frm = calc.util_period_for(period)
    if pct != calc.util_adj(tid, frm, db):
        db.execute("INSERT INTO tenant_util_adj(tenant_id, from_period, pct) VALUES (?,?,?) "
                   "ON CONFLICT(tenant_id, from_period) DO UPDATE SET pct=excluded.pct", (tid, frm, pct))
        db.commit()
        what = f"{'скидка' if pct < 0 else 'индексация'} {abs(pct):g}%" if pct else "убрана"
        log("Скидка / индексация коммунальных", f"{t['name']}: {what} с {calc.period_label(frm)}")
    flash(_("Сохранено. Черновик акта пересчитается при следующем формировании."))
    return back


@app.route("/acts/make_company", methods=["POST"])
def acts_make_company():
    """Сформировать акты всех контактов компании за месяц и скачать архивом."""
    db = get_db()
    period = get_period()
    scope = request.form.get("company_id", "")
    fmt = _fmt()
    if scope == "all":                                  # архів місяця: усі активні орендарі
        ids = [r["id"] for r in db.execute("SELECT id FROM tenants WHERE active=1").fetchall()]
        who = None
    else:
        cid = int(scope) if scope.isdigit() else None
        q = "SELECT id FROM tenants WHERE active=1 AND " + ("company_id=?" if cid else "company_id IS NULL")
        ids = [r["id"] for r in db.execute(q, (cid,) if cid else ()).fetchall()]
        co = db.execute("SELECT name FROM companies WHERE id=?", (cid,)).fetchone() if cid else None
        who = re.sub(r'[\\/:*?"<>|]+', " ", co["name"]) if co else "Без компанії"
    act_ids = [calc.save_act(tid, period)[0] for tid in ids]
    log("Акты компании сформированы", f"{len(act_ids)} шт. за {calc.period_label(period)}")
    # «Усе одним архівом» — ще й АКТ Борода, поруч із папками компаній
    extra = boroda.archive_file(period, fmt) if scope == "all" and _part() == "both" else None
    return _zip_acts(act_ids, fmt, _zip_name(period, fmt, _part(), who), _part(), extra)


def load_act(aid):
    a = get_db().execute("SELECT * FROM acts WHERE id=?", (aid,)).fetchone()
    if not a:
        abort(404)
    d = dict(a)
    d["data"] = json.loads(a["data"])
    return d


@app.route("/acts/<int:aid>")
def act_view(aid):
    act = load_act(aid)
    lay = calc.act_layout(act["data"])
    return render_template("act_view.html", act=act, lay=lay, adj_label=documents.adj_rows(lay)[1][0] if lay["adj"] else "",
                           words=calc.amount_in_words(act["data"]["totals"]["total"]),
                           util_words=calc.amount_in_words(lay["util_total"]))


@app.route("/acts/<int:aid>/status", methods=["POST"])
def act_status(aid):
    act = load_act(aid)
    db = get_db()
    action = request.form["action"]
    log({"final": "Акт утверждён", "draft": "Акт возвращён в черновик", "recalc": "Акт пересчитан",
         "delete": "Акт удалён"}.get(action, action), f"№{act['number']} {act['data']['tenant']['name']}")
    if action == "final":
        db.execute("UPDATE acts SET status='final' WHERE id=?", (aid,))
    elif action == "draft":
        db.execute("UPDATE acts SET status='draft' WHERE id=?", (aid,))
    elif action == "recalc":
        db.commit()
        calc.save_act(act["tenant_id"], act["period"])
    elif action == "delete":
        db.execute("DELETE FROM acts WHERE id=?", (aid,))
        db.commit()
        return redirect(url_for("acts", period=act["period"]))
    db.commit()
    return redirect(url_for("act_view", aid=aid))


def _fname(act, ext, part="all"):
    """Ім'я файлу: на кого виставлено + номер акта («ТОВ Альфа — Акт № А-1026-001.pdf»)."""
    who = re.sub(r'"([^"]*)"?', r"«\1»", act["data"]["tenant"]["name"])          # прямі лапки — недопустимі у Windows
    who = re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|\r\n]+', " ", who)).strip().strip(".")[:80] or "Орендар"
    num = re.sub(r'[\\/:*?"<>|]+', "-", act["number"] or "")
    kind = "Деталізація до акта" if part == "detail" else "Акт"
    return f"{who} — {kind} № {num}.{ext}"


def _render(act, fmt, part="all"):
    return documents.act_docx(act, part) if fmt == "docx" else documents.act_pdf(act, part)


def _send_act(act, fmt, inline=False, part="all"):
    import io
    if fmt == "docx":
        return send_file(io.BytesIO(_render(act, "docx", part)), as_attachment=True, download_name=_fname(act, "docx", part),
                         mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    return send_file(io.BytesIO(_render(act, "pdf", part)), mimetype="application/pdf",
                     download_name=_fname(act, "pdf", part), as_attachment=not inline)


def _part():
    fp = request.values.get("fp", "")
    part = fp.split("|")[1] if "|" in fp else request.values.get("part")
    return part if part in ("detail", "both", "act") else "all"


def _fmt():
    fp = request.values.get("fp", "")
    f = fp.split("|")[0] if fp else request.values.get("fmt", "pdf")
    return "docx" if f == "docx" else "pdf"


def _folder(name):
    """Назва папки компанії в архіві: лапки -> «», без недопустимих у Windows символів."""
    n = re.sub(r'"([^"]*)"?', r"«\1»", name or "Без компанії")
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|\r\n]+', " ", n)).strip().strip(".")[:80] or "Без компанії"


def _zip_acts(act_ids, fmt, name, part="all", extra=None):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        if extra:                                          # (ім'я, вміст) — у корені архіву
            z.writestr(*extra)
        for aid in act_ids:
            act = load_act(aid)
            has_util = bool(calc.act_layout(act["data"])["util"])
            co_ = act["data"]["company"]
            folder = _folder(co_.get("company_short") or co_.get("company_name"))
            if part == "both":                             # акт і деталізація — окремими файлами в папці компанії
                z.writestr(f"{folder}/{_fname(act, fmt, 'act')}", _render(act, fmt, "act"))
                if has_util:
                    z.writestr(f"{folder}/{_fname(act, fmt, 'detail')}", _render(act, fmt, "detail"))
                continue
            if part == "detail" and not has_util:
                continue                                   # без комунальних — деталізації немає
            z.writestr(f"{folder}/{_fname(act, fmt, part)}", _render(act, fmt, part))
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=name)


@app.route("/acts/<int:aid>.pdf")
def act_pdf(aid):
    return _send_act(load_act(aid), "pdf", inline=request.args.get("dl") != "1", part=_part())


@app.route("/acts/<int:aid>.docx")
def act_docx(aid):
    return _send_act(load_act(aid), "docx", part=_part())


@app.route("/acts/zip")
def acts_zip():
    period = get_period()
    fmt = request.args.get("fmt", "pdf")
    ids = [r["id"] for r in get_db().execute("SELECT id FROM acts WHERE period=?", (period,)).fetchall()]
    return _zip_acts(ids, fmt, _zip_name(period, fmt, _part()), _part())


def _zip_name(period, fmt, part, who=None):
    kind = {"detail": "Деталізації", "both": "Акти та деталізації"}.get(part, "Акти")
    return f"{kind} {calc.period_label(period)}{' — ' + who if who else ''} ({fmt.upper()}).zip"


# ---------------- настройки ----------------

@app.route("/settings", methods=["GET", "POST"])
@auth.perm_required("settings")
def settings_page():
    db = get_db()
    if request.method == "POST":
        for k, v in request.form.items():
            if k.startswith("s_"):
                db.execute("INSERT INTO settings(key, value) VALUES (?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k[2:], v.strip()))
        f = request.files.get("plan")
        if f and f.filename:
            from PIL import Image
            ext = os.path.splitext(f.filename)[1].lower() or ".png"
            name = f"plan{ext}"
            os.makedirs(uploads_dir(), exist_ok=True)
            path = os.path.join(uploads_dir(), name)
            f.save(path)
            with Image.open(path) as im:
                w, h = im.size
            for k, v in {"plan_image": name, "plan_w": str(w), "plan_h": str(h)}.items():
                db.execute("INSERT INTO settings(key, value) VALUES (?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
        db.commit()
        log("Настройки изменены")
        flash(_("Настройки сохранены"))
        return redirect(url_for("settings_page"))
    return render_template("settings.html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
