"""Weibo account management for the authenticated dashboard."""
import asyncio
import base64
import logging
import re
import shutil
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from .admin import COOKIE, digest
from .cookie_manager import CookieManager, DEFAULT_UA, cookies_to_header, parse_cookie_string

logger = logging.getLogger(__name__)
BASE = "https://weibo.com/"
STORAGE_ERROR = "无法保存微博登录信息，请检查 /app/data 写入权限、剩余空间和 cookie.key 文件。"


def parse_identity(payload, endpoint):
    """Only trust identity returned by a current-session endpoint, never a public UID lookup."""
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        data = payload
    login = data.get("login", data.get("isLogin", payload.get("login")))
    if (str(payload.get("ok")) == "-100" or str(login).lower() in ("0", "false")
            or str(payload.get("error_code")) in ("21315", "21327", "21332")):
        return False
    if str(payload.get("ok", 1)) not in ("1", "True"):
        return None
    confirmed = str(login).lower() in ("1", "true")
    user = data.get("user") or data.get("userInfo") or data.get("user_info") or {}
    if not isinstance(user, dict):
        user = {}
    if not user and endpoint == "side/user":
        user = data
    uid = str(user.get("idstr") or user.get("id") or user.get("uid") or data.get("uid") or "")
    if not re.fullmatch(r"[1-9][0-9]{0,23}", uid):
        uid = ""
    if not confirmed and not (uid and payload.get("ok") in (1, "1")):
        return None
    name = user.get("screen_name") or user.get("name") or ""
    avatar = user.get("profile_image_url") or user.get("avatar_large") or ""
    if not isinstance(avatar, str) or not re.match(r"^https://[a-zA-Z0-9.-]+\.sinaimg\.cn/", avatar):
        avatar = ""
    return {"uid": uid, "name": name if isinstance(name, str) else "", "avatar": avatar}


async def identify(cookies, proxy, diagnostics=None):
    """A profile means signed in, False means explicitly signed out, None means unknown."""
    header = cookies_to_header(cookies, BASE)
    if not header:
        return False
    headers = {"User-Agent": DEFAULT_UA, "Referer": BASE, "Accept": "application/json, text/plain, */*",
               "X-Requested-With": "XMLHttpRequest", "Cookie": header}
    notes = diagnostics if diagnostics is not None else []
    expired = False
    confirmed = None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6),
                                     cookie_jar=aiohttp.DummyCookieJar()) as session:
        for endpoint in ("side/user", "config", "profile/info"):
            try:
                async with session.get(BASE + "ajax/" + endpoint, headers=headers,
                                       proxy=proxy, allow_redirects=False) as response:
                    if response.status != 200:
                        redirect = urlparse(response.headers.get("Location", "")).hostname
                        if response.status == 401 or redirect in ("passport.weibo.com", "login.sina.com.cn"):
                            expired = True
                        notes.append(f"{endpoint} HTTP {response.status}")
                        continue
                    payload = await response.json(content_type=None)
                    result = parse_identity(payload, endpoint)
                    if result is False:
                        expired = True
                        notes.append(f"{endpoint} 未登录")
                    elif result:
                        if result["uid"]:
                            return result
                        confirmed = result
                    else:
                        notes.append(f"{endpoint} 未返回账号信息")
            except asyncio.TimeoutError:
                notes.append(f"{endpoint} 超时")
            except aiohttp.ClientSSLError:
                notes.append(f"{endpoint} TLS 证书异常")
            except aiohttp.ClientError:
                notes.append(f"{endpoint} 网络连接失败")
            except (ValueError, TypeError):
                notes.append(f"{endpoint} 响应格式异常")
    if confirmed:
        return confirmed
    logger.warning("微博登录校验未通过：%s", "，".join(notes))
    return False if expired else None


def has_session(cookies):
    return any(c.get("name") == "SUB" and c.get("value") for c in cookies)


async def wait_for_login(context, page):
    # SSO may update cookies before, during or after navigation. Ignore pre-scan guest cookies.
    before = await context.cookies([BASE])
    old = {c["value"] for c in before if c["name"] == "SUB"}
    for _ in range(120):
        await asyncio.sleep(1)
        cookies = await context.cookies([BASE])
        updated = any(c["name"] == "SUB" and c["value"] and c["value"] not in old for c in cookies)
        landed = urlparse(page.url).hostname in ("weibo.com", "www.weibo.com")
        if updated or (landed and has_session(cookies)):
            await asyncio.sleep(1)
            return await context.cookies([BASE, "https://m.weibo.cn/"])
    return []


class WebCookies(CookieManager):
    def __init__(self, cfg, proxy):
        super().__init__(cfg, proxy)
        self.lock = asyncio.Lock()
        self.profile = {"state": "guest"}
        self.retry = None
        self.scan = None
        self.qr = {"state": "idle"}
        self.scan_owner = None

    def pending(self, cookies, notes):
        self.profile = {**self.profile, "state": "unknown", "detail": "，".join(notes)}
        self._cookies = cookies
        if self.retry is None or self.retry.done():
            self.retry = asyncio.create_task(self.retry_pending())

    async def retry_pending(self):
        for delay in (60, 180, 600):
            await asyncio.sleep(delay)
            if self.profile["state"] != "unknown":
                return
            await self.ensure_valid_cookies()

    async def close(self, app):
        if self.retry:
            self.retry.cancel()
            await asyncio.gather(self.retry, return_exceptions=True)
        await self.cancel()

    async def ensure_valid_cookies(self, allow_qr=False):
        async with self.lock:
            # An encrypted empty list records an explicit logout even if YAML still contains a Cookie.
            saved = self.cookie_file.exists()
            cookies = self.cookies or (self.load_cached_cookies() if saved else parse_cookie_string(self.cfg.cookie_string))
            if not cookies:
                self.profile = {"state": "guest"}
                return []
            notes = []
            user = await identify(cookies, self.proxy, notes)
            if user:
                if not saved:
                    self.save_cookies(cookies)
                self._cookies = cookies
                self.profile = dict(state="online", **user)
            elif user is False:
                self._cookies = []
                self.profile = {"state": "expired"}
            else:
                self.pending(cookies, notes)
            return self.cookies

    async def replace(self, cookies, notes):
        async with self.lock:
            user = await identify(cookies, self.proxy, notes)
            if user:
                self.save_cookies(cookies)
                self.profile = dict(state="online", **user)
            elif user is None and has_session(cookies) and self.profile["state"] in ("guest", "expired"):
                # Keep the supplied session for retry without falsely claiming verified login.
                self.save_cookies(cookies)
                self.pending(cookies, notes)
                return self.profile
            return user

    async def cancel(self, app=None):
        if self.scan:
            self.scan.cancel()
            await asyncio.gather(self.scan, return_exceptions=True)
        self.scan = self.scan_owner = None
        self.qr = {"state": "idle"}

    async def scan_login(self):
        stage = "启动扫码浏览器"
        await asyncio.sleep(0.5)
        try:
            from playwright.async_api import async_playwright
            async with async_playwright() as engine:
                executable = shutil.which("chromium-headless-shell") or shutil.which("chromium")
                proxy = {"server": self.proxy} if self.proxy else None
                browser = await engine.chromium.launch(executable_path=executable, proxy=proxy)
                try:
                    context = await browser.new_context(viewport={"width": 1280, "height": 800})
                    page = await context.new_page()
                    stage = "加载微博登录页和二维码"
                    await page.goto("https://passport.weibo.com/sso/signin?url=https%3A%2F%2Fweibo.com%2F",
                                    wait_until="domcontentloaded", timeout=20000)
                    image = page.get_by_text("扫描二维码登录", exact=True).locator("..").locator("img").first
                    await image.wait_for(timeout=15000)
                    if urlparse(page.url).hostname != "passport.weibo.com":
                        raise ValueError("Unexpected sign-in host")
                    await page.wait_for_function(
                        "img => img.complete && img.naturalWidth >= 100 && img.naturalHeight >= 100",
                        arg=await image.element_handle(), timeout=12000,
                    )
                    png = await image.screenshot(timeout=5000)
                    self.qr = {"state": "waiting", "image": base64.b64encode(png).decode()}
                    stage = "等待微博登录回调"
                    cookies = await wait_for_login(context, page)
                    if not cookies:
                        self.qr = {"state": "failed", "message": "等待 120 秒仍未收到微博登录凭证。请在手机确认登录后重试。"}
                        return
                    self.qr = {"state": "checking"}
                finally:
                    await browser.close()
            stage = "验证微博账号"
            notes = []
            result = await self.replace(cookies, notes)
            if result:
                self.qr = {"state": "done"}
            elif result is False:
                self.qr = {"state": "failed", "message": "扫码已返回，但微博未确认登录。请检查手机是否有额外验证。"}
            else:
                self.qr = {"state": "failed", "message": "无法验证新账号，原账号未更改。" + "，".join(notes)}
        except Exception as exc:
            # Do not expose browser errors, cookies, URLs or response bodies.
            logger.warning("微博%s失败 (%s)", stage, type(exc).__name__)
            message = STORAGE_ERROR if stage == "验证微博账号" and isinstance(exc, (OSError, ValueError)) else (
                f"{stage}失败（{type(exc).__name__}），请检查 NAS 网络并重试。")
            self.qr = {"state": "failed", "message": message}

    async def manage(self, request):
        action = request.match_info["action"]
        owner = digest(request.cookies[COOKIE])
        if action == "qr-status":
            if owner != self.scan_owner:
                raise web.HTTPConflict()
            return web.json_response(self.qr)
        if action == "cancel":
            if owner == self.scan_owner:
                await self.cancel()
        elif action == "check":
            await self.ensure_valid_cookies()
        elif action == "logout":
            await self.cancel()
            async with self.lock:
                self.save_cookies([])
                self.profile = {"state": "guest"}
        elif action == "cookie":
            try:
                body = await request.json()
                value = body.get("cookie", "") if isinstance(body, dict) else ""
                if not isinstance(value, str) or not re.fullmatch(r"[ -~]+", value.strip()):
                    raise ValueError()
                cookies = parse_cookie_string(re.sub(r"^cookie:\s*", "", value.strip(), flags=re.I))
                if not has_session(cookies):
                    return web.json_response({"message": "缺少 SUB，请从已登录的 weibo.com 网页复制完整请求 Cookie。"}, status=400)
            except ValueError:
                raise web.HTTPBadRequest()
            await self.cancel()
            notes = []
            try:
                result = await self.replace(cookies, notes)
            except (OSError, ValueError):
                return web.json_response({"message": STORAGE_ERROR}, status=500)
            if result is None:
                return web.json_response({"message": "无法验证账号，请检查 Cookie 和 NAS 网络。" + "，".join(notes)}, status=502)
            if not result:
                raise web.HTTPUnprocessableEntity()
        elif action == "scan":
            await self.cancel()
            self.qr = {"state": "loading"}
            self.scan_owner = owner
            self.scan = asyncio.create_task(self.scan_login())
        else:
            raise web.HTTPNotFound()
        return web.json_response(self.profile)
