from pathlib import Path
import shutil
import requests
from mutagen.id3 import ID3, ID3NoHeaderError, APIC

def cover(path):
    try:
        frames=ID3(path).getall('APIC')
        if frames and frames[0].mime in ('image/jpeg','image/png','image/webp'):
            return frames[0]
    except Exception:
        pass

def embed(path,key,copy_to=None):
    """Never modify a previously downloaded original when exporting it."""
    if cover(path):
        return path
    try:
        with requests.get(f'https://i.ytimg.com/vi/{key}/hqdefault.jpg',timeout=8,stream=True) as r:
            r.raise_for_status()
            data=r.raw.read(4000001)
        if not data.startswith(b'\xff\xd8') or len(data)>4000000:
            return path
        target=Path(copy_to or path)
        tmp=target.with_suffix('.tagging')
        shutil.copyfile(path,tmp)
        try:
            tags=ID3(tmp)
        except ID3NoHeaderError:
            tags=ID3()
        tags.add(APIC(encoding=3,mime='image/jpeg',type=3,desc='Cover',data=data))
        tags.save(tmp)
        tmp.replace(target)
        return target
    except Exception:
        return path
