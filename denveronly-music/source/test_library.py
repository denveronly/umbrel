import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZipFile
from mutagen.id3 import ID3, APIC
import collection_export as bulk
import exports, mirror, moves, sync

class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=patch.object(exports,'ROOT',Path(tmp.name))
        root.start()
        self.addCleanup(root.stop)
        self.y=Mock()
        self.cache=sync.PlaylistCache(Path(tmp.name)/'cache',threading.Lock(),lambda:True,lambda:self.y)
        self.item=dict(videoId='abcdefghijk',setVideoId='original',title='Лето',artists=[dict(name='Jazz')])
        self.cache.store('index',[dict(playlistId='a',title='Первый'),dict(playlistId='b',title='Второй')])
        self.cache.store('a',dict(title='Первый',tracks=[self.item]))
        self.cache.store('b',dict(title='Второй',tracks=[]))
        self.file=exports.ROOT/'abcdefghijk.mp3'
        self.file.write_bytes(b'audio')
        tags=ID3()
        tags.add(APIC(mime='image/jpeg',type=3,data=b'art'))
        tags.save(self.file)
        self.task=dict(p='a',target='b',tracks=[self.item])

    def run_move(self):
        queue=moves.MoveQueue(self.cache)
        queue.enqueue(self.task)
        queue.pool.shutdown()
        return queue.status()[0]

    def test_move_local_copy(self):
        mirror.reconcile(mirror.groups_from_cache(self.cache))
        old=exports.ROOT/'Playlists/Первый/001 - Jazz — Лето.mp3'
        self.assertTrue(old.samefile(self.file))
        self.y.call.side_effect=[dict(items=[]),dict(id='new',snippet=dict(playlistId='b',resourceId=dict(videoId='abcdefghijk')))]
        self.y.remove_playlist_items.return_value='STATUS_SUCCEEDED'
        self.assertEqual(self.run_move()['done'],['original'])
        mirror.reconcile(mirror.groups_from_cache(self.cache))
        self.assertFalse(old.exists())
        self.assertTrue((exports.ROOT/'Playlists/Второй'/old.name).samefile(self.file))

    def test_duplicate(self):
        self.y.call.return_value=dict(items=[dict(id='existing')])
        self.assertEqual(self.run_move()['skipped'],['original'])
        self.y.remove_playlist_items.assert_not_called()
        self.assertEqual(self.cache.read('a')['tracks'],[self.item])

    def test_failed_insert(self):
        self.y.call.side_effect=[dict(items=[]),dict(id='bad',snippet={})]
        self.assertEqual(self.run_move()['failed'],['original'])
        self.y.remove_playlist_items.assert_not_called()

    def test_no_network(self):
        self.cache.store('b',dict(title='Второй',tracks=[self.item]))
        tracks=bulk.flatten(bulk.snapshot(self.cache))
        fetch=Mock(side_effect=AssertionError())
        for destination in ('umbrel','browser'):
            folder,m=exports.create(dict(name='Shelf',format='library',destination=destination,tracks=tracks))
            bulk.build(folder,m,tracks,fetch)
            self.assertEqual(m['state'],'ready')
            self.assertEqual(m['reused'],2)
        fetch.assert_not_called()
        with ZipFile(folder/m['name']) as z:
            self.assertEqual(len(z.namelist()),2)
            tags=ID3(io.BytesIO(z.read('Второй/001 - Jazz — Лето.mp3')))
            self.assertEqual(tags.getall('APIC')[0].data,b'art')
            self.assertEqual(str(tags['TPE1']),'Jazz')
            self.assertEqual(str(tags['TIT2']),'Лето')

    def test_only_missing(self):
        groups=bulk.snapshot(self.cache)
        groups[1]['tracks']=[dict(id='12345678901',name='New')]
        tracks=bulk.flatten(groups)
        def fetch(key,folder):
            (folder/(key+'.mp3')).write_bytes(b'test')
            return True
        getter=Mock(side_effect=fetch)
        folder,m=exports.create(dict(format='library',destination='umbrel',tracks=tracks,name='Songs'))
        bulk.build(folder,m,tracks,getter)
        self.assertEqual(m['state'],'ready')
        getter.assert_called_once_with('12345678901',folder/'work')
