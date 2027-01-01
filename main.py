from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from src.config import load_config
from src.cookie_manager import CookieManager
from src.monitor import WeiboLiveMonitor


def setup_logging(log_dir: Path, debug: bool = False) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    level = logging.DEBUG if debug else logging.INFO
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(console)

    file_handler = RotatingFileHandler(
        log_dir / "recorder.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)


async def _run_main(args: argparse.Namespace) -> None:
    cfg = load_config(args.config)
    if args.login:
        cm = CookieManager(cfg.auth, proxy=cfg.monitor.proxy)
        await cm.force_qr_login()
        return

    monitor = WeiboLiveMonitor(cfg)
    if args.check_once:
        await monitor.check_once()
        return

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, monitor.request_stop)
        except NotImplementedError:
            pass  # Windows 环境下回退到 KeyboardInterrupt

    await monitor.run()


def main() -> None:
    parser = argparse.ArgumentParser(description="微博直播监控、最高画质录制与自动回放下载工具")
    parser.add_argument("-c", "--config", default="config.yaml", help="配置文件路径（默认 config.yaml）")
    parser.add_argument("--login", action="store_true", help="强制弹出浏览器扫码登录并加密保存 Cookie")
    parser.add_argument("--check-once", action="store_true", help="仅检测一次所有目标状态与最高画质流地址后退出")
    parser.add_argument("--debug", action="store_true", help="输出 DEBUG 级日志")
    args = parser.parse_args()

    setup_logging(Path("./logs"), debug=args.debug)
    try:
        asyncio.run(_run_main(args))
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("收到中断信号，已退出。")


if __name__ == "__main__":
    main()
