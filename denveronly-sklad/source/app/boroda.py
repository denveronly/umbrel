"""АКТ Борода: комунальні за місяць кількох орендарів одним довгим документом із загальною сумою в кінці.

Орендарі відмічаються галочками; вибір запам'ятовується для об'єкта одразу при натисканні
й підставляється в усі наступні місяці.
Рядки й суми — ті самі, що в деталізації акта кожного орендаря (затверджений акт — як зафіксований).
"""
import io
import json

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
    """Комунальні кожного орендаря за місяць -> [{t, whs, rows, total, vat, vat_rate, warnings}]."""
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
        out.append({"t": t, "whs": ", ".join(w["name"] for w in calc.warehouses_of(t["id"], uperiod, db)),
                    "rows": documents._detail_rows(lay, {"data": data}), "total": lay["util_total"], "vat": lay["util_vat"],
                    "vat_rate": data["totals"].get("vat_rate"),
                    "warnings": [w for w in warnings if not any(x in w for x in NOT_UTIL)]})
    return out


def _uperiod():
    import app as main
    return main.get_period()


@bp.route("/acts/boroda")
def page():
    period = _uperiod()
    blocks = tenant_blocks(period)
    return render_template("acts_boroda.html", tab="boroda", period=period, act_period=_act_period(period),
                           blocks=[b for b in blocks if b["rows"]], empty=[b for b in blocks if not b["rows"]],
                           picked=_saved(), prev_p=calc.prev_period(period), next_p=calc.next_period(period))


@bp.route("/acts/boroda/pick", methods=["POST"])
def pick():
    """Галочки зберігаються одразу: {"on": [id…], "off": [id…]}."""
    d = request.get_json(silent=True) or {}
    on, off = d.get("on") or [], d.get("off") or []
    if not all(isinstance(x, list) and all(type(i) is int for i in x) for x in (on, off)):
        abort(400)
    _save(on, off)
    return jsonify(ok=True)


@bp.route("/acts/boroda/make", methods=["POST"])
def make():
    period = _uperiod()
    fmt = request.form.get("fmt", "pdf")
    if fmt not in ("pdf", "docx"):
        abort(400)
    picked = set(request.form.getlist("tid", type=int))
    offered = [b for b in tenant_blocks(period) if b["rows"]]
    chosen = [b for b in offered if b["t"]["id"] in picked]
    if not chosen:
        flash(_("Отметьте хотя бы одного арендатора"))
        return redirect(url_for("acts_boroda.page", period=period))
    # хто цього місяця без комунальних — у списку не був, його галочку не чіпаємо
    ids = {b["t"]["id"] for b in chosen}
    _save(ids, {b["t"]["id"] for b in offered} - ids)
    total = calc.r2(sum(b["total"] for b in chosen))
    doc = {"title": "АКТ БОРОДА", "subtitle": f"комунальні послуги за {calc.period_label(period)}",
           "date": calc.act_date_text(_act_period(period)), "total": total, "vat": calc.r2(sum(b["vat"] for b in chosen)),
           "blocks": [{"name": b["t"]["name"], "whs": b["whs"], "contract": b["t"]["contract_no"], "rows": b["rows"],
                       "total": b["total"], "vat": b["vat"], "vat_rate": b["vat_rate"]} for b in chosen]}
    log("АКТ Борода сформирован", f"{calc.period_label(period)}: {len(chosen)} орендарів, {calc.fmt_money(total)} грн")
    body = documents.boroda_docx(doc) if fmt == "docx" else documents.boroda_pdf(doc)
    return send_file(io.BytesIO(body), as_attachment=True, download_name=f"АКТ Борода — {calc.period_label(period)}.{fmt}",
                     mimetype="application/pdf" if fmt == "pdf" else
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document")


def init_app(app):
    app.register_blueprint(bp)
