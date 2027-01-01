import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock, MagicMock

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

    @patch("src.account.identify", new_callable=AsyncMock)
    async def test_unavailable_profile_then_retry(self, identify):
        await self.post("auth/setup", password=PASSWORD)
        identify.return_value = None
        self.assertEqual(await self.post("account/cookie", cookie="SUB=unconfirmed"), 200)
        manager = self.monitor.cookie_mgr
        self.assertEqual(manager.profile["state"], "unknown")
        self.assertEqual(manager.load_cached_cookies()[0]["value"], "unconfirmed")
        identify.return_value = {"name": "测试", "uid": "123", "avatar": ""}
        self.assertEqual(await self.post("account/check"), 200)
        self.assertEqual(manager.profile["state"], "online")
        identify.return_value = None
        self.assertEqual(await self.post("account/cookie", cookie="SUB=another"), 502)
        self.assertEqual(manager.cookies[0]["value"], "unconfirmed")

    @patch("src.account.identify", new_callable=AsyncMock)
    async def test_save_permission_error(self, identify):
        await self.post("auth/setup", password=PASSWORD)
        identify.return_value = {"name": "测试", "uid": "123", "avatar": ""}
        with patch.object(self.monitor.cookie_mgr, "save_cookies", side_effect=PermissionError("secret")):
            r = await self.client.post("/api/account/cookie", headers=HEADERS, json={"cookie":"SUB=secret"})
            self.assertEqual(r.status, 500)
            self.assertIn("写入权限", (await r.json())["message"])
            self.assertNotIn("secret", await r.text())


class AccountResponseTest(unittest.IsolatedAsyncioTestCase):
    def test_session_formats(self):
        from src.account import parse_identity
        self.assertEqual(parse_identity({"ok": "1", "data": {"idstr": "23", "screen_name": "A"}},
                                        "side/user")["name"], "A")
        self.assertEqual(parse_identity({"data": {"login": True}}, "config")["uid"], "")
        self.assertEqual(parse_identity({"ok": 1, "data": {"uid": "123"}}, "config")["uid"], "123")
        self.assertFalse(parse_identity({"ok": 1, "data": {"login": False, "uid": 123}}, "config"))
        self.assertIsNone(parse_identity({"ok": 1, "data": {"uid": "0"}}, "config"))
        self.assertIsNone(parse_identity({"error": "Forbidden"}, "config"))
        self.assertIsNone(parse_identity({"ok": 1, "data": {"user": {"id": 0}}}, "profile/info"))

    @patch("src.account.asyncio.sleep", new_callable=AsyncMock)
    async def test_sso_waits_for_session_not_navigation(self, sleep):
        from unittest.mock import Mock
        from src.account import wait_for_login
        cookies = [{"name":"SUB","value":"after"}]
        context = Mock()
        context.cookies = AsyncMock(side_effect=[[], [], cookies, cookies])
        page = Mock(url="https://passport.weibo.com/sso/signin")
        self.assertEqual(await wait_for_login(context, page), cookies)

    @patch("src.account.aiohttp.ClientSession")
    async def test_backup_check_and_redaction(self, session):
        from unittest.mock import Mock
        from src.account import identify
        from src.cookie_manager import parse_cookie_string
        blocked = Mock(status=403, headers={})
        ok = Mock(status=200, headers={}, json=AsyncMock(return_value={"ok":1,"data":{"login":True,"uid":"123"}}))
        session.return_value.__aenter__.return_value = MagicMock()
        get = session.return_value.__aenter__.return_value.get
        get.return_value.__aenter__.side_effect = [blocked, ok]
        notes = []
        user = await identify(parse_cookie_string("SUB=do-not-log"), None, notes)
        self.assertEqual(user["uid"], "123")
        self.assertEqual(notes, ["side/user HTTP 403"])
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
