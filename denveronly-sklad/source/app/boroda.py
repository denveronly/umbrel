"""АКТ Борода: комунальні за місяць кількох орендарів одним довгим документом із загальною сумою в кінці.

Орендарі відмічаються галочками; вибір запам'ятовується для об'єкта одразу при натисканні
й підставляється в усі наступні місяці.
Внизу можна додати свої витрати (прибиральниця…) — вони теж ідуть в акт і додаються до загальної суми або віднімаються від неї.
Рядки й суми — ті самі, що в деталізації акта кожного орендаря (затверджений акт — як зафіксований).
"""
import io
import json
import math

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, send_file, url_for

import calc
import documents
from audit import log
from db import get_db, set_setting, settings
from i18n import _

bp = Blueprint("acts_boroda", __name__)

SETTING = "boroda_tenants"
# попередження акта, що не стосуються комунальних (оренда, реквізити)
NOT_UTIL = ("Не вказано компанію", "Оплата з ПДВ", "не приймає форму оплати", "За орендарем не закріплено",
            "орендар уже не орендував", "орендар з'їхав", "заплановане підвищення")


def _saved():
    try:
        return {int(x) for x in json.loads(settings().get(SETTING) or "[]")}
    except (ValueError, TypeError):
        return set()


def _save(on, off):
    """Додати / зняти галочки. Запис блокується до читання, щоб одночасні натискання не затирали одне одного."""
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    set_setting(SETTING, json.dumps(sorted((_saved() - set(off)) | set(on))))
    db.commit()


def _act_period(uperiod):
    """Місяць акта, у який потрапляють комунальні за uperiod."""
    nxt = calc.next_period(uperiod)
    return nxt if calc.util_period_for(nxt) == uperiod else uperiod


def tenant_blocks(uperiod):
    """Комунальні кожного орендаря за місяць -> [{t, whs, rows, adj, total, vat, vat_rate, warnings}]."""
    db = get_db()
    period = _act_period(uperiod)
    finals = {r["tenant_id"]: json.loads(r["data"]) for r in
              db.execute("SELECT tenant_id, data FROM acts WHERE period=? AND status='final'", (period,)).fetchall()}
    out = []
    for t in calc.month_tenants(period, db):
        if t["id"] in finals:
            data, warnings = finals[t["id"]], []
        else:
            lines, totals, warnings = calc.build_act(t["id"], period)
            data = {"lines": lines, "totals": totals, "period_label": calc.period_label(period),
                    "util_period_label": calc.period_label(uperiod)}
        lay = calc.act_layout(data)
        a = lay["adj"]                                     # (назва, сума, «знижки» / «індексації»)
        out.append({"t": t, "adj": (a["name"], a.get("gross", a["sum"]), "знижки" if a["pct"] < 0 else "індексації") if a else None,
                    "whs": ", ".join(w["name"] for w in calc.warehouses_of(t["id"], uperiod, db)),
                    "rows": documents._detail_rows(lay, {"data": data}), "total": lay["util_total"], "vat": lay["util_vat"],
                    "vat_rate": data["totals"].get("vat_rate"),
                    "warnings": [w for w in warnings if not any(x in w for x in NOT_UTIL)]})
    return out


def _uperiod():
    import app as main
    return main.get_period()


def extras(uperiod):
    """Свої витрати, що діють у цьому місяці."""
    return get_db().execute("SELECT * FROM boroda_extras WHERE from_period<=? AND (to_period IS NULL OR to_period>=?) ORDER BY id",
                            (uperiod, uperiod)).fetchall()


def build_doc(uperiod, blocks, picked):
    """Дані документа з відмічених орендарів і своїх витрат; None — нема чого показувати."""
    out = [{"name": b["t"]["name"], "whs": b["whs"], "contract": b["t"]["contract_no"], "rows": b["rows"], "adj": b["adj"],
            "total": b["total"], "vat": b["vat"], "vat_rate": b["vat_rate"]} for b in blocks if b["rows"] and b["t"]["id"] in picked]
    ex = [(x["name"], x["amount"]) for x in extras(uperiod)]
    if not out and not ex:
        return None
    util = calc.r2(sum(b["total"] for b in out))
    return {"title": "АКТ БОРОДА", "subtitle": f"комунальні послуги за {calc.period_label(uperiod)}",
            "date": calc.act_date_text(_act_period(uperiod)), "blocks": out,
            "extras": ex, "util": util, "total": calc.r2(util + sum(a for _n, a in ex)), "vat": calc.r2(sum(b["vat"] for b in out))}


def render(doc, uperiod, fmt):
    """-> (ім'я файлу, вміст)"""
    body = documents.boroda_docx(doc) if fmt == "docx" else documents.boroda_pdf(doc)
    return f"АКТ Борода — {calc.period_label(uperiod)}.{fmt}", body


def archive_file(period, fmt):
    """АКТ Борода для загального архіву місяця акта: збережені галочки + свої витрати; None — якщо порожньо."""
    uperiod = calc.util_period_for(period)
    doc = build_doc(uperiod, tenant_blocks(uperiod), _saved())
    return render(doc, uperiod, fmt) if doc else None


@bp.route("/acts/boroda")
def page():
    period = _uperiod()
    blocks = tenant_blocks(period)
    return render_template("acts_boroda.html", tab="boroda", period=period, act_period=_act_period(period),
                           blocks=[b for b in blocks if b["rows"]], empty=[b for b in blocks if not b["rows"]],
                           picked=_saved(), extras=extras(period), prev_p=calc.prev_period(period), next_p=calc.next_period(period))


@bp.route("/acts/boroda/pick", methods=["POST"])
def pick():
    """Галочки зберігаються одразу: {"on": [id…], "off": [id…]}."""
    d = request.get_json(silent=True) or {}
    on, off = d.get("on") or [], d.get("off") or []
    if not all(isinstance(x, list) and all(type(i) is int for i in x) for x in (on, off)):
        abort(400)
    _save(on, off)
    return jsonify(ok=True)


def _extra_form():
    """(назва, сума зі знаком) з форми або None, якщо заповнено неправильно."""
    name = " ".join((request.form.get("name") or "").split())[:120]
    raw = "".join((request.form.get("amount") or "").split()).replace(",", ".")
    try:
        amount = calc.r2(float(raw)) if math.isfinite(float(raw)) else 0
    except (ValueError, ArithmeticError):
        amount = 0
    if not name or not 0 < amount < 1e9:
        flash(_("Укажите название и сумму расхода больше нуля"))
        return None
    return name, -amount if request.form.get("sign") == "-" else amount


@bp.route("/acts/boroda/extra", methods=["POST"])
def extra_add():
    period, v, db = _uperiod(), _extra_form(), get_db()
    if v:
        db.execute("INSERT INTO boroda_extras(name, amount, from_period, to_period) VALUES (?,?,?,?)",
                   (*v, period, None if request.form.get("monthly") else period))
        db.commit()
        log("АКТ Борода: расход добавлен", f"{calc.period_label(period)}: {v[0]}, {calc.fmt_money(v[1])} грн")
    return redirect(url_for("acts_boroda.page", period=period))


@bp.route("/acts/boroda/extra/<int:xid>", methods=["POST"])
def extra_edit(xid):
    """Змінити або прибрати витрату з цього місяця й надалі; минулі місяці лишаються як були."""
    period, db = _uperiod(), get_db()
    back = redirect(url_for("acts_boroda.page", period=period))
    x = next((e for e in extras(period) if e["id"] == xid), None)
    if not x:
        abort(404)
    delete = request.form.get("action") == "delete"
    v = None if delete else _extra_form()
    if not delete and (not v or v == (x["name"], x["amount"])):
        return back
    if x["from_period"] < period:
        db.execute("UPDATE boroda_extras SET to_period=? WHERE id=?", (calc.prev_period(period), xid))
        if v:
            db.execute("INSERT INTO boroda_extras(name, amount, from_period, to_period) VALUES (?,?,?,?)",
                       (*v, period, x["to_period"]))
    elif v:
        db.execute("UPDATE boroda_extras SET name=?, amount=? WHERE id=?", (*v, xid))
    else:
        db.execute("DELETE FROM boroda_extras WHERE id=?", (xid,))
    db.commit()
    was = f"{x['name']}, {calc.fmt_money(x['amount'])} грн"
    log("АКТ Борода: расход удалён" if delete else "АКТ Борода: расход изменён",
        f"{calc.period_label(period)}: {was}" + (f" → {v[0]}, {calc.fmt_money(v[1])} грн" if v else ""))
    return back


@bp.route("/acts/boroda/make", methods=["POST"])
def make():
    period = _uperiod()
    fmt = request.form.get("fmt", "pdf")
    if fmt not in ("pdf", "docx"):
        abort(400)
    blocks = tenant_blocks(period)
    offered = {b["t"]["id"] for b in blocks if b["rows"]}
    picked = set(request.form.getlist("tid", type=int)) & offered
    doc = build_doc(period, blocks, picked)
    if not doc:
        flash(_("Отметьте хотя бы одного арендатора"))
        return redirect(url_for("acts_boroda.page", period=period))
    # хто цього місяця без комунальних — у списку не був, його галочку не чіпаємо
    _save(picked, offered - picked)
    log("АКТ Борода сформирован", f"{calc.period_label(period)}: {len(picked)} орендарів, {calc.fmt_money(doc['total'])} грн")
    name, body = render(doc, period, fmt)
    return send_file(io.BytesIO(body), as_attachment=True, download_name=name,
                     mimetype="application/pdf" if fmt == "pdf" else
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document")


def init_app(app):
    app.register_blueprint(bp)
