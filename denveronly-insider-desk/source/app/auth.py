"""Login portal: one user name and password, a session cookie, and nothing else.

Only a salted scrypt hash is ever stored. Until the password is changed in Settings the
login is the one chosen at install (user "admin"); its hash below is all the code knows of it.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from typing import Any

from . import db

COOKIE = "desk_session"
SESSION_DAYS = 30
DEFAULT_USER = "admin"
# scrypt (n=2^15, r=8, p=1) of the initial password; replaced by the one set in Settings.
DEFAULT_HASH = "scrypt$15$0d576ecdcb332d0b7cf8af5f1c38eace$abdb4d9047e2e123766a0142013ad9d0df78ae9f108a96dbab1d56fb363ac7ae"
MIN_PASSWORD = 8

# Wrong passwords: after MAX_FAILS inside FAIL_WINDOW seconds, logins are refused until the window passes.
MAX_FAILS = 10
FAIL_WINDOW = 300
_fails: list[float] = []

class LockedOut(Exception):
    pass


def enabled() -> bool:
    """DESK_LOGIN=off turns the portal off (tests, or a standalone install behind another login)."""
    return os.environ.get("DESK_LOGIN", "on").lower() not in ("off", "0", "false", "no")


def hash_password(password: str, salt: bytes | None = None, log_n: int = 15) -> str:
    salt = salt or os.urandom(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=2 ** log_n, r=8, p=1, maxmem=128 * 1024 * 1024, dklen=32)
    return f"scrypt${log_n}${salt.hex()}${h.hex()}"


def _check_hash(password: str, stored: str) -> bool:
    try:
        algo, log_n, salt, want = stored.split("$")
        if algo != "scrypt":
            return False
        got = hash_password(password, bytes.fromhex(salt), int(log_n)).split("$")[3]
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


def credentials() -> dict[str, Any]:
    saved = db.kv_get("login")
    if saved and saved.get("user") and saved.get("hash"):
        return {"user": saved["user"], "hash": saved["hash"], "default": False}
    return {"user": DEFAULT_USER, "hash": DEFAULT_HASH, "default": True}


def verify(user: str, password: str) -> bool:
    """Checks a login; counts failures so the password can't be guessed by brute force."""
    now = time.time()
    _fails[:] = [t for t in _fails if now - t < FAIL_WINDOW]
    if len(_fails) >= MAX_FAILS:
        raise LockedOut(f"Too many wrong passwords. Try again in {int(FAIL_WINDOW - (now - _fails[0])) // 60 + 1} min.")
    c = credentials()
    ok_user = hmac.compare_digest(user.strip().lower().encode(), c["user"].lower().encode())
    ok_pass = _check_hash(password, c["hash"])  # always hashed, so a wrong user name takes as long
    if ok_user and ok_pass:
        return True
    _fails.append(now)
    return False


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_session(agent: str = "") -> str:
    token = secrets.token_urlsafe(32)
    db.run("INSERT INTO auth_sessions(token_hash, created_ts, seen_ts, agent) VALUES(?,?,?,?)",
           (_digest(token), db.now(), db.now(), agent[:200]))
    return token


def session_ok(token: str | None) -> bool:
    if not token or len(token) > 200:
        return False
    row = db.one("SELECT seen_ts FROM auth_sessions WHERE token_hash=?", (_digest(token),))
    if not row:
        return False
    if db.now() - row["seen_ts"] > SESSION_DAYS * 86400:
        end_session(token)
        return False
    if db.now() - row["seen_ts"] > 3600:  # sliding expiry, written at most once an hour
        db.run("UPDATE auth_sessions SET seen_ts=? WHERE token_hash=?", (db.now(), _digest(token)))
    return True


def end_session(token: str | None) -> None:
    if token:
        db.run("DELETE FROM auth_sessions WHERE token_hash=?", (_digest(token),))


def prune() -> None:
    db.run("DELETE FROM auth_sessions WHERE seen_ts < ?", (db.now() - SESSION_DAYS * 86400,))


def change(current: str, user: str, password: str, keep_token: str | None) -> None:
    """New user name and/or password. Every other signed-in browser is signed out."""
    c = credentials()
    if not _check_hash(current, c["hash"]):
        raise ValueError("The current password is wrong.")
    user = (user or c["user"]).strip()
    if not user or len(user) > 64 or any(ch.isspace() for ch in user):
        raise ValueError("The user name must be 1 to 64 characters, without spaces.")
    if password:
        if len(password) < MIN_PASSWORD:
            raise ValueError(f"The new password must be at least {MIN_PASSWORD} characters.")
        if len(password) > 256:
            raise ValueError("The new password is too long.")
        new_hash = hash_password(password)
    else:
        new_hash = c["hash"]
    db.kv_set("login", {"user": user, "hash": new_hash, "ts": db.now()})
    db.run("DELETE FROM auth_sessions WHERE token_hash <> ?", (_digest(keep_token or ""),))


def bootstrap(directory: str) -> None:
    """Kept for 1.18.0's startup call. The initial login stays the one chosen at install (DEFAULT_HASH): no random
    first-login password is made, so an install that never changed its password keeps working after the update."""
    return None
