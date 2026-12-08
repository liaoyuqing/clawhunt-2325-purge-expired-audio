"""到期前 7 天提醒（ip_notices）与工作台可用性判断接口。"""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.models import Notice
from app.purge import NOTICE_TYPE_AUDIO_EXPIRY, run_purge

pytestmark = [pytest.mark.pg, pytest.mark.minio]

TODAY = dt.date(2026, 12, 7)


def _notice_count(session, project_id, notice_type, due_date) -> int:
    stmt = select(func.count()).select_from(Notice).where(
        Notice.project_id == project_id,
        Notice.notice_type == notice_type,
        Notice.due_date == due_date,
        Notice.deleted_at.is_(None),
    )
    return int(session.execute(stmt).scalar_one())


def test_notice_created_seven_days_before_expiry(session, factory, storage):
    """到期前 7 天生成提醒。"""
    today = dt.date(2026, 12, 1)
    p = factory.make_project()
    audio = factory.make_audio(p, retention_until=dt.date(2026, 12, 8))  # 距今 7 天
    factory.upload_files(audio)

    report = run_purge(session, storage, run_date=today, notice_days=7, today=today)
    assert report.notices_created == 1
    assert _notice_count(session, p.id, NOTICE_TYPE_AUDIO_EXPIRY, dt.date(2026, 12, 8)) == 1

    rows = list(session.execute(select(Notice).where(Notice.project_id == p.id)).scalars())
    assert len(rows) == 1
    n = rows[0]
    assert n.notice_type == NOTICE_TYPE_AUDIO_EXPIRY
    assert n.due_date == dt.date(2026, 12, 8)
    assert n.status == "open"
    assert n.message


def test_notice_not_created_outside_window(session, factory, storage):
    """距到期超过 7 天不生成提醒。"""
    today = dt.date(2026, 11, 1)
    p = factory.make_project()
    audio = factory.make_audio(p, retention_until=dt.date(2026, 12, 8))
    factory.upload_files(audio)

    report = run_purge(session, storage, run_date=today, notice_days=7, today=today)
    assert report.notices_created == 0
    assert _notice_count(session, p.id, NOTICE_TYPE_AUDIO_EXPIRY, dt.date(2026, 12, 8)) == 0


def test_notice_not_created_after_expiry(session, factory, storage):
    """已过期后不再补写提醒（过期走清理路径）。"""
    today = dt.date(2026, 12, 20)
    p = factory.make_project()
    audio = factory.make_audio(p, retention_until=dt.date(2026, 12, 8))
    factory.upload_files(audio)

    report = run_purge(session, storage, run_date=today, notice_days=7, today=today)
    assert report.notices_created == 0


def test_notice_is_unique_per_project_type_due_date(session, factory, storage):
    """同项目同类型同到期日只生成一条提醒。"""
    today = dt.date(2026, 12, 1)
    p = factory.make_project()
    a1 = factory.make_audio(p, retention_until=dt.date(2026, 12, 8), title="录音一")
    a2 = factory.make_audio(p, retention_until=dt.date(2026, 12, 8), title="录音二")
    factory.upload_files(a1)
    factory.upload_files(a2)

    run_purge(session, storage, run_date=today, notice_days=7, today=today)
    run_purge(session, storage, run_date=today, notice_days=7, today=today)
    assert _notice_count(session, p.id, NOTICE_TYPE_AUDIO_EXPIRY, dt.date(2026, 12, 8)) == 1


def test_notices_listing_api(session, factory, storage):
    """工作台提醒列表接口可读。"""
    from app import api as api_mod
    from app.db import get_session

    today = dt.date(2026, 12, 1)
    p = factory.make_project()
    audio = factory.make_audio(p, retention_until=dt.date(2026, 12, 8))
    factory.upload_files(audio)
    run_purge(session, storage, run_date=today, notice_days=7, today=today)

    def _override():
        return session

    app = api_mod.app
    app.dependency_overrides[get_session] = _override
    try:
        with TestClient(app) as client:
            resp = client.get(f"/ip/projects/{p.id}/notices")
            assert resp.status_code == 200
            body = resp.json()
            assert len(body) == 1
            assert body[0]["notice_type"] == NOTICE_TYPE_AUDIO_EXPIRY
            assert body[0]["due_date"] == "2026-12-08"
    finally:
        app.dependency_overrides.clear()


def test_playback_endpoint_reports_unavailable_after_purge(session, factory, storage):
    """工作台「播放原音」可用性判断接口：清理后自动失效。"""
    from app import api as api_mod
    from app.db import get_session

    p = factory.make_project()
    audio = factory.make_audio(p, retention_until=dt.date(2026, 6, 1))
    factory.upload_files(audio)

    def _override():
        return session

    app = api_mod.app
    app.dependency_overrides[get_session] = _override
    try:
        with TestClient(app) as client:
            before = client.get(f"/ip/audios/{audio.id}/playback")
            assert before.status_code == 200
            assert before.json()["playable"] is True

            run_purge(session, storage, run_date=dt.date(2026, 6, 2))

            after = client.get(f"/ip/audios/{audio.id}/playback")
            assert after.status_code == 200
            assert after.json()["playable"] is False
            assert after.json()["reason"] == "retention"
    finally:
        app.dependency_overrides.clear()


def test_retention_plan_endpoint(session, factory):
    """有效截止日查询接口。"""
    from app import api as api_mod
    from app.db import get_session

    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2027, 1, 1))

    def _override():
        return session

    app = api_mod.app
    app.dependency_overrides[get_session] = _override
    try:
        with TestClient(app) as client:
            resp = client.get(f"/ip/audios/{audio.id}/retention")
            assert resp.status_code == 200
            body = resp.json()
            assert body["retention_until"] == "2027-01-01"
            assert body["consent_valid_until"] == "2026-06-01"
            assert body["effective_until"] == "2026-06-01"
    finally:
        app.dependency_overrides.clear()
