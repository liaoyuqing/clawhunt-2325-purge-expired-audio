"""AC2：删除后对象存储中原始文件、WAV 与切块文件均不存在（MinIO 集成测试）。

用真实 MinIO 服务：先上传三个副本，逐个 HEAD 确认存在；
跑完清理后再逐个 HEAD，确认全部 404 不存在，并核对桶内对象列表为空。
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from app.models import AudioFile
from app.purge import run_purge

pytestmark = [pytest.mark.pg, pytest.mark.minio]

TODAY = dt.date(2026, 12, 7)


def _head(storage, key: str) -> int:
    """返回 HTTP 状态码：200 存在，404 不存在。"""
    try:
        storage._client.head_object(Bucket=storage.bucket, Key=key)
        return 200
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code in ("404", "NoSuchKey", "NotFound"):
            return 404
        raise


def test_all_three_object_copies_gone_after_purge(session, factory, storage):
    """三个副本删除后在 MinIO 中均不存在。"""
    p = factory.make_project()
    audio = factory.make_audio(p, retention_until=dt.date(2026, 6, 1))
    files = factory.upload_files(audio)
    roles = [f.file_role for f in files]
    assert roles == ["original", "preprocessed_wav", "chunk"]

    # 前置确认：三个副本都真实存在于 MinIO
    for f in files:
        assert _head(storage, f.storage_key) == 200

    run_purge(session, storage, run_date=dt.date(2026, 6, 2))

    # 后置确认：三个副本都不存在
    for f in files:
        assert _head(storage, f.storage_key) == 404
        assert storage.exists(f.storage_key) is False

    # 桶内该音频前缀下已无任何对象
    prefix = f"ip/{p.org_id}/{audio.id}/"
    resp = storage._client.list_objects_v2(Bucket=storage.bucket, Prefix=prefix)
    assert resp.get("KeyCount", 0) == 0


def test_transcript_survives_object_deletion(session, factory, storage):
    """对象被删后转写稿仍可读，播放原音自动失效。"""
    from app.purge import plan_audios

    p = factory.make_project()
    audio = factory.make_audio(p, retention_until=dt.date(2026, 6, 1))
    files = factory.upload_files(audio)
    t = factory.transcript(audio)
    run_purge(session, storage, run_date=dt.date(2026, 6, 2))

    live = list(
        session.execute(
            select(AudioFile).where(
                AudioFile.audio_id == audio.id,
                AudioFile.storage_deleted_at.is_(None),
            )
        ).scalars()
    )
    assert live == []  # 播放原音失效
    session.expire_all()
    assert session.get(type(t), t.id) is not None
    assert session.get(type(t), t.id).deleted_at is None
