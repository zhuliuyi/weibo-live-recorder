"""Weibo account management for the authenticated dashboard."""
import asyncio
import base64
import re
import shutil
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from .admin import COOKIE, digest
from .cookie_manager import CookieManager, DEFAULT_UA, cookies_to_header, parse_cookie_string


async def identify(cookies, proxy):
    """Return a confirmed identity, False for sign-out, or None for inconclusive checks."""
    header = cookies_to_header(cookies, "https://weibo.com/")
    if not header:
        return False
    headers = {"User-Agent": DEFAULT_UA, "Referer": "https://weibo.com/",
               "X-Requested-With": "XMLHttpRequest", "Cookie": header}
    expired = False
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
        for endpoint in ("config", "profile/info"):
            try:
                async with session.get("https://weibo.com/ajax/" + endpoint, headers=headers,
                                       proxy=proxy, allow_redirects=False) as response:
                    if response.status == 401 or "passport.weibo.com" in response.headers.get("Location", ""):
                        expired = True
                    if response.status != 200:
                        continue
                    payload = await response.json(content_type=None)
                    data = payload.get("data") or payload
                    if payload.get("ok") == -100 or data.get("login") is False:
                        expired = True
                        continue
                    user = data.get("user") or {}
                    uid = str(user.get("idstr") or user.get("id") or data.get("uid") or "")
                    if (uid.isdigit() and int(uid) and
                            (payload.get("ok") == 1 or data.get("login") is True)):
                        if not user.get("screen_name"):
                            try:
                                async with session.get("https://weibo.com/ajax/profile/info", params={"uid": uid},
                                                       proxy=proxy, headers=headers, allow_redirects=False) as detail:
                                    profile = (await detail.json(content_type=None)).get("data") or {}
                                    if str((profile.get("user") or {}).get("id")) == uid:
                                        user = profile["user"]
                            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, AttributeError):
                                pass
                        avatar = user.get("profile_image_url") or user.get("avatar_large") or ""
                        host = urlparse(avatar).hostname or ""
                        return dict(uid=uid, name=user.get("screen_name") or uid,
                                    avatar=avatar if avatar.startswith("https://") and host.endswith(".sinaimg.cn") else "")
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, AttributeError, TypeError):
                continue
    return False if expired else None


class WebCookies(CookieManager):
    def __init__(self, cfg, proxy):
        super().__init__(cfg, proxy)
        self.lock = asyncio.Lock()
        self.profile = {"state": "guest"}
        self.scan = None
        self.qr = {"state": "idle"}
        self.scan_owner = None

    async def ensure_valid_cookies(self, allow_qr=False):
        async with self.lock:
            # An encrypted empty list records an explicit logout even if YAML still contains a Cookie.
            saved = self.cookie_file.exists()
            cookies = self.cookies or (self.load_cached_cookies() if saved else parse_cookie_string(self.cfg.cookie_string))
            if not cookies:
                self.profile = {"state": "guest"}
                return []
            user = await identify(cookies, self.proxy)
            if user:
                if not saved:
                    self.save_cookies(cookies)
                self._cookies = cookies
                self.profile = dict(state="online", **user)
            elif user is False:
                self._cookies = []
                self.profile = {"state": "expired"}
            else:
                self.profile = {**self.profile, "state": "unknown"}
                self._cookies = cookies
            return self.cookies

    async def replace(self, cookies):
        async with self.lock:
            user = await identify(cookies, self.proxy)
            if user:
                self.save_cookies(cookies)
                self.profile = dict(state="online", **user)
            return user

    async def cancel(self, app=None):
        if self.scan:
            self.scan.cancel()
            await asyncio.gather(self.scan, return_exceptions=True)
        self.scan = self.scan_owner = None
        self.qr = {"state": "idle"}

    async def scan_login(self):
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
                    await page.wait_for_url(re.compile(r"^https://(www\.)?weibo\.com/"), timeout=120000,
                                            wait_until="domcontentloaded")
                    self.qr = {"state": "checking"}
                    cookies = await context.cookies(["https://weibo.com/", "https://m.weibo.cn/"])
                finally:
                    await browser.close()
            self.qr = {"state": "done" if await self.replace(cookies) else "failed"}
        except Exception:
            # Browser errors may include sensitive redirect URLs.
            self.qr = {"state": "failed"}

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
                if not cookies:
                    raise ValueError()
            except ValueError:
                raise web.HTTPBadRequest()
            await self.cancel()
            result = await self.replace(cookies)
            if result is None:
                raise web.HTTPBadGateway()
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
