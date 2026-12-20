"""A single writer processes each batch even after the page is closed."""
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

class MoveQueue:
    def __init__(self,cache):
        self.cache=cache
        self.lock=threading.Lock()
        self.pool=ThreadPoolExecutor(1)
        self.jobs={}

    def enqueue(self,d):
        source,target=d.get('p'),d.get('target')
        tracks=d.get('tracks')
        if (not self.cache.connected() or not source or not target or source==target
            or not isinstance(tracks,list) or not 1<=len(tracks)<=5000
            or any(not isinstance(t,dict) or not isinstance(t.get('setVideoId'),str)
                   or not t['setVideoId'] or not re.fullmatch('[a-zA-Z0-9_-]{11}',str(t.get('videoId','')))
                   for t in tracks)):
            return dict(error='Не удалось поставить перенос в очередь.')
        key=uuid.uuid4().hex
        with self.lock:
            self.jobs={i:j for i,j in self.jobs.items() if not j.get('end') or time.time()-j['end']<900}
            pending={a for j in self.jobs.values() if not j.get('end') for a in j['pending']}
            ids=[t['setVideoId'] for t in tracks]
            if pending.intersection(ids) or len(set(ids))!=len(ids):
                return dict(error='Эти песни уже переносятся.')
            job=dict(id=key,p=source,target=target,title=str(d.get('title',''))[:180],
                     pending=ids,done=[],skipped=[],failed=[],total=len(ids))
            self.jobs[key]=job
            self.pool.submit(self.run,job,tracks,self.cache.generation)
        return dict(id=key)

    def status(self):
        with self.lock:
            return [dict(j,pending=list(j['pending']),done=list(j['done']),
                         skipped=list(j['skipped']),failed=list(j['failed']))
                    for j in self.jobs.values() if not j.get('end') or time.time()-j['end']<900]

    def run(self,job,tracks,generation):
        for item in tracks:
            try:
                with self.cache.mutex:
                    if generation!=self.cache.generation:
                        raise ValueError()
                    outcome=self.one(job,item)
            except Exception:
                outcome='failed'
            with self.lock:
                job[outcome].append(job['pending'].pop(0))
                if outcome=='failed':
                    job['failed'].extend(job['pending'])
                    job['pending'].clear()
                    break
            time.sleep(.05)
        with self.lock:
            job['end']=time.time()

    def one(self,job,item):
        p,target=job['p'],job['target']
        video,key=item['videoId'],item['setVideoId']
        y=self.cache.connect()
        source=self.cache.read(p)
        if not source:
            source=y.get_playlist(p)
            self.cache.store(p,source)
        dest=self.cache.read(target)
        if not dest:
            dest=y.get_playlist(target)
            self.cache.store(target,dest)
        track=next((t for t in source['tracks'] if t.get('setVideoId')==key and t.get('videoId')==video),None)
        if not track:
            return 'failed'
        if y.call('playlistItems',part='id',playlistId=target,videoId=video).get('items'):
            return 'skipped'
        inserted=y.call('playlistItems','POST',dict(snippet=dict(playlistId=target,
                        resourceId=dict(kind='youtube#video',videoId=video))),part='snippet')
        sn=inserted.get('snippet',{})
        if not inserted.get('id') or sn.get('playlistId')!=target or sn.get('resourceId',{}).get('videoId')!=video:
            return 'failed'
        dest['tracks'].insert(sn.get('position',len(dest['tracks'])),dict(track,setVideoId=inserted['id']))
        self.cache.store(target,dest)
        status=y.remove_playlist_items(p,[dict(videoId=video,setVideoId=key)])
        if status!='STATUS_SUCCEEDED':
            return 'failed'
        if track:
            source['tracks'].remove(track)
            self.cache.store(p,source)
        return 'done'
