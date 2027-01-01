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
        from src.identity import parse_identity, BASIC, MOBILE_CONFIG
        self.assertEqual(parse_identity({"data": {"screen_name": "A"}}, BASIC)["name"], "A")
        self.assertEqual(parse_identity({"data": {"login": True}}, MOBILE_CONFIG)["uid"], "")
        self.assertEqual(parse_identity({"ok": 1, "data": {"uid": "123"}}, BASIC)["uid"], "123")
        self.assertFalse(parse_identity({"ok": 1, "data": {"login": False, "uid": 123}}, BASIC))
        self.assertIsNone(parse_identity({"ok": 1, "data": {"uid": "0"}}, BASIC))
        self.assertIsNone(parse_identity({"error": "Forbidden"}, BASIC))
        self.assertIsNone(parse_identity({"ok": 1, "data": {"user": {"id": 123}}}, "ajax/profile/info"))
        self.assertIsNone(parse_identity({"ok": 0, "data": {"screen_name": "A"}}, BASIC))
        self.assertIsNone(parse_identity({"ok": 1, "data": {"uid": "23"}}, MOBILE_CONFIG))

    @patch("src.account.asyncio.sleep", new_callable=AsyncMock)
    async def test_sso_waits_for_session_not_navigation(self, sleep):
        from unittest.mock import Mock
        from src.account import wait_for_login
        cookies = [{"name":"SUB","value":"after"}]
        context = Mock()
        context.cookies = AsyncMock(side_effect=[[], [], cookies, cookies])
        page = Mock(url="https://passport.weibo.com/sso/signin")
        self.assertEqual(await wait_for_login(context, page), cookies)

    @patch("src.identity.aiohttp.ClientSession")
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
        cookies = parse_cookie_string("SUB=do-not-log")
        cookies.append({"name": "SUB", "value": "mobile", "domain": ".weibo.cn"})
        user = await identify(cookies, None, notes)
        self.assertEqual(user["uid"], "123")
        self.assertEqual(notes, ["ajax/setting/getBasicInfo HTTP 403"])
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertEqual(get.call_args.args[0], "https://m.weibo.cn/api/config")
        self.assertEqual(get.call_args.kwargs["headers"]["Cookie"], "SUB=mobile")

    async def test_nas_saved_session(self):
        from src.account import WebCookies
        from src.config import AuthConfig
        from src.cookie_manager import parse_cookie_string
        from src.identity import BASIC
        from aiohttp import web
        calls = []

        async def handler(request):
            calls.append((request.path, request.query.get("uid")))
            if request.path in ("/ajax/side/user", "/ajax/config"):
                return web.Response(status=404)
            if request.path == "/ajax/profile/info":
                if not request.query.get("uid"):
                    return web.Response(status=400)
                return web.json_response({"ok": 1, "data": {"user": {"id": 123, "screen_name": "测试"}}})
            if request.path == "/" + BASIC:
                return web.json_response({"ok": 1, "data": {
                    "screen_name": "测试", "domain": {"tips_url": "https://weibo.com/123/home"}}})
            return web.Response(status=404)

        app = web.Application()
        app.router.add_get("/{path:.*}", handler)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AuthConfig(cookie_file=tmp+"/auth.enc", key_file=tmp+"/key")
            WebCookies(cfg, None).save_cookies(parse_cookie_string("SUB=sample"))
            manager = WebCookies(cfg, None)
            async with TestServer(app) as server:
                with patch("src.identity.PC", str(server.make_url("/"))):
                    await manager.ensure_valid_cookies()
            self.assertEqual(calls, [("/ajax/setting/getBasicInfo", None), ("/ajax/profile/info", "123")])
            self.assertEqual(manager.profile["state"], "online")
            self.assertEqual(manager.profile["uid"], "123")

    @patch("src.identity.aiohttp.ClientSession")
    async def test_nickname_without_uid_skips_public_lookup(self, session):
        from src.cookie_manager import identify, parse_cookie_string
        session.return_value.__aenter__.return_value = MagicMock()
        get = session.return_value.__aenter__.return_value.get
        response = get.return_value.__aenter__.return_value
        response.status = 200
        response.json = AsyncMock(return_value={"ok": 1, "data": {"screen_name": "示例"}})
        user = await identify(parse_cookie_string("SUB=sample"), None)
        self.assertEqual(user, {"name": "示例", "uid": "", "avatar": ""})
        self.assertEqual(get.call_count, 1)

    @patch("src.identity.aiohttp.ClientSession")
    async def test_profile_error_does_not_invalidate_account(self, session):
        from unittest.mock import Mock
        from src.cookie_manager import identify, parse_cookie_string
        session.return_value.__aenter__.return_value = MagicMock()
        get = session.return_value.__aenter__.return_value.get
        basic = Mock(status=200, json=AsyncMock(return_value={"ok": 1, "data": {"uid": "123"}}))
        get.return_value.__aenter__.side_effect = [basic, Mock(status=400, headers={})]
        user = await identify(parse_cookie_string("SUB=sample"), None)
        self.assertEqual(user["uid"], "123")
        self.assertEqual(get.call_args.kwargs["params"], {"uid":"123"})
