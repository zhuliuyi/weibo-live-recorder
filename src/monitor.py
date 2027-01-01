from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import AppConfig, Target, sanitize_filename
from .cookie_manager import CookieManager
from .db import RecordDB
from .notifier import Notifier
from .recorder import FFmpegProcess, remux_to_mp4_sync, start_ffmpeg_record, stop_ffmpeg_gracefully
from .s3_uploader import upload_file_if_enabled
from .weibo_api import LiveCheckResult, LiveState, WeiboLiveAPI

logger = logging.getLogger(__name__)


@dataclass
class TargetRuntime:
    target: Target
    nickname: str = ""
    active: bool = False
    paused: bool = False
    last_check: int = 0
    state: str = "waiting"
    exhausted: bool = False
    broadcast_key: str = ""
    info: LiveCheckResult | None = None
    ff: FFmpegProcess | None = None
    part_index: int = 1
    restart_count: int = 0
    offline_streak: int = 0
    auth_warned: bool = False
    last_file_size: int = 0
    last_growth_ts: float = 0.0


def _jitter(seconds: float) -> float:
    return max(1.0, seconds * random.uniform(0.85, 1.15))


class WeiboLiveMonitor:
    """整合三项目优点的主调度器：防抖下播、崩溃自启、非阻塞回放抓取、SQLite 去重、优雅退出。"""

    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.db = RecordDB(cfg.recording.db_path)
        self.cookie_mgr = CookieManager(cfg.auth, proxy=cfg.monitor.proxy)
        self.api = WeiboLiveAPI(
            self.cookie_mgr,
            proxy=cfg.monitor.proxy,
            timeout_sec=cfg.monitor.request_timeout,
            quality_pref=cfg.recording.quality,
            prefer_protocol=cfg.recording.prefer_protocol,
        )
        self.notifier = Notifier(cfg.notify)
        self.runtimes: dict[str, TargetRuntime] = {
            t.key: TargetRuntime(target=t, nickname=t.uid or t.live_id or t.raw)
            for t in cfg.targets
        }
        self._bg_tasks: set[asyncio.Task[object]] = set()
        self.workers: dict[str, asyncio.Task] = {}
        self.ready = False
        self._finishing: set[asyncio.Task] = set()
        self._replays: set[str] = set()
        self._stop_event = asyncio.Event()
        self._last_auth_refresh_ts = float("-inf")

    def _spawn(self, coro) -> asyncio.Task[object]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._background_done)
        return task

    def _finish_task(self, coro) -> asyncio.Task:
        task = self._spawn(coro)
        self._finishing.add(task)
        task.add_done_callback(self._finishing.discard)
        return task

    def _background_done(self, task: asyncio.Task) -> None:
        self._bg_tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error("后台任务异常", exc_info=task.exception())

    def start_target(self, rt: TargetRuntime) -> None:
        rt.paused = False
        rt.state = "waiting"
        self.workers[rt.target.key] = asyncio.create_task(self._monitor_target(rt))

    async def pause_target(self, rt: TargetRuntime) -> None:
        rt.paused = True
        task = self.workers.pop(rt.target.key, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if rt.ff:
            await self._stop_segment(rt)
        rt.active = False
        rt.offline_streak = 0
        rt.info = None

    async def _stop_segment(self, rt: TargetRuntime) -> None:
        ff = rt.ff
        if ff:
            rt.ff = None
            await asyncio.shield(self._finish_task(self._close_segment(rt.broadcast_key, ff)))

    async def _close_segment(self, key: str, ff: FFmpegProcess) -> None:
        await asyncio.to_thread(stop_ffmpeg_gracefully, ff)
        self._finish_task(self._finalize_file(key, ff.output_path))

    def _record_dir_for(self, target: Target) -> Path:
        return Path(self.cfg.recording.record_dir) / target.dir_name

    def _build_filename(self, prefix: str, nickname: str, dt: datetime, ext: str, part: int = 1) -> str:
        safe_name = sanitize_filename(nickname)
        ts = dt.strftime("%Y-%m-%d_%H-%M-%S")
        suffix = f"_part{part}" if part > 1 else ""
        return f"[{prefix}]{safe_name}_{ts}{suffix}.{ext.lstrip('.')}"

    def _cdn_cookie_for(self, stream_url: str) -> str:
        if not self.cfg.recording.send_cookie_to_cdn:
            return ""
        return self.cookie_mgr.get_header_for_url(stream_url, allow_third_party=False)

    async def _finalize_file(self, broadcast_key: str, raw_path: Path) -> Path:
        final_path = raw_path
        if self.cfg.recording.remux_to_mp4 and raw_path.suffix.lower() != ".mp4":
            final_path = await asyncio.to_thread(
                remux_to_mp4_sync,
                raw_path,
                ffmpeg_path=self.cfg.recording.ffmpeg_path,
                keep_raw=self.cfg.recording.keep_raw_after_remux,
            )
        if final_path != raw_path:
            self.db.replace_live_file(broadcast_key, str(raw_path), str(final_path))
        if final_path.exists() and final_path.stat().st_size:
            uploaded = await upload_file_if_enabled(final_path, self.cfg.s3)
            if uploaded:
                self.db.mark_file_uploaded(broadcast_key, str(final_path))
        return final_path

    async def _append_replay_url_file(self, uid: str | None, status_id: str | None, live_id: str | None, url: str) -> None:
        save_path = Path(self.cfg.recording.replay_save_list)
        save_path.parent.mkdir(parents=True, exist_ok=True)
        line = (
            f"{datetime.now().isoformat()} | UID:{uid or '-'} | "
            f"live_id:{live_id or '-'} | status_id:{status_id or '-'} | {url}\n"
        )
        with open(save_path, "a", encoding="utf-8") as f:
            f.write(line)

    async def _download_replay_and_finish(self, **kwargs) -> None:
        key = kwargs["broadcast_key"]
        if key in self._replays or self.db.is_replay_done(
            broadcast_key=key, live_id=kwargs["live_id"], status_id=kwargs["status_id"]
        ):
            return
        self._replays.add(key)
        try:
            await self._download_replay(**kwargs)
        finally:
            self._replays.discard(key)

    async def _download_replay(
        self,
        *,
        target: Target,
        broadcast_key: str,
        nickname: str,
        live_id: str | None,
        status_id: str | None,
        replay_url: str,
        source: str,
        start_dt: datetime,
    ) -> None:
        await self._append_replay_url_file(target.uid, status_id, live_id, replay_url)

        if not self.cfg.recording.download_replay:
            self.db.mark_replay_result(
                broadcast_key, replay_status="recorded_url", replay_url=replay_url
            )
            msg = (
                f"【回放已记录】\n博主：{nickname}\n直播ID：{live_id or '-'}\n"
                f"来源：{source}\n地址：{replay_url}"
            )
            await self.notifier.notify(msg)
            await self.notifier.notify_email(f"微博直播回放 - {nickname}", msg)
            return

        ext = "mp4" if ".mp4" in replay_url.split("?", 1)[0].lower() else self.cfg.recording.container
        out_path = self._record_dir_for(target) / self._build_filename(
            "Replay", nickname, start_dt, ext
        )
        logger.info("[%s] 开始下载回放 (%s) -> %s", nickname, source, out_path)
        ff = start_ffmpeg_record(
            replay_url,
            out_path,
            ffmpeg_path=self.cfg.recording.ffmpeg_path,
            cookie_header=self._cdn_cookie_for(replay_url),
            referer="https://weibo.com/",
            is_live=False,
        )
        try:
            while ff.poll() is None:
                await asyncio.sleep(0.5)
            rc = ff.proc.returncode
        finally:
            await asyncio.to_thread(stop_ffmpeg_gracefully, ff)

        min_bytes = max(1, int(self.cfg.recording.min_valid_size_kb)) * 1024
        size = out_path.stat().st_size if out_path.exists() else 0
        if rc == 0 and size >= min_bytes:
            final_path = await self._finalize_file(broadcast_key, out_path)
            size_mb = final_path.stat().st_size / (1024 * 1024) if final_path.exists() else size / (1024 * 1024)
            self.db.mark_replay_result(
                broadcast_key,
                replay_status="downloaded",
                replay_url=replay_url,
                replay_file=str(final_path),
            )
            logger.info("[%s] 回放下载完成: %s (%.2f MB)", nickname, final_path, size_mb)
            msg = (
                f"【回放下载完成】\n博主：{nickname}\n直播ID：{live_id or '-'}\n"
                f"大小：{size_mb:.2f} MB\n来源：{source}\n文件：{final_path}\n地址：{replay_url}"
            )
            await self.notifier.notify(msg)
            await self.notifier.notify_email(f"微博直播回放 - {nickname}", msg)
        else:
            tail = ff.tail_log(8)
            self.db.mark_replay_result(
                broadcast_key, replay_status="failed", replay_url=replay_url
            )
            logger.error(
                "[%s] 回放下载失败 (rc=%s, size=%d bytes)\n%s",
                nickname,
                rc,
                size,
                tail,
            )
            await self.notifier.notify(
                f"【回放下载失败】\n博主：{nickname}\n直播ID：{live_id or '-'}\n"
                f"原因：returncode={rc}, size={size} bytes"
            )

    async def _fetch_replay_background(
        self,
        *,
        target: Target,
        broadcast_key: str,
        nickname: str,
        info: LiveCheckResult,
        start_dt: datetime,
    ) -> None:
        """完全异步在后台重试抓取回放，不阻塞 monitor_target 及时捕获下一场开播。"""
        if self.db.is_replay_done(
            live_id=info.live_id,
            status_id=info.status_id,
            broadcast_key=broadcast_key,
        ):
            logger.info("[%s] 回放已在数据库中记录，跳过重复抓取", nickname)
            return

        attempts = max(1, int(self.cfg.recording.replay_retry_count))
        delay = max(3, int(self.cfg.recording.replay_retry_delay))
        for i in range(attempts):
            if self._stop_event.is_set():
                return
            replay_url, source = await self.api.get_replay_url_once(
                uid=info.uid or target.uid,
                live_id=info.live_id,
                status_id=info.status_id,
                object_id=info.object_id,
                start_time=info.start_time,
            )
            if replay_url:
                logger.info("[%s] 通过 %s 获取到回放地址: %s", nickname, source, replay_url)
                await self._download_replay_and_finish(
                    target=target,
                    broadcast_key=broadcast_key,
                    nickname=nickname,
                    live_id=info.live_id,
                    status_id=info.status_id,
                    replay_url=replay_url,
                    source=source,
                    start_dt=start_dt,
                )
                return
            if i < attempts - 1:
                logger.info(
                    "[%s] 回放暂未就绪 (%d/%d)，%d 秒后重试...",
                    nickname,
                    i + 1,
                    attempts,
                    delay,
                )
                await asyncio.sleep(delay)

        if broadcast_key in self._replays or self.db.is_replay_done(broadcast_key=broadcast_key):
            return
        self.db.mark_replay_result(broadcast_key, replay_status="not_found")
        msg = f"【回放获取失败】\n博主：{nickname}\n直播ID：{info.live_id or '-'}\n已重试 {attempts} 次，可能已删除或尚未生成。"
        logger.warning("[%s] %s", nickname, msg.replace("\n", " | "))
        await self.notifier.notify(msg)

    async def _start_recording(self, rt: TargetRuntime, info: LiveCheckResult, *, is_restart: bool = False) -> None:
        if not self.cfg.recording.record_live:
            return
        if not info.streams:
            logger.warning("[%s] 未获取到直播流地址，跳过本次录制", rt.nickname)
            if not is_restart:
                await self.notifier.notify(
                    f"【直播流获取失败】\n博主：{rt.nickname}\n直播ID：{info.live_id or '-'}"
                )
            return

        # 每次重启轮换候选流（例如主 HLS 挂了自动切原画 FLV）
        chosen = info.streams[rt.restart_count % len(info.streams)]
        ext = self.cfg.recording.container
        if ext == "flv" and chosen.protocol == "hls":
            ext = "ts"
        start_dt = datetime.fromtimestamp(info.start_time) if info.start_time else datetime.now()
        out_path = self._record_dir_for(rt.target) / self._build_filename(
            "Live", rt.nickname, start_dt, ext, part=rt.part_index
        )
        # 同场重启程序或恢复监控时保留已有分段（包括转封装后的文件）。
        previous = self.db.get_broadcast(rt.broadcast_key)
        used = set(json.loads(previous["live_files"])) if previous else set()
        while (out_path.exists() or out_path.with_suffix(".mp4").exists()
               or str(out_path) in used or str(out_path.with_suffix(".mp4")) in used):
            rt.part_index += 1
            out_path = self._record_dir_for(rt.target) / self._build_filename(
                "Live", rt.nickname, start_dt, ext, part=rt.part_index
            )
        referer = (
            f"https://weibo.com/l/wblive/p/show/{info.live_id}"
            if info.live_id
            else "https://weibo.com/"
        )
        rt.ff = start_ffmpeg_record(
            chosen.url,
            out_path,
            ffmpeg_path=self.cfg.recording.ffmpeg_path,
            cookie_header=self._cdn_cookie_for(chosen.url),
            referer=referer,
            is_live=True,
        )
        rt.last_file_size = 0
        rt.last_growth_ts = time.monotonic()
        self.db.append_live_file(rt.broadcast_key, str(out_path))
        logger.info(
            "[%s] %s录制 -> %s [画质=%s, 协议=%s, 来源=%s]",
            rt.nickname,
            f"重启(part{rt.part_index})" if is_restart else "开始",
            out_path,
            chosen.quality,
            chosen.protocol,
            chosen.source,
        )

    async def _finish_live_session(self, rt: TargetRuntime) -> None:
        info = rt.info or LiveCheckResult(state=LiveState.OFFLINE, uid=rt.target.uid)
        broadcast_key = rt.broadcast_key
        nickname = rt.nickname
        start_dt = datetime.fromtimestamp(info.start_time) if info.start_time else datetime.now()

        rt.active = False
        rt.offline_streak = 0
        rt.restart_count = 0
        rt.part_index = 1

        await self._stop_segment(rt)

        self.db.mark_live_ended(broadcast_key, int(time.time()))
        end_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._spawn(self.notifier.notify(
            f"【下播通知】\n博主：{nickname}\n直播ID：{info.live_id or '-'}\n下播时间：{end_str}"
        ))
        logger.info("[%s] 确认下播，已启动后台回放抓取任务", nickname)

        # 非阻塞：立即在后台抓回放
        self._spawn(
            self._fetch_replay_background(
                target=rt.target,
                broadcast_key=broadcast_key,
                nickname=nickname,
                info=info,
                start_dt=start_dt,
            )
        )

    async def _check_target_once(self, rt: TargetRuntime) -> LiveCheckResult:
        if rt.target.kind == "live_room" and rt.target.live_id:
            return await self.api.check_live_by_room(
                rt.target.live_id, quality_override=rt.target.quality_override
            )
        return await self.api.check_live_by_uid(
            rt.target.uid or "", quality_override=rt.target.quality_override
        )

    async def _maybe_refresh_cookie(self) -> None:
        now = time.monotonic()
        if now - self._last_auth_refresh_ts < 300:
            return
        self._last_auth_refresh_ts = now
        logger.warning("检测到登录态可能失效，尝试重新验证/刷新 Cookie...")
        await self.cookie_mgr.ensure_valid_cookies()

    async def _monitor_target(self, rt: TargetRuntime) -> None:
        while not self._stop_event.is_set():
            try:
                res = await self._check_target_once(rt)
                rt.last_check = int(time.time())
                rt.state = res.state.value
                if (res.state == LiveState.LIVE and rt.active and rt.info
                        and rt.info.live_id and res.live_id and rt.info.live_id != res.live_id):
                    await self._finish_live_session(rt)
                if res.nickname:
                    rt.nickname = res.nickname

                if res.state in (LiveState.ERROR, LiveState.AUTH_EXPIRED):
                    rt.offline_streak = 0
                if res.state == LiveState.AUTH_EXPIRED:
                    if not rt.auth_warned:
                        rt.auth_warned = True
                        msg = f"【Cookie 失效告警】\n目标：{rt.nickname}\n详情：{res.error_message}"
                        logger.error(msg.replace("\n", " | "))
                        await self.notifier.notify(msg)
                    await self._maybe_refresh_cookie()
                    await asyncio.sleep(_jitter(self.cfg.monitor.idle_interval))
                    continue
                rt.auth_warned = False

                if res.state == LiveState.ERROR:
                    # 网络错误/限流绝不误判为下播！
                    logger.warning("[%s] 检测异常（保持当前状态）: %s", rt.nickname, res.error_message)
                    wait = self.cfg.monitor.live_check_interval if rt.active else self.cfg.monitor.idle_interval
                    await asyncio.sleep(_jitter(wait))
                    continue

                if res.state == LiveState.LIVE:
                    rt.offline_streak = 0
                    if not rt.active:
                        # 新开播
                        rt.exhausted = False
                        rt.info = res
                        rt.part_index = 1
                        rt.restart_count = 0
                        rt.broadcast_key = self.db.make_key(
                            res.live_id,
                            res.status_id,
                            res.object_id,
                            uid=rt.target.uid,
                            start_time=res.start_time or int(time.time()),
                        )
                        self.db.upsert_broadcast(
                            rt.broadcast_key,
                            uid=res.uid or rt.target.uid,
                            nickname=rt.nickname,
                            live_id=res.live_id,
                            status_id=res.status_id,
                            object_id=res.object_id,
                            title=res.title,
                            start_time=res.start_time or int(time.time()),
                        )
                        rt.active = True
                        best_desc = (
                            f"{res.streams[0].quality}/{res.streams[0].protocol}"
                            if res.streams
                            else "无可用流"
                        )
                        self._spawn(self.notifier.notify(
                            f"【开播通知】\n博主：{rt.nickname}\n标题：{res.title or '-'}\n"
                            f"直播ID：{res.live_id or '-'}\n首选流：{best_desc}"
                        ))
                        await self._start_recording(rt, res, is_restart=False)
                    else:
                        # 直播中：更新流列表与元数据 + 监控 FFmpeg 存活与死流
                        if res.streams:
                            rt.info = res
                        if self.cfg.recording.record_live:
                            if rt.ff is not None:
                                await self._watchdog_ffmpeg(rt, res)
                            elif res.streams and not rt.exhausted:
                                await self._start_recording(rt, res, is_restart=True)
                    await asyncio.sleep(_jitter(self.cfg.monitor.live_check_interval))
                else:
                    # OFFLINE
                    if rt.active:
                        rt.offline_streak += 1
                        if rt.offline_streak < self.cfg.monitor.end_confirm_count:
                            logger.info(
                                "[%s] 检测到疑似下播 (%d/%d)，等待确认...",
                                rt.nickname,
                                rt.offline_streak,
                                self.cfg.monitor.end_confirm_count,
                            )
                            await asyncio.sleep(_jitter(self.cfg.monitor.live_check_interval))
                            continue
                        await self._finish_live_session(rt)
                    await asyncio.sleep(_jitter(self.cfg.monitor.idle_interval))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                rt.offline_streak = 0
                rt.state = "error"
                logger.exception("[%s] 监控循环未捕获异常: %s", rt.nickname, e)
                await asyncio.sleep(_jitter(self.cfg.monitor.idle_interval))

    async def _watchdog_ffmpeg(self, rt: TargetRuntime, latest_info: LiveCheckResult) -> None:
        ff = rt.ff
        if ff is None:
            return
        exited = ff.poll() is not None
        stalled = False
        stall_sec = self.cfg.recording.stall_timeout_sec
        if not exited and stall_sec > 0:
            cur_size = ff.output_path.stat().st_size if ff.output_path.exists() else 0
            now = time.monotonic()
            if cur_size > rt.last_file_size:
                rt.last_file_size = cur_size
                rt.last_growth_ts = now
            elif now - rt.last_growth_ts >= stall_sec:
                stalled = True

        if not exited and not stalled:
            return

        reason = "进程异常退出" if exited else f"连续 {stall_sec}s 文件未增长（疑似死流）"
        logger.warning("[%s] %s，准备处理录制恢复", rt.nickname, reason)
        await self._stop_segment(rt)

        if rt.restart_count >= self.cfg.recording.max_restart_attempts:
            rt.exhausted = True
            logger.error(
                "[%s] 已达到最大自动重启次数 (%d)，不再重启本场录制",
                rt.nickname,
                self.cfg.recording.max_restart_attempts,
            )
            await self.notifier.notify(
                f"【录制中断】\n博主：{rt.nickname}\n原因：{reason}，已达最大重启次数"
            )
            return

        rt.restart_count += 1
        rt.part_index += 1
        backoff = min(30, 3 * rt.restart_count)
        await asyncio.sleep(backoff)
        await self._start_recording(rt, latest_info, is_restart=True)

    async def _periodic_cookie_refresh(self) -> None:
        interval = max(1, int(self.cfg.auth.cookie_refresh_days)) * 86400
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                logger.info("执行定时 Cookie 校验/刷新...")
                await self.cookie_mgr.ensure_valid_cookies()

    async def _scan_recent_replays(self) -> None:
        hours = self.cfg.monitor.check_recent_hours
        if hours <= 0:
            return
        for rt in list(self.runtimes.values()):
            if rt.paused:
                continue
            if rt.target.kind != "uid" or not rt.target.uid:
                continue
            replays = await self.api.get_recent_live_replays(rt.target.uid, hours=hours)
            if rt.paused:
                continue
            if not replays:
                logger.info("[%s] 近 %d 小时无待补抓的直播回放", rt.nickname, hours)
                continue
            for rep in replays:
                bkey = self.db.make_key(
                    rep.live_id,
                    rep.status_id,
                    rep.object_id,
                    uid=rt.target.uid,
                    start_time=rep.start_time,
                )
                if self.db.is_replay_done(
                    live_id=rep.live_id, status_id=rep.status_id, broadcast_key=bkey
                ):
                    continue
                self.db.upsert_broadcast(
                    bkey,
                    uid=rt.target.uid,
                    nickname=rt.nickname,
                    live_id=rep.live_id,
                    status_id=rep.status_id,
                    object_id=rep.object_id,
                    title=rep.title,
                    start_time=rep.start_time,
                )
                info = LiveCheckResult(
                    state=LiveState.OFFLINE,
                    uid=rt.target.uid,
                    nickname=rt.nickname,
                    live_id=rep.live_id,
                    status_id=rep.status_id,
                    object_id=rep.object_id,
                    title=rep.title,
                    start_time=rep.start_time,
                )
                start_dt = datetime.fromtimestamp(rep.start_time) if rep.start_time else datetime.now()
                if rep.replay_url:
                    self._spawn(
                        self._download_replay_and_finish(
                            target=rt.target,
                            broadcast_key=bkey,
                            nickname=rt.nickname,
                            live_id=rep.live_id,
                            status_id=rep.status_id,
                            replay_url=rep.replay_url,
                            source="recent_scan",
                            start_dt=start_dt,
                        )
                    )
                else:
                    self._spawn(
                        self._fetch_replay_background(
                            target=rt.target,
                            broadcast_key=bkey,
                            nickname=rt.nickname,
                            info=info,
                            start_dt=start_dt,
                        )
                    )

    async def check_once(self) -> list[LiveCheckResult]:
        await self.cookie_mgr.ensure_valid_cookies(allow_qr=False)
        results: list[LiveCheckResult] = []
        try:
            for rt in self.runtimes.values():
                res = await self._check_target_once(rt)
                results.append(res)
                logger.info(
                    "目标=%s | 状态=%s | 昵称=%s | 标题=%s | live_id=%s | 最优流=%s",
                    rt.target.raw,
                    res.state.value,
                    res.nickname or "-",
                    res.title or "-",
                    res.live_id or "-",
                    f"{res.streams[0].quality}/{res.streams[0].protocol} {res.streams[0].url}"
                    if res.streams
                    else "-",
                )
        finally:
            await self.api.close()
        return results

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        init = asyncio.create_task(self._initialize())
        stopped = asyncio.create_task(self._stop_event.wait())
        try:
            await asyncio.wait([init, stopped], return_when=asyncio.FIRST_COMPLETED)
            if init.done():
                await init
                for rt in self.runtimes.values():
                    if not rt.paused:
                        self.start_target(rt)
                self.ready = True
                self._spawn(self._periodic_cookie_refresh())
                await stopped
        finally:
            self.ready = False
            tasks = [init, stopped, *self.workers.values()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            # 下载与轮询可取消，正在收尾的分段必须完成。
            for task in list(self._bg_tasks):
                if task not in self._finishing:
                    task.cancel()
            await asyncio.gather(*(self._stop_segment(rt) for rt in self.runtimes.values()))
            while self._bg_tasks:
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
            await self.api.close()
            logger.info("已安全停止。")

    async def _initialize(self) -> None:
        logger.info("正在初始化 Cookie...")
        await self.cookie_mgr.ensure_valid_cookies()

        # 初始化昵称与关注状态
        unfollowed: list[str] = []
        for rt in list(self.runtimes.values()):
            if rt.paused:
                continue
            if rt.target.kind == "uid" and rt.target.uid:
                nickname, following = await self.api.get_user_profile(rt.target.uid)
                rt.nickname = nickname
                if self.cfg.monitor.check_following:
                    if following is False:
                        unfollowed.append(f"{nickname}({rt.target.uid})")
                        logger.warning("[%s(%s)] 未关注！将无法检测粉丝/好友圈可见直播", nickname, rt.target.uid)
                    elif following is True:
                        logger.info("[%s(%s)] 关注状态: 已关注", nickname, rt.target.uid)
            else:
                logger.info("单场直播间监控就绪: %s", rt.target.raw)

        if unfollowed:
            await self.notifier.notify(
                "⚠️ 以下博主未被监控账号关注，可能漏检粉丝可见直播：\n" + ", ".join(unfollowed)
            )

        logger.info(
            "开始监控 %d 个目标 | 直播录制=%s | 回放下载=%s | 画质=%s | 协议偏好=%s | 容器=%s",
            len(self.runtimes),
            self.cfg.recording.record_live,
            self.cfg.recording.download_replay,
            self.cfg.recording.quality,
            self.cfg.recording.prefer_protocol,
            self.cfg.recording.container,
        )

        self._spawn(self._scan_recent_replays())
