"""Local file exports, shared read-only with the UI container."""
import artwork
import json
import re
import shutil
import time
import uuid
import zipfile
from pathlib import Path

ROOT = Path('/music')
TTL = 24 * 3600
ID = re.compile(r'[0-9a-f]{32}')

def clean(text):
    text = re.sub(r'[\x00-\x1f<>:"/\\|?*\u202a-\u202e]', '_', str(text))
    return text.encode()[:175].decode(errors='ignore').strip(' .') or 'Music Shelf'

def validate(d):
    tracks=d.get('tracks')
    if (d.get('destination') not in ('browser','umbrel') or
        d.get('format') not in ('mp3','zip','library') or not isinstance(tracks,list)
        or not 1 <= len(tracks) <= (250000 if d['format']=='library' else 5000) or (d['format']=='mp3' and len(tracks)!=1)):
        raise ValueError()
    for item in tracks:
        if not isinstance(item,dict) or not isinstance(item.get('name'),str):
            raise ValueError()
        if item.get('id') is not None and not re.fullmatch('[a-zA-Z0-9_-]{11}',item['id']):
            raise ValueError()
    if not any(t.get('id') for t in tracks):
        raise ValueError()

def save(folder,meta):
    tmp=folder/'status.tmp'
    tmp.write_text(json.dumps(meta,ensure_ascii=False))
    tmp.replace(folder/'status.json')

def create(d):
    validate(d)
    key=uuid.uuid4().hex
    folder=ROOT/'exports'/key
    folder.mkdir(parents=True)
    meta=dict(id=key,name=clean(d.get('name','Music Shelf'))+'.'+d['format'],
              destination=d['destination'],created=time.time(),state='queued',
              total=len(d['tracks']),done=0,missing=0)
    if d['format']=='library':
        meta['folders']=d['destination']=='umbrel'
        meta['name']=clean(d['name'])+('' if meta['folders'] else '.zip')
    save(folder,meta)
    return folder,meta

def listing():
    for f in (ROOT/'exports').glob('*/status.json'):
        if ID.fullmatch(f.parent.name):
            try:
                yield f.parent,json.loads(f.read_text())
            except (ValueError,OSError):
                continue

def cleanup(startup=False):
    for folder,m in listing():
        if m['state'] in ('queued','working'):
            if startup:
                shutil.rmtree(folder,ignore_errors=True)
        elif m.get('expires',float('inf')) < time.time():
            shutil.rmtree(folder,ignore_errors=True)

def build(folder,m,tracks,fetch):
    m['state']='working'
    save(folder,m)
    temp=folder/'partial'
    scratch=folder/'tracks'
    missing=[]
    failed=set()
    try:
        scratch.mkdir()
        archive=m['name'].endswith('.zip')
        destination=ROOT if m['destination']=='umbrel' else scratch
        def source(key):
            if not key or key in failed:
                return None
            existing=ROOT/(key+'.mp3')
            if existing.is_file():
                return artwork.embed(existing,key,scratch/existing.name)
            path=destination/existing.name
            if not path.is_file() and not fetch(key,destination):
                failed.add(key)
                return None
            return path
        if archive:
            with zipfile.ZipFile(temp,'w',allowZip64=True) as z:
                for i,t in enumerate(tracks,1):
                    path=source(t.get('id'))
                    title=f"{i:0{max(2,len(str(len(tracks))))}d} - {clean(t['name'])}"
                    if path:
                        z.write(path,title+'.mp3')
                    else:
                        missing.append(title)
                    m.update(done=i,missing=len(missing))
                    save(folder,m)
                if missing:
                    z.writestr('Недоступные треки.txt','\n'.join(missing))
            if len(missing)==len(tracks):
                raise ValueError()
        else:
            path=source(tracks[0]['id'])
            if not path:
                m['missing']=1
                raise ValueError()
            shutil.copyfile(path,temp)
            m['done']=1
        temp.replace(folder/m['name'])
        m['state']='ready'
    except Exception:
        m['state']='failed'
    finally:
        shutil.rmtree(scratch,ignore_errors=True)
        temp.unlink(missing_ok=True)
        if m['destination']=='browser' or m['state']=='failed':
            m['expires']=time.time()+TTL
        save(folder,m)
