"""Maintain only our own playlist links. Originals remain in the audio library."""
import json
import os
import re
import threading
import time
import exports

lock=threading.Lock()
VIDEO=re.compile(r'[a-zA-Z0-9_-]{11}')
SAFE=re.compile(r'[a-zA-Z0-9_-]{1,150}')

def read():
    path=exports.ROOT/'.playlist-map.json'
    return json.loads(path.read_text()) if path.exists() else {}

def write(data):
    tmp=exports.ROOT/'.playlist-map.tmp'
    tmp.write_text(json.dumps(data,ensure_ascii=False))
    tmp.replace(exports.ROOT/'.playlist-map.json')

def reconcile(groups):
    """One hard link per occurrence. Never remove unrelated files or master MP3s."""
    with lock:
        base=exports.ROOT/'Playlists'
        base.mkdir(exist_ok=True)
        if base.is_symlink():
            raise ValueError()
        mapping=read()
        for g in groups:
            pid=g.get('id')
            if not isinstance(pid,str) or not SAFE.fullmatch(pid):
                continue
            old=mapping.get(pid,{})
            name=exports.clean(g['title'])
            olddir=base/old.get('folder','_')
            if olddir.is_symlink():
                continue
            if old and old.get('title')==name and olddir.is_dir():
                dest=olddir
            else:
                dest=base/name
                num=1
                while dest.exists() or dest.is_symlink():
                    num+=1
                    dest=base/f'{name} ({num})'
                dest.mkdir()
            linked={}
            for i,t in enumerate(g['tracks'],1):
                video=t.get('id')
                if not isinstance(video,str) or not VIDEO.fullmatch(video):
                    continue
                master=exports.ROOT/(video+'.mp3')
                if not master.is_file() or master.is_symlink():
                    continue
                stem=f"{i:03d} - {exports.clean(t.get('name') or video)}"
                file=dest/(stem+'.mp3')
                num=1
                while file.is_symlink() or (file.exists() and not file.samefile(master)):
                    num+=1
                    file=dest/f'{stem} ({num}).mp3'
                if not file.exists():
                    os.link(master,file)
                linked[file.name]=video
            for filename,key in old.get('files',{}).items():
                f=olddir/filename
                if f.parent!=olddir or f.is_symlink() or not VIDEO.fullmatch(key):
                    continue
                if olddir==dest and filename in linked:
                    continue
                original=exports.ROOT/(key+'.mp3')
                if f.is_file() and original.is_file() and f.samefile(original):
                    f.unlink()
            if old and olddir!=dest:
                try:
                    olddir.rmdir()
                except OSError:
                    pass
            mapping[pid]=dict(title=name,folder=dest.name,files=linked)
        if read()!=mapping:
            write(mapping)
    return len(groups)

def groups_from_cache(cache):
    groups=[]
    for entry in cache.read('index') or []:
        pid=entry['playlistId']
        data=cache.read(pid)
        if data is None:
            continue
        tracks=[]
        for t in data['tracks']:
            artists=', '.join(a.get('name','').removesuffix(' - Topic') for a in t.get('artists',[]) if a.get('name'))
            tracks.append(dict(id=t.get('videoId'),name=' — '.join(filter(None,[artists,t.get('title')]))))
        groups.append(dict(id=pid,title=data['title'],tracks=tracks))
    return groups

def watch(cache,worker):
    import requests
    from hashlib import sha256
    last=None
    while True:
        try:
            if cache.connected() and not cache.running:
                # Retry after worker restarts and notice newly completed downloads.
                stamp=(tuple(sorted((p.name,p.stat().st_mtime_ns) for p in cache.folder.glob('*.json'))),
                       exports.ROOT.stat().st_mtime_ns)
                signature=sha256(repr(stamp).encode()).digest()
                if signature!=last:
                    groups=groups_from_cache(cache)
                    if groups:
                        resp=requests.post(worker+'mirror',json=dict(groups=groups),timeout=90)
                        if resp.ok:
                            last=signature
        except (OSError,ValueError,requests.RequestException):
            pass
        time.sleep(5)
