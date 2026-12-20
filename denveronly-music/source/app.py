from youtube import Library, LibraryError
import exports, artwork, collection_export, mirror
from sync import PlaylistCache
from moves import MoveQueue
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
    response.headers['Content-Security-Policy'] = "default-src 'self'; img-src 'self' https://*.ytimg.com https://*.googleusercontent.com https://*.ggpht.com; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-src 'none'; frame-ancestors 'none'"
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

cache=PlaylistCache('/data/library',mutex,lambda:client.exists() and Path(token).exists(),connect)

moves=MoveQueue(cache)

from queue import Queue
cache_updates=Queue()

def refill():
    while True:
        generation,key,index=cache_updates.get()
        try:
            with mutex:
                if generation!=cache.generation or not cache.connected():
                    continue
                if index and cache.read('index') is None:
                    cache.store('index',connect().get_library_playlists(limit=None))
                if key and cache.read(key) is None:
                    cache.store(key,connect().get_playlist(key,limit=None))
        except Exception:
            cache.error=True
        finally:
            cache_updates.task_done()


@app.get('/art/<key>')
def art(key):
    if not re.fullmatch('[a-zA-Z0-9_-]{11}',key):
        abort(404)
    frame=artwork.cover(exports.ROOT/(key+'.mp3'))
    if not frame:
        abort(404)
    return app.response_class(frame.data,mimetype=frame.mime)

@app.get('/audio/<key>')
def audio(key):
    if not re.fullmatch(r'[\w-]{11}', key):
        abort(404)
    return send_from_directory('/music', key + '.mp3', conditional=True)

@app.get('/local/<key>')
def local_mp3(key):
    if not re.fullmatch('[a-zA-Z0-9_-]{11}',key):
        abort(404)
    names=json.loads(labels.read_text()) if labels.exists() else {}
    return send_from_directory(exports.ROOT,key+'.mp3',conditional=True,as_attachment=True,
                               download_name=exports.clean(names.get(key,key))+'.mp3')

@app.get('/files/<key>')
def file_export(key):
    if not exports.ID.fullmatch(key):
        abort(404)
    folder=exports.ROOT/'exports'/key
    try:
        meta=json.loads((folder/'status.json').read_text())
    except (ValueError,OSError):
        abort(404)
    if meta['state']!='ready' or meta.get('folders'):
        abort(404)
    return send_from_directory(folder,meta['name'],as_attachment=True,conditional=True)

def start_export(d):
    if d.get('format')=='mp3' and d.get('destination')=='browser':
        exports.validate(d)
        key=d['tracks'][0]['id']
        if (exports.ROOT/(key+'.mp3')).is_file():
            return dict(local=key)
    if d.get('format')=='zip' and d.get('destination')=='umbrel':
        d=dict(d,format='library',tracks=collection_export.flatten([dict(id=d.get('playlistId'),title=d['name'],tracks=d['tracks'])]))
    try:
        exports.validate(d)
    except (ValueError,TypeError):
        return dict(error='Проверьте список. Нужен хотя бы один доступный трек, максимум 5000 позиций.')
    r=requests.post(worker+'export',json=d,timeout=10)
    if not r.ok:
        return dict(error='Не удалось начать загрузку. Проверьте очередь и свободное место.')
    if d['destination']=='umbrel':
        names=json.loads(labels.read_text()) if labels.exists() else {}
        for i,t in enumerate(d['tracks'],1):
            if t.get('id'):
                names[t['id']]=t['name'][:300]
        tmp=labels.with_suffix('.tmp')
        tmp.write_text(json.dumps(names))
        tmp.replace(labels)
    return r.json()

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

def discover(d):
    if d['op']=='highlights':
        artists={}
        tracks={}
        for pl in cache.read('index') or []:
            data=cache.read(pl['playlistId']) or {}
            for t in data.get('tracks',[]):
                if not t.get('isAvailable',True) or not t.get('videoId'):
                    continue
                tracks.setdefault(t['videoId'],t)
                for artist in t.get('artists',[]):
                    name=artist.get('name','').removesuffix(' - Topic')
                    if not name:
                        continue
                    entry=artists.setdefault(name,dict(title=name,count=0,thumbnails=t.get('thumbnails')))
                    entry['count']+=1
        import random
        return dict(artists=sorted(artists.values(),key=lambda x:-x['count'])[:16],
                    tracks=random.sample(list(tracks.values()),min(12,len(tracks))))
    try:
        y=YTMusic()
        if d['op']=='artist':
            key=d['id']
            if not re.fullmatch('[a-zA-Z0-9_-]{8,120}',key):
                return dict(error='Некорректная ссылка на исполнителя.')
            return y.get_artist(key)
        kind=d['kind']
        if kind not in ('songs','albums','artists'):
            return dict(error='Выберите категорию.')
        return y.search(d['q'][:160],filter=kind,limit=20)
    except Exception:
        return dict(error='Каталог YouTube Music временно недоступен. Попробуйте другой запрос или откройте плейлисты.')


@app.post('/api')
def api():
    d=request.json
    op=d.get('op')
    if op=='folders':
        try:
            return list(mirror.read().values())
        except (OSError,ValueError):
            return []
    if op=='queueMove':
        return moves.enqueue(d)
    if op=='moves':
        return moves.status()
    if op in ('highlights','catalog','artist'):
        return discover(d)
    if op=='sync':
        if d.get('refresh') and not cache.running:
            cache.signal.set()
        return dict(running=cache.running or cache.signal.is_set(),total=cache.total,
                    done=cache.completed,error=cache.error,updated=cache.read('updated'))
    key='index' if op=='list' else d.get('p') if op=='open' else None
    if key and not d.get('fresh'):
        cached=cache.read(key)
        if cached is not None:
            return dict(cached,playlistId=key) if op=='open' else cached
    if op in ('state','exports','offline'):
        return handle(d)
    with mutex:
        result=handle(d)
        if isinstance(result,dict) and result.get('error'):
            return result
        if key:
            cache.store(key,result)
        else:
            cache.invalidate(d)
            if op in ('transfer','add','create','rename','remove','move'):
                cache_updates.put((cache.generation, d.get('target') or d.get('p') or result.get('id'), op in ('rename','create')))
        return result

def handle(d):
    try:
        op = d['op']
        if op in ('libraryInfo','exportLibrary'):
            groups=collection_export.snapshot(cache)
            if not groups:
                cache.signal.set()
                return dict(error='Библиотека ещё не готова. Обновляю списки, попробуйте через минуту.')
            if op=='libraryInfo':
                available={f.stem for f in exports.ROOT.glob('*.mp3')}
                local_count=len({t['id'] for g in groups for t in g['tracks'] if t['id'] in available})
                return dict(local=local_count,count=len(groups),total=sum(len(g['tracks']) for g in groups),
                            unique=len({t['id'] for g in groups for t in g['tracks'] if t.get('id')}))
            return start_export(dict(name='Music Shelf',destination=d['destination'],format='library',
                                     tracks=collection_export.flatten(groups)))
        if op=='export':
            return start_export(d)
        if op=='exports':
            return sorted([m for _,m in exports.listing()],key=lambda m:-m['created'])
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
            return dict(y.get_playlist(p, limit=None),playlistId=p)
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
                return dict(duplicate=True,error='Песня уже есть в этом списке. Исходный список не изменён.')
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
        return dict(error='Откройте «Настройки» для входа в Google.')
    except Exception as exc:
        app.logger.warning('API: %s', type(exc).__name__)
        return dict(error='Ошибка YouTube Music. Проверьте соединение и авторизацию, затем обновите страницу.')


if Path('/data').is_dir():
    threading.Thread(target=cache.run,name='library-sync',daemon=True).start()
    threading.Thread(target=refill,name='cache-refill',daemon=True).start()
    threading.Thread(target=mirror.watch,args=(cache,worker),name='local-playlists',daemon=True).start()

@app.get('/listen/<key>')
def listen(key):
    if not re.fullmatch('[a-zA-Z0-9_-]{11}',key):
        abort(404)
    if (exports.ROOT/(key+'.mp3')).is_file():
        return send_from_directory(exports.ROOT,key+'.mp3',conditional=True)
    try:
        upstream=requests.get(worker+'listen/'+key,stream=True,timeout=(4,75))
    except requests.RequestException:
        abort(502)
    if upstream.status_code!=200:
        upstream.close()
        abort(502)
    def chunks():
        with upstream:
            yield from upstream.iter_content(16384)
    response=app.response_class(chunks(),mimetype='audio/mpeg')
    response.headers['X-Accel-Buffering']='no'
    response.headers['Accept-Ranges']='none'
    response.call_on_close(upstream.close)
    return response
