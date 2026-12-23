"""Генерація акта у PDF (reportlab) та DOCX (python-docx).

Аркуш 1 — акт: оренда + один рядок «Компенсація комунальних послуг» на загальну суму.
Аркуш 2 — «Деталізація комунальних послуг»: кожна послуга з показниками лічильників.
"""
import io
import os

from calc import MONTHS_UK_GEN, act_layout, amount_in_words, fmt_money, fmt_num, r2

FONT_DIRS = ["/usr/share/fonts/truetype/dejavu", os.path.join(os.path.dirname(__file__), "fonts")]

MAIN_HEAD = ["№", "Найменування", "Од.", "К-сть", "Ціна, грн", "Сума, грн"]
DETAIL_HEAD = ["№", "Послуга", "Приміщення", "Показники", "Од.", "К-сть", "Ціна, грн", "Сума, грн"]

VOWELS = set("аеєиіїоуюяaeiouыэё")


def _syll_points(word):
    """Місця для переносу в слові: після голосної перед приголосною (мо|то|го|дин), не ближче 2 літер від країв."""
    out = []
    for i in range(2, len(word) - 1):
        if word[i - 1].lower() in VOWELS and word[i].lower() not in VOWELS and word[i].isalpha():
            if sum(ch.lower() in VOWELS for ch in word[i:]) and sum(ch.lower() in VOWELS for ch in word[:i]):
                out.append(i)
    return out


def hyph_fit(text, width_pt, font="DejaVu", size=8):
    """Одиниця виміру в вузькій колонці PDF: довге слово переноситься з дефісом («мото-<br/>годин»)."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    parts = []
    for word in str(text or "").split(" "):
        while stringWidth(word, font, size) > width_pt:
            pts = [i for i in _syll_points(word) if stringWidth(word[:i] + "-", font, size) <= width_pt]
            if not pts:
                break
            i = pts[-1]
            parts.append(word[:i] + "-<br/>")
            word = word[i:]
        parts.append(word + " ")
    return "".join(parts).strip()


def soft_hyph(text):
    """Для Word: м'які переноси в довгих словах — Word сам перенесе з дефісом, якщо не влізе."""
    out = []
    for word in str(text or "").split(" "):
        if len(word) >= 7:
            pts = _syll_points(word)
            for i in reversed(pts):
                word = word[:i] + "\u00ad" + word[i:]
        out.append(word)
    return " ".join(out)



def _font(name):
    for d in FONT_DIRS:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    raise FileNotFoundError(f"Шрифт {name} не знайдено (встановіть fonts-dejavu-core)")


def _act_date(act):
    """Дата акта зі знімка; для старих актів — останній день місяця."""
    if act["data"].get("act_date"):
        return act["data"]["act_date"]
    import calendar
    y, m = map(int, act["period"].split("-"))
    return f"{calendar.monthrange(y, m)[1]} {MONTHS_UK_GEN[m - 1]} {y} р."


def _ulabel(act):
    return act["data"].get("util_period_label") or act["data"]["period_label"]


def _party(p):
    rows = [p.get("name") or ""]
    if p.get("edrpou"):
        rows.append(f"{'РНОКПП' if p.get('person') else 'ЄДРПОУ/РНОКПП'}: {p['edrpou']}")
    if p.get("ipn"):
        rows.append(f"ІПН: {p['ipn']}")
    if p.get("passport"):
        rows.append(p["passport"][:1].upper() + p["passport"][1:])
    if p.get("address"):
        rows.append(p["address"])
    if p.get("iban"):
        rows.append(f"IBAN: {p['iban']}")
    bank = ", ".join(x for x in [f"банк {p['bank']}" if p.get("bank") else "", f"МФО {p['mfo']}" if p.get("mfo") else ""] if x)
    if bank:
        rows.append(bank[:1].upper() + bank[1:])
    return rows + _contact_lines(p)


def _contact_lines(p):
    """Пошта й контактні особи компанії: «Бухгалтерія: Іваненко І., тел. …, e-mail …»."""
    rows = []
    if p.get("email"):
        rows.append(f"E-mail: {p['email']}")
    for x in p.get("contacts") or []:
        body = ", ".join(v for v in (x.get("name"), f"тел. {x['phone']}" if x.get("phone") else "",
                                     f"e-mail {x['email']}" if x.get("email") else "") if v)
        if body or x.get("role"):
            rows.append(f"{x.get('role') or 'Контакт'}: {body}" if body else x["role"])
    return rows


def _company(act):
    c = act["data"]["company"]
    return {"name": c.get("company_name"), "edrpou": c.get("company_edrpou"),
            "address": c.get("company_address"), "iban": c.get("company_iban"),
            "bank": c.get("company_bank"), "mfo": c.get("company_mfo"), "ipn": c.get("company_ipn"), "signer": c.get("company_signer"),
            "position": c.get("company_signer_position"), "basis": c.get("company_basis"),
            "email": c.get("company_email"), "contacts": c.get("company_contacts") or []}


def _tenant(act):
    t = act["data"]["tenant"]
    if t.get("party_type") == "person":
        passport = ""
        if t.get("passport_number"):
            passport = (f"паспорт серії {t['passport_series']} № {t['passport_number']}" if t.get("passport_series")
                        else f"паспорт № {t['passport_number']}")
            if t.get("passport_issued"):
                passport += f", виданий {t['passport_issued']}"
        return {"name": t.get("name"), "edrpou": t.get("edrpou"), "address": t.get("address"), "iban": t.get("iban"),
                "bank": t.get("bank"), "mfo": t.get("mfo"), "ipn": t.get("ipn"), "signer": t.get("name"), "position": "", "basis": "", "person": True, "passport": passport}
    return {"name": t.get("name"), "edrpou": t.get("edrpou"), "address": t.get("address"),
            "iban": t.get("iban"), "bank": t.get("bank"), "mfo": t.get("mfo"), "ipn": t.get("ipn"), "signer": t.get("contact"),
            "position": t.get("director_position"), "basis": t.get("basis")}


def short_name(full):
    """«Іваненко Іван Іванович» -> «Іваненко І.І.»; інше — без змін."""
    parts = (full or "").split()
    if len(parts) in (2, 3) and all(p[:1].isupper() for p in parts) and "." not in full:
        return parts[0] + " " + "".join(p[0] + "." for p in parts[1:])
    return full or ""


def _who(p, role):
    """«ТОВ «Альфа» (Орендар), від імені якого діє Директор Іваненко Іван Іванович на підставі Статуту»."""
    if p.get("person"):                       # фізична особа
        s = f"громадянин(ка) {p['name'] or ''} (далі — {role})"
        if p.get("passport"):
            s += f", {p['passport']}"
        if p.get("edrpou"):
            s += f", РНОКПП {p['edrpou']}"
        return s
    s = f"{p['name'] or ''} (далі — {role})"
    if p.get("signer"):
        s += f", від імені якого діє {p.get('position') or 'представник'} {p['signer']}"
        if p.get("basis"):
            s += f" на підставі {p['basis']}"
    return s


def _sign_line(p):
    pos = (p.get("position") or "").strip()
    return (pos + " " if pos else "") + "_______________ " + short_name(p.get("signer"))


def _contract(act):
    t = act["data"]["tenant"]
    if not t.get("contract_no"):
        return ""
    s = f"Договором № {t['contract_no']}"
    if t.get("contract_date"):
        s += f" від {t['contract_date']}"
    return s


def _intro(act):
    d = act["data"]
    contract = _contract(act)
    lay = act_layout(d)
    has_rent = any(l.get("group") == "rent" for l in d["lines"])
    parts = []
    if has_rent:
        parts.append(f"послуги з оренди за {d['period_label']}")
    if lay["util"]:
        parts.append(f"компенсацію комунальних послуг за {_ulabel(act)}")
    what = " та ".join(parts) if parts else f"послуги за {d['period_label']}"
    return (f"{_who(_company(act), 'Орендодавець')}, з одного боку, та {_who(_tenant(act), 'Орендар')}, "
            f"з другого боку, склали цей акт про те, що Орендодавцем надано, а Орендарем прийнято {what}"
            + (f" згідно з {contract}" if contract else "") + ":")


def _detail_intro_parts(act):
    """Вступ деталізації частинами [(текст, жирний)] — назви сторін жирним."""
    d = act["data"]
    contract = _contract(act)
    return [("Орендодавець: ", False), (_company(act)["name"] or "", True), (". Орендар: ", False),
            (d["tenant"]["name"], True),
            (f". Період споживання: {_ulabel(act)}." + (f" Підстава: Договір{contract[len('Договором'):]}." if contract else ""),
             False)]


def _detail_intro(act):
    from xml.sax.saxutils import escape
    return "".join(f"<b>{escape(t)}</b>" if b else escape(t) for t, b in _detail_intro_parts(act))


def _vat_rate(act):
    try:
        return float(act["data"]["totals"].get("vat_rate") or 0)
    except (TypeError, ValueError):
        return 0


def _gross(lines, rate, total):
    """Для актів з ПДВ — ціни й суми рядків одразу з ПДВ. Суми рядків підганяються на копійки так,
    щоб разом точно дорівнювати «Усього з ПДВ». -> [(ціна, сума)] у порядку рядків."""
    if not rate:
        return [(l["price"], l["sum"]) for l in lines]
    k = 1 + rate / 100
    out = [[l["gross_price"], l["gross"]] if "gross" in l else [r2(l["price"] * k), r2(l["sum"] * k)] for l in lines]
    diff = r2(total - sum(x[1] for x in out))
    if out and diff:
        i = max(range(len(out)), key=lambda j: abs(out[j][1]))
        out[i][1] = r2(out[i][1] + diff)
    return [tuple(x) for x in out]


def _main_rows(act, lay):
    rate, main = _vat_rate(act), lay["main"]
    other = [l for l in main if l.get("group") != "comp"]
    util_total = lay["util_total"] if rate else lay["util_sum"]
    go = iter(_gross(other, rate, r2(act["data"]["totals"]["total"] - (util_total if len(other) < len(main) else 0))))
    # рядок «Компенсація комунальних» = точно підсумок деталізації (з ПДВ — разом з ПДВ)
    g = [(util_total, util_total) if l.get("group") == "comp" else next(go) for l in main]
    return [[str(i), l["name"], l["unit"], fmt_num(l["qty"]), fmt_money(p), fmt_money(s)]
            for i, (l, (p, s)) in enumerate(zip(lay["main"], g), 1)]


def _totals_rows(act):
    tt = act["data"]["totals"]
    if tt.get("vat_rate"):
        return [("Усього з ПДВ:", fmt_money(tt["total"])), (f"у т.ч. ПДВ {tt['vat_rate']}%:", fmt_money(tt["vat"]))]
    return [("Всього (без ПДВ):", fmt_money(tt["total"]))]


def adj_rows(lay):
    """Знижка / індексація в деталізації: [(підпис, сума)] — «Знижка 10%», «Усього з урахуванням знижки»; без неї — []."""
    a = lay["adj"]
    if not a:
        return []
    what = "знижки" if a["pct"] < 0 else "індексації"
    return [(a["name"], a.get("gross", a["sum"])), (f"Усього з урахуванням {what}", lay["util_total"])]


def _detail_totals_rows(act, lay):
    vr = act["data"]["totals"].get("vat_rate")
    if lay["adj"]:
        rows = [("Усього з ПДВ:" if vr else "Всього (без ПДВ):", fmt_money(lay["util_base_total"]))]
        rows += [(f"{name}:", fmt_money(x)) for name, x in adj_rows(lay)]
        return rows + ([(f"у т.ч. ПДВ {vr}%:", fmt_money(lay["util_vat"]))] if vr else [])
    if vr:
        return [("Усього з ПДВ:", fmt_money(lay["util_total"])), (f"у т.ч. ПДВ {vr}%:", fmt_money(lay["util_vat"]))]
    return [("Всього (без ПДВ):", fmt_money(lay["util_sum"]))]


def _prices_note(act):
    return ("Ціни вказано з ПДВ." if _vat_rate(act) else "Ціни вказано без ПДВ.") + \
        " Кількість за лічильниками = поточні − попередні показники."


def _words(act):
    tt = act["data"]["totals"]
    s = f"Загальна вартість: {amount_in_words(tt['total'])}"
    return s + (f", у т.ч. ПДВ {fmt_money(tt['vat'])} грн." if tt.get("vat_rate") else ", без ПДВ.")


def _detail_rows(lay, act=None):
    """Рядки таблиці деталізації (текстом). Для актів з ПДВ — ціни й суми з ПДВ."""
    rows = []
    g = _gross(lay["util"], _vat_rate(act) if act else 0, lay["util_base_total"])
    for i, l in enumerate(lay["util"], 1):
        l = dict(l, price=g[i - 1][0], sum=g[i - 1][1])
        if "service" in l:                                    # структуровані дані
            where = l.get("wh") or "—"
            if l.get("serial"):
                where += f", №{l['serial']}"
            if "cur" in l:
                nb = lambda x: fmt_num(x).replace(" ", "\u00a0")       # число не рветься при переносі
                readings = f"{nb(l['prev'])} → {nb(l['cur'])}"
                if (l.get("coef") or 1) != 1:
                    readings += f" ×{fmt_num(l['coef'])}"
            elif "rnote" in l:                                # порожньо — свідомо нічого (реактив)
                readings = l["rnote"]
            else:
                readings = "—"
            name = l["service"]
        else:                                                 # акти, сформовані до цієї версії
            name, where, readings = l["name"], "—", "—"
        if l.get("only_sum"):
            rows.append([str(i), name, where, readings, l["unit"], "", "", fmt_money(l["sum"])])
            continue
        rows.append([str(i), name, where, readings, l["unit"], fmt_num(l["qty"]),
                     fmt_money(l["price"]), fmt_money(l["sum"])])
    return rows


# ---------------- PDF ----------------

def _pdf_fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    if "DejaVu" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("DejaVu", _font("DejaVuSans.ttf")))
        pdfmetrics.registerFont(TTFont("DejaVu-Bold", _font("DejaVuSans-Bold.ttf")))
        from reportlab.lib.fonts import addMapping            # щоб <b>…</b> у тексті брав жирний DejaVu
        addMapping("DejaVu", 0, 0, "DejaVu")
        addMapping("DejaVu", 1, 0, "DejaVu-Bold")
        addMapping("DejaVu", 0, 1, "DejaVu")
        addMapping("DejaVu", 1, 1, "DejaVu-Bold")


def act_pdf(act, part="all"):
    """part: all — акт і деталізація; detail — лише деталізація."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    _pdf_fonts()
    base = ParagraphStyle("b", fontName="DejaVu", fontSize=9, leading=12)
    small = ParagraphStyle("s", parent=base, fontSize=8, leading=10)
    title = ParagraphStyle("t", parent=base, fontName="DejaVu-Bold", fontSize=13, leading=16, alignment=TA_CENTER)
    center = ParagraphStyle("c", parent=base, alignment=TA_CENTER)
    right = ParagraphStyle("r", parent=small, alignment=TA_RIGHT)
    bold = ParagraphStyle("bo", parent=base, fontName="DejaVu-Bold")
    bold_s = ParagraphStyle("bos", parent=small, fontName="DejaVu-Bold")
    small_r = ParagraphStyle("sr", parent=small, alignment=2)

    d = act["data"]
    lay = act_layout(d)
    c, t = _company(act), _tenant(act)

    def header(lines):
        out = [Paragraph(lines[0], title)] + [Paragraph(x, center) for x in lines[1:]] + [Spacer(1, 3 * mm)]
        out.append(Table([[Paragraph(d.get("city") or "", base), Paragraph(_act_date(act), right)]],
                         colWidths=[90 * mm, 90 * mm]))
        return out + [Spacer(1, 3 * mm)]

    def table(head, rows, widths, num_from):
        # текстові колонки переносяться в межах клітинки (назва, приміщення, показники)
        wrap_cols = (1, 2, 3) if len(head) > 6 else (1, 2)
        data = [[Paragraph(h, bold_s) for h in head]]
        uc = head.index("Од.") if "Од." in head else -1
        for r in rows:
            data.append([Paragraph(str(x), small) if j in wrap_cols
                         else Paragraph(str(x), small_r if j >= num_from else small) if j == uc else x
                         for j, x in enumerate(r)])
        tb = Table(data, colWidths=[w * mm for w in widths], repeatRows=1)
        tb.setStyle(TableStyle([
            ("FONT", (0, 0), (-1, -1), "DejaVu", 8),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (num_from, 1), (-1, -1), "RIGHT"),
            ("ALIGN", (0, 1), (0, -1), "CENTER"),
        ]))
        return tb

    def totals(rows):
        tb = Table([[Paragraph(a, bold), Paragraph(b, bold)] for a, b in rows], colWidths=[155 * mm, 25 * mm])
        tb.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "RIGHT")]))
        return tb

    def signatures(full=True):
        # під «Від …» — лише назва сторони жирним; в акті ще пошта й контактні особи компанії
        from xml.sax.saxutils import escape
        left = [Paragraph("Від Орендодавця:", bold), Paragraph(f"<b>{escape(c.get('name') or '')}</b>", base)]
        rightc = [Paragraph("Від Орендаря:", bold), Paragraph(f"<b>{escape(t.get('name') or '')}</b>", base)]
        if full:                                         # акт: під назвою — повні реквізити сторін
            left += [Paragraph(escape(x), small) for x in _party(c)[1:] if x]
            rightc += [Paragraph(escape(x), small) for x in _party(t)[1:] if x]
        rows = [[left, rightc], ["", ""],
                [Paragraph(_sign_line(c), base), Paragraph(_sign_line(t), base)],
                [Paragraph("М.П.", small), Paragraph("М.П.", small)]]
        sg = Table(rows, colWidths=[90 * mm, 90 * mm], rowHeights=[None, 10 * mm, None, None])
        sg.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
        return sg

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm, title=f"Акт {act['number']}")

    # ---- аркуш 1: акт ----
    el = []
    if part != "detail":
        el += header([f"АКТ № {act['number']}", "приймання-передачі наданих послуг"])
        el += [Paragraph(_intro(act), base), Spacer(1, 3 * mm)]
        main_rows = _main_rows(act, lay)
        el.append(table(MAIN_HEAD, main_rows, [8, 89, 23, 18, 21, 21], 3))
        el += [Spacer(1, 2 * mm), totals(_totals_rows(act)), Spacer(1, 3 * mm),
               Paragraph(_words(act), base), Spacer(1, 2 * mm)]
        if lay["util"]:
            el.append(Paragraph("Розрахунок суми компенсації комунальних послуг наведено в Деталізації "
                                "(додаток до цього акта).", base))
        el += [Paragraph(f"Форма оплати: {d['payment_label']}. Сторони претензій одна до одної не мають.", base),
               Spacer(1, 10 * mm), signatures()]

    # ---- аркуш 2: деталізація ----
    if lay["util"] and part != "act":
        if el:
            el.append(PageBreak())
        el += header(["ПОСЛУГИ З ОБСЛУГОВУВАННЯ",
                      f"за {_ulabel(act)} — додаток до акта № {act['number']} від {_act_date(act)}"])
        el += [Paragraph(_detail_intro(act), base), Spacer(1, 3 * mm)]
        el.append(table(DETAIL_HEAD, _detail_rows(lay, act), [8, 41, 27, 27, 22, 17, 19, 19], 4))
        el += [Spacer(1, 2 * mm), totals(_detail_totals_rows(act, lay)), Spacer(1, 3 * mm),
               Paragraph(f"Сума послуг з обслуговування: {amount_in_words(lay['util_total'])}"
                         + (f", у т.ч. ПДВ {fmt_money(lay['util_vat'])} грн." if lay["util_vat"] else ", без ПДВ."),
                         base),
               Paragraph(_prices_note(act), small),
               Spacer(1, 10 * mm), signatures(full=False)]

    doc.build(el)
    return buf.getvalue()


# ---------------- DOCX ----------------

def act_docx(act, part="all"):
    from docx import Document
    from docx.enum.section import WD_SECTION
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt

    d = act["data"]
    lay = act_layout(d)
    c, t = _company(act), _tenant(act)

    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Mm(210), Mm(297)
    sec.left_margin = sec.right_margin = Mm(15)
    sec.top_margin = sec.bottom_margin = Mm(15)
    st = doc.styles["Normal"]
    st.font.name = "Times New Roman"
    st.font.size = Pt(11)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "Times New Roman")
    st.paragraph_format.space_after = Pt(2)

    def para(text="", bold=False, align=None, size=None):
        p = doc.add_paragraph()
        r = p.add_run(text)
        r.bold = bold
        if size:
            r.font.size = Pt(size)
        if align is not None:
            p.alignment = align
        return p

    def header(lines):
        para(lines[0], bold=True, align=WD_ALIGN_PARAGRAPH.CENTER, size=14)
        for x in lines[1:]:
            para(x, align=WD_ALIGN_PARAGRAPH.CENTER)
        hdr = doc.add_table(rows=1, cols=2)
        hdr.cell(0, 0).text = d.get("city") or ""
        hdr.cell(0, 1).text = _act_date(act)
        hdr.cell(0, 1).paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT
        para()

    def table(head, rows, widths_mm, num_from):
        widths = [Mm(w) for w in widths_mm]
        tbl = doc.add_table(rows=1, cols=len(head))
        tbl.style = "Table Grid"
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        tbl.autofit = False
        for gc, w in zip(tbl._tbl.tblGrid.findall(qn("w:gridCol")), widths):
            gc.set(qn("w:w"), str(int(w.twips)))
        for i, h in enumerate(head):
            cell = tbl.rows[0].cells[i]
            cell.text = ""
            cell.paragraphs[0].add_run(h).bold = True
            shd = OxmlElement("w:shd")
            shd.set(qn("w:val"), "clear")
            shd.set(qn("w:fill"), "EEEEEE")
            cell._tc.get_or_add_tcPr().append(shd)
        for r in rows:
            cells = tbl.add_row().cells
            uc = head.index("Од.") if "Од." in head else -1
            for j, v in enumerate(r):
                cells[j].text = str(v)
                if j >= num_from:
                    cells[j].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT
        for row in tbl.rows:
            for j, w in enumerate(widths):
                row.cells[j].width = w
                for p in row.cells[j].paragraphs:
                    for run in p.runs:
                        run.font.size = Pt(9)

    def signatures(full=True):
        para()
        sig = doc.add_table(rows=2, cols=2)
        for col, (label, party) in enumerate([("Від Орендодавця:", c), ("Від Орендаря:", t)]):
            cell = sig.cell(0, col)
            cell.text = ""
            cell.paragraphs[0].add_run(label).bold = True
            if party.get("name"):                           # лише назва сторони жирним
                cell.add_paragraph().add_run(party["name"]).bold = True
            if full:                                        # акт: повні реквізити під назвою
                for x in _party(party)[1:]:
                    if x:
                        cell.add_paragraph(x).runs[0].font.size = Pt(9)
            sc = sig.cell(1, col)
            sc.text = ""
            sc.paragraphs[0].paragraph_format.space_before = Pt(24)
            sc.paragraphs[0].add_run(_sign_line(party))
            sc.add_paragraph("М.П.")

    # ---- аркуш 1: акт ----
    if part != "detail":
        header([f"АКТ № {act['number']}", "приймання-передачі наданих послуг"])
        para(_intro(act)).alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        main_rows = _main_rows(act, lay)
        table(MAIN_HEAD, main_rows, [8, 89, 23, 18, 21, 21], 3)
        for a, b in _totals_rows(act):
            para(f"{a} {b}", bold=True, align=WD_ALIGN_PARAGRAPH.RIGHT)
        para(_words(act))
        if lay["util"]:
            para("Розрахунок суми компенсації комунальних послуг наведено в Деталізації (додаток до цього акта).")
        para(f"Форма оплати: {d['payment_label']}. Сторони претензій одна до одної не мають.")
        signatures()

    # ---- аркуш 2: деталізація ----
    if lay["util"] and part != "act":
        if part != "detail":
            doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
        header(["ПОСЛУГИ З ОБСЛУГОВУВАННЯ", f"за {_ulabel(act)} — додаток до акта № {act['number']} від {_act_date(act)}"])
        ip = doc.add_paragraph()
        ip.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        for txt, b in _detail_intro_parts(act):
            ip.add_run(txt).bold = b
        table(DETAIL_HEAD, _detail_rows(lay, act), [8, 41, 27, 27, 22, 17, 19, 19], 4)
        for a, b in _detail_totals_rows(act, lay):
            para(f"{a} {b}", bold=True, align=WD_ALIGN_PARAGRAPH.RIGHT)
        para(f"Сума послуг з обслуговування: {amount_in_words(lay['util_total'])}"
             + (f", у т.ч. ПДВ {fmt_money(lay['util_vat'])} грн." if lay["util_vat"] else ", без ПДВ."))
        para(_prices_note(act), size=9)
        signatures(full=False)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---------------- АКТ Борода: комунальні кількох орендарів одним списком ----------------

BORODA_WIDTHS = [7, 43, 32, 37, 19, 16, 16, 20]          # разом 190 мм: поля по 10 мм, щоб акт займав менше сторінок


def _boroda_head(i, b):
    """(жирна частина, решта) заголовка орендаря в таблиці."""
    rest = [x for x in (b.get("whs"), f"договір № {b['contract']}" if b.get("contract") else "",
                        "ціни з ПДВ" if b.get("vat_rate") else "") if x]
    return f"{i}. {b['name']}", (" — " + ", ".join(rest)) if rest else ""


def _boroda_total(b):
    vat = f" (у т.ч. ПДВ {fmt_money(b['vat'])})" if b.get("vat") else ""
    return f"Разом {b['name']}{' з урахуванням ' + b['adj'][2] if b.get('adj') else ''}{vat}:"


def _boroda_ends(b):
    """Рядки під послугами орендаря: [(підпис, сума, жирний)] — знижка / індексація, якщо є, і «Разом»."""
    return ([(f"{b['adj'][0]}:", b["adj"][1], False)] if b.get("adj") else []) + [(_boroda_total(b), b["total"], True)]


def _boroda_summary(d):
    """Кінець акта: [(підпис, сума, головний рядок)] — разом комунальні, що додається, що віднімається, що залишається."""
    vat = f" (у т.ч. ПДВ {fmt_money(d['vat'])})" if d.get("vat") else ""
    if not d["extras"]:
        return [(f"ВСЬОГО{vat}:", d["total"], True)]
    plus, minus = [x for x in d["extras"] if x[1] > 0], [x for x in d["extras"] if x[1] < 0]
    out = [(f"Разом комунальні{vat}:", d["util"], True)] if d["blocks"] else []
    out += [(f"Додається — {n}:", a, False) for n, a in plus]
    if plus and minus:
        out.append(("Разом:", r2(d["util"] + sum(a for _n, a in plus)), True))
    out += [(f"Віднімається — {n}:", a, False) for n, a in minus]
    return out + [("ЗАЛИШАЄТЬСЯ:" if minus else "ВСЬОГО:", d["total"], True)]


def _boroda_words(d):
    words = amount_in_words(abs(d["total"]))
    s = "Сума прописом: " + ("Мінус " + words[:1].lower() + words[1:] if d["total"] < 0 else words)
    return s + (f", у т.ч. ПДВ {fmt_money(d['vat'])} грн." if d.get("vat") and not d["extras"] else ".")


def boroda_pdf(d):
    from xml.sax.saxutils import escape
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    _pdf_fonts()
    base = ParagraphStyle("b", fontName="DejaVu", fontSize=9, leading=12)
    small = ParagraphStyle("s", parent=base, fontSize=8, leading=10)
    small_r = ParagraphStyle("sr", parent=small, alignment=TA_RIGHT)
    bold_s = ParagraphStyle("bos", parent=small, fontName="DejaVu-Bold")
    bold_r = ParagraphStyle("bor", parent=bold_s, alignment=TA_RIGHT)
    head_s = ParagraphStyle("hs", parent=bold_s, fontSize=7, leading=9)
    big_r = ParagraphStyle("br", parent=base, fontName="DejaVu-Bold", fontSize=10, leading=12, alignment=TA_RIGHT)
    money = lambda x: fmt_money(x).replace(" ", "\u00a0")

    last = len(DETAIL_HEAD) - 1
    data = [[Paragraph(h, head_s) for h in DETAIL_HEAD]]
    style = [("FONT", (0, 0), (-1, -1), "DejaVu", 8), ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
             ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
             ("ALIGN", (4, 1), (-1, -1), "RIGHT"), ("ALIGN", (0, 1), (0, -1), "CENTER"),
             ("TOPPADDING", (0, 0), (-1, -1), 1.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
             ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3)]
    for i, b in enumerate(d["blocks"], 1):
        r = len(data)
        name, rest = _boroda_head(i, b)
        data.append([Paragraph(f"<b>{escape(name)}</b>{escape(rest)}", small)] + [""] * last)
        # назва орендаря не лишається внизу сторінки без рядків, підсумок — не відривається від останнього рядка
        style += [("SPAN", (0, r), (-1, r)), ("BACKGROUND", (0, r), (-1, r), colors.HexColor("#e3f0ec")),
                  ("NOSPLIT", (0, r), (-1, r + 1))]
        for row in b["rows"]:
            data.append([Paragraph(escape(str(x)), small) if j in (1, 2, 3) else Paragraph(escape(str(x)), small_r) if j == 4
                         else x for j, x in enumerate(row)])
        ends = _boroda_ends(b)
        for text, x, strong in ends:
            st_ = bold_r if strong else small_r
            style.append(("SPAN", (0, len(data)), (last - 1, len(data))))
            data.append([Paragraph(escape(text), st_)] + [""] * (last - 1) + [Paragraph(money(x), st_)])
        style.append(("NOSPLIT", (0, len(data) - len(ends) - 1), (-1, len(data) - 1)))
    tb = Table(data, colWidths=[w * mm for w in BORODA_WIDTHS], repeatRows=1)
    tb.setStyle(TableStyle(style))

    rows = [[Paragraph(escape(a), big_r if strong else small_r), Paragraph(money(x), big_r if strong else small_r)]
            for a, x, strong in _boroda_summary(d)]
    end_tb = Table(rows, colWidths=[150 * mm, 40 * mm])
    end_tb.setStyle(TableStyle([("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                                ("RIGHTPADDING", (0, 0), (-1, -1), 3), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                                ("LINEABOVE", (0, len(rows) - 1), (-1, len(rows) - 1), 0.7, colors.black)]))
    end = [Spacer(1, 2 * mm), end_tb, Spacer(1, 1 * mm), Paragraph(_boroda_words(d), small_r)]

    def page_no(canvas, doc):
        canvas.setFont("DejaVu", 7)
        canvas.drawRightString(A4[0] - 10 * mm, 5 * mm, f"{d['title']}, {d['subtitle']} — стор. {doc.page}")

    top = Table([[Paragraph(f'<font size="11"><b>{escape(d["title"])}</b></font> — {escape(d["subtitle"])}', base),
                  Paragraph(d["date"], small_r)]], colWidths=[150 * mm, 40 * mm])
    top.setStyle(TableStyle([("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                             ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                             ("VALIGN", (0, 0), (-1, -1), "BOTTOM")]))
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=10 * mm, rightMargin=10 * mm, topMargin=6 * mm,
                            bottomMargin=8 * mm, title=f"{d['title']} — {d['subtitle']}")
    doc.build([top] + ([tb] if d["blocks"] else []) + [KeepTogether(end)], onFirstPage=page_no, onLaterPages=page_no)
    return buf.getvalue()


def boroda_docx(d):
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt

    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Mm(210), Mm(297)
    sec.left_margin = sec.right_margin = Mm(10)
    sec.top_margin = sec.bottom_margin = Mm(8)
    sec.header_distance = sec.footer_distance = Mm(4)
    st = doc.styles["Normal"]
    st.font.name = "Times New Roman"
    st.font.size = Pt(11)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "Times New Roman")
    st.paragraph_format.space_after = Pt(0)
    right = WD_ALIGN_PARAGRAPH.RIGHT

    def para(text, bold=False, align=None, size=None, keep=False):
        p = doc.add_paragraph()
        r = p.add_run(text)
        r.bold = bold
        if size:
            r.font.size = Pt(size)
        p.alignment = align
        p.paragraph_format.keep_with_next = keep

    def put(cell, parts, align=None, fill=None, keep=False):
        p = cell.paragraphs[0]
        for text, bold in parts:
            r = p.add_run(text)
            r.bold = bold
            r.font.size = Pt(9)
        p.alignment = align
        p.paragraph_format.keep_with_next = keep
        if fill:
            shd = OxmlElement("w:shd")
            shd.set(qn("w:val"), "clear")
            shd.set(qn("w:fill"), fill)
            cell._tc.get_or_add_tcPr().append(shd)

    p = doc.add_paragraph()                                # заголовок і дата — одним рядком
    p.paragraph_format.tab_stops.add_tab_stop(Mm(190), WD_TAB_ALIGNMENT.RIGHT)
    p.paragraph_format.space_after = Pt(3)
    r = p.add_run(d["title"])
    r.bold = True
    r.font.size = Pt(13)
    p.add_run(f" — {d['subtitle']}\t{d['date']}").font.size = Pt(10)

    last = len(DETAIL_HEAD) - 1
    widths = [Mm(w) for w in BORODA_WIDTHS]
    tbl = doc.add_table(rows=1, cols=last + 1)
    tbl.style = "Table Grid"
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    for gc, w in zip(tbl._tbl.tblGrid.findall(qn("w:gridCol")), widths):
        gc.set(qn("w:w"), str(int(w.twips)))

    def new_row():
        cells = tbl.add_row().cells
        for c, w in zip(cells, widths):
            c.width = w
        return cells

    for c, h, w in zip(tbl.rows[0].cells, DETAIL_HEAD, widths):
        c.width = w
        put(c, [(h, True)], fill="EEEEEE")
    rep = OxmlElement("w:tblHeader")                       # шапка повторюється на кожній сторінці
    rep.set(qn("w:val"), "true")
    tbl.rows[0]._tr.get_or_add_trPr().append(rep)
    for i, b in enumerate(d["blocks"], 1):
        name, rest = _boroda_head(i, b)
        c = new_row()
        put(c[0].merge(c[last]), [(name, True), (rest, False)], fill="E3F0EC", keep=True)
        for k, row in enumerate(b["rows"], 1):
            for j, (cell, v) in enumerate(zip(new_row(), row)):
                put(cell, [(str(v), False)], align=right if j >= 4 else None, keep=k == len(b["rows"]))
        ends = _boroda_ends(b)
        for text, x, strong in ends:
            c, keep = new_row(), text != ends[-1][0]
            put(c[last], [(fmt_money(x), strong)], align=right, keep=keep)
            put(c[0].merge(c[last - 1]), [(text, strong)], align=right, keep=keep)

    if not d["blocks"]:
        tbl._tbl.getparent().remove(tbl._tbl)
    for a, x, strong in _boroda_summary(d):
        para(f"{a} {fmt_money(x)} грн", bold=strong, align=right, size=12 if strong else 10, keep=True)
    para(_boroda_words(d), align=right, size=10)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
