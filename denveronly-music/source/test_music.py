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
