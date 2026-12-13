import json
import os
import shutil
import stat
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
FIX = os.path.join(os.path.dirname(__file__), "fixtures")

FAKE_CLAUDE = '''#!/usr/bin/env python3
import json, os, sys
rec = os.environ["FAKE_CLAUDE_DIR"]
with open(os.path.join(rec, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": os.getcwd(),
                        "env": {k: v for k, v in os.environ.items() if k.startswith(("ANTHROPIC", "CLAUDE"))}}) + "\\n")
print(open(os.path.join(rec, "reply.json")).read())
'''


def fixture(name: str, mode: str = "r"):
    with open(os.path.join(FIX, name), mode) as f:
        return f.read()


@pytest.fixture(autouse=True)
def desk(tmp_path, monkeypatch):
    """A fresh database, data dir and (un-paused) Claude wrapper for every test."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DESK_LOGIN", "off")  # tests/test_auth.py turns the login portal back on
    for k in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "DASH_PASSWORD", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SEC_CONTACT"):
        monkeypatch.delenv(k, raising=False)
    from app import committees, config, db, llm
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    db.connect(":memory:")
    llm.resume()
    committees._cache.clear()
    os.makedirs(tmp_path / "cache", exist_ok=True)
    for f in os.listdir(os.path.join(FIX, "committees")):
        shutil.copy(os.path.join(FIX, "committees", f), tmp_path / "cache" / f)
    db.kv_set("committees_ts", db.now())
    yield tmp_path


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """Replace the `claude` program with a script that records its call and prints a canned result."""
    from app import config, llm
    (tmp_path / "bin").mkdir()
    path = tmp_path / "bin" / "claude"   # DATA_DIR/claude is the CLI's own config folder
    path.write_text(FAKE_CLAUDE)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(tmp_path))
    monkeypatch.setattr(llm, "CLAUDE_BIN", str(path))
    config.set_many({"claude_code_oauth_token": "sk-ant-oat01-test-token-0000000000000000-1234"})

    class Fake:
        def reply(self, structured=None, **over):
            res = {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(structured),
                   "structured_output": structured, "total_cost_usd": 0.004, "api_error_status": None}
            res.update(over)
            (tmp_path / "reply.json").write_text(json.dumps(res))

        def calls(self):
            p = tmp_path / "calls.jsonl"
            return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    return Fake()
