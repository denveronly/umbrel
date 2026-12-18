import re, subprocess, threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from flask import Flask, request, abort

app = Flask(__name__)
pool = ThreadPoolExecutor(1)
lock = threading.Lock()
jobs = {}

def download(key):
    jobs[key] = 'Загружается'
    try:
        subprocess.run(['yt-dlp', '--ignore-config', '--no-playlist', '--js-runtimes', 'node',
                        '--match-filter', '!is_live & duration < 3600', '-f', 'bestaudio/best',
                        '-x', '--audio-format', 'mp3', '--audio-quality', '2',
                        '-o', '/music/%(id)s.%(ext)s', 'https://www.youtube.com/watch?v=' + key],
                       timeout=900, check=True, stdout=subprocess.DEVNULL)
        if not Path('/music', key + '.mp3').is_file():
            raise ValueError()
        jobs[key] = 'Готово'
    except Exception:
        jobs[key] = 'Не удалось скачать'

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
