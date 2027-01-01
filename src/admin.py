"""Single administrator, server-side sessions and first-use setup."""
import asyncio
import hashlib
import hmac
import secrets
import sqlite3
import time
from collections import deque
from pathlib import Path

from aiohttp import web

LIFETIME = 30 * 86400
COOKIE = "weibo_recorder_session"


def derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=32768, r=8, p=1, maxmem=64 << 20)


def digest(value):
    return hashlib.sha256(value.encode()).digest()


class Admin:
    def __init__(self, path: Path):
        path.touch(mode=0o600, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS admin (
                id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB, verifier BLOB);
            CREATE TABLE IF NOT EXISTS sessions (hash BLOB PRIMARY KEY, expires INTEGER);
        """)
        self.lock = asyncio.Lock()
        self.failures = deque()

    async def close(self, app):
        self.db.close()

    def authenticated(self, request):
        key = request.cookies.get(COOKIE, "")
        return bool(key and self.db.execute(
            "SELECT 1 FROM sessions WHERE hash=? AND expires>?", (digest(key), time.time())
        ).fetchone())

    async def state(self, request):
        return web.json_response({
            "setup": self.db.execute("SELECT 1 FROM admin").fetchone() is None,
            "loggedIn": self.authenticated(request),
        })

    async def logout(self, request):
        with self.db:
            self.db.execute("DELETE FROM sessions WHERE hash=?", (digest(request.cookies.get(COOKIE, "")),))
        response = web.json_response({"ok": True})
        response.del_cookie(COOKIE, path="/api")
        return response

    async def login(self, request):
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest()
        if not isinstance(body, dict):
            raise web.HTTPBadRequest()
        action = request.match_info["action"]
        password = body.get("password")
        if not isinstance(password, str) or not 8 <= len(password) <= 128 or not password.strip():
            raise web.HTTPBadRequest()
        if self.lock.locked():
            raise web.HTTPTooManyRequests()
        async with self.lock:
            row = self.db.execute("SELECT salt, verifier FROM admin").fetchone()
            if (action == "setup") != (row is None):
                raise web.HTTPConflict()
            if row:
                while self.failures and self.failures[0] < time.monotonic() - 60:
                    self.failures.popleft()
                if len(self.failures) >= 8:
                    raise web.HTTPTooManyRequests()
                current = body.get("current") if action == "change" else password
                if not isinstance(current, str) or len(current) > 128:
                    raise web.HTTPBadRequest()
                candidate = await asyncio.to_thread(derive, current, row[0])
                if not hmac.compare_digest(candidate, row[1]):
                    self.failures.append(time.monotonic())
                    raise web.HTTPForbidden()
                self.failures.clear()
            if action != "login":
                salt = secrets.token_bytes(16)
                verifier = await asyncio.to_thread(derive, password, salt)
            session = secrets.token_urlsafe(32)
            with self.db:
                if action == "setup":
                    try:
                        self.db.execute("INSERT INTO admin VALUES(1,?,?)", (salt, verifier))
                    except sqlite3.IntegrityError:
                        raise web.HTTPConflict()
                elif action == "change":
                    self.db.execute("UPDATE admin SET salt=?, verifier=?", (salt, verifier))
                    self.db.execute("DELETE FROM sessions")
                self.db.execute("DELETE FROM sessions WHERE expires<=? OR hash=?",
                                (time.time(), digest(request.cookies.get(COOKIE, ""))))
                self.db.execute("INSERT INTO sessions VALUES(?,?)", (digest(session), int(time.time()) + LIFETIME))
        response = web.json_response({"ok": True})
        response.set_cookie(COOKIE, session, httponly=True, secure=request.secure,
                            samesite="Strict", path="/api", max_age=LIFETIME)
        return response
