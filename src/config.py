from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

import yaml

TargetKind = Literal["uid", "live_room"]

_FORBIDDEN_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def sanitize_filename(name: str, fallback: str = "unknown", max_len: int = 80) -> str:
    """移除 Windows/Linux 非法路径字符，防止昵称或标题导致写入失败。"""
    cleaned = _FORBIDDEN_CHARS_RE.sub("_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return fallback
    return cleaned[:max_len].strip(" .") or fallback


@dataclass(frozen=True)
class Target:
    raw: str
    kind: TargetKind
    uid: str | None = None
    live_id: str | None = None
    quality_override: str | None = None

    @property
    def key(self) -> str:
        return f"uid:{self.uid}" if self.kind == "uid" else f"room:{self.live_id}"

    @property
    def dir_name(self) -> str:
        raw_name = self.uid if self.kind == "uid" else f"room_{self.live_id}"
        return sanitize_filename(raw_name or "unknown")


def parse_target(raw: str | int) -> Target:
    """
    兼容三种项目的全部目标格式：
    - 纯数字 UID: "1696708922"
    - 主页 URL: "https://weibo.com/u/1696708922" 或 "https://m.weibo.cn/u/1696708922"
    - 短主页 URL: "https://weibo.com/1696708922"
    - 单场直播间 URL: "https://weibo.com/l/wblive/p/show/1022:232132500001[?q=1080]"
    """
    text = str(raw).strip()
    if not text:
        raise ValueError("监控目标不能为空")

    if text.isdigit():
        return Target(raw=text, kind="uid", uid=text)

    if not text.startswith(("http://", "https://")):
        raise ValueError(f"无法识别的监控目标: {text}")

    parsed = urlparse(text)
    path = parsed.path.rstrip("/")
    query = parse_qs(parsed.query)
    q_override = query.get("q", [None])[0]

    # 单场直播间 URL，例如 /l/wblive/p/show/1022:232132500001
    if "/show/" in path:
        live_id = path.split("/show/", 1)[1].split("/")[0].strip()
        if not live_id:
            raise ValueError(f"直播间链接缺少 live_id: {text}")
        return Target(raw=text, kind="live_room", live_id=live_id, quality_override=q_override)

    # 带 /u/<uid> 的主页链接
    parts = [p for p in path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "u" and parts[1].isdigit():
        return Target(raw=text, kind="uid", uid=parts[1], quality_override=q_override)

    # 短主页链接 /<uid>
    if len(parts) == 1 and parts[0].isdigit():
        return Target(raw=text, kind="uid", uid=parts[0], quality_override=q_override)

    raise ValueError(
        f"无法解析微博监控目标: {text}（支持纯 UID、/u/<uid>、/<uid>、/l/wblive/p/show/<live_id>）"
    )


@dataclass
class MonitorConfig:
    idle_interval: int = 20
    live_check_interval: int = 8
    end_confirm_count: int = 3
    request_timeout: int = 15
    proxy: str = ""
    check_recent_hours: int = 24
    check_following: bool = True


@dataclass
class AuthConfig:
    cookie_string: str = ""
    enable_qr_login: bool = True
    cookie_file: str = "./data/weibo_cookies.enc"
    key_file: str = "./data/cookie.key"
    cookie_refresh_days: int = 6


@dataclass
class RecordingConfig:
    record_dir: str = "./recordings"
    record_live: bool = True
    download_replay: bool = True
    quality: str = "origin"  # origin | hd | ld
    prefer_protocol: str = "hls"  # hls | flv
    container: str = "ts"  # ts | flv | mkv | mp4
    remux_to_mp4: bool = True
    keep_raw_after_remux: bool = False
    send_cookie_to_cdn: bool = False
    min_valid_size_kb: int = 50
    max_restart_attempts: int = 5
    stall_timeout_sec: int = 90
    replay_retry_count: int = 8
    replay_retry_delay: int = 15
    replay_save_list: str = "./data/replay_urls.txt"
    db_path: str = "./data/records.db"
    ffmpeg_path: str = "ffmpeg"


@dataclass
class AppConfig:
    targets: list[Target]
    monitor: MonitorConfig = field(default_factory=MonitorConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    notify: dict[str, Any] = field(default_factory=dict)
    s3: dict[str, Any] = field(default_factory=dict)


def _merge_dataclass(cls: type, data: dict[str, Any] | None) -> Any:
    if not data:
        return cls()
    valid_fields = set(cls.__dataclass_fields__.keys())  # type: ignore[attr-defined]
    filtered = {k: v for k, v in data.items() if k in valid_fields and v is not None}
    return cls(**filtered)


def load_config(config_path: str | Path = "config.yaml", *, allow_empty: bool = False) -> AppConfig:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(
            f"配置文件不存在: {path}，请先复制 config.example.yaml 为 {path} 并填写配置。"
        )
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    raw_targets = raw.get("targets") or raw.get("uids") or []
    if not isinstance(raw_targets, list):
        raise ValueError("targets 必须是列表")
    if not raw_targets and not allow_empty:
        raise ValueError("配置文件中未设置 targets（或 uids）监控目标")

    targets: list[Target] = []
    seen: set[str] = set()
    for item in raw_targets:
        t = parse_target(item)
        if t.key not in seen:
            seen.add(t.key)
            targets.append(t)

    monitor = _merge_dataclass(MonitorConfig, raw.get("monitor"))
    auth = _merge_dataclass(AuthConfig, raw.get("auth"))
    recording = _merge_dataclass(RecordingConfig, raw.get("recording"))

    # 支持环境变量覆盖（便于 Docker 部署，不把密钥写进文件）
    env_cookie = os.getenv("WEIBO_COOKIE", "").strip()
    if env_cookie:
        auth.cookie_string = env_cookie
    env_proxy = os.getenv("WEIBO_PROXY", "").strip()
    if env_proxy:
        monitor.proxy = env_proxy

    # 参数合法性兜底
    recording.quality = recording.quality.lower()
    if recording.quality not in ("origin", "hd", "ld"):
        recording.quality = "origin"
    recording.prefer_protocol = recording.prefer_protocol.lower()
    if recording.prefer_protocol not in ("hls", "flv"):
        recording.prefer_protocol = "hls"
    recording.container = recording.container.lower().lstrip(".")
    if recording.container not in ("ts", "flv", "mkv", "mp4"):
        recording.container = "ts"
    monitor.end_confirm_count = max(1, int(monitor.end_confirm_count))
    monitor.idle_interval = max(3, int(monitor.idle_interval))
    monitor.live_check_interval = max(3, int(monitor.live_check_interval))

    return AppConfig(
        targets=targets,
        monitor=monitor,
        auth=auth,
        recording=recording,
        notify=raw.get("notify") or {},
        s3=raw.get("s3") or {},
    )
