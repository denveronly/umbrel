"""Імпорт старих повідомлень групи з експорту Telegram Desktop (result.json або messages.html + папки з фото й відео).

Бот не бачить історію до свого додавання, тож власник експортує чат (JSON або HTML) і вибирає папку на сторінці «Журнал».
Браузер спершу надсилає сам список повідомлень, потім — лише потрібні фото й відео, по одному. Далі повідомлення обробляються
у фоні в порядку дат: тексти пачками, фото й відео — по одному. Стан кожного повідомлення — у home_import, тож
перезапуск нічого не губить, а повторне завантаження тієї ж папки не створює дублів.

Таблиці світла й газу імпорт лише доповнює: місяці до початку обліку та клітинки, заповнені вручну, не змінюються.
"""
import json
import os
import re
import shutil
import time
import traceback
import uuid
from datetime import date, datetime
from html.parser import HTMLParser

from flask import Blueprint, abort, jsonify, request

import hbot as H
from audit import log
from db import current_site, get_db, set_setting, settings, site_dir, using_site
from i18n import _

bp = Blueprint("hbot_import", __name__)

BATCH = 25                       # текстів за одне звернення до ШІ
MAX_UPLOAD = 200 * 1024 * 1024
ALBUM_GAP = 2                    # секунд між фото одного альбому (в експорті немає його номера)

SCHEMA = """
CREATE TABLE IF NOT EXISTS home_import (
    ext TEXT PRIMARY KEY,            -- <чат>:<повідомлення> з експорту
    ts INTEGER NOT NULL, author TEXT, text TEXT,
    files TEXT,                      -- JSON: [{path, kind, saved}]
    status TEXT NOT NULL,            -- upload | wait | done | dup | error
    tries INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
"""

BATCH_PROMPT = """Старі повідомлення з групи, де власник дому пише про оплати, а охоронець — показники лічильників.
Лічильники газу: {meters}.
Кожне повідомлення має номер і дату; роздивляйся їх окремо, дату оплати рахуй від дати цього повідомлення.

{messages}

Випиши лише ЗДІЙСНЕНІ оплати та показники лічильників. Плани («треба оплатити 500»), питання, ціни, рахунки, час, телефони — не оплати.
Зарплата, аванс, премія працівнику -> salary. Короткий запис «сума + за що» («6000 бензин») — здійснена витрата: other, title «Бензин».
Сума з ім'ям людини («9000 женя») або «наличка», «готівка» — це виплачена зарплата: salary, title — ім'я (без імені — «Зарплата»). Уже відомі працівники: {people}; пиши ім'я так само.
Якщо це оплата, але неясно, куди її віднести, постав "sure": false — власника перепитають.
Не вигадуй того, чого немає в тексті. Відповідай ЛИШЕ JSON, "n" — номер повідомлення:
{{"items": [
 {{"n": 1, "type": "payment", "category": "electricity|gas|salary|other", "title": "<за що, коротко, українською; для salary — лише кому, у називному відмінку>",
   "amount": 1250.50, "date": "YYYY-MM-DD або null", "period": "YYYY-MM або null — лише якщо названо", "gas_meter_id": null, "sure": true}},
 {{"n": 2, "type": "reading", "utility": "electricity|gas", "zone": "day|night|t1|t2 або null", "value": 12345.6,
   "period": "YYYY-MM або null", "gas_meter_id": null}}]}}
Якщо нічого немає — {{"items": []}}."""


def ensure_schema():
    H.ensure_schema()
    get_db().executescript(SCHEMA)
    get_db().commit()


def _dir():
    d = os.path.join(site_dir(), "tg_import")            # тимчасова папка, у бекапи не входить
    os.makedirs(d, exist_ok=True)
    return d


# ---------------- розбір result.json ----------------

def _text(m):
    t = m.get("text")
    if isinstance(t, list):
        t = "".join(x if isinstance(x, str) else str(x.get("text") or "") for x in t if isinstance(x, (str, dict)))
    return str(t or "").strip()


def _media(m):
    """(шлях у папці експорту або None, photo|video); None — медіа немає."""
    mime = str(m.get("mime_type") or "")
    if m.get("photo"):
        path, kind = m["photo"], "photo"
    elif m.get("file") and (m.get("media_type") in ("video_file", "video_message") or mime.startswith("video/")):
        path, kind = m["file"], "video"
    elif m.get("file") and mime.startswith("image/") and m.get("media_type") != "sticker":
        path, kind = m["file"], "photo"
    else:
        return None
    path = str(path)
    if path.startswith("(") or ".." in path.split("/") or path.startswith("/"):   # «(File not included…)»
        path = None
    return path, kind


class _Html(HTMLParser):
    """messages.html -> повідомлення у вигляді result.json (лише поля, які читає parse)."""
    VOID = {"br", "img", "meta", "link", "input", "hr", "source"}

    def __init__(self):
        super().__init__()
        self.title, self.messages, self.m, self.author = "", [], None, "?"
        self.stack = []                                    # [(тег, що збираємо)]

    def _into(self, what):
        return any(w == what for _t, w in self.stack)

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        cls, what, m = a.get("class", "").split(), None, self.m
        if tag == "div" and "message" in cls:
            self.m = m = None
            if "service" not in cls:
                num = re.search(r"\d+$", a.get("id", ""))
                self.m = {"id": int(num[0]) if num else None, "type": "message", "text": "", "name": ""}
                what = "message"
        elif not m:
            if "page_header" in cls:
                what = "header"
            elif self._into("header") and "text" in cls:
                what = "title"
        elif "forwarded" in cls:
            what = "forwarded"                             # ім'я й дата всередині — чужі
        elif "date" in cls and a.get("title") and "date_unixtime" not in m and not self._into("forwarded"):
            t = re.match(r"(\d\d)\.(\d\d)\.(\d{4}) (\d\d):(\d\d):(\d\d)(?: UTC([+-]\d\d):?(\d\d))?", a["title"])
            if t:
                iso = f"{t[3]}-{t[2]}-{t[1]}T{t[4]}:{t[5]}:{t[6]}" + (f"{t[7]}:{t[8]}" if t[7] else "")
                m["date_unixtime"] = int(datetime.fromisoformat(iso).timestamp())
        elif "from_name" in cls and not self._into("forwarded"):
            what = "name"
        elif tag == "div" and "text" in cls:
            what = "text"
        elif tag == "a" and "photo_wrap" in cls:
            m["photo"] = a.get("href")
        elif tag == "a" and ("video_file_wrap" in cls or a.get("href", "").startswith(("video_files/", "round_video_messages/"))):
            m.update(file=a.get("href"), media_type="video_file")
        elif "media_photo" in cls or "media_video" in cls:  # файл не експортовано або картинка файлом
            path = a.get("href") or "(File not included)"
            m.update({"photo": path} if "media_photo" in cls else {"file": path, "media_type": "video_file"})
        if tag == "br" and self._into("text"):
            m["text"] += "\n"
        if tag not in self.VOID:
            self.stack.append((tag, what))

    def handle_endtag(self, tag):
        i = next((i for i in range(len(self.stack) - 1, -1, -1) if self.stack[i][0] == tag), None)
        if i is None:
            return
        closed, self.stack = self.stack[i:], self.stack[:i]
        m = self.m
        if m and any(w == "message" for _t, w in closed):
            self.author = " ".join(m.pop("name").split()) or self.author       # «joined»: автор — як у попереднього
            m.update({"from": self.author, "text": "\n".join(x.strip() for x in m["text"].split("\n")).strip()})
            self.messages.append(m)
            self.m = None

    def handle_data(self, data):
        if self._into("title"):
            if not self.messages:                          # назва повторюється на кожній сторінці
                self.title += data
        elif self.m and self._into("text"):
            self.m["text"] += data.replace("\n", " ")
        elif self.m and self._into("name"):
            self.m["name"] += data


def read_html(pages, c):
    """Сторінки messages*.html -> чат у вигляді result.json. Номера чату в HTML немає: беремо прив'язаний."""
    p = _Html()
    for x in pages:
        p.m, p.stack = None, []
        p.feed(x)
    name = " ".join(p.title.split())[:200]
    return {"id": re.sub(r"^-(100)?", "", c["chat"]) or "html", "name": name, "messages": p.messages}


def pick_chat(data, linked):
    """Один чат з експорту; якщо експортовано всі чати — той, що прив'язаний до бота."""
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("messages"), list):
        return data
    chats = [c for k in ("chats", "left_chats") for c in ((data.get(k) or {}).get("list") or []) if isinstance(c, dict)]
    return next((c for c in chats if linked and _same_chat(c, linked)), None)


def _same_chat(chat, linked):
    cid = str(chat.get("id") or "")
    return bool(cid) and linked in (cid, "-" + cid, "-100" + cid)


def parse(chat, since, bot_id):
    """-> ([{ext, ts, author, text, files}], скільки фото/відео немає в експорті)."""
    out, lost, prev = [], 0, None
    for m in chat["messages"]:
        if not isinstance(m, dict) or m.get("type") != "message" or m.get("from_id") == f"user{bot_id}":
            continue
        try:
            ts = int(m["date_unixtime"])
        except (KeyError, ValueError, TypeError):
            continue
        if since and date.fromtimestamp(ts).isoformat() < since:
            continue
        text, media = _text(m), _media(m)
        files = []
        if media:
            if media[0]:
                files = [{"path": media[0], "kind": media[1], "saved": None}]
            else:
                lost += 1
        if not files and (not re.search(r"\d", text) or text.startswith("/") or len(text) > 3000):
            continue
        author = str(m.get("from") or "?")[:60]
        if files and prev and prev["files"] and prev["author"] == author and 0 <= ts - prev["last"] <= ALBUM_GAP \
                and len(prev["files"]) < 10 and prev["next"] == m.get("id"):
            prev["files"] += files                          # фото одного альбому
            prev["text"] = (prev["text"] + " " + text).strip()
        else:
            prev = {"ext": f"{chat.get('id')}:{m.get('id')}", "ts": ts, "author": author, "text": text, "files": files}
            out.append(prev)
        prev["last"], prev["next"] = ts, (m["id"] + 1 if isinstance(m.get("id"), int) else None)
    return out, lost


# ---------------- що не вносити в таблиці ----------------

def _cutoffs():
    """Перший місяць, що вже ведеться в таблицях, на момент імпорту: старіше лишається тільки в журналі."""
    db = get_db()
    el = db.execute("SELECT MIN(period) FROM home_el").fetchone()[0]
    gas = {str(m["id"]): m["start_period"] or db.execute("SELECT MIN(period) FROM gas_readings WHERE meter_id=? AND value IS NOT NULL",
                                                         (m["id"],)).fetchone()[0] for m in H.homegas.meters()}
    return {"electricity": el, "gas": gas}


def keep_out(e):
    """Причина не вносити імпортований запис у таблицю або None."""
    if not H._in_table(e):
        return None
    db = get_db()
    cut = json.loads(settings().get("hbot_import_cut") or "{}")
    first = cut.get("electricity") if e["category"] == "electricity" else (cut.get("gas") or {}).get(str(e["meter_id"]))
    if first and e["period"] < first:
        return "до початку обліку в таблиці — лише в журналі"
    mine = db.execute("SELECT 1 FROM home_journal WHERE kind=? AND applied=1 AND category=? AND period=? "
                      "AND COALESCE(meter_id, 0)=COALESCE(?, 0)", (e["kind"], e["category"], e["period"], e["meter_id"])).fetchone()
    if mine:
        return None
    if e["kind"] == "payment":
        cur = H._pay_cell(db, e)[0]
        return f"у таблиці вже {H.calc.fmt_money(cur)} грн — не додано" if cur is not None else None
    if e["category"] == "electricity":
        r = db.execute("SELECT day, night FROM home_el WHERE period=?", (e["period"],)).fetchone()
        busy = [r[z] for z in ("day", "night") if e[z] is not None and r[z] is not None] if r else []
    else:
        r = db.execute("SELECT value FROM gas_readings WHERE meter_id=? AND period=?", (e["meter_id"], e["period"])).fetchone()
        busy = [r["value"]] if r and r["value"] is not None else []
    return "у таблиці вже є показник (" + " · ".join(H.calc.fmt_num(x) for x in busy) + ") — не змінено" if busy else None


# ---------------- обробка у фоні ----------------

def _seen(r, d):
    """Чи є це повідомлення в журналі: з минулого імпорту або вже записане ботом (зокрема скасоване)."""
    db, raw = get_db(), r["text"][:1000]
    if db.execute("SELECT 1 FROM home_journal WHERE ext=?", (r["ext"],)).fetchone():
        return True
    media = 1 if json.loads(r["files"] or "[]") else 0
    return bool(db.execute(
        "SELECT 1 FROM home_journal WHERE source='bot' AND ((msg_ts=? AND (?=1 OR raw=?)) OR (msg_ts IS NULL AND entry_date=? "
        "AND ((?=0 AND raw=?) OR (?=1 AND photos IS NOT NULL AND author=?))))",
        (r["ts"], media, raw, d.isoformat(), media, raw, media, r["author"])).fetchone())


def _finish(ext, status, error=None):
    db = get_db()
    r = db.execute("SELECT files FROM home_import WHERE ext=?", (ext,)).fetchone()
    db.execute("UPDATE home_import SET status=?, error=? WHERE ext=?", (status, error, ext))
    db.commit()
    if status != "error":
        for f in json.loads(r["files"] or "[]"):
            if f.get("saved"):
                try:
                    os.remove(os.path.join(_dir(), f["saved"]))
                except OSError:
                    pass


def _base(r):
    return {"author": r["author"], "source": "import", "msg_ts": r["ts"], "ext": r["ext"]}


def _settle(ids):
    for i in ids:
        H.settle(i, "імпорт Telegram")


def _texts(rows):
    """Пачка текстів: одне звернення до ШІ, далі кожне повідомлення окремо."""
    bare = {r["ext"]: H.parse_bare(r["text"]) for r in rows}                # саму суму розуміємо без ШІ
    ask = [r for r in rows if bare[r["ext"]] is None]
    msgs = "\n".join(f'<message n="{i}" date="{date.fromtimestamp(r["ts"]).isoformat()}">\n{r["text"]}\n</message>'
                     for i, r in enumerate(ask, 1))
    try:
        items = H.ask_ai([{"type": "text", "text": BATCH_PROMPT.format(
            meters=H._meters_hint(), people=H._people_hint(), messages=msgs)}]).get("items") if ask else []
        items = [x for x in items if isinstance(x, dict)] if isinstance(items, list) else []
    except H.NoAI:
        items = [{**x, "n": i} for i, r in enumerate(ask, 1) for x in H.parse_simple(r["text"])]
    num = {r["ext"]: str(i) for i, r in enumerate(ask, 1)}
    for r in rows:
        mine = bare[r["ext"]]
        if mine is None:
            mine = [x for x in items if str(x.get("n")) == num[r["ext"]]]
        _settle(H.make_entries(mine, r["text"], date.fromtimestamp(r["ts"]), {**_base(r), "raw": r["text"][:1000]}))
        _finish(r["ext"], "done")


def _one_media(r):
    imgs, video = [], False
    for f in json.loads(r["files"]):
        if not f.get("saved"):
            continue
        with open(os.path.join(_dir(), f["saved"]), "rb") as fh:
            data = fh.read()
        video = video or f["kind"] == "video"
        imgs += H.load_video(data, 10) if f["kind"] == "video" else H.load_photo(data)     # відео в історії багато — менше кадрів
    d = date.fromtimestamp(r["ts"])
    ids, problem = H.read_media(imgs, video, r["text"][:1000], d, _base(r)) if imgs else (None, None)
    if ids is None and re.search(r"\d", r["text"]):          # чек або фото з підписом «6000 бензин»
        return _texts([r])
    _settle(ids or [])
    _finish(r["ext"], "done" if ids or not problem else "error", None if ids else problem)


def step():
    """Обробити наступну порцію. -> True, якщо щось зроблено."""
    db = get_db()
    rows = db.execute("SELECT * FROM home_import WHERE status='wait' ORDER BY ts, ext LIMIT ?", (BATCH,)).fetchall()
    if not rows:
        return False
    group = []
    for r in rows:
        if _seen(r, date.fromtimestamp(r["ts"])):
            _finish(r["ext"], "dup")
            continue
        media = json.loads(r["files"] or "[]")
        if media and group:
            break
        group.append(r)
        if media:
            break
    if not group:
        return True
    first = group[0]
    try:
        if json.loads(first["files"] or "[]"):
            _one_media(first)
        else:
            _texts(group)
    except Exception as e:  # noqa
        db.rollback()
        # збій мережі або ліміт ШІ — чекаємо й повторюємо; зіпсований файл чи відповідь — після двох спроб далі
        if isinstance(e, RuntimeError) and not isinstance(e, H.BadReply):
            raise
        traceback.print_exc()
        for r in group:
            db.execute("UPDATE home_import SET tries=tries+1 WHERE ext=?", (r["ext"],))
            db.commit()
            if r["tries"] >= 1:
                _finish(r["ext"], "error", str(e)[:200] or type(e).__name__)
    for r in group:                                        # імпорт видалили, поки відповідав ШІ
        if not db.execute("SELECT 1 FROM home_import WHERE ext=?", (r["ext"],)).fetchone():
            _forget("ext=?", (r["ext"],))
    return True


def _forget(where, args=()):
    db = get_db()
    ids = [x[0] for x in db.execute(f"SELECT id FROM home_journal WHERE source='import' AND {where} ORDER BY id DESC", args)]
    for i in ids:
        H.unapply(i)
        db.execute("DELETE FROM home_journal WHERE id=?", (i,))
    db.commit()
    return len(ids)


def loop(app, site):
    fails = 0
    while True:
        pause = 5
        try:
            with app.app_context(), using_site(site):
                if settings().get("hbot_import") == "1":
                    try:
                        more = step()
                        fails = 0
                        pause = 0.5
                        if not more:
                            set_setting("hbot_import", "0")
                        if settings().get("hbot_import_err"):
                            set_setting("hbot_import_err", "")
                        get_db().commit()
                    except Exception as e:  # noqa
                        get_db().rollback()
                        fails += 1
                        set_setting("hbot_import_err", str(e)[:200])
                        if fails >= 48:                     # ліміт підписки оновлюється за кілька годин; 12 годин без успіху — стоп
                            set_setting("hbot_import", "0")
                            fails = 0
                        get_db().commit()
                        pause = 900
        except Exception:  # noqa
            traceback.print_exc()
            pause = 30
        time.sleep(pause)


def progress():
    ensure_schema()
    db, s = get_db(), settings()
    n = {r[0]: r[1] for r in db.execute("SELECT status, COUNT(*) FROM home_import GROUP BY status")}
    return {"running": s.get("hbot_import") == "1", "error": s.get("hbot_import_err") or "", "total": sum(n.values()),
            "left": n.get("wait", 0), "upload": n.get("upload", 0), "bad": n.get("error", 0), "dup": n.get("dup", 0),
            "done": n.get("done", 0) + n.get("dup", 0) + n.get("error", 0),
            "found": db.execute("SELECT COUNT(*) FROM home_journal WHERE source='import' AND status<>'cancelled'").fetchone()[0]}


# ---------------- сторінка ----------------

def _guard():
    H._require_home()
    H._admin()
    ensure_schema()


@bp.route("/journal/import", methods=["POST"])
def start_upload():
    """result.json -> список повідомлень; відповідь — які файли ще треба надіслати."""
    _guard()
    c, db = H.config(), get_db()
    ups, html = request.files.getlist("file"), False
    try:
        html = ups[0].filename.lower().endswith(".html")
        data = read_html([u.read().decode("utf-8") for u in ups], c) if html else json.load(ups[0].stream)
        if html and not data["messages"]:
            raise ValueError
    except (IndexError, ValueError):
        return jsonify(error=_("Не удалось прочитать файл экспорта")), 400
    if html and c["token"]:                                # у HTML немає id авторів: відповіді бота пізнаємо за іменем
        import yasno
        try:
            me = yasno.tg_call(c["token"], "getMe")
        except Exception as e:  # noqa
            return jsonify(error=_("Ошибка Telegram") + f": {e}"), 502
        data["messages"] = [m for m in data["messages"] if m["from"] != " ".join(str(me.get("first_name") or "").split())]
    chat = pick_chat(data, c["chat"])
    if not chat:
        return jsonify(error=_("В экспорте не нашлась группа бота. Экспортируйте историю именно этой группы.")), 400
    same = not c["chat_title"] or chat["name"] == " ".join(c["chat_title"].split()) if html else _same_chat(chat, c["chat"])
    if c["chat"] and not same and not request.form.get("force"):
        return jsonify(confirm=_("Это экспорт другого чата") + f": «{chat.get('name') or '?'}». " + _("Всё равно загрузить?"))
    since = request.form.get("since") or ""
    rows, lost = parse(chat, since if re.fullmatch(r"\d{4}-\d{2}-\d{2}", since) else "", (c["token"] or ":").split(":")[0])
    new = 0
    for r in rows:
        new += db.execute("INSERT OR IGNORE INTO home_import(ext, ts, author, text, files, status) SELECT ?,?,?,?,?,? WHERE NOT EXISTS "
                          "(SELECT 1 FROM home_import WHERE ts=? AND author=? AND text=? AND substr(ext, 1, instr(ext, ':'))<>?)",
                          (r["ext"], r["ts"], r["author"], r["text"], json.dumps(r["files"]) if r["files"] else None,
                           "upload" if r["files"] else "wait",
                           r["ts"], r["author"], r["text"], f"{chat.get('id')}:")).rowcount   # той самий чат з іншого формату експорту
    db.commit()
    need = []
    for r in db.execute("SELECT ext, files FROM home_import WHERE status='upload' ORDER BY ts"):
        need += [{"ext": r["ext"], "path": f["path"]} for f in json.loads(r["files"]) if not f["saved"]]
    return jsonify(name=chat.get("name") or "", new=new, known=len(rows) - new, lost=lost, need=need)


@bp.route("/journal/import/file", methods=["POST"])
def upload_file():
    _guard()
    db = get_db()
    r = db.execute("SELECT * FROM home_import WHERE ext=? AND status='upload'", (request.form.get("ext"),)).fetchone()
    files = json.loads(r["files"]) if r else []
    f = next((x for x in files if x["path"] == request.form.get("path") and not x["saved"]), None)
    up = request.files.get("file")
    if not f or not up:
        return jsonify(ok=False)
    name = uuid.uuid4().hex
    p = os.path.join(_dir(), name)
    up.save(p)
    if os.path.getsize(p) > MAX_UPLOAD:
        os.remove(p)
        return jsonify(ok=False)
    f["saved"] = name
    db.execute("UPDATE home_import SET files=? WHERE ext=?", (json.dumps(files), r["ext"]))
    db.commit()
    return jsonify(ok=True)


@bp.route("/journal/import/run", methods=["POST"])
def run():
    """Файли надіслано (або «Продовжити»): запустити обробку."""
    _guard()
    import backup
    db = get_db()
    if request.form.get("stop"):
        set_setting("hbot_import", "0")
        db.commit()
        return jsonify(ok=True)
    for r in db.execute("SELECT * FROM home_import WHERE status='upload'").fetchall():
        have = [f for f in json.loads(r["files"]) if f["saved"]]
        if have:
            db.execute("UPDATE home_import SET status='wait', files=? WHERE ext=?", (json.dumps(have), r["ext"]))
        else:                                              # файлу в папці не було: читаємо хоча б підпис; дозавантажити можна потім
            text = bool(re.search(r"\d", r["text"] or ""))
            db.execute("UPDATE home_import SET status=?, files=? WHERE ext=?",
                       ("wait" if text else "upload", None if text else r["files"], r["ext"]))
    if request.form.get("retry"):
        db.execute("UPDATE home_import SET status='wait', tries=0, error=NULL WHERE status='error'")
    db.commit()
    if not db.execute("SELECT 1 FROM home_journal WHERE source='import'").fetchone():
        set_setting("hbot_import_cut", json.dumps(_cutoffs()))
        db.commit()
        backup.create_backup("pre-ai")
    set_setting("hbot_import", "1")
    set_setting("hbot_import_err", "")
    log("Импорт истории Telegram запущен", commit=False)
    db.commit()
    return jsonify(ok=True)


@bp.route("/journal/import/status")
def status():
    _guard()
    return jsonify(progress())


@bp.route("/journal/import/undo", methods=["POST"])
def undo():
    """Прибрати все імпортоване: таблиці повертаються, журнал бота й ручні записи лишаються."""
    _guard()
    db = get_db()
    set_setting("hbot_import", "0")
    db.commit()
    db.execute("DELETE FROM home_import")
    n = _forget("1=1")
    log("Импорт истории Telegram удалён", str(n), commit=False)
    db.commit()
    shutil.rmtree(_dir(), ignore_errors=True)
    return jsonify(ok=True)
