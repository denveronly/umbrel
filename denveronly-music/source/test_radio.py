import subprocess
import unittest
from unittest.mock import patch
import shutil
import app,worker

class RadioTests(unittest.TestCase):
    def test_invalid_key(self):
        self.assertEqual(app.app.test_client().get('/listen/bad').status_code,404)
        self.assertEqual(worker.app.test_client().get('/listen/bad').status_code,400)

    @unittest.skipUnless(shutil.which('ffmpeg'),'requires FFmpeg')
    def test_audio(self):
        popen=subprocess.Popen
        def test_source(args,**kw):
            if args[0]=='yt-dlp':
                args=['ffmpeg','-v','error','-f','lavfi','-i','sine=frequency=440:duration=1','-f','wav','pipe:1']
            return popen(args,**kw)
        with patch('radio.subprocess.Popen',side_effect=test_source):
            with worker.app.test_client().get('/listen/abcde123456') as r:
                self.assertEqual(r.status_code,200)
                self.assertEqual(r.mimetype,'audio/mpeg')
                self.assertGreater(len(r.data),16000)
