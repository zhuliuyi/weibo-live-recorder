from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .cookie_manager import DEFAULT_UA

logger = logging.getLogger(__name__)


@dataclass
class FFmpegProcess:
    proc: subprocess.Popen[bytes]
    output_path: Path
    log_path: Path
    log_fp: object

    def poll(self) -> int | None:
        return self.proc.poll()

    def close_log(self) -> None:
        try:
            self.log_fp.close()  # type: ignore[attr-defined]
        except Exception:
            pass

    def tail_log(self, lines: int = 10) -> str:
        try:
            content = self.log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            return "\n".join(content[-lines:])
        except Exception:
            return ""


def build_ffmpeg_headers(cookie_header: str = "", referer: str = "https://weibo.com/") -> str:
    lines = [
        f"User-Agent: {DEFAULT_UA}",
        f"Referer: {referer}",
        "Origin: https://weibo.com",
    ]
    if cookie_header:
        lines.append(f"Cookie: {cookie_header}")
    return "\r\n".join(lines) + "\r\n"


def start_ffmpeg_record(
    stream_url: str,
    output_path: Path,
    *,
    ffmpeg_path: str = "ffmpeg",
    cookie_header: str = "",
    referer: str = "https://weibo.com/",
    is_live: bool = True,
) -> FFmpegProcess:
    """
    启动 FFmpeg 录制直播或下载回放。
    - 增加 rw_timeout=15s 防止网络挂死永久卡住
    - 仅在输出 MP4 时启用 aac_adtstoasc，TS/FLV/MKV 原生抗崩溃
    - 支持 stdin 发送 'q' 优雅收尾
    """
    if not stream_url.startswith(("http://", "https://")):
        raise ValueError("仅支持 HTTP(S) 媒体地址")
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    log_path = output_path.with_suffix(output_path.suffix + ".log")

    headers_str = build_ffmpeg_headers(cookie_header=cookie_header, referer=referer)
    is_hls = ".m3u8" in stream_url.lower()
    is_mp4 = output_path.suffix.lower() == ".mp4"

    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel", "warning",
        "-y",
        "-protocol_whitelist", "http,https,tcp,tls,crypto",
        "-headers", headers_str,
        "-rw_timeout", "15000000",  # 15s 读写超时
    ]

    if is_live:
        cmd += [
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
        ]
        if is_hls:
            cmd += ["-live_start_index", "-1"]
    else:
        cmd += [
            "-reconnect", "1",
            "-reconnect_delay_max", "5",
        ]

    cmd += ["-i", stream_url, "-c", "copy"]
    if is_mp4:
        cmd += ["-bsf:a", "aac_adtstoasc", "-movflags", "+faststart"]
    elif output_path.suffix.lower() == ".ts":
        cmd += ["-f", "mpegts"]

    cmd.append(str(output_path))

    log_fp = open(log_path, "w", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=log_fp,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception:
        log_fp.close()
        raise
    return FFmpegProcess(proc=proc, output_path=output_path, log_path=log_path, log_fp=log_fp)


def stop_ffmpeg_gracefully(ff: FFmpegProcess, timeout: int = 8) -> int | None:
    """优先发送 'q' 让 FFmpeg 正常写入文件尾/moov，超时再 terminate/kill。"""
    proc = ff.proc
    if proc.poll() is None:
        try:
            if proc.stdin:
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
    if proc.stdin:
        proc.stdin.close()
    ff.close_log()
    return proc.returncode


def remux_to_mp4_sync(
    raw_path: Path,
    *,
    ffmpeg_path: str = "ffmpeg",
    keep_raw: bool = False,
) -> Path:
    """将录制完成的 TS/FLV/MKV 无损重封装为带 faststart 的 MP4；失败则保留原文件。"""
    if not raw_path.exists():
        return raw_path
    if raw_path.suffix.lower() == ".mp4":
        return raw_path

    mp4_path = raw_path.with_suffix(".mp4")
    # 先带 aac_adtstoasc 转封装；失败再尝试不带 bsf
    attempts = [
        [ffmpeg_path, "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw_path), "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(mp4_path)],
        [ffmpeg_path, "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw_path), "-c", "copy", "-movflags", "+faststart", str(mp4_path)],
    ]
    for cmd in attempts:
        try:
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=600)
            if res.returncode == 0 and mp4_path.exists() and mp4_path.stat().st_size > 1024:
                if not keep_raw:
                    raw_path.unlink(missing_ok=True)
                    log_file = raw_path.with_suffix(raw_path.suffix + ".log")
                    log_file.unlink(missing_ok=True)
                logger.info("已无损转封装为 MP4: %s", mp4_path)
                return mp4_path
        except Exception as e:
            logger.warning("转封装尝试失败: %s", e)

    logger.warning("转封装 MP4 失败，保留原始录制文件: %s", raw_path)
    if mp4_path.exists() and mp4_path.stat().st_size <= 1024:
        mp4_path.unlink(missing_ok=True)
    return raw_path
