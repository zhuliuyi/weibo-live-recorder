"""Verify the signed-in Weibo account independently of public profile lookups."""
import asyncio
import logging
import re
from urllib.parse import urlparse

import aiohttp

logger = logging.getLogger(__name__)
PC = "https://weibo.com/"
MOBILE = "https://m.weibo.cn/"
BASIC = "ajax/setting/getBasicInfo"
MOBILE_CONFIG = "api/config"


def _field(value):
    if isinstance(value, dict):
        value = value.get("value")
    return str(value).strip() if isinstance(value, (str, int)) else ""


def _uid(data):
    for field in ("idstr", "uid", "id"):
        value = _field(data.get(field))
        if re.fullmatch(r"[1-9][0-9]{0,23}", value):
            return value
    return ""


def _tips_uid(value):
    # Only inspect server-provided tips_url fields, not arbitrary URLs in a user's bio.
    if isinstance(value, dict):
        link = value.get("tips_url")
        if isinstance(link, str):
            match = re.match(r"^(?:https?:)?//(?:www\.)?weibo\.com/(?:u/)?([1-9]\d{0,23})(?:[/?#]|$)", link)
            if match:
                return match.group(1)
        value = value.values()
    elif not isinstance(value, list):
        return ""
    for entry in value:
        uid = _tips_uid(entry)
        if uid:
            return uid
    return ""


def _details(user):
    name = _field(user.get("screen_name")) or _field(user.get("name"))
    avatar = _field(user.get("profile_image_url")) or _field(user.get("avatar_large"))
    if not re.match(r"^https://[a-zA-Z0-9.-]+\.sinaimg\.cn/", avatar):
        avatar = ""
    return {"name": name, "avatar": avatar}


def parse_identity(payload, endpoint):
    if not isinstance(payload, dict) or endpoint not in (BASIC, MOBILE_CONFIG):
        return None
    data = payload.get("data")
    data = data if isinstance(data, dict) else {}
    login = str(data.get("login", data.get("isLogin", payload.get("login")))).lower()
    if (str(payload.get("ok")) == "-100" or login in ("0", "false")
            or str(payload.get("error_code")) in ("21315", "21327", "21332")):
        return False
    if str(payload.get("ok", 1)) not in ("1", "True"):
        return None
    user = data.get("user") or data.get("userInfo") or data.get("user_info")
    if not isinstance(user, dict):
        user = data
    uid = _uid(user) or _uid(data)
    if not uid and endpoint == BASIC:
        uid = _tips_uid(data)
    details = _details(user)
    explicit = login in ("1", "true")
    if endpoint == MOBILE_CONFIG and not explicit:
        return None
    if not explicit:
        if payload.get("error") or payload.get("error_code") not in (None, 0, "0"):
            return None
        if not _field(user.get("screen_name")) and not (uid and payload.get("ok") in (1, "1")):
            return None
    return dict(uid=uid, **details)


async def _request(session, base, endpoint, header, agent, proxy, notes, params=None):
    headers = {"User-Agent": agent, "Referer": base, "Accept": "application/json, text/plain, */*",
               "X-Requested-With": "XMLHttpRequest", "Cookie": header}
    try:
        async with session.get(base + endpoint, headers=headers, params=params,
                               proxy=proxy, allow_redirects=False) as response:
            if response.status == 200:
                return await response.json(content_type=None)
            redirect = urlparse(response.headers.get("Location", "")).hostname
            notes.append(f"{endpoint} HTTP {response.status}")
            if response.status == 401 or redirect in ("passport.weibo.com", "login.sina.com.cn"):
                return {"ok": -100}
    except asyncio.TimeoutError:
        notes.append(f"{endpoint} 超时")
    except aiohttp.ClientSSLError:
        notes.append(f"{endpoint} TLS 证书异常")
    except aiohttp.ClientError:
        notes.append(f"{endpoint} 网络连接失败")
    except (ValueError, TypeError):
        notes.append(f"{endpoint} 响应格式异常")
    return None


async def verify(pc_header, mobile_header, agent, proxy, notes):
    """Return a profile for a verified session, False for explicit logout, None if inconclusive."""
    if not pc_header and not mobile_header:
        return False
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6),
                                     cookie_jar=aiohttp.DummyCookieJar()) as session:
        for base, endpoint, header in ((PC, BASIC, pc_header), (MOBILE, MOBILE_CONFIG, mobile_header)):
            if not header:
                continue
            payload = await _request(session, base, endpoint, header, agent, proxy, notes)
            user = parse_identity(payload, endpoint)
            if user is False:
                # A mobile session cannot override an explicitly rejected desktop session.
                if base == PC or not pc_header:
                    return False
                notes.append("移动端未登录")
                continue
            if user is None:
                if payload is not None:
                    notes.append(f"{endpoint} 未返回账号信息")
                continue
            if base == PC and user["uid"] and (not user["avatar"] or not user["name"]):
                detail = await _request(session, PC, "ajax/profile/info", header, agent, proxy,
                                        [], params={"uid": user["uid"]})
                data = detail.get("data") if isinstance(detail, dict) else None
                profile = data.get("user") if isinstance(data, dict) else None
                if isinstance(profile, dict) and _uid(profile) == user["uid"]:
                    user.update({k: v for k, v in _details(profile).items() if v})
            return user
    logger.warning("微博登录状态暂无法确认：%s", "，".join(notes))
    return None
