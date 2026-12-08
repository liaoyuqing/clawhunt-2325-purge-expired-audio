"""AC4：同一天重复执行任务不报错，审计记录不重复。

同时验证：
- 第二次执行返回零删除、不抛异常
- ip_audit_logs 中同一 (audio_id, action, purge_date) 只有一条
- 同日补删（两次之间补写新文件）时审计行的 file_count / total_bytes 是两轮之和
- 审计只含文件数与字节数，不含任何内容字段
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import func, select

from app.models import AuditLog, AudioFile
from app.purge import (
    AUDIT_CREATED,
    AUDIT_SKIPPED,
    AUDIT_UPDATED,
    run_purge,
    write_audit,
)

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


def _audit_row(session, audio_id, run_date) -> AuditLog:
    rows = list(
        session.execute(
            select(AuditLog).where(
                AuditLog.audio_id == audio_id, AuditLog.purge_date == run_date
            )
        ).scalars()
    )
    assert len(rows) == 1
    return rows[0]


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
    assert first.audits_created == 1
    assert _audit_count(session, audio.id, run_date) == 1

    # 第二次：不抛异常，零删除
    second = run_purge(session, storage, run_date=run_date)
    assert second.purged_audios == 0
    assert second.deleted_files == 0
    assert second.deleted_bytes == 0
    assert second.skipped_already_purged == 1
    assert second.audits_skipped == 1
    assert second.audits_updated == 0
    assert _audit_count(session, audio.id, run_date) == 1

    # 第三次：仍然稳定
    third = run_purge(session, storage, run_date=run_date)
    assert third.deleted_files == 0
    assert _audit_count(session, audio.id, run_date) == 1

    # 审计内容：一条，文件数 3，字节数与首次一致（没有新删除 -> 数字不变）
    audit = _audit_row(session, audio.id, run_date)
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
    """数据库层兜底：唯一约束阻止同一天重复写审计行。"""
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


def test_same_day_refill_accumulates_into_same_audit_row(session, factory, storage):
    """同日补删：两次之间补写新文件 -> 审计仍 1 行，file_count / total_bytes 是两轮之和。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2027, 1, 1))
    factory.upload_files(audio)
    run_date = dt.date(2026, 6, 2)

    first = run_purge(session, storage, run_date=run_date)
    assert first.deleted_files == 3
    assert first.audits_created == 1
    first_bytes = first.deleted_bytes
    assert _audit_count(session, audio.id, run_date) == 1
    row = _audit_row(session, audio.id, run_date)
    assert row.file_count == 3
    assert row.total_bytes == first_bytes

    # 业务侧又补写了新文件（同一天、同一个音频）
    late = factory.upload_files(audio)
    late_bytes = sum(f.size_bytes for f in late)

    second = run_purge(session, storage, run_date=run_date)
    assert second.deleted_files == 3
    assert second.deleted_bytes == late_bytes
    assert second.audits_updated == 1
    assert second.audits_created == 0

    # 仍然只有一行，且数字是两轮之和（不是静默丢弃）
    assert _audit_count(session, audio.id, run_date) == 1
    row = _audit_row(session, audio.id, run_date)
    assert row.file_count == 6, f"两轮之和应为 6，实际 {row.file_count}"
    assert row.total_bytes == first_bytes + late_bytes

    # 新文件确实被删了
    for f in late:
        assert storage.exists(f.storage_key) is False

    # 再跑一次（没有新文件）：数字不变，仍 1 行
    third = run_purge(session, storage, run_date=run_date)
    assert third.deleted_files == 0
    assert third.audits_skipped == 1
    assert third.audits_updated == 0
    assert _audit_count(session, audio.id, run_date) == 1
    row = _audit_row(session, audio.id, run_date)
    assert row.file_count == 6
    assert row.total_bytes == first_bytes + late_bytes


def test_write_audit_returns_three_states(session, factory, storage):
    """write_audit 的返回值区分 created / updated / skipped。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2027, 1, 1))
    factory.upload_files(audio)
    run_date = dt.date(2026, 6, 2)

    # 第一次：created
    assert write_audit(session, audio, run_date, "retention", 2, 100) == AUDIT_CREATED
    session.commit()

    # 第二次有删除：updated（累加到同一行）
    assert write_audit(session, audio, run_date, "retention", 3, 200) == AUDIT_UPDATED
    session.commit()
    row = _audit_row(session, audio.id, run_date)
    assert row.file_count == 5
    assert row.total_bytes == 300

    # 第三次没有删除：skipped（什么都不做）
    assert write_audit(session, audio, run_date, "retention", 0, 0) == AUDIT_SKIPPED
    session.commit()
    row = _audit_row(session, audio.id, run_date)
    assert row.file_count == 5
    assert row.total_bytes == 300
    assert _audit_count(session, audio.id, run_date) == 1
