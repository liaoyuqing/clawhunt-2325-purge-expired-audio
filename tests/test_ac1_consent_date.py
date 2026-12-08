"""AC1：授权 valid_until 早于 retention_until 时，按授权日期删除。

判据：
- 有效截止日 = min(retention_until, 项目内嘉宾授权最早 valid_until)
- 授权早于保留期时 purge_reason = consent_expired
- 到期后对象存储中原始文件 / 预处理 WAV / 切块文件均被删除
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import select

from app.models import AudioFile, AuditLog
from app.purge import (
    REASON_CONSENT_EXPIRED,
    REASON_RETENTION,
    effective_until,
    earliest_consent_until,
    plan_audios,
    run_purge,
)

pytestmark = [pytest.mark.pg, pytest.mark.minio]

TODAY = dt.date(2026, 12, 7)


def test_effective_until_is_min_of_retention_and_earliest_consent(session, factory):
    """纯逻辑：min(保留期, 最早授权)。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1), code="GUEST-A")
    factory.consent(p, dt.date(2026, 9, 30), code="GUEST-B")
    consent_until = earliest_consent_until(session, p.id)
    assert consent_until == dt.date(2026, 6, 1)
    assert effective_until(dt.date(2027, 1, 1), consent_until) == dt.date(2026, 6, 1)
    # 保留期早于授权时取保留期
    assert effective_until(dt.date(2026, 5, 1), consent_until) == dt.date(2026, 5, 1)


def test_purged_by_consent_date_not_retention_date(session, factory, storage):
    """授权 2026-06-01 早于保留期 2027-01-01：在 2026-06-02 即应清理。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1), code="GUEST-A")
    audio = factory.make_audio(p, retention_until=dt.date(2027, 1, 1))
    files = factory.upload_files(audio)
    factory.transcript(audio)
    factory.output(audio)

    # 保留期内但已超授权日期：已到期
    run_date = dt.date(2026, 6, 2)
    plans = {pl.audio_id: pl for pl in plan_audios(session, run_date)}
    plan = plans[str(audio.id)]
    assert plan.retention_until == dt.date(2027, 1, 1)
    assert plan.consent_until == dt.date(2026, 6, 1)
    assert plan.effective_until == dt.date(2026, 6, 1)
    assert plan.expired is True
    assert plan.purge_reason == REASON_CONSENT_EXPIRED

    report = run_purge(session, storage, run_date=run_date)
    assert report.purged_audios == 1
    assert report.deleted_files == 3
    assert report.deleted_bytes > 0

    # 三个副本在对象存储中都不存在
    for f in files:
        assert storage.exists(f.storage_key) is False

    # ip_audio_files 写了 storage_deleted_at 与 purge_reason，并软删除
    rows = list(session.execute(select(AudioFile).where(AudioFile.audio_id == audio.id)).scalars())
    assert len(rows) == 3
    for row in rows:
        assert row.storage_deleted_at is not None
        assert row.purge_reason == REASON_CONSENT_EXPIRED
        assert row.deleted_at is not None
        # 元数据保留
        assert row.storage_key
        assert row.size_bytes > 0
        assert row.bucket


def test_retention_only_case_uses_retention_reason(session, factory, storage):
    """无授权或授权晚于保留期时，保留期到期按 retention 清理。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2027, 6, 1), code="GUEST-LATE")
    audio = factory.make_audio(p, retention_until=dt.date(2026, 6, 1))
    files = factory.upload_files(audio)

    run_date = dt.date(2026, 6, 2)
    plans = {pl.audio_id: pl for pl in plan_audios(session, run_date)}
    plan = plans[str(audio.id)]
    assert plan.effective_until == dt.date(2026, 6, 1)
    assert plan.purge_reason == REASON_RETENTION

    run_purge(session, storage, run_date=run_date)
    for f in files:
        assert storage.exists(f.storage_key) is False
    rows = list(session.execute(select(AudioFile).where(AudioFile.audio_id == audio.id)).scalars())
    assert all(r.purge_reason == REASON_RETENTION for r in rows)


def test_transcript_and_output_are_kept(session, factory, storage):
    """转写稿与已审核产出不随音频删除。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2027, 1, 1))
    factory.upload_files(audio)
    t = factory.transcript(audio, body="示例转写稿正文")
    o = factory.output(audio)

    run_purge(session, storage, run_date=dt.date(2026, 6, 2))
    session.expire_all()
    assert session.get(type(t), t.id).deleted_at is None
    assert session.get(type(o), o.id).deleted_at is None
    assert session.get(type(t), t.id).body == "示例转写稿正文"
