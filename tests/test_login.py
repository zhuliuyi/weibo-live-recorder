import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

from src.config import AppConfig
from src.monitor import WeiboLiveMonitor
from src.web import create_app

PASSWORD = "sample-password"
HEADERS = {"X-Recorder": "1"}


class LoginTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = AppConfig([])
        self.cfg.recording.db_path = tmp.name + "/records.db"
        self.cfg.auth.cookie_file = tmp.name + "/cookies.enc"
        self.cfg.auth.key_file = tmp.name + "/cookie.key"
        self.jar = CookieJar(unsafe=True)
        await self.start()

    async def start(self):
        self.monitor = WeiboLiveMonitor(self.cfg)
        self.client = TestClient(TestServer(create_app(self.monitor)), cookie_jar=self.jar)
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, path, **body):
        return (await self.client.post("/api/" + path, json=body, headers=HEADERS)).status

    async def test_admin(self):
        c = self.client
        self.assertEqual((await c.get("/api/status")).status, 401)
        self.assertEqual(await self.post("account/scan"), 401)
        self.assertEqual((await c.post("/api/auth/setup", json={"password": PASSWORD})).status, 403)
        self.assertEqual(await self.post("auth/setup", password="short"), 400)
        self.assertEqual(await self.post("auth/setup", password=PASSWORD), 200)
        self.assertEqual(await self.post("auth/setup", password=PASSWORD), 409)
        self.assertEqual((await c.get("/api/status")).status, 200)
        old = next(iter(self.jar))
        self.assertTrue(old["httponly"])
        self.assertEqual(int(old["max-age"]), 30*86400)
        await c.close()
        await self.start()
        self.assertEqual((await self.client.get("/api/status")).status, 200)
        self.assertEqual(await self.post("auth/change", password="new-password", current=PASSWORD), 200)
        self.jar.clear()
        self.jar.update_cookies({old.key: old.value})
        self.assertEqual((await self.client.get("/api/status")).status, 401)
        self.assertEqual(await self.post("auth/login", password=PASSWORD), 403)
        self.assertEqual(await self.post("auth/login", password="new-password"), 200)
        self.assertEqual(await self.post("auth/logout"), 200)
        self.assertEqual((await self.client.get("/api/status")).status, 401)
        self.assertNotIn(PASSWORD.encode(), Path(self.cfg.recording.db_path).with_name("admin.db").read_bytes())

    @patch("src.account.identify", new_callable=AsyncMock)
    async def test_account(self, identify):
        identify.return_value = {"name":"测试", "uid":"123", "avatar":""}
        await self.post("auth/setup", password=PASSWORD)
        self.assertEqual(await self.post("account/cookie", cookie="Cookie: SUB=test-sensitive"), 200)
        self.assertNotIn(b"test-sensitive", Path(self.cfg.auth.cookie_file).read_bytes())
        self.assertNotIn("test-sensitive", await (await self.client.get("/api/status")).text())
        await self.client.close()
        await self.start()
        manager = self.monitor.cookie_mgr
        await manager.ensure_valid_cookies()
        self.assertEqual(manager.profile["uid"], "123")
        identify.return_value = False
        self.assertEqual(await self.post("account/cookie", cookie="SUB=wrong"), 422)
        self.assertEqual(manager.cookies[0]["value"], "test-sensitive")
        identify.return_value = None
        await self.post("account/check")
        self.assertEqual(manager.profile["state"], "unknown")
        self.assertTrue(manager.cookies)
        identify.return_value = False
        await self.post("account/check")
        self.assertEqual(manager.profile["state"], "expired")
        self.assertFalse(manager.cookies)
        self.assertEqual(await self.post("account/logout"), 200)
        manager.cfg.cookie_string = "SUB=old"
        self.assertFalse(await manager.ensure_valid_cookies())
        self.assertEqual(manager.profile["state"], "guest")
