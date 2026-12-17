"""Offline checks, no GPU, network or CatBoost needed."""

import unittest
from unittest.mock import patch
import worker


class TestWorker(unittest.TestCase):
    def test_purge(self):
        rows = [[i, i + 1, str(i), [], i % 2] for i in range(240)]
        rows[0][2] = rows[-1][2]
        rows[1][1] = 230
        train, test, cut = worker.split(rows)
        self.assertFalse({r[2] for r in train} & {r[2] for r in test})
        self.assertLess(max(r[1] for r in train), cut)

    def test_insufficient(self):
        with self.assertRaises(ValueError):
            worker.split([])

    def test_summary(self):
        with patch.object(
            worker, "call", return_value={"message": {"content": "summary"}}
        ) as send:
            self.assertEqual(
                worker.brief({"titles": ["market"]}, {"ollama": "test"}), "summary"
            )
            self.assertEqual(send.call_args.args[0], "http://127.0.0.1:11434/api/chat")


if __name__ == "__main__":
    unittest.main()
