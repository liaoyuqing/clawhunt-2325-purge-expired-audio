"""对象存储访问层（S3 兼容，MinIO）。

只依赖 boto3；所有凭据来自环境变量，不落盘、不进日志。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from app.config import settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeleteResult:
    """删除结果：只回计数与字节数，不含任何内容。"""

    deleted_count: int = 0
    deleted_bytes: int = 0
    missing_count: int = 0


class ObjectStorage:
    """MinIO / S3 兼容对象存储客户端。"""

    def __init__(self) -> None:
        self.bucket = settings.s3_bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url or None,
            aws_access_key_id=settings.s3_access_key_id or None,
            aws_secret_access_key=settings.s3_secret_access_key or None,
            region_name=settings.s3_region,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )

    def ensure_bucket(self) -> None:
        """确保桶存在（幂等）。"""
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except ClientError:
            self._client.create_bucket(Bucket=self.bucket)
            log.info("bucket created: %s", self.bucket)

    def put_bytes(self, key: str, data: bytes) -> int:
        """上传并返回字节数。"""
        self._client.put_object(Bucket=self.bucket, Key=key, Body=data)
        return len(data)

    def exists(self, key: str) -> bool:
        """对象是否存在。"""
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError:
            return False

    def delete(self, key: str, size_bytes: int) -> tuple[bool, int]:
        """删除单个对象，返回 (是否真的删除, 释放字节数)。

        对象已不存在时返回 (False, 0)，调用方据此保证幂等。
        """
        try:
            self._client.delete_object(Bucket=self.bucket, Key=key)
            return True, size_bytes
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "404", "NoSuchBucket"):
                return False, 0
            raise

    def purge_keys(self, items: list[tuple[str, int]]) -> DeleteResult:
        """批量删除 (key, size_bytes)，返回计数与字节数。"""
        deleted = 0
        freed = 0
        missing = 0
        for key, size in items:
            ok, n = self.delete(key, size)
            if ok:
                deleted += 1
                freed += n
            else:
                missing += 1
        return DeleteResult(deleted_count=deleted, deleted_bytes=freed, missing_count=missing)
