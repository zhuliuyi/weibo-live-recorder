from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from cryptography.fernet import Fernet

from .config import AuthConfig

logger = logging.getLogger(__name__)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def parse_cookie_string(cookie_str: str) -> list[dict[str, Any]]:
    """将浏览器复制的 'a=1; b=2' Cookie 字符串转为统一结构。"""
    cookies: list[dict[str, Any]] = []
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if not name:
            continue
        cookies.append({"name": name, "value": value.strip(), "domain": ".weibo.com"})
    return cookies


def cookies_to_header(cookies: list[dict[str, Any]], target_url: str | None = None) -> str:
    """
    构造 Cookie 请求头；如果传入 target_url，则仅发送匹配域名的 Cookie，
    避免把完整微博登录态 Cookie 泄露给无关第三方 CDN。
    """
    host = ""
    if target_url:
        host = (urlparse(target_url).hostname or "").lower()

    pairs: list[str] = []
    seen: set[str] = set()
    for c in cookies:
        name = c.get("name", "")
        value = c.get("value", "")
        if not name or name in seen:
            continue
        if host:
            domain = (c.get("domain") or "").lstrip(".").lower()
            if not domain or (host != domain and not host.endswith("." + domain)):
                continue
        seen.add(name)
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def is_weibo_cdn_domain(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(
        host == d or host.endswith("." + d)
        for d in ("weibo.com", "weibo.cn", "weibocdn.com", "sinaimg.cn")
    )


class CookieManager:
    """
    融合三种项目的 Cookie 方案：
    - 支持环境变量 WEIBO_COOKIE / config.yaml 明文粘贴（适配无 GUI 服务器/Docker）
    - 支持 Playwright 扫码登录 + Fernet 加密存储（不残留明文 login_state.json）
    - 支持异步验证与自动切换，配合动态回调热更新到监控协程
    """

    def __init__(self, auth_cfg: AuthConfig, proxy: str = "") -> None:
        self.cfg = auth_cfg
        self.proxy = proxy or None
        self.cookie_file = Path(auth_cfg.cookie_file)
        self.key_file = Path(auth_cfg.key_file)
        self._cookies: list[dict[str, Any]] = []

    @property
    def cookies(self) -> list[dict[str, Any]]:
        return list(self._cookies)

    def _get_cipher(self) -> Fernet:
        self.key_file.parent.mkdir(parents=True, exist_ok=True)
        if not self.key_file.exists():
            key = Fernet.generate_key()
            self.key_file.write_bytes(key)
            try:
                os.chmod(self.key_file, 0o600)
            except OSError:
                pass
        else:
            key = self.key_file.read_bytes()
        return Fernet(key)

    def save_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self.cookie_file.parent.mkdir(parents=True, exist_ok=True)
        cipher = self._get_cipher()
        payload = cipher.encrypt(json.dumps(cookies, ensure_ascii=False).encode("utf-8"))
        self.cookie_file.write_bytes(payload)
        try:
            os.chmod(self.cookie_file, 0o600)
        except OSError:
            pass
        self._cookies = list(cookies)

    def load_cached_cookies(self) -> list[dict[str, Any]]:
        if not self.cookie_file.exists():
            return []
        try:
            cipher = self._get_cipher()
            raw = cipher.decrypt(self.cookie_file.read_bytes()).decode("utf-8")
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except Exception as e:
            logger.warning("读取缓存 Cookie 失败: %s", e)
            return []

    async def validate_cookies(self, cookies: list[dict[str, Any]]) -> tuple[bool, str | None]:
        """异步校验 Cookie 是否处于已登录状态，并返回当前登录用户昵称（若可获取）。"""
        if not cookies:
            return False, None

        timeout = aiohttp.ClientTimeout(total=15)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 1) 优先校验 PC 端接口（对纯 PC Cookie 兼容性更好）
            pc_cookie = cookies_to_header(cookies, "https://weibo.com/")
            if pc_cookie:
                try:
                    async with session.get(
                        "https://weibo.com/ajax/profile/info",
                        headers={
                            "User-Agent": DEFAULT_UA,
                            "Referer": "https://weibo.com/",
                            "X-Requested-With": "XMLHttpRequest",
                            "Cookie": pc_cookie,
                        },
                        allow_redirects=False,
                        proxy=self.proxy,
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json(content_type=None)
                            if data.get("ok") == 1:
                                user = data.get("data", {}).get("user", {})
                                if user.get("idstr") or user.get("id"):
                                    return True, user.get("screen_name")
                except Exception as e:
                    logger.debug("PC 端 Cookie 校验异常: %s", e)

            # 2) 回退校验移动端接口
            m_cookie = cookies_to_header(cookies, "https://m.weibo.cn/")
            if m_cookie:
                try:
                    async with session.get(
                        "https://m.weibo.cn/api/config",
                        headers={
                            "User-Agent": DEFAULT_UA,
                            "Referer": "https://m.weibo.cn/",
                            "X-Requested-With": "XMLHttpRequest",
                            "Cookie": m_cookie,
                        },
                        allow_redirects=False,
                        proxy=self.proxy,
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json(content_type=None)
                            info = data.get("data", {})
                            if info.get("login"):
                                name = info.get("user", {}).get("screen_name")
                                return True, name
                except Exception as e:
                    logger.debug("移动端 Cookie 校验异常: %s", e)

        return False, None

    def _qr_login_sync(self, max_attempts: int = 2) -> list[dict[str, Any]]:
        """使用 Playwright 在内存中提取 Cookie，不向磁盘写明文 login_state.json。"""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "未安装 playwright，无法弹出扫码窗口。请安装 playwright 或在 config.yaml / 环境变量 WEIBO_COOKIE 中直接填入 Cookie。"
            ) from exc

        for attempt in range(max_attempts):
            logger.info("请在弹出的浏览器窗口中扫码登录微博... (尝试 %d/%d)", attempt + 1, max_attempts)
            try:
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=False)
                    context = browser.new_context()
                    page = context.new_page()
                    page.goto("https://passport.weibo.com/sso/signin", wait_until="networkidle")
                    page.wait_for_url("https://weibo.com/**", timeout=120000)
                    page.wait_for_load_state("networkidle", timeout=20000)
                    cookies = context.cookies(["https://weibo.com", "https://m.weibo.cn"])
                    browser.close()
                    if cookies:
                        return cookies
                    raise RuntimeError("登录成功但未获取到 Cookie")
            except Exception as e:
                logger.warning("扫码登录过程异常: %s", e)
                if attempt < max_attempts - 1:
                    time.sleep(3)
                else:
                    raise
        return []

    async def force_qr_login(self) -> list[dict[str, Any]]:
        cookies = await asyncio.to_thread(self._qr_login_sync)
        self.save_cookies(cookies)
        valid, name = await self.validate_cookies(cookies)
        logger.info("扫码登录完成，校验=%s，账号=%s", valid, name or "未知")
        return cookies

    async def ensure_valid_cookies(self, allow_qr: bool | None = None) -> list[dict[str, Any]]:
        """
        按优先级获取可用 Cookie：
        1. 环境变量 WEIBO_COOKIE / config.yaml 中的 cookie_string
        2. 加密缓存文件 weibo_cookies.enc
        3. 可选 Playwright 扫码登录
        4. 若以上都不可用但关闭了扫码，返回空列表（仍可尝试监控公开直播）
        """
        if allow_qr is None:
            allow_qr = self.cfg.enable_qr_login

        # 1) 直接配置的 Cookie 字符串
        if self.cfg.cookie_string.strip():
            configured = parse_cookie_string(self.cfg.cookie_string)
            valid, name = await self.validate_cookies(configured)
            if valid:
                logger.info("使用配置的 Cookie 字符串（当前账号: %s）", name or "已登录")
                self.save_cookies(configured)
                return configured
            logger.warning("配置的 Cookie 字符串验证未通过（可能已过期或网络受限），将继续尝试缓存或扫码")

        # 2) 本地加密缓存
        cached = self.load_cached_cookies()
        if cached:
            valid, name = await self.validate_cookies(cached)
            if valid:
                logger.info("本地加密 Cookie 有效（当前账号: %s）", name or "已登录")
                self._cookies = cached
                return cached
            logger.warning("本地加密 Cookie 已失效")

        # 3) Playwright 扫码登录
        if allow_qr:
            try:
                return await self.force_qr_login()
            except Exception as e:
                logger.error("扫码登录失败: %s", e)

        # 4) 降级：允许无 Cookie 运行（仅能检测到部分公开直播间）
        logger.warning(
            "当前无有效登录 Cookie，将以访客模式运行（无法检测粉丝/好友圈可见直播）。"
        )
        self._cookies = []
        return []

    def get_header_for_url(self, url: str, allow_third_party: bool = False) -> str:
        if not self._cookies:
            return ""
        if allow_third_party:
            return cookies_to_header(self._cookies)
        if is_weibo_cdn_domain(url):
            return cookies_to_header(self._cookies, url)
        return ""
