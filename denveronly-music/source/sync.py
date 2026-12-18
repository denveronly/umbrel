"""One background reader per web process. Store one atomic snapshot per list."""
import json
import re
import threading
import time
from pathlib import Path

class PlaylistCache:
    def __init__(self,folder,mutex,connected,connect):
        self.folder=Path(folder)
        self.mutex=mutex
        self.connected=connected
        self.connect=connect
        self.signal=threading.Event()
        self.running=False
        self.generation=0
        self.error=False
        self.completed=0
        self.total=0

    def path(self,key):
        if not isinstance(key,str) or not re.fullmatch('[a-zA-Z0-9_-]{1,150}',key):
            raise ValueError('invalid playlist ID')
        return self.folder/(key+'.json')

    def read(self,key):
        if self.connected():
            try:
                return json.loads(self.path(key).read_text())
            except (OSError,ValueError,TypeError):
                pass
        return None

    def store(self,key,data):
        self.folder.mkdir(parents=True,exist_ok=True)
        file=self.path(key)
        tmp=file.with_suffix('.tmp')
        tmp.write_text(json.dumps(data,ensure_ascii=False))
        tmp.replace(file)

    def invalidate(self,d):
        if d['op'] in ('finish','logout'):
            self.generation+=1
            for f in self.folder.glob('*.json'):
                f.unlink(missing_ok=True)
            self.error=False
            if d['op']=='finish':
                self.signal.set()
        if d['op'] in ('rename','create'):
            self.path('index').unlink(missing_ok=True)
        if d['op'] in ('transfer','remove','add','move','rename'):
            for key in (d.get('p'),d.get('target')):
                if key:
                    self.path(key).unlink(missing_ok=True)

    def sync(self):
        with self.mutex:
            if not self.connected():
                return
            self.running=True
            self.error=False
            self.completed=self.total=0
            generation=self.generation
        try:
            with self.mutex:
                if generation!=self.generation:
                    return
                lists=self.connect().get_library_playlists(limit=None)
                keys={p['playlistId'] for p in lists}
                self.store('index',lists)
                self.total=len(lists)
                for f in self.folder.glob('*.json'):
                    if f.stem not in keys|{'index','updated'}:
                        f.unlink(missing_ok=True)
            for item in lists:
                key=item['playlistId']
                with self.mutex:
                    if generation!=self.generation:
                        return
                    try:
                        self.store(key,self.connect().get_playlist(key,limit=None))
                    except Exception:
                        self.error=True
                    self.completed+=1
                time.sleep(.08)
            with self.mutex:
                if generation==self.generation and not self.error:
                    self.store('updated',int(time.time()))
        except Exception:
            self.error=True
        finally:
            self.running=False

    def run(self):
        while True:
            self.signal.clear()
            self.sync()
            self.signal.wait(3*3600)
