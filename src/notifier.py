from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import smtplib
import time
from email.header import Header
from email.mime.text import MIMEText
from typing import Any
from urllib.parse import quote_plus

import aiohttp

logger = logging.getLogger(__name__)


def build_dingtalk_signed_url(webhook_url: str, secret: str, timestamp_ms: int | None = None) -> str:
    """
    生成带 URL 编码签名的钉钉 Webhook URL。
    修复 WeiboLiveAutoRecord 未对 Base64 签名做 quote_plus 导致 '+'/'/' 验签失败的问题。
    """
    if not secret:
        return webhook_url
    ts = str(timestamp_ms if timestamp_ms is not None else round(time.time() * 1000))
    string_to_sign = f"{ts}\n{secret}"
    hmac_code = hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    sign = quote_plus(base64.b64encode(hmac_code).decode("utf-8"))
    sep = "&" if "?" in webhook_url else "?"
    return f"{webhook_url}{sep}timestamp={ts}&sign={sign}"


def build_feishu_payload(content: str, secret: str = "", timestamp_s: int | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": content},
    }
    if secret:
        ts = int(timestamp_s if timestamp_s is not None else time.time())
        string_to_sign = f"{ts}\n{secret}"
        hmac_code = hmac.new(
            string_to_sign.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
        payload["timestamp"] = str(ts)
        payload["sign"] = base64.b64encode(hmac_code).decode("utf-8")
    return payload


def _send_email_sync(
    smtp_server: str,
    smtp_port: int,
    username: str,
    password: str,
    to_addr: str,
    subject: str,
    body: str,
) -> bool:
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = username
    msg["To"] = to_addr
    port = int(smtp_port)
    try:
        if port == 465:
            with smtplib.SMTP_SSL(smtp_server, port, timeout=15) as server:
                server.login(username, password)
                server.sendmail(username, [to_addr], msg.as_string())
        else:
            with smtplib.SMTP(smtp_server, port, timeout=15) as server:
                server.ehlo()
                if port == 587:
                    server.starttls()
                server.login(username, password)
                server.sendmail(username, [to_addr], msg.as_string())
        return True
    except Exception as e:
        logger.warning("邮件通知发送失败: %s", e)
        return False


class Notifier:
    def __init__(self, notify_cfg: dict[str, Any] | None = None) -> None:
        self.cfg = notify_cfg or {}

    async def notify(self, content: str) -> None:
        tasks = []
        ding = self.cfg.get("dingtalk") or {}
        if ding.get("enabled") and ding.get("webhook_url"):
            tasks.append(self._send_dingtalk(ding["webhook_url"], ding.get("secret", ""), content))
        feishu = self.cfg.get("feishu") or {}
        if feishu.get("enabled") and feishu.get("webhook_url"):
            tasks.append(self._send_feishu(feishu["webhook_url"], feishu.get("secret", ""), content))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def notify_email(self, subject: str, body: str) -> None:
        email_cfg = self.cfg.get("email") or {}
        if not email_cfg.get("enabled"):
            return
        await asyncio.to_thread(
            _send_email_sync,
            email_cfg["smtp_server"],
            email_cfg["smtp_port"],
            email_cfg["username"],
            email_cfg["password"],
            email_cfg["to_addr"],
            subject,
            body,
        )

    async def _send_dingtalk(self, webhook_url: str, secret: str, content: str) -> None:
        url = build_dingtalk_signed_url(webhook_url, secret)
        payload = {"msgtype": "text", "text": {"content": content}}
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=payload) as resp:
                    if resp.status != 200:
                        logger.warning("钉钉通知 HTTP %s", resp.status)
        except Exception as e:
            logger.warning("钉钉通知失败: %s", e)

    async def _send_feishu(self, webhook_url: str, secret: str, content: str) -> None:
        payload = build_feishu_payload(content, secret)
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(webhook_url, json=payload) as resp:
                    if resp.status != 200:
                        logger.warning("飞书通知 HTTP %s", resp.status)
        except Exception as e:
            logger.warning("飞书通知失败: %s", e)
