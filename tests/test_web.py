from datetime import datetime
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from src.config import AppConfig, parse_target
from src.monitor import WeiboLiveMonitor
from src.web import create_app
from src.weibo_api import LiveCheckResult, LiveState, StreamCandidate

PASSWORD = "example-password-123"


class MonitorTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = AppConfig([parse_target("123")])
        cfg.recording.db_path = tmp.name + "/db"
        cfg.recording.record_dir = tmp.name
        cfg.recording.replay_save_list = tmp.name + "/urls"
        self.m = WeiboLiveMonitor(cfg)
        self.rt = self.m.runtimes["uid:123"]

    async def test_detail_error_is_not_offline(self):
        payload = {"ok": 1, "data": {"list": [{"page_info": {
            "object_type": "live", "object_id": "1022:123"}}]}}
        self.m.api._get_json = AsyncMock(side_effect=[
            (200, payload, ""), (503, None, "timeout"), (503, None, "timeout")])
        result = await self.m.api.check_live_by_uid("123")
        self.assertEqual(result.state, LiveState.ERROR)

    async def test_missing_fields_are_not_offline(self):
        api = self.m.api
        api._get_json = AsyncMock(return_value=(200, {"ok": 1, "error_code": 0, "data": {"item": {}}}, ""))
        self.assertEqual((await api.check_live_by_room("1")).state, LiveState.ERROR)
        self.assertEqual((await api.check_live_by_uid("123")).state, LiveState.ERROR)

    async def test_cookies_scoped(self):
        cm = self.m.cookie_mgr
        cm._cookies = [{"name": "SUB", "value": "secret", "domain": ".weibo.com"}]
        self.assertFalse(cm.get_header_for_url("https://cdn.sinaimg.cn/video"))
        self.assertEqual(cm.get_header_for_url("https://weibo.com/"), "SUB=secret")

    async def test_late_stream_and_new_live(self):
        m = self.m
        stream = StreamCandidate("https://cdn/a.flv", "flv", "origin", "test")
        results = iter([LiveCheckResult(LiveState.LIVE, live_id=key, streams=streams)
                        for key, streams in [("a", []), ("a", [stream]), ("b", [stream])]])

        async def check(rt):
            result = next(results)
            if result.live_id == "b":
                m.request_stop()
            return result

        m._check_target_once = check
        m._fetch_replay_background = AsyncMock()
        m.notifier.notify = AsyncMock()
        with patch("src.monitor._jitter", return_value=0), patch("src.monitor.start_ffmpeg_record") as start, \
                patch("src.monitor.stop_ffmpeg_gracefully"), patch.object(m, "_finalize_file", new=AsyncMock()):
            await m._monitor_target(self.rt)
            await asyncio.gather(*m._bg_tasks)
            self.assertEqual(start.call_count, 2)
            self.assertEqual(self.rt.broadcast_key, "live:b")
            self.assertIsNotNone(m.db.get_broadcast("live:a")["end_time"])
            m._fetch_replay_background.assert_awaited_once()

    async def test_existing_mp4_not_overwritten(self):
        stream = StreamCandidate("https://cdn/live.flv", "flv", "origin", "test")
        info = LiveCheckResult(LiveState.LIVE, streams=[stream], start_time=1700000000)
        with patch("src.monitor.start_ffmpeg_record") as start:
            await self.m._start_recording(self.rt, info)
            old = start.call_args.args[1].with_suffix(".mp4")
            old.parent.mkdir()
            old.write_bytes(b"previous recording")
            await self.m._start_recording(self.rt, info)
            self.assertIn("_part2", start.call_args.args[1].name)

    async def test_cancel_replay_stops_child(self):
        ff = Mock()
        ff.poll.return_value = None
        with patch("src.monitor.start_ffmpeg_record", return_value=ff), \
                patch("src.monitor.stop_ffmpeg_gracefully") as stop:
            task = asyncio.create_task(self.m._download_replay_and_finish(
                target=self.rt.target, broadcast_key="live:x", nickname="name", live_id="x",
                status_id=None, replay_url="https://cdn/a.mp4", source="test",
                start_dt=datetime.now()))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            stop.assert_called_once_with(ff)
            self.assertFalse(self.m._replays)

    async def test_stop_during_init(self):
        self.m.cookie_mgr.ensure_valid_cookies = asyncio.Event().wait
        task = asyncio.create_task(self.m.run())
        await asyncio.sleep(0)
        self.m.request_stop()
        await asyncio.wait_for(task, 1)

    async def test_remux_updates_database(self):
        m = self.m
        m.db.upsert_broadcast("key")
        path = Path(m.cfg.recording.record_dir) / "live.ts"
        m.db.append_live_file("key", str(path))
        with patch("src.monitor.remux_to_mp4_sync", return_value=path.with_suffix(".mp4")):
            await m._finalize_file("key", path)
        self.assertEqual(json.loads(m.db.get_broadcast("key")["live_files"]), [str(path.with_suffix(".mp4"))])

    async def test_dashboard(self):
        m = self.m
        m.cfg.auth.cookie_string = "private-cookie"
        m.db.upsert_broadcast("key", title="示例")
        m.db.mark_replay_result("key", replay_status="downloaded", replay_url="private-url", replay_file="/secret/file")
        m._check_target_once = AsyncMock(return_value=LiveCheckResult(LiveState.OFFLINE))
        async with TestClient(TestServer(create_app(m))) as client:
            headers = {"X-Recorder": "1"}

            async def manage(action, key):
                r = await client.post("/api/targets", headers=headers, json=dict(action=action, key=key))
                return r.status

            self.assertEqual((await client.get("/api/status")).status, 401)
            self.assertEqual((await client.post("/api/targets")).status, 401)
            login = await client.post("/api/auth/setup", headers=headers, json={"password": PASSWORD})
            client.session.cookie_jar.update_cookies(login.cookies)
            self.assertEqual(await manage("add", "456"), 503)
            m.ready = True
            self.assertEqual(await manage("add", "https://example.org/u/123"), 400)
            self.assertEqual(await manage("add", "https://weibo.com/u/456?token=private"), 200)
            self.assertEqual(await manage("add", "456"), 409)
            self.assertEqual(await manage("pause", "uid:456"), 200)
            self.assertEqual(await manage("pause", "uid:123"), 200)
            self.assertEqual(await manage("remove", "uid:123"), 409)
            restored = WeiboLiveMonitor(m.cfg)
            async with TestClient(TestServer(create_app(restored))):
                pass
            self.assertTrue(restored.runtimes["uid:456"].paused)
            self.assertTrue(restored.runtimes["uid:123"].paused)
            self.assertNotIn("private", restored.runtimes["uid:456"].target.raw)
            self.assertEqual(await manage("resume", "uid:456"), 200)
            self.assertIn("uid:456", m.workers)
            self.assertEqual(await manage("pause", "uid:456"), 200)
            self.assertEqual(await manage("remove", "uid:456"), 200)
            r = await client.get("/api/status", headers=headers)
            body = await r.text()
            self.assertNotIn("private", body)
            self.assertNotIn("/secret", body)
            self.assertEqual(json.loads(body)["history"][0]["title"], "示例")
            self.assertEqual(len(json.loads(body)["targets"]), 1)

    async def test_concurrent_replay_download(self):
        m = self.m
        started = asyncio.Event()
        release = asyncio.Event()

        async def download(**kwargs):
            started.set()
            await release.wait()

        m._download_replay = AsyncMock(side_effect=download)
        args = dict(broadcast_key="live:1", live_id="1", status_id=None)
        task = asyncio.create_task(m._download_replay_and_finish(**args))
        await asyncio.wait_for(started.wait(), 1)
        await m._download_replay_and_finish(**args)
        release.set()
        await task
        m._download_replay.assert_awaited_once()

    async def test_restart_limit_respected(self):
        m = self.m
        m.cfg.recording.max_restart_attempts = 0
        self.rt.active = True
        self.rt.ff = Mock()
        self.rt.ff.poll.return_value = 1
        m._stop_segment = AsyncMock()
        m._start_recording = AsyncMock()
        await m._watchdog_ffmpeg(self.rt, LiveCheckResult(LiveState.LIVE))
        self.assertTrue(self.rt.exhausted)
        m._start_recording.assert_not_awaited()

    async def test_no_download_of_string_live_status(self):
        item = {"page_info": {"object_type": "live", "media_info": {
            "live_id": "1", "live_status": "1", "stream_url": "https://cdn/live.m3u8"}}}
        self.m.api._get_json = AsyncMock(side_effect=[
            (200, {"ok": 1, "data": {"list": [item]}}, ""),
            (200, {"ok": 1, "data": {"list": []}}, "")])
        self.assertEqual(await self.m.api.get_recent_live_replays("123"), [])
