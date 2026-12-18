import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock,patch
from zipfile import ZipFile
import app, artwork, exports, sync

class Features(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        root=patch.object(exports,'ROOT',self.root)
        root.start()
        self.addCleanup(root.stop)
        self.track=dict(id='abcdefghijk',name='../Звёзды')
        self.data=dict(destination='browser',format='zip',name='В дороге',
                       tracks=[self.track,dict(id=None,name='нет'),self.track])
        self.http=app.app.test_client()

    def fetch(self,key,folder):
        (folder/(key+'.mp3')).write_bytes(b'audio')
        return True

    def test_archive(self):
        folder,m=exports.create(self.data)
        exports.build(folder,m,self.data['tracks'],self.fetch)
        self.assertEqual(m['missing'],1)
        self.assertFalse(list(self.root.glob('*.mp3')))
        with self.http.get('/files/'+m['id']) as response:
            self.assertEqual(response.status_code,200)
            with ZipFile(io.BytesIO(response.data)) as z:
                self.assertEqual(z.namelist(),['01 - _Звёзды.mp3','03 - _Звёзды.mp3','Недоступные треки.txt'])
        with patch('exports.time.time',return_value=m['expires']+1):
            exports.cleanup()
        self.assertFalse(folder.exists())

    def test_local(self):
        self.data.update(destination='umbrel',tracks=[self.track])
        folder,m=exports.create(self.data)
        exports.build(folder,m,self.data['tracks'],self.fetch)
        self.assertTrue((folder/m['name']).exists())
        self.assertTrue((self.root/'abcdefghijk.mp3').exists())
        self.assertNotIn('expires',m)

    @patch('artwork.requests.get')
    def test_cover(self,get):
        data=b'\xff\xd8\xff\xd9'
        get.return_value.__enter__.return_value.raw.read.return_value=data
        original=self.root/'abcdefghijk.mp3'
        original.write_bytes(b'mp3')
        folder,m=exports.create(dict(self.data,tracks=[self.track],format='mp3'))
        exports.build(folder,m,[self.track],self.fetch)
        self.assertEqual(artwork.cover(folder/m['name']).data,data)
        self.assertEqual(original.read_bytes(),b'mp3')

    def test_sync(self):
        api=Mock()
        api.get_library_playlists.return_value=[dict(playlistId='a'),dict(playlistId='b')]
        api.get_playlist.return_value=dict(tracks=[self.track])
        cache=sync.PlaylistCache(self.root,threading.Lock(),lambda:True,lambda:api)
        cache.sync()
        self.assertEqual(cache.completed,2)
        api.get_playlist.side_effect=RuntimeError()
        cache.sync()
        self.assertTrue(cache.error)
        self.assertEqual(cache.read('b')['tracks'],[self.track])
        cache.invalidate(dict(op='transfer',p='a',target='b'))
        self.assertIsNone(cache.read('a'))
        self.assertIsNone(cache.read('b'))
        cache.invalidate(dict(op='logout'))
        self.assertIsNone(cache.read('index'))
