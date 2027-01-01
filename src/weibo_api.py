from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

import aiohttp

from .cookie_manager import CookieManager, DEFAULT_UA

logger = logging.getLogger(__name__)

_BITRATE_SUFFIX_RE = re.compile(r"(_wb\d+[a-z0-9]*|_origin|_hd|_sd|_ld)(\.(?:flv|m3u8))(\?.*)?$", re.I)
_FLV_WB_QUALITY_RE = re.compile(r"_wb\d+avc\.flv")
_TIME_FORMATS = (
    "%a %b %d %H:%M:%S %z %Y",
    "%a %b  %d %H:%M:%S %z %Y",
)


class LiveState(str, Enum):
    LIVE = "live"
    OFFLINE = "offline"
    AUTH_EXPIRED = "auth_expired"
    ERROR = "error"


@dataclass(frozen=True)
class StreamCandidate:
    url: str
    protocol: str  # "hls" | "flv" | "mp4" | "other"
    quality: str  # "origin" | "hd" | "ld" | "unknown"
    source: str  # "anchor_live" | "show_pc_live" | "mymblog" | "statuses_show"


@dataclass
class LiveCheckResult:
    state: LiveState
    uid: str | None = None
    nickname: str = ""
    live_id: str | None = None
    status_id: str | None = None
    object_id: str | None = None
    title: str = ""
    start_time: int = 0
    streams: list[StreamCandidate] = field(default_factory=list)
    error_message: str = ""


@dataclass
class ReplayCandidate:
    status_id: str | None
    object_id: str | None
    live_id: str | None
    created_at: str
    title: str
    replay_url: str | None
    start_time: int = 0


def parse_weibo_time(time_str: str | None) -> datetime:
    if not time_str:
        return datetime.now(timezone.utc)
    for fmt in _TIME_FORMATS:
        try:
            dt = datetime.strptime(time_str, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
            return dt
        except ValueError:
            continue
    logger.warning("无法解析微博时间字符串: %s", time_str)
    return datetime.now(timezone.utc)


def _detect_protocol(url: str) -> str:
    lower = url.split("?", 1)[0].lower()
    if lower.endswith(".m3u8"):
        return "hls"
    if lower.endswith(".flv"):
        return "flv"
    if lower.endswith(".mp4"):
        return "mp4"
    return "other"


def _apply_quality_override(url: str, quality_override: str | None) -> str:
    """借鉴 bililive-go：支持 ?q=1080 等参数强制替换 FLV 码率后缀。"""
    if not quality_override or not quality_override.isdigit():
        return url
    if _detect_protocol(url) != "flv":
        return url
    target = f"_wb{quality_override}avc.flv"
    if _FLV_WB_QUALITY_RE.search(url):
        return _FLV_WB_QUALITY_RE.sub(target, url)
    return url.replace(".flv", target, 1)


def _strip_bitrate_suffix(url: str) -> str | None:
    """借鉴 DouyinLiveRecorder：尝试去除码率后缀作为原画兜底链接。"""
    match = _BITRATE_SUFFIX_RE.search(url)
    if not match:
        return None
    suffix, ext, query = match.group(1), match.group(2), match.group(3) or ""
    if suffix.lower() == "_origin":
        return None
    base = url[: match.start()] + ext + query
    return base if base != url else None


def rank_stream_candidates(
    candidates: list[StreamCandidate],
    *,
    quality_pref: str = "origin",
    prefer_protocol: str = "hls",
    quality_override: str | None = None,
) -> list[StreamCandidate]:
    """按最高画质优先（origin > hd > ld）及协议偏好排序并去重。"""
    if quality_pref == "hd":
        q_order = {"hd": 0, "origin": 1, "ld": 2, "unknown": 3}
    elif quality_pref == "ld":
        q_order = {"ld": 0, "hd": 1, "origin": 2, "unknown": 3}
    else:
        q_order = {"origin": 0, "hd": 1, "ld": 2, "unknown": 3}

    if prefer_protocol == "flv":
        p_order = {"flv": 0, "hls": 1, "mp4": 2, "other": 3}
    else:
        p_order = {"hls": 0, "flv": 1, "mp4": 2, "other": 3}

    expanded: list[StreamCandidate] = []
    seen: set[str] = set()
    for c in candidates:
        if not c.url:
            continue
        url = _apply_quality_override(c.url, quality_override)
        if url not in seen:
            seen.add(url)
            expanded.append(
                StreamCandidate(
                    url=url,
                    protocol=_detect_protocol(url),
                    quality=c.quality,
                    source=c.source,
                )
            )
        # 仅在追求最高画质时追加去后缀原画兜底
        if quality_pref == "origin" and not quality_override:
            stripped = _strip_bitrate_suffix(c.url)
            if stripped and stripped not in seen:
                seen.add(stripped)
                expanded.append(
                    StreamCandidate(
                        url=stripped,
                        protocol=_detect_protocol(stripped),
                        quality="origin",
                        source=f"{c.source}_raw",
                    )
                )

    expanded.sort(
        key=lambda x: (
            q_order.get(x.quality, 9),
            1 if x.source.endswith("_raw") else 0,
            p_order.get(x.protocol, 9),
        )
    )
    return expanded


def pick_best_replay_url(replay_dict: dict[str, Any] | str | None, *, quality_pref: str = "origin") -> str | None:
    """从 replay_url 字典中按画质优先级挑选回放地址（修复原项目默认选 ld 的问题）。"""
    if isinstance(replay_dict, str) and replay_dict.startswith(("https://", "http://")):
        return replay_dict
    if not isinstance(replay_dict, dict):
        return None
    if quality_pref == "hd":
        keys = ("hd", "origin", "fhd", "1080p", "720p", "ld", "sd")
    elif quality_pref == "ld":
        keys = ("ld", "sd", "hd", "origin")
    else:
        keys = ("origin", "fhd", "1080p", "hd", "720p", "ld", "sd")
    for k in keys:
        val = replay_dict.get(k)
        if isinstance(val, str) and val.startswith("http"):
            return val
    for val in replay_dict.values():
        if isinstance(val, str) and val.startswith("http"):
            return val
    return None


def _extract_media_live_streams(media: dict[str, Any], source: str) -> list[StreamCandidate]:
    mapping = [
        ("live_origin_hls_url", "origin"),
        ("live_origin_flv_url", "origin"),
        ("live_origin_url", "origin"),
        ("live_hd", "hd"),
        ("live_hd_flv", "hd"),
        ("stream_url_hd", "hd"),
        ("live_ld", "ld"),
        ("stream_url", "unknown"),
    ]
    out: list[StreamCandidate] = []
    for key, quality in mapping:
        val = media.get(key)
        if isinstance(val, str) and val.startswith("http"):
            out.append(StreamCandidate(url=val, protocol=_detect_protocol(val), quality=quality, source=source))
    return out


def _extract_media_replay_url(page_info: dict[str, Any], *, quality_pref: str = "origin") -> str | None:
    obj_type = page_info.get("object_type")
    media = page_info.get("media_info") or {}
    if not isinstance(media, dict):
        return None

    if obj_type == "live":
        # 最高画质优先：origin > hd > ld
        if quality_pref == "hd":
            keys = ("replay_hd", "replay_origin_url", "replay_origin", "replay_ld", "stream_url")
        elif quality_pref == "ld":
            keys = ("replay_ld", "replay_hd", "replay_origin_url", "replay_origin")
        else:
            keys = ("replay_origin_url", "replay_origin", "replay_hd", "replay_ld", "stream_url")
        for key in keys:
            val = media.get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
        nested = media.get("replay_url")
        if isinstance(nested, str) and nested.startswith(("https://", "http://")):
            return nested
        if isinstance(nested, dict):
            return pick_best_replay_url(nested, quality_pref=quality_pref)

    if obj_type == "video":
        # 尝试从 playback_list 按画质/码率挑选最高清晰度
        playback_list = media.get("playback_list")
        if isinstance(playback_list, list) and playback_list:
            best_url = _pick_best_from_playback_list(playback_list)
            if best_url:
                return best_url
        keys = (
            "mp4_1080p_mp4",
            "mp4_720p_mp4",
            "stream_url_hd",
            "mp4_hd_url",
            "h265_mp4_hd",
            "stream_url",
            "mp4_sd_url",
        )
        if quality_pref == "ld":
            keys = ("mp4_sd_url", "stream_url", "mp4_hd_url", "mp4_720p_mp4", "mp4_1080p_mp4")
        for key in keys:
            val = media.get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
    return None


def _pick_best_from_playback_list(playback_list: list[Any]) -> str | None:
    best_score = (-1, -1)
    best_url: str | None = None
    for entry in playback_list:
        if not isinstance(entry, dict):
            continue
        play_info = entry.get("play_info") or {}
        url = play_info.get("url")
        if not isinstance(url, str) or not url.startswith("http"):
            continue
        height = int(play_info.get("height") or 0)
        bitrate = int(play_info.get("bitrate") or 0)
        score = (height, bitrate)
        if score > best_score:
            best_score = score
            best_url = url
    return best_url


def _is_auth_expired_payload(status: int, data: Any) -> bool:
    if status in (401, 403):
        return True
    if not isinstance(data, dict):
        return False
    if data.get("ok") == -100:
        return True
    if data.get("error_code") in (21315, 21327, 21332):
        return True
    return False


class WeiboLiveAPI:
    """
    全异步 aiohttp 微博直播客户端，融合三个项目的接口优势：
    - mymblog（WeiboLiveAutoRecord + DouyinLiveRecorder）：扫全页发现博主新开播
    - anchor/live（DouyinLiveRecorder + WeiboLiveAutoRecord）：准确判定直播态、原画流、秒删抢回放
    - show_pc_live.json（bililive-go）：双接口互补校验与原画 FLV 兜底
    - statuses/show（WeiboLiveAutoRecord）：回放链接补充来源
    """

    def __init__(
        self,
        cookie_manager: CookieManager,
        *,
        proxy: str = "",
        timeout_sec: int = 15,
        quality_pref: str = "origin",
        prefer_protocol: str = "hls",
    ) -> None:
        self.cookie_manager = cookie_manager
        self.proxy = proxy or None
        self.timeout_sec = timeout_sec
        self.quality_pref = quality_pref
        self.prefer_protocol = prefer_protocol
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.timeout_sec)
            connector = aiohttp.TCPConnector(limit=30, ttl_dns_cache=300)
            self._session = aiohttp.ClientSession(timeout=timeout, connector=connector, cookie_jar=aiohttp.DummyCookieJar())
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    def _headers(self, url: str, referer: str = "https://weibo.com/") -> dict[str, str]:
        headers = {
            "User-Agent": DEFAULT_UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": referer,
            "X-Requested-With": "XMLHttpRequest",
        }
        cookie = self.cookie_manager.get_header_for_url(url, allow_third_party=False)
        if cookie:
            headers["Cookie"] = cookie
        return headers

    async def _get_json(self, url: str, referer: str = "https://weibo.com/") -> tuple[int, dict[str, Any] | None, str]:
        session = await self._get_session()
        try:
            async with session.get(
                url,
                headers=self._headers(url, referer=referer),
                proxy=self.proxy,
                allow_redirects=False,
            ) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location", "")
                    if "passport" in loc or "login" in loc or "signin" in loc:
                        return 401, None, f"重定向至登录页: {loc}"
                    return resp.status, None, f"异常重定向: {loc}"
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    text = await resp.text(errors="ignore")
                    return resp.status, None, f"返回非 JSON (HTTP {resp.status}): {text[:120]}"
                if not isinstance(data, dict):
                    return resp.status, None, "JSON 根节点不是对象"
                return resp.status, data, ""
        except asyncio.TimeoutError:
            return 0, None, "请求超时"
        except Exception as e:
            return 0, None, str(e)

    async def get_user_profile(self, uid: str) -> tuple[str, bool | None]:
        """返回 (昵称, 是否已关注或 None)。"""
        url = f"https://weibo.com/ajax/profile/info?uid={uid}"
        status, data, _ = await self._get_json(url, referer=f"https://weibo.com/u/{uid}")
        if status == 200 and data and data.get("ok") == 1:
            user = (data.get("data") or {}).get("user") or {}
            nickname = user.get("screen_name") or uid
            following = user.get("following")
            return nickname, following if isinstance(following, bool) else None
        return uid, None

    async def fetch_anchor_live(self, live_id: str) -> tuple[int, dict[str, Any] | None, str]:
        url = f"https://weibo.com/l/pc/anchor/live?live_id={live_id}"
        return await self._get_json(url, referer=f"https://weibo.com/l/wblive/p/show/{live_id}")

    async def fetch_show_pc_live(self, live_id: str) -> tuple[int, dict[str, Any] | None, str]:
        url = f"https://weibo.com/l/!/2/wblive/room/show_pc_live.json?live_id={live_id}"
        return await self._get_json(url, referer=f"https://weibo.com/l/wblive/p/show/{live_id}")

    async def check_live_by_room(
        self,
        live_id: str,
        *,
        quality_override: str | None = None,
        extra_streams: list[StreamCandidate] | None = None,
    ) -> LiveCheckResult:
        """
        融合 DouyinLiveRecorder（anchor/live）与 bililive-go（show_pc_live.json）：
        准确校验直播状态，并优先获取原画 HLS + FLV。
        """
        # 1) 优先 anchor/live
        status, data, err = await self.fetch_anchor_live(live_id)
        if _is_auth_expired_payload(status, data):
            return LiveCheckResult(
                state=LiveState.AUTH_EXPIRED,
                live_id=live_id,
                error_message=err or f"Cookie 可能失效 (HTTP {status})",
            )

        candidates: list[StreamCandidate] = list(extra_streams or [])
        anchor_name = ""
        title = ""
        start_time = 0
        uid = None
        is_live_flag: bool | None = None

        if status == 200 and data and data.get("error_code") == 0 and data.get("data"):
            d = data["data"]
            user_info = d.get("user_info") or {}
            item = d.get("item") or {}
            anchor_name = user_info.get("name") or ""
            uid = str(user_info.get("id") or "") or None
            title = item.get("desc") or item.get("title") or ""
            start_time = int(item.get("create_time") or item.get("start_time") or 0)
            live_status = item.get("status")
            if live_status is not None:
                is_live_flag = live_status in (1, "1")
            if is_live_flag:
                stream_info = item.get("stream_info") or {}
                pull = stream_info.get("pull") or {}
                candidates.extend(_extract_media_live_streams(pull, "anchor_live"))

        # 2) 互补/回退：show_pc_live.json（bililive-go 同款接口）
        if is_live_flag is None or (is_live_flag and not candidates):
            s2, d2, e2 = await self.fetch_show_pc_live(live_id)
            if _is_auth_expired_payload(s2, d2):
                return LiveCheckResult(
                    state=LiveState.AUTH_EXPIRED,
                    live_id=live_id,
                    error_message=e2 or f"Cookie 可能失效 (HTTP {s2})",
                )
            if s2 == 200 and d2 and d2.get("error_code") == 0 and d2.get("data"):
                rd = d2["data"]
                user = rd.get("user") or {}
                anchor_name = anchor_name or user.get("screenName") or ""
                uid = uid or (str(user.get("id")) if user.get("id") else None)
                title = title or rd.get("title") or ""
                start_time = start_time or int(rd.get("start_time") or 0)
                st = rd.get("status")
                if st is not None:
                    is_live_flag = st in (1, "1")
                if is_live_flag:
                    candidates.extend(_extract_media_live_streams(rd, "show_pc_live"))
            elif is_live_flag is None:
                return LiveCheckResult(
                    state=LiveState.ERROR,
                    live_id=live_id,
                    error_message=err or e2 or "双直播接口均未返回有效数据",
                )

        if is_live_flag is None:
            return LiveCheckResult(state=LiveState.ERROR, live_id=live_id, error_message="直播状态缺失")
        if not is_live_flag:
            return LiveCheckResult(
                state=LiveState.OFFLINE,
                uid=uid,
                nickname=anchor_name,
                live_id=live_id,
                title=title,
                start_time=start_time,
            )

        ranked = rank_stream_candidates(
            candidates,
            quality_pref=self.quality_pref,
            prefer_protocol=self.prefer_protocol,
            quality_override=quality_override,
        )
        return LiveCheckResult(
            state=LiveState.LIVE,
            uid=uid,
            nickname=anchor_name,
            live_id=live_id,
            title=title,
            start_time=start_time,
            streams=ranked,
        )

    async def check_live_by_uid(
        self,
        uid: str,
        *,
        quality_override: str | None = None,
    ) -> LiveCheckResult:
        """
        先用 mymblog 扫整页（解决只看前 2 条和置顶旧直播误判问题），
        再对候选 live_id 调用 anchor/live + show_pc_live 确认实时状态与原画流地址。
        """
        url = f"https://weibo.com/ajax/statuses/mymblog?uid={uid}&page=1&feature=0"
        status, data, err = await self._get_json(url, referer=f"https://weibo.com/u/{uid}")
        if _is_auth_expired_payload(status, data):
            return LiveCheckResult(
                state=LiveState.AUTH_EXPIRED,
                uid=uid,
                error_message=err or f"Cookie 可能失效 (HTTP {status})",
            )
        if status != 200 or not data or data.get("ok") != 1:
            return LiveCheckResult(
                state=LiveState.ERROR,
                uid=uid,
                error_message=err or f"mymblog 异常: ok={data.get('ok') if data else None}",
            )

        items = (data.get("data") or {}).get("list")
        if not isinstance(items, list):
            return LiveCheckResult(state=LiveState.ERROR, uid=uid, error_message="微博列表缺失")
        if not items:
            return LiveCheckResult(state=LiveState.OFFLINE, uid=uid)

        # 收集整页所有直播微博，避免置顶或连续发帖遮蔽当前开播
        live_candidates: list[tuple[int, int, dict[str, Any]]] = []
        for idx, item in enumerate(items):
            page_info = item.get("page_info") or {}
            if page_info.get("object_type") != "live":
                continue
            media = page_info.get("media_info") or {}
            live_status = media.get("live_status", 0)
            is_top = 1 if item.get("isTop") else 0
            # 排序：live_status in (1,2) 最优先；其次非置顶；最后按时间顺序
            priority = 0 if live_status in (1, 2, "1", "2") else 1
            live_candidates.append((priority, is_top, item))

        if not live_candidates:
            return LiveCheckResult(state=LiveState.OFFLINE, uid=uid)

        live_candidates.sort(key=lambda x: (x[0], x[1]))

        # 对最多前 3 个直播候选做二次精确校验，避免被旧直播卡住
        detail_error = None
        for _, _, item in live_candidates[:3]:
            page_info = item.get("page_info") or {}
            media = page_info.get("media_info") or {}
            object_id = page_info.get("object_id")
            live_id = media.get("live_id") or object_id
            status_id = str(item.get("idstr") or item.get("id") or "") or None
            start_ts = int(media.get("live_start_time") or 0)
            mblog_streams = _extract_media_live_streams(media, "mymblog")
            mblog_live_status = media.get("live_status", 0)

            if live_id:
                detail = await self.check_live_by_room(
                    str(live_id),
                    quality_override=quality_override,
                    extra_streams=mblog_streams,
                )
                if detail.state == LiveState.AUTH_EXPIRED:
                    return detail
                if detail.state == LiveState.LIVE:
                    detail.uid = detail.uid or uid
                    detail.status_id = status_id or detail.status_id
                    detail.object_id = object_id or detail.object_id
                    detail.start_time = detail.start_time or start_ts
                    detail.title = detail.title or (page_info.get("page_title") or "")
                    return detail
                if detail.state == LiveState.ERROR:
                    detail_error = detail
                # 如果二次接口暂时出错但 mymblog 明确显示正在播且有流，兜底使用 mymblog
                if detail.state == LiveState.ERROR and mblog_live_status in (1, 2, "1", "2") and mblog_streams:
                    ranked = rank_stream_candidates(
                        mblog_streams,
                        quality_pref=self.quality_pref,
                        prefer_protocol=self.prefer_protocol,
                        quality_override=quality_override,
                    )
                    return LiveCheckResult(
                        state=LiveState.LIVE,
                        uid=uid,
                        live_id=str(live_id),
                        status_id=status_id,
                        object_id=object_id,
                        title=page_info.get("page_title") or "",
                        start_time=start_ts,
                        streams=ranked,
                    )
            elif mblog_live_status in (1, 2, "1", "2") and mblog_streams:
                ranked = rank_stream_candidates(
                    mblog_streams,
                    quality_pref=self.quality_pref,
                    prefer_protocol=self.prefer_protocol,
                    quality_override=quality_override,
                )
                return LiveCheckResult(
                    state=LiveState.LIVE,
                    uid=uid,
                    status_id=status_id,
                    object_id=object_id,
                    title=page_info.get("page_title") or "",
                    start_time=start_ts,
                    streams=ranked,
                )

        return detail_error or LiveCheckResult(state=LiveState.OFFLINE, uid=uid)

    async def get_replay_url_once(
        self,
        *,
        uid: str | None = None,
        live_id: str | None = None,
        status_id: str | None = None,
        object_id: str | None = None,
        start_time: int | None = None,
    ) -> tuple[str | None, str]:
        """
        单轮四级回放探测（返回 (replay_url, source)），严格匹配本场直播，绝不误抓历史视频：
        1. anchor/live?live_id= （秒删微博也能尝试拿到，origin > hd > ld）
        2. show_pc_live.json?live_id=
        3. statuses/show?id=
        4. mymblog 列表严格匹配 live_id / status_id / object_id 或时间窗口
        """
        valid_live_id = live_id if live_id and live_id != "未知" else None
        valid_status_id = status_id if status_id and status_id != "未知" else None

        # Tier 1: anchor/live
        if valid_live_id:
            status, data, _ = await self.fetch_anchor_live(valid_live_id)
            if status == 200 and data and data.get("error_code") == 0 and data.get("data"):
                item = data["data"].get("item") or {}
                stream_info = item.get("stream_info") or {}
                replay_url = pick_best_replay_url(
                    stream_info.get("replay_url"), quality_pref=self.quality_pref
                )
                if replay_url:
                    return replay_url, "anchor_live"

            # Tier 2: show_pc_live.json
            s2, d2, _ = await self.fetch_show_pc_live(valid_live_id)
            if s2 == 200 and d2 and d2.get("error_code") == 0 and d2.get("data"):
                rd = d2["data"]
                nested = rd.get("replay_url")
                if isinstance(nested, dict):
                    u = pick_best_replay_url(nested, quality_pref=self.quality_pref)
                    if u:
                        return u, "show_pc_live"
                elif isinstance(nested, str) and nested.startswith("http"):
                    return nested, "show_pc_live"
                for k in ("replay_origin_url", "replay_hd_url", "replay_ld_url", "playback_url"):
                    v = rd.get(k)
                    if isinstance(v, str) and v.startswith("http"):
                        return v, "show_pc_live"

        # Tier 3: statuses/show
        if valid_status_id:
            url = f"https://weibo.com/ajax/statuses/show?id={valid_status_id}"
            status, data, _ = await self._get_json(url)
            if status == 200 and data and data.get("ok") == 1:
                page_info = data.get("page_info") or {}
                u = _extract_media_replay_url(page_info, quality_pref=self.quality_pref)
                if u:
                    return u, "statuses_show"

        # Tier 4: mymblog（严格匹配，防止抓错博主之前的普通视频）
        if uid and (valid_live_id or valid_status_id or object_id or start_time):
            url = f"https://weibo.com/ajax/statuses/mymblog?uid={uid}&page=1&feature=0"
            status, data, _ = await self._get_json(url, referer=f"https://weibo.com/u/{uid}")
            if status == 200 and data and data.get("ok") == 1:
                items = (data.get("data") or {}).get("list") or []
                for item in items:
                    item_sid = str(item.get("idstr") or item.get("id") or "")
                    page_info = item.get("page_info") or {}
                    obj_type = page_info.get("object_type")
                    if obj_type not in ("live", "video"):
                        continue
                    media = page_info.get("media_info") or {}
                    item_oid = str(page_info.get("object_id") or "")
                    item_lid = str(media.get("live_id") or "")
                    matched = False
                    if valid_live_id and (item_lid == valid_live_id or item_oid == valid_live_id):
                        matched = True
                    elif valid_status_id and item_sid == valid_status_id:
                        matched = True
                    elif object_id and item_oid == str(object_id):
                        matched = True
                    elif start_time and obj_type == "live" and not (valid_live_id or valid_status_id or object_id):
                        created_ts = int(parse_weibo_time(item.get("created_at")).timestamp())
                        if abs(created_ts - start_time) <= 1800:
                            matched = True
                    if not matched:
                        continue
                    u = _extract_media_replay_url(page_info, quality_pref=self.quality_pref)
                    if u:
                        return u, "mymblog_strict"

        return None, ""

    async def get_recent_live_replays(self, uid: str, hours: int = 24) -> list[ReplayCandidate]:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        replays: list[ReplayCandidate] = []
        page = 1
        while page <= 10:
            url = f"https://weibo.com/ajax/statuses/mymblog?uid={uid}&page={page}&feature=0"
            status, data, _ = await self._get_json(url, referer=f"https://weibo.com/u/{uid}")
            if status != 200 or not data or data.get("ok") != 1:
                break
            items = (data.get("data") or {}).get("list") or []
            if not items:
                break
            non_pinned_old = 0
            non_pinned_total = 0
            for item in items:
                created_str = item.get("created_at") or ""
                created = parse_weibo_time(created_str)
                is_top = bool(item.get("isTop"))
                if not is_top:
                    non_pinned_total += 1
                if created < cutoff:
                    if not is_top:
                        non_pinned_old += 1
                    continue
                page_info = item.get("page_info") or {}
                if page_info.get("object_type") not in ("live", "video"):
                    continue
                media = page_info.get("media_info") or {}
                # 只关注直播或明确带 live_id / replay 的条目，避免下载无关短视频
                is_live_like = page_info.get("object_type") == "live" or bool(media.get("live_id"))
                if not is_live_like:
                    continue
                if media.get("live_status") in (1, 2, "1", "2"):
                    continue  # 仍在直播中，不作为回放处理
                replay_url = _extract_media_replay_url(page_info, quality_pref=self.quality_pref)
                replays.append(
                    ReplayCandidate(
                        status_id=str(item.get("idstr") or item.get("id") or "") or None,
                        object_id=page_info.get("object_id"),
                        live_id=str(media.get("live_id") or "") or None,
                        created_at=created_str,
                        title=page_info.get("page_title") or "",
                        replay_url=replay_url,
                        start_time=int(media.get("live_start_time") or created.timestamp()),
                    )
                )
            if non_pinned_total > 0 and non_pinned_old == non_pinned_total:
                break
            page += 1
        return replays
