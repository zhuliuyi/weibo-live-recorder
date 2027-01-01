from __future__ import annotations

import argparse
import asyncio
import logging
import os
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
    cfg = load_config(args.config, allow_empty=args.web)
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

    if not args.web:
        await monitor.run()
        return

    from aiohttp import web
    from src.web import create_app

    app = create_app(monitor, os.getenv("WEIBO_WEB_TOKEN", ""))
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, args.web_host, args.web_port).start()
        logging.info("管理界面 http://%s:%d", args.web_host, args.web_port)
        await monitor.run()
    finally:
        await runner.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="微博直播监控、最高画质录制与自动回放下载工具")
    parser.add_argument("-c", "--config", default="config.yaml", help="配置文件路径（默认 config.yaml）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--web", action="store_true", help="启动监控及 Web 管理界面")
    parser.add_argument("--web-host", default="127.0.0.1")
    parser.add_argument("--web-port", type=int, default=8765)
    mode.add_argument("--login", action="store_true", help="强制弹出浏览器扫码登录并加密保存 Cookie")
    mode.add_argument("--check-once", action="store_true", help="仅检测一次所有目标状态与最高画质流地址后退出")
    parser.add_argument("--debug", action="store_true", help="输出 DEBUG 级日志")
    args = parser.parse_args()

    setup_logging(Path("./logs"), debug=args.debug)
    try:
        asyncio.run(_run_main(args))
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("收到中断信号，已退出。")


if __name__ == "__main__":
    main()
