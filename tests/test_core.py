from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from src.config import load_config, parse_target, sanitize_filename
from src.cookie_manager import CookieManager, cookies_to_header, parse_cookie_string
from src.db import RecordDB
from src.notifier import build_dingtalk_signed_url
from src.weibo_api import (
    LiveState,
    StreamCandidate,
    WeiboLiveAPI,
    pick_best_replay_url,
    rank_stream_candidates,
)


class TestConfigAndTarget(unittest.TestCase):
    def test_parse_target_variants(self) -> None:
        t1 = parse_target("1696708922")
        self.assertEqual(t1.kind, "uid")
        self.assertEqual(t1.uid, "1696708922")

        t2 = parse_target("https://weibo.com/u/7296586678?tabtype=home")
        self.assertEqual(t2.kind, "uid")
        self.assertEqual(t2.uid, "7296586678")

        t3 = parse_target("https://weibo.com/6101484530")
        self.assertEqual(t3.kind, "uid")
        self.assertEqual(t3.uid, "6101484530")

        t4 = parse_target("https://weibo.com/l/wblive/p/show/1022:232132500001?q=1080")
        self.assertEqual(t4.kind, "live_room")
        self.assertEqual(t4.live_id, "1022:232132500001")
        self.assertEqual(t4.quality_override, "1080")

        with self.assertRaises(ValueError):
            parse_target("https://weibo.com/l/wblive/p/show/")

        with self.assertRaises(ValueError):
            parse_target("not_a_valid_target")

    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename('A/B\\C:*?"<>|D'), "A_B_C_D")
        self.assertEqual(sanitize_filename("   ...  "), "unknown")
        self.assertLessEqual(len(sanitize_filename("x" * 200)), 80)

    def test_load_example_config(self) -> None:
        example_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
        cfg = load_config(example_path)
        self.assertGreaterEqual(len(cfg.targets), 1)
        self.assertEqual(cfg.recording.quality, "origin")
        self.assertEqual(cfg.recording.container, "ts")


class TestQualityAndCookies(unittest.TestCase):
    def test_rank_stream_candidates_origin_first(self) -> None:
        items = [
            StreamCandidate("https://cdn/live_ld.m3u8", "hls", "ld", "mymblog"),
            StreamCandidate("https://cdn/live_hd.flv", "flv", "hd", "mymblog"),
            StreamCandidate("https://cdn/live_wb720avc.flv", "flv", "origin", "anchor_live"),
            StreamCandidate("https://cdn/live_origin.m3u8", "hls", "origin", "anchor_live"),
        ]
        ranked = rank_stream_candidates(items, quality_pref="origin", prefer_protocol="hls")
        self.assertEqual(ranked[0].url, "https://cdn/live_origin.m3u8")
        # 应生成去码率后缀的 FLV 原画兜底
        urls = [c.url for c in ranked]
        self.assertIn("https://cdn/live.flv", urls)

    def test_quality_override_flv(self) -> None:
        items = [
            StreamCandidate("https://cdn/room_wb720avc.flv", "flv", "origin", "show_pc_live"),
        ]
        ranked = rank_stream_candidates(
            items, quality_pref="origin", prefer_protocol="flv", quality_override="1080"
        )
        self.assertEqual(ranked[0].url, "https://cdn/room_wb1080avc.flv")

    def test_pick_best_replay_url_origin_over_ld(self) -> None:
        replay = {
            "ld": "https://cdn/replay_ld.m3u8",
            "hd": "https://cdn/replay_hd.m3u8",
            "origin": "https://cdn/replay_origin.m3u8",
        }
        self.assertEqual(
            pick_best_replay_url(replay, quality_pref="origin"),
            "https://cdn/replay_origin.m3u8",
        )
        self.assertEqual(
            pick_best_replay_url(replay, quality_pref="hd"),
            "https://cdn/replay_hd.m3u8",
        )

    def test_cookie_domain_filtering(self) -> None:
        cookies = [
            {"name": "SUB", "value": "secret", "domain": ".weibo.com"},
            {"name": "OTHER", "value": "1", "domain": "example.org"},
        ]
        self.assertEqual(cookies_to_header(cookies, "https://weibo.com/ajax"), "SUB=secret")
        self.assertEqual(cookies_to_header(cookies, "https://third-party-cdn.net/v.m3u8"), "")
        parsed = parse_cookie_string("SUB=abc; XSRF-TOKEN=xyz")
        self.assertEqual(len(parsed), 2)

    def test_dingtalk_signature_url_encoded(self) -> None:
        # 校验 sign 参数确实被 URL 编码（不含裸 '+' 或 '/' 或 '='）
        url = build_dingtalk_signed_url(
            "https://oapi.dingtalk.com/robot/send?access_token=tok",
            "SEC_test_secret_key",
            timestamp_ms=1700000000000,
        )
        raw_sign_part = url.split("&sign=", 1)[1]
        self.assertNotIn("+", raw_sign_part)
        self.assertNotIn("/", raw_sign_part)
        self.assertNotIn("=", raw_sign_part)
        qs = parse_qs(urlparse(url).query)
        self.assertEqual(qs["timestamp"], ["1700000000000"])
        self.assertTrue(qs["sign"][0])


class TestWeiboAPIAndDB(unittest.IsolatedAsyncioTestCase):
    def _make_api(self) -> WeiboLiveAPI:
        from src.config import AuthConfig

        cm = CookieManager(AuthConfig(enable_qr_login=False))
        return WeiboLiveAPI(cm, quality_pref="origin", prefer_protocol="hls")

    async def test_check_live_skips_pinned_old_live(self) -> None:
        api = self._make_api()
        mymblog_payload = {
            "ok": 1,
            "data": {
                "list": [
                    {
                        "idstr": "111",
                        "isTop": 1,
                        "page_info": {
                            "object_type": "live",
                            "object_id": "1022:old",
                            "media_info": {"live_id": "1022:old", "live_status": 0},
                        },
                    },
                    {"idstr": "222", "page_info": {"object_type": "article"}},
                    {"idstr": "333", "page_info": {"object_type": "video"}},
                    {
                        "idstr": "444",
                        "page_info": {
                            "object_type": "live",
                            "object_id": "1022:new",
                            "media_info": {
                                "live_id": "1022:new",
                                "live_status": 1,
                                "live_start_time": 1700000000,
                                "live_ld": "https://cdn/ld.m3u8",
                            },
                        },
                    },
                ]
            },
        }
        anchor_live_new = {
            "error_code": 0,
            "data": {
                "user_info": {"name": "测试主播", "id": 12345},
                "item": {
                    "status": 1,
                    "desc": "今晚直播标题",
                    "stream_info": {
                        "pull": {
                            "live_origin_hls_url": "https://cdn/origin.m3u8",
                            "live_origin_flv_url": "https://cdn/origin.flv",
                        }
                    },
                },
            },
        }

        async def fake_get_json(url: str, referer: str = ""):
            if "mymblog" in url:
                return 200, mymblog_payload, ""
            if "live_id=1022:new" in url:
                return 200, anchor_live_new, ""
            return 200, {"error_code": 0, "data": {"item": {"status": 0}}}, ""

        with patch.object(api, "_get_json", new=AsyncMock(side_effect=fake_get_json)):
            res = await api.check_live_by_uid("12345")

        self.assertEqual(res.state, LiveState.LIVE)
        self.assertEqual(res.live_id, "1022:new")
        self.assertEqual(res.status_id, "444")
        self.assertEqual(res.nickname, "测试主播")
        self.assertEqual(res.title, "今晚直播标题")
        self.assertEqual(res.streams[0].url, "https://cdn/origin.m3u8")

    async def test_auth_expired_and_error_not_offline(self) -> None:
        api = self._make_api()
        with patch.object(api, "_get_json", new=AsyncMock(return_value=(200, {"ok": -100}, ""))):
            res = await api.check_live_by_uid("12345")
            self.assertEqual(res.state, LiveState.AUTH_EXPIRED)

        with patch.object(api, "_get_json", new=AsyncMock(return_value=(0, None, "请求超时"))):
            res = await api.check_live_by_uid("12345")
            self.assertEqual(res.state, LiveState.ERROR)

    async def test_replay_strict_match_ignores_unrelated_video(self) -> None:
        api = self._make_api()
        mymblog_payload = {
            "ok": 1,
            "data": {
                "list": [
                    {
                        "idstr": "999999",
                        "created_at": "Mon Jan 01 12:00:00 +0800 2024",
                        "page_info": {
                            "object_type": "video",
                            "object_id": "1034:unrelated",
                            "media_info": {"mp4_hd_url": "https://cdn/old_video.mp4"},
                        },
                    }
                ]
            },
        }

        async def fake_get_json(url: str, referer: str = ""):
            if "mymblog" in url:
                return 200, mymblog_payload, ""
            return 200, {"error_code": 1}, ""

        with patch.object(api, "_get_json", new=AsyncMock(side_effect=fake_get_json)):
            replay_url, source = await api.get_replay_url_once(
                uid="12345", live_id="1022:target", status_id="888888"
            )
        self.assertIsNone(replay_url)
        self.assertEqual(source, "")

    async def test_replay_ignores_placeholder_unknown_live_id(self) -> None:
        api = self._make_api()
        mock_get = AsyncMock(return_value=(200, {"error_code": 1}, ""))
        with patch.object(api, "_get_json", new=mock_get):
            replay_url, _ = await api.get_replay_url_once(live_id="未知", status_id="未知")
        self.assertIsNone(replay_url)
        mock_get.assert_not_awaited()

    def test_db_deduplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = RecordDB(Path(tmp) / "records.db")
            key = db.make_key("1022:abc", "555", "1022:abc")
            db.upsert_broadcast(key, uid="123", live_id="1022:abc", status_id="555")
            self.assertFalse(db.is_replay_done(live_id="1022:abc"))
            db.mark_replay_result(
                key,
                replay_status="downloaded",
                replay_url="https://cdn/r.m3u8",
                replay_file="/tmp/r.mp4",
            )
            self.assertTrue(db.is_replay_done(live_id="1022:abc"))
            self.assertTrue(db.is_replay_done(status_id="555"))


if __name__ == "__main__":
    unittest.main()
