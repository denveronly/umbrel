"""Build a full-library archive or named Umbrel folders from one snapshot."""
import json
import os
import shutil
import time
import zipfile
from collections import Counter
from pathlib import Path
from mutagen.id3 import ID3, ID3NoHeaderError, TIT2, TPE1, TALB, TRCK
import exports, mirror
import artwork

def snapshot(cache):
    lists=cache.read('index')
    if not lists:
        return None
    groups=[]
    for entry in lists:
        data=cache.read(entry['playlistId'])
        if data is None:
            return None
        tracks=[]
        for t in data['tracks']:
            artist=', '.join(a.get('name','').removesuffix(' - Topic') for a in t.get('artists',[]) if a.get('name'))
            name=t.get('title') or 'Без названия'
            tracks.append(dict(id=t.get('videoId') if t.get('isAvailable',True) else None,
                               name=' — '.join(filter(None,[artist,name])),artist=artist,title=name))
        groups.append(dict(id=entry['playlistId'],title=entry['title'],tracks=tracks))
    return groups

def flatten(groups):
    names=set()
    result=[]
    for group in groups:
        base=exports.clean(group['title'])
        name=base
        suffix=1
        while name.casefold() in names:
            suffix+=1
            name=f"{base.encode()[:150].decode(errors='ignore')} ({suffix})"
        names.add(name.casefold())
        for i,t in enumerate(group['tracks'],1):
            result.append(dict(t,group=name,number=i,playlistId=group.get('id')))
    return result

def tagged(path,t,target):
    shutil.copyfile(path,target)
    try:
        tags=ID3(target)
    except ID3NoHeaderError:
        tags=ID3()
    if t.get('title'):
        tags.setall('TIT2',[TIT2(encoding=3,text=t['title'])])
    if t.get('artist'):
        tags.setall('TPE1',[TPE1(encoding=3,text=t['artist'])])
    if not tags.get('TALB'):
        tags.add(TALB(encoding=3,text=t['group']))
    if t.get('number'):
        tags.setall('TRCK',[TRCK(encoding=3,text=str(t['number']))])
    tags.save(target)
    return bool(tags.getall('APIC'))

def build(folder,m,tracks,fetch):
    scratch=folder/'work'
    local=m['destination']=='umbrel'
    archive=None
    failed=set()
    errors=[]
    refs=Counter(t.get('id') for t in tracks)
    destinations={}
    m.update(state='working',noArt=0)
    exports.save(folder,m)
    try:
        scratch.mkdir()
        if not local:
            archive=zipfile.ZipFile(folder/'partial','w',allowZip64=True)
        for i,t in enumerate(tracks,1):
            key=t.get('id')
            group=exports.clean(t['group'])
            filename=f"{int(t['number']):03d} - {exports.clean(t['name'])}.mp3"
            if local:
                import hashlib
                pid=t.get('playlistId') or 'public-'+hashlib.sha256(group.encode()).hexdigest()[:24]
                destinations.setdefault(pid,dict(id=pid,title=group,tracks=[]))['tracks'].append(t)
            if shutil.disk_usage(folder).free<256*1024**2:
                m['reason']='Недостаточно места на Umbrel'
                raise OSError()
            path=None
            if key and key not in failed:
                audio=scratch/(key+'.mp3')
                existing=exports.ROOT/audio.name
                if existing.is_file():
                    path=existing
                    m['reused']=m.get('reused',0)+1
                elif audio.is_file() or fetch(key,scratch):
                    path=audio
                else:
                    failed.add(key)
            if path:
                tmp=scratch/'tagged.tmp'
                if local:
                    if path!=existing:
                        if not tagged(path,dict(t,group=group,number=None),tmp):
                            m['noArt']+=1
                        tmp.replace(existing)
                    elif not artwork.cover(existing):
                        m['noArt']+=1
                else:
                    if not tagged(path,dict(t,group=group),tmp):
                        m['noArt']+=1
                    archive.write(tmp,group+'/'+filename)
                    tmp.unlink()
                refs[key]-=1
                if not refs[key] and path!=existing:
                    path.unlink(missing_ok=True)
            else:
                errors.append(group+'/'+filename)
            m.update(done=i,missing=len(errors),current=group)
            exports.save(folder,m)
        if local:
            # The live mirror owns account playlist ordering. A stale export must
            # never revert intervening edits made during a long download.
            managed=mirror.read()
            mirror.reconcile([g for pid,g in destinations.items() if pid not in managed or pid.startswith('public-')])
        if errors:
            report='\n'.join(errors)
            if archive:
                archive.writestr('Недоступные треки.txt',report)
            else:
                (exports.ROOT/'Playlists'/('Недоступные треки '+m['id'][:8]+'.txt')).write_text(report)
        if len(errors)==len(tracks):
            raise ValueError()
        if archive:
            archive.close()
            (folder/'partial').replace(folder/m['name'])
        m['state']='ready'
    except Exception:
        m['state']='failed'
    finally:
        if archive:
            archive.close()
        (folder/'partial').unlink(missing_ok=True)
        shutil.rmtree(scratch,ignore_errors=True)
        if not local or m['state']=='failed':
            m['expires']=time.time()+exports.TTL
        exports.save(folder,m)
