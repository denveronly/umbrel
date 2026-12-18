from youtube import Library, LibraryError
import os, json, re, threading, requests
from pathlib import Path
from flask import Flask, request, abort
from ytmusicapi import YTMusic, OAuthCredentials

os.umask(0o077)
client = Path('/data/client.json')
token = '/data/oauth.json'
app = Flask(__name__, static_folder=None)


@app.before_request
def guard():
    if request.method == 'POST' and (request.headers.get("X-Music") != "1" or not request.is_json):
        abort(403)

@app.after_request
def protect(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Content-Security-Policy'] = "default-src 'self'; img-src 'self' https://*.ytimg.com https://*.googleusercontent.com https://*.ggpht.com; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    return response

@app.get('/')
def home():
    return Path(__file__).with_name('index.html').read_text()

def connect():
    return Library(client, token)

from flask import send_from_directory
from ytmusicapi.auth.oauth.token import RefreshingToken
mutex = threading.Lock()
pending = {}
worker = 'http://worker:8090/'
labels = Path('/data/names.json')

@app.get('/audio/<key>')
def audio(key):
    if not re.fullmatch(r'[\w-]{11}', key):
        abort(404)
    return send_from_directory('/music', key + '.mp3', conditional=True)

def local(op, d):
    names = json.loads(labels.read_text()) if labels.exists() else {}
    if op == 'offline':
        try:
            jobs = requests.get(worker, timeout=2).json()
        except requests.RequestException:
            jobs = {}
        for f in Path('/music').glob('*.mp3'):
            jobs[f.stem] = 'Готово'
        return [dict(videoId=k,title=names.get(k,k),status=v) for k,v in jobs.items()]
    if op == 'download':
        key = d['videoId']
        r = requests.post(worker, json=dict(id=key), timeout=4)
        if not r.ok:
            return dict(error='Очередь заполнена или неверный ID.')
        names[key] = d['name'][:300]
        tmp = labels.with_suffix('.tmp')
        tmp.write_text(json.dumps(names))
        tmp.replace(labels)
        return r.json()
    if op == 'login':
        creds = OAuthCredentials(d['key'], d['secret'])
        code = creds.get_code()
        if 'device_code' not in code:
            return dict(error='Проверьте тип OAuth-клиента и Client ID.')
        pending.update(creds=creds, code=code['device_code'], pair=[d['key'], d['secret']])
        return dict(code=code['user_code'], url=code['verification_url'])
    if op == 'finish':
        creds = pending['creds']
        raw = creds.token_from_code(pending['code'])
        if not raw.get('refresh_token'):
            return dict(error='Завершите вход в Google и повторите попытку.')
        t = RefreshingToken(credentials=creds, **{k:raw[k] for k in ('access_token','refresh_token','scope','token_type','expires_in')})
        t.update(raw)
        t.local_cache = Path(token)
        client.write_text(json.dumps(pending['pair']))
        pending.clear()
        return dict(ok=True)
    if op == 'logout':
        pending.clear()
        client.unlink(missing_ok=True)
        Path(token).unlink(missing_ok=True)
        return dict(ok=True)

@app.post('/api')
def api():
    with mutex:
        return handle(request.json)

def handle(d):
    try:
        op = d['op']
        if op in ('login','finish','logout','offline','download'):
            return local(op,d)
        p = d.get('p')
        if op == 'state':
            return dict(connected=client.exists() and Path(token).exists())
        if op == 'public':
            if not isinstance(p, str) or not re.fullmatch('[A-Za-z0-9_-]{10,100}', p):
                return dict(error='Проверьте ссылку на плейлист.')
            try:
                music = YTMusic()
                if p.startswith('MPRE'):
                    result = music.get_album(p)
                elif p.startswith('OLAK'):
                    album = music.get_album_browse_id(p)
                    result = music.get_album(album) if album else music.get_playlist(p, limit=None)
                else:
                    result = music.get_playlist(p, limit=None)
                result['owned'] = False
                return result
            except Exception:
                return dict(error='Список недоступен. Проверьте интернет и доступ по ссылке.')
        y = connect()
        if op == 'list':
            return y.get_library_playlists(limit=None)
        if op == 'open':
            return y.get_playlist(p, limit=None)
        if op == 'search':
            return YTMusic().search(d['q'], filter='songs', limit=15)
        if op == 'create':
            pid = y.create_playlist(d['title'], '', privacy_status='PRIVATE')
            if isinstance(pid, str):
                return dict(id=pid)
            return dict(error='Не удалось создать плейлист.')
        if op == 'transfer':
            target, video = d['target'], d['videoId']
            if not target or p == target or not video:
                return dict(error='Выберите другой плейлист.')
            dest = y.get_playlist(target, limit=None)
            if not dest.get('owned'):
                return dict(error='Нельзя изменить этот плейлист.')
            if any(t.get('videoId') == video for t in dest['tracks']):
                return dict(error='Песня уже есть в этом списке. Исходный список не изменён.')
            result = y.add_playlist_items(target, [video])
            if not isinstance(result, dict) or result.get('status') != 'STATUS_SUCCEEDED':
                return dict(error='Добавление не подтверждено. Исходный список не изменён.')
            if d.get('remove') and d.get('setVideoId'):
                try:
                    check = y.get_playlist(target, limit=None)
                    if not any(t.get('videoId') == video for t in check['tracks']):
                        return dict(error='Не удалось проверить копию. Исходный список не изменён.')
                    status = y.remove_playlist_items(p, [dict(videoId=video, setVideoId=d['setVideoId'])])
                    if status == 'STATUS_SUCCEEDED':
                        return dict(ok=True)
                except Exception:
                    pass
                return dict(notice='Копия добавлена. Удаление из исходного списка не подтверждено.')
            return dict(ok=True)
        if op == 'rename':
            result = y.edit_playlist(p, title=d['title'])
        elif op == 'add':
            result = y.add_playlist_items(p, [d['videoId']])
        elif op == 'remove':
            result = y.remove_playlist_items(p, [d])
        elif op == 'move':
            result = y.edit_playlist(p, moveItem=(d['item'], d['before']) if d.get('before') else d['item'])
        else:
            abort(400)
        if isinstance(result, dict):
            result = result.get('status')
        if result != 'STATUS_SUCCEEDED':
            return dict(error='Изменение не подтверждено. Обновите список и проверьте права.')
        return dict(ok=True)
    except LibraryError as exc:
        return dict(error=str(exc))
    except requests.RequestException:
        return dict(error='Сервер Umbrel не смог связаться с сервисом. Проверьте интернет и DNS.')
    except FileNotFoundError:
        return dict(error='Откройте «Аккаунт» для входа в Google.')
    except Exception as exc:
        app.logger.warning('API: %s', type(exc).__name__)
        return dict(error='Ошибка YouTube Music. Проверьте соединение и авторизацию, затем обновите страницу.')
