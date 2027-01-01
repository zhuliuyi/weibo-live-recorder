"""可选的单用户控制台。只有开启 --web 时才加载管理状态。"""
import asyncio
import hmac
import re
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web

from .config import parse_target
from .monitor import TargetRuntime, WeiboLiveMonitor

STATIC = Path(__file__).with_name("static")


def create_app(monitor: WeiboLiveMonitor, token: str) -> web.Application:
    if not re.fullmatch(r"[!-~]{16,256}", token):
        raise ValueError("请将 WEIBO_WEB_TOKEN 设置为 16 至 256 位不含空格的可打印 ASCII 字符")
    configured = set(monitor.runtimes)
    lock = asyncio.Lock()
    for row in monitor.db.web_targets():
        if row["key"] not in configured and row["raw"]:
            target = parse_target(row["raw"])
            monitor.runtimes[target.key] = TargetRuntime(target, target.uid or target.live_id)
        if row["key"] in monitor.runtimes:
            monitor.runtimes[row["key"]].paused = bool(row["paused"])

    @web.middleware
    async def protect(request, handler):
        if request.path.startswith("/api/"):
            auth = request.headers.get("Authorization", "")
            if not hmac.compare_digest(auth.encode(), f"Bearer {token}".encode()):
                raise web.HTTPUnauthorized()
        response = await handler(request)
        response.headers.update({
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            "X-Content-Type-Options": "nosniff",
        })
        return response

    async def status(request):
        history = await asyncio.to_thread(monitor.db.recent)
        targets = []
        for key, rt in monitor.runtimes.items():
            targets.append(dict(
                key=key, name=rt.nickname, configured=key in configured,
                state="paused" if rt.paused else rt.state, active=rt.active,
                recording=bool(rt.ff and rt.ff.poll() is None),
                title=rt.info.title if rt.active and rt.info else "",
                checked=rt.last_check, exhausted=rt.exhausted and rt.active,
            ))
        cfg = monitor.cfg.recording
        return web.json_response(dict(
            ready=monitor.ready, targets=targets, history=history,
            quality=cfg.quality, protocol=cfg.prefer_protocol,
            record=cfg.record_live, replay=cfg.download_replay,
        ))

    async def manage(request):
        try:
            data = await request.json()
        except (ValueError, web.HTTPBadRequest):
            raise web.HTTPBadRequest()
        if not isinstance(data, dict) or not isinstance(data.get("key"), str):
            raise web.HTTPBadRequest()
        action, key = data.get("action"), data["key"].strip()
        async with lock:
            if not monitor.ready:
                raise web.HTTPServiceUnavailable()
            if action == "add":
                try:
                    if len(key) > 512 or not key.isascii():
                        raise ValueError
                    target = parse_target(key)
                    if not key.isdigit() and urlparse(key).netloc not in (
                        "weibo.com", "www.weibo.com", "m.weibo.cn", "weibo.cn"
                    ):
                        raise ValueError
                    if not re.fullmatch(r"uid:[0-9]{1,24}|room:[a-zA-Z0-9:_-]{1,80}", target.key):
                        raise ValueError
                    if target.quality_override and not re.fullmatch(r"[0-9]{1,5}", target.quality_override):
                        raise ValueError
                except ValueError:
                    raise web.HTTPBadRequest()
                if target.key in monitor.runtimes:
                    raise web.HTTPConflict()
                # 不保存用户链接中附带的分享参数或凭据。
                raw = (f"https://weibo.com/u/{target.uid}" if target.uid
                       else f"https://weibo.com/l/wblive/p/show/{target.live_id}")
                if target.quality_override:
                    raw += "?q=" + target.quality_override
                rt = TargetRuntime(parse_target(raw), target.uid or target.live_id)
                monitor.db.save_target(target.key, raw, False)
                monitor.runtimes[target.key] = rt
                monitor.start_target(rt)
            else:
                rt = monitor.runtimes.get(key)
                if not rt or action not in ("pause", "resume", "remove"):
                    raise web.HTTPBadRequest()
                if action == "remove":
                    if key in configured or not rt.paused:
                        raise web.HTTPConflict()
                    monitor.db.save_target(key, None, False)
                    del monitor.runtimes[key]
                elif (action == "pause") != rt.paused:
                    raw = None if key in configured else rt.target.raw
                    monitor.db.save_target(key, raw, action == "pause")
                    if action == "pause":
                        await monitor.pause_target(rt)
                    else:
                        monitor.start_target(rt)
        return web.json_response({"ok": True})

    async def asset(request):
        return web.FileResponse(STATIC / (request.path[1:] or "index.html"))

    app = web.Application(middlewares=[protect], client_max_size=4096)
    for path in ("/", "/app.js", "/style.css"):
        app.router.add_get(path, asset)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/targets", manage)
    return app
