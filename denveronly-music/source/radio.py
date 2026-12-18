"""Stream public audio via a bounded, isolated worker. No account credentials."""
import os
import re
import signal
import subprocess
import threading
from flask import Response, abort

slots=threading.BoundedSemaphore(2)

def stop(process):
    if process is None:
        return
    if process.stdout:
        process.stdout.close()
    if process.poll() is None:
        try:
            os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()

def stream(key):
    if not re.fullmatch('[a-zA-Z0-9_-]{11}',key):
        abort(400)
    if not slots.acquire(blocking=False):
        abort(429)
    source=codec=timer=None
    def cleanup():
        if timer:
            timer.cancel()
        stop(codec)
        stop(source)
    def kill():
        for proc in (codec,source):
            if proc and proc.poll() is None:
                try:
                    os.killpg(proc.pid,signal.SIGKILL)
                except ProcessLookupError:
                    pass
    try:
        source=subprocess.Popen(['yt-dlp','--ignore-config','--no-playlist','--no-progress',
            '--js-runtimes','node','--socket-timeout','12','--retries','1',
            '--match-filter','!is_live & duration < 3600','-f','bestaudio/best','-o','-',
            'https://www.youtube.com/watch?v='+key],stdout=subprocess.PIPE,start_new_session=True)
        codec=subprocess.Popen(['ffmpeg','-hide_banner','-loglevel','error','-i','pipe:0',
            '-vn','-map','0:a:0','-codec:a','libmp3lame','-b:a','192k','-f','mp3','pipe:1'],
            stdin=source.stdout,stdout=subprocess.PIPE,start_new_session=True)
        source.stdout.close()
        timer=threading.Timer(65,kill)
        timer.start()
        first=codec.stdout.read(8192)
        timer.cancel()
        if not first:
            abort(502)
        timer=threading.Timer(3900,kill)
        timer.start()
    except Exception:
        cleanup()
        slots.release()
        raise
    def chunks():
        try:
            yield first
            yield from iter(lambda:codec.stdout.read(16384),b'')
        finally:
            cleanup()
            slots.release()
    return Response(chunks(),mimetype='audio/mpeg',headers={'Cache-Control':'no-store'})
