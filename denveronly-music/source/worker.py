import exports, artwork, collection_export, mirror
import re, subprocess, threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from flask import Flask, request, abort

app = Flask(__name__)
pool = ThreadPoolExecutor(1)
lock = threading.Lock()
jobs = {}

def fetch(key,folder):
    try:
        subprocess.run(['yt-dlp', '--ignore-config', '--no-playlist', '--js-runtimes', 'node',
                        '--match-filter', '!is_live & duration < 3600', '-f', 'bestaudio/best',
                        '--embed-metadata', '--embed-thumbnail', '--convert-thumbnails', 'jpg', '-x', '--audio-format', 'mp3', '--audio-quality', '0',
                        '-o', str(folder/'%(id)s.%(ext)s'), 'https://www.youtube.com/watch?v=' + key],
                       timeout=900, check=True, stdout=subprocess.DEVNULL)
    except (OSError,subprocess.SubprocessError):
        pass
    path=folder/(key+'.mp3')
    if not path.is_file() or path.stat().st_size==0:
        return False
    artwork.embed(path,key)
    return True

def download(key):
    jobs[key] = 'Загружается'
    jobs[key] = 'Готово' if fetch(key, exports.ROOT) else 'Не удалось скачать'

def expire():
    exports.cleanup()
    timer=threading.Timer(900,expire)
    timer.daemon=True
    timer.start()

if Path('/music').is_dir():
    exports.cleanup(startup=True)
    expire()

@app.post('/export')
def export():
    d=request.json
    try:
        with lock:
            if sum(m['state'] in ('queued','working') for _,m in exports.listing())>=20:
                abort(429)
            folder,meta=exports.create(d)
            fn=collection_export.build if d['format']=='library' else exports.build
            pool.submit(fn,folder,meta,d['tracks'],fetch)
            return dict(id=meta['id'])
    except (TypeError,ValueError):
        abort(400)

@app.post('/')
def queue():
    key = request.json['id']
    if not re.fullmatch('[a-zA-Z0-9_-]{11}', key):
        abort(400)
    with lock:
        if Path('/music', key + '.mp3').is_file():
            return dict(status='Готово')
        if jobs.get(key) not in ('В очереди', 'Загружается'):
            if sum(v in ('В очереди','Загружается') for v in jobs.values()) >= 500:
                abort(429)
            jobs[key] = 'В очереди'
            pool.submit(download, key)
    return dict(status=jobs[key])

@app.get('/')
def status():
    return jobs.copy()

from radio import stream
app.add_url_rule('/listen/<key>',view_func=stream)


@app.post('/mirror')
def sync_files():
    return dict(count=mirror.reconcile(request.json['groups']))
