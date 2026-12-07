"""AC3：延长保留期超过授权有效期返回 422（有测试）。

同时覆盖领域层（ExtensionBeyondConsentError）与接口层（HTTP 422）。
"""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import Audio
from app.purge import ExtensionBeyondConsentError, earliest_consent_until, extend_retention

pytestmark = [pytest.mark.pg]

TODAY = dt.date(2026, 12, 7)


def test_domain_layer_raises_when_beyond_consent(session, factory):
    """领域层：超出授权有效期抛 ExtensionBeyondConsentError。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2026, 5, 1))

    with pytest.raises(ExtensionBeyondConsentError) as exc:
        extend_retention(session, audio.id, dt.date(2026, 6, 2))
    assert exc.value.requested == dt.date(2026, 6, 2)
    assert exc.value.consent_until == dt.date(2026, 6, 1)

    # 未被修改
    session.expire_all()
    assert session.get(Audio, audio.id).retention_until == dt.date(2026, 5, 1)


def test_domain_layer_allows_within_consent(session, factory):
    """不超过授权有效期时允许延期。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2026, 5, 1))
    extend_retention(session, audio.id, dt.date(2026, 6, 1))
    session.expire_all()
    assert session.get(Audio, audio.id).retention_until == dt.date(2026, 6, 1)


def test_api_returns_422(session, factory, monkeypatch):
    """接口层：POST /ip/audios/{id}/retention/extend 超出授权返回 HTTP 422。"""
    from app import api as api_mod
    from app.db import get_session

    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2026, 5, 1))

    def _override():
        return session

    app = api_mod.app
    app.dependency_overrides[get_session] = _override
    try:
        with TestClient(app) as client:
            resp = client.post(
                f"/ip/audios/{audio.id}/retention/extend",
                json={"retention_until": "2026-06-02"},
            )
            assert resp.status_code == 422
            body = resp.json()
            assert body["detail"]["requested_retention_until"] == "2026-06-02"
            assert body["detail"]["consent_valid_until"] == "2026-06-01"

            # 边界：恰好等于授权有效期，允许
            resp2 = client.post(
                f"/ip/audios/{audio.id}/retention/extend",
                json={"retention_until": "2026-06-01"},
            )
            assert resp2.status_code == 200
            assert resp2.json()["retention_until"] == "2026-06-01"
            assert resp2.json()["effective_until"] == "2026-06-01"
    finally:
        app.dependency_overrides.clear()


def test_api_allows_when_no_consent(session, factory, monkeypatch):
    """没有授权记录时，延期只受保留期本身约束（不误报 422）。"""
    from app import api as api_mod
    from app.db import get_session

    p = factory.make_project()
    audio = factory.make_audio(p, retention_until=dt.date(2026, 5, 1))

    def _override():
        return session

    app = api_mod.app
    app.dependency_overrides[get_session] = _override
    try:
        with TestClient(app) as client:
            resp = client.post(
                f"/ip/audios/{audio.id}/retention/extend",
                json={"retention_until": "2026-09-01"},
            )
            assert resp.status_code == 200
            assert resp.json()["consent_valid_until"] is None
            assert resp.json()["effective_until"] == "2026-09-01"
    finally:
        app.dependency_overrides.clear()
