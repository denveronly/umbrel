import unittest
from unittest.mock import patch
import app, worker

class Tests(unittest.TestCase):
    def test_api(self):
        c = app.app.test_client()
        self.assertEqual(c.post('/api',json={}).status_code,403)
        def post(**data):
            return c.post('/api',json=data,headers={'X-Music':'1'}).json
        with patch('app.connect') as connect:
            y = connect.return_value
            y.edit_playlist.return_value='STATUS_SUCCEEDED'
            self.assertTrue(post(op='move',p='a',item='b',before='c')['ok'])
            y.edit_playlist.assert_called_with('a',moveItem=('b','c'))
            with patch('app.requests.get',side_effect=app.requests.ConnectionError):
                self.assertIsInstance(post(op='offline'),list)
            connect.assert_called_once()
        self.assertEqual(worker.app.test_client().post('/',json={'id':'../invalid'}).status_code,400)

    @patch('app.connect')
    @patch('app.YTMusic')
    def test_public(self, music, private):
        music.return_value.get_playlist.return_value = dict(owned=True,tracks=[])
        self.assertFalse(app.handle(dict(op='public',p='PL1234567890'))['owned'])
        self.assertIn('error', app.handle(dict(op='public',p='https://example.org')))
        music.assert_called_once_with()
        private.assert_not_called()

    @patch('app.YTMusic')
    def test_album(self, music):
        y = music.return_value
        y.get_album_browse_id.return_value = 'MPRE123456789'
        y.get_album.return_value = dict(title='Album', tracks=[dict(videoId='12345678901')])
        for p in ('OLAK12345678','MPRE123456789'):
            self.assertEqual(app.handle(dict(op='public',p=p))['title'],'Album')
        self.assertEqual(y.get_album.call_count,2)

    @patch('worker.pool.submit')
    @patch('worker.Path.is_file',return_value=True)
    def test_skip(self, exists, submit):
        r = worker.app.test_client().post('/',json=dict(id='12345678901'))
        self.assertEqual(r.json['status'],'Готово')
        submit.assert_not_called()

    @patch('app.connect')
    def test_transfer(self, connect):
        y = connect.return_value
        data = dict(op='transfer', p='a',target='b',videoId='song',setVideoId='item',remove=True)
        empty = dict(owned=True,tracks=[])
        full = dict(owned=True,tracks=[dict(videoId='song')])
        y.get_playlist.return_value=full
        self.assertIn('error',app.handle(data))
        y.add_playlist_items.assert_not_called()
        y.get_playlist.return_value=empty
        y.add_playlist_items.return_value=dict(status='STATUS_FAILED')
        self.assertIn('error',app.handle(data))
        y.add_playlist_items.return_value=dict(status='STATUS_SUCCEEDED')
        self.assertIn('error',app.handle(data))
        self.assertTrue(app.handle(dict(data,remove=False))['ok'])
        y.remove_playlist_items.assert_not_called()
        y.get_playlist.side_effect=[empty,full]
        y.remove_playlist_items.return_value='STATUS_SUCCEEDED'
        self.assertTrue(app.handle(data)['ok'])
        y.remove_playlist_items.assert_called_once_with('a',[dict(videoId='song',setVideoId='item')])

    def test_official_api(self):
        from youtube import Library
        from unittest.mock import Mock
        y = Library.__new__(Library)
        item = dict(id='one',snippet=dict(title='Playlist'))
        y.call = Mock(side_effect=[dict(items=[item],nextPageToken='second'),dict(items=[])])
        self.assertEqual(y.get_library_playlists()[0]['playlistId'],'one')
        self.assertEqual(y.call.call_args.kwargs['pageToken'],'second')
        y.call = Mock()
        y.get_playlist = Mock(return_value=dict(tracks=[dict(setVideoId=i,videoId=i) for i in 'abc']))
        y.edit_playlist('p',moveItem=('a','c'))
        self.assertEqual(y.call.call_args.args[2]['snippet']['position'],1)
