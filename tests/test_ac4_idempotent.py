"""AC4：同一天重复执行任务不报错，审计记录不重复。

同时验证：
- 第二次执行返回零删除、不抛异常
- ip_audit_logs 中同一 (audio_id, action, purge_date) 只有一条
- 审计只含文件数与字节数，不含任何内容字段
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import func, select

from app.models import AuditLog, AudioFile
from app.purge import run_purge

pytestmark = [pytest.mark.pg, pytest.mark.minio]

TODAY = dt.date(2026, 12, 7)


def _audit_count(session, audio_id, run_date) -> int:
    stmt = select(func.count()).select_from(AuditLog).where(
        AuditLog.audio_id == audio_id,
        AuditLog.action == "purge_audio",
        AuditLog.purge_date == run_date,
        AuditLog.deleted_at.is_(None),
    )
    return int(session.execute(stmt).scalar_one())


def test_same_day_rerun_is_idempotent(session, factory, storage):
    """同一天重复执行：不报错、审计不重复、字节数不累加。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2027, 1, 1))
    files = factory.upload_files(audio)
    run_date = dt.date(2026, 6, 2)

    first = run_purge(session, storage, run_date=run_date)
    assert first.purged_audios == 1
    assert first.deleted_files == 3
    first_bytes = first.deleted_bytes
    assert first_bytes > 0
    assert _audit_count(session, audio.id, run_date) == 1

    # 第二次：不抛异常，零删除
    second = run_purge(session, storage, run_date=run_date)
    assert second.purged_audios == 0
    assert second.deleted_files == 0
    assert second.deleted_bytes == 0
    assert second.skipped_already_purged == 1
    assert _audit_count(session, audio.id, run_date) == 1

    # 第三次：仍然稳定
    third = run_purge(session, storage, run_date=run_date)
    assert third.deleted_files == 0
    assert _audit_count(session, audio.id, run_date) == 1

    # 审计内容：一条，文件数 3，字节数与首次一致
    rows = list(
        session.execute(
            select(AuditLog).where(AuditLog.audio_id == audio.id, AuditLog.purge_date == run_date)
        ).scalars()
    )
    assert len(rows) == 1
    audit = rows[0]
    assert audit.file_count == 3
    assert audit.total_bytes == first_bytes
    assert audit.purge_reason == "consent_expired"

    # 审计表不含内容字段
    assert not hasattr(audit, "body")
    assert not hasattr(audit, "content")
    assert not hasattr(audit, "transcript")

    # 对象存储仍是空的
    for f in files:
        assert storage.exists(f.storage_key) is False


def test_audit_unique_constraint_blocks_duplicate(session, factory, storage):
    """数据库层兜底：唯一约束阻止同一天重复写审计。"""
    from sqlalchemy.exc import IntegrityError

    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2027, 1, 1))
    factory.upload_files(audio)
    run_date = dt.date(2026, 6, 2)
    run_purge(session, storage, run_date=run_date)

    dup = AuditLog(
        org_id=p.org_id,
        site_id=p.site_id,
        project_id=audio.project_id,
        audio_id=audio.id,
        action="purge_audio",
        purge_date=run_date,
        file_count=99,
        total_bytes=999,
        purge_reason="retention",
        created_by="tester",
    )
    session.add(dup)
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()
    assert _audit_count(session, audio.id, run_date) == 1


def test_rerun_after_new_file_written_still_does_not_duplicate_audit(
    session, factory, storage
):
    """清理后又补写了新文件：再跑会删除新文件，但当天审计仍只有一条（不重复记）。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2027, 1, 1))
    factory.upload_files(audio)
    run_date = dt.date(2026, 6, 2)
    run_purge(session, storage, run_date=run_date)
    assert _audit_count(session, audio.id, run_date) == 1

    # 业务侧又补了一个文件（同一天）
    late = factory.upload_files(audio)
    second = run_purge(session, storage, run_date=run_date)
    assert second.deleted_files == 3
    for f in late:
        assert storage.exists(f.storage_key) is False
    # 审计仍只有一条，不重复记
    assert _audit_count(session, audio.id, run_date) == 1
