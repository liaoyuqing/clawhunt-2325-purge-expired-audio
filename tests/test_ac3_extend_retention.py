"""AC3：延长保留期超过授权有效期返回 422（有测试）。

同时覆盖领域层（ExtensionBeyondConsentError）与接口层（HTTP 422），
以及本单范围第 5 条要求的「谁能延期」权限校验（非主管 403、库不变）。
"""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import Audio
from app.purge import (
    ExtensionBeyondConsentError,
    PermissionDeniedError,
    earliest_consent_until,
    extend_retention,
)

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


# ---------------------------------------------------------------------------
# 权限：主管可延期 / 非主管 403 且库里不变
# ---------------------------------------------------------------------------


def _client(session):
    from app import api as api_mod
    from app.db import get_session

    app = api_mod.app
    app.dependency_overrides[get_session] = lambda: session
    return app, TestClient(app)


def test_supervisor_can_extend(session, factory):
    """主管延期成功：HTTP 200，库里的 retention_until 实际改到新日期。"""
    from app.config import settings

    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2026, 5, 1))

    app, client = _client(session)
    try:
        with client:
            resp = client.post(
                f"/ip/audios/{audio.id}/retention/extend",
                json={"retention_until": "2026-06-01"},
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["retention_until"] == "2026-06-01"
        assert resp.json()["consent_valid_until"] == "2026-06-01"
        assert resp.json()["effective_until"] == "2026-06-01"
    finally:
        app.dependency_overrides.clear()

    # stub 模式默认角色就是主管，且库已落库
    assert settings.ip_actor_stub_role.lower() == "supervisor"
    session.expire_all()
    assert session.get(Audio, audio.id).retention_until == dt.date(2026, 6, 1)


def test_non_supervisor_gets_403_and_row_unchanged(session, factory, monkeypatch):
    """非主管调用延期接口返回 403，且库里 retention_until 保持原值。"""
    from app.config import settings

    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2026, 5, 1))

    # 把 stub 角色切成普通运营
    monkeypatch.setattr(settings, "ip_actor_stub_role", "operator")

    app, client = _client(session)
    try:
        with client:
            resp = client.post(
                f"/ip/audios/{audio.id}/retention/extend",
                json={"retention_until": "2026-06-01"},
            )
        assert resp.status_code == 403, resp.text
        detail = resp.json()["detail"]
        assert detail["role"] == "operator"
        assert detail["required_role"] == "supervisor"
        assert detail["message"]

        # 越权请求也不能借道 422 分支：请求值合法但角色不够，依然 403
        over = client.post(
            f"/ip/audios/{audio.id}/retention/extend",
            json={"retention_until": "2026-12-31"},
        )
        assert over.status_code == 403
    finally:
        app.dependency_overrides.clear()

    session.expire_all()
    assert session.get(Audio, audio.id).retention_until == dt.date(2026, 5, 1)


@pytest.mark.parametrize("role", ["", "  ", "OPERATOR", "viewer", "admin-x"])
def test_role_check_is_explicit_and_case_insensitive(session, factory, role):
    """角色判定：只有 supervisor（大小写不敏感）放行，其余任何值都拒绝。"""
    p = factory.make_project()
    factory.consent(p, dt.date(2026, 6, 1))
    audio = factory.make_audio(p, retention_until=dt.date(2026, 5, 1))

    with pytest.raises(PermissionDeniedError):
        extend_retention(session, audio.id, dt.date(2026, 6, 1), role=role)
    session.expire_all()
    assert session.get(Audio, audio.id).retention_until == dt.date(2026, 5, 1)

    # 大小写不敏感：SUPERVISOR 也放行
    extend_retention(session, audio.id, dt.date(2026, 6, 1), role="  SuperVisor ")
    session.expire_all()
    assert session.get(Audio, audio.id).retention_until == dt.date(2026, 6, 1)
