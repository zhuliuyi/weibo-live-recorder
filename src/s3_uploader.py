from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)


def _build_s3_client(s3_cfg: dict[str, Any]):
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config

    conf_kwargs: dict[str, Any] = {
        "s3": {"addressing_style": s3_cfg.get("addressing_style", "auto")},
        "retries": {"max_attempts": 5, "mode": "standard"},
    }
    sig = s3_cfg.get("signature_version", "s3v4")
    conf_kwargs["signature_version"] = UNSIGNED if sig == "unsigned" else sig
    user_agent = s3_cfg.get("custom_user_agent", "")
    if user_agent:
        conf_kwargs["user_agent"] = user_agent

    return boto3.client(
        "s3",
        endpoint_url=s3_cfg["endpoint_url"],
        aws_access_key_id=s3_cfg.get("aws_access_key_id"),
        aws_secret_access_key=s3_cfg.get("aws_secret_access_key"),
        region_name=s3_cfg.get("region_name") or None,
        config=Config(**conf_kwargs),
    )


def _object_key(file_path: Path, s3_cfg: dict[str, Any]) -> str:
    prefix = (s3_cfg.get("path_prefix") or "").strip("/")
    name = file_path.name.replace("[", "【").replace("]", "】")
    return f"{prefix}/{name}" if prefix else name


def _multipart_upload_sync(file_path: Path, s3_cfg: dict[str, Any], key: str) -> tuple[bool, str]:
    from boto3.s3.transfer import TransferConfig

    s3 = _build_s3_client(s3_cfg)
    bucket = s3_cfg["bucket_name"]
    transfer_cfg = TransferConfig(
        multipart_threshold=16 * 1024 * 1024,
        multipart_chunksize=16 * 1024 * 1024,
        max_concurrency=4,
    )
    s3.upload_file(str(file_path), bucket, key, Config=transfer_cfg)
    return True, key


def _presign_put_sync(s3_cfg: dict[str, Any], key: str) -> str:
    s3 = _build_s3_client(s3_cfg)
    return s3.generate_presigned_url(
        "put_object",
        Params={"Bucket": s3_cfg["bucket_name"], "Key": key},
        ExpiresIn=3600,
        HttpMethod="PUT",
    )


async def upload_file_if_enabled(file_path: Path, s3_cfg: dict[str, Any]) -> bool:
    """
    上传录制/回放文件到 S3 兼容对象存储：
    - 默认走 boto3 Multipart Upload（支持大文件、自动重试）
    - 如遇不支持 aws-chunked 的兼容服务，可设置 use_presigned_put: true
    - 上传成功且开启 delete_after_upload 时，一并清理同名 .log 文件
    """
    if not s3_cfg.get("enabled"):
        return False
    if not file_path.exists():
        return False

    key = _object_key(file_path, s3_cfg)
    try:
        if s3_cfg.get("use_presigned_put"):
            presigned_url = await asyncio.to_thread(_presign_put_sync, s3_cfg, key)
            headers = {"Content-Length": str(file_path.stat().st_size)}
            if s3_cfg.get("custom_user_agent"):
                headers["User-Agent"] = s3_cfg["custom_user_agent"]
            timeout = aiohttp.ClientTimeout(total=3600)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                with open(file_path, "rb") as f:
                    async with session.put(presigned_url, data=f, headers=headers) as resp:
                        if resp.status not in (200, 201, 204):
                            text = await resp.text(errors="ignore")
                            logger.error("S3 预签名上传失败 HTTP %s: %s", resp.status, text[:200])
                            return False
        else:
            await asyncio.to_thread(_multipart_upload_sync, file_path, s3_cfg, key)

        logger.info("S3 上传成功: %s", key)
        if s3_cfg.get("delete_after_upload"):
            file_path.unlink(missing_ok=True)
            log_file = file_path.with_suffix(file_path.suffix + ".log")
            log_file.unlink(missing_ok=True)
            logger.info("已清理本地文件: %s", file_path)
        return True
    except ImportError:
        logger.error("未安装 boto3，无法上传 S3")
        return False
    except Exception as e:
        logger.error("S3 上传异常 (%s): %s", file_path.name, e)
        return False
