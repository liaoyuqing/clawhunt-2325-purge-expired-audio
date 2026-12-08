"""FastAPI 接口层。

对接点说明：
- 身份与权限：默认使用内置 stub（IP_AUTH_MODE=stub），
  真实部署时切换到 IP_AUTH_MODE=header，由平台 IAM 工单在请求头注入调用者标识。
- 定时任务：提供 POST /ip/tasks/purge-expired-audio 供调度器（cron / Airflow）每日调用；
  同时提供 python -m app.cli purge 本地演示入口。
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_session
from app.models import Audio, AudioFile, Notice, Transcript
from app.purge import (
    ExtensionBeyondConsentError,
    PermissionDeniedError,
    NOTICE_TYPE_AUDIO_EXPIRY,
    earliest_consent_until,
    effective_until,
    extend_retention,
    require_supervisor,
    run_purge,
)
from app.storage import ObjectStorage

log = logging.getLogger(__name__)

app = FastAPI(
    title="IP 原始录音保留期到期自动清理",
    version="1.0.0",
    description="ip.purge_expired_audio —— 每日定时清理到期原始录音",
)


Caller = tuple[str, str]  # (actor_id, role)


def current_actor(
    x_actor_id: str | None = Header(default=None),
    x_actor_role: str | None = Header(default=None),
) -> Caller:
    """解析调用者标识与角色，返回 (actor_id, role)。

    stub 模式：取配置里的固定标识与固定角色（IP_ACTOR_STUB_ID / IP_ACTOR_STUB_ROLE）。
    header 模式：等待平台 IAM 工单注入 X-Actor-Id 与 X-Actor-Role，缺任意一个都拒绝。
    角色由这里统一解析，业务接口再用 require_supervisor 判定能否执行敏感操作。
    """
    if settings.ip_auth_mode == "header":
        if not x_actor_id:
            raise HTTPException(status_code=401, detail="缺少调用者标识")
        if not x_actor_role:
            raise HTTPException(status_code=401, detail="缺少调用者角色")
        return x_actor_id, x_actor_role.strip().lower()
    return settings.ip_actor_stub_id, settings.ip_actor_stub_role.strip().lower()


class ExtendRequest(BaseModel):
    retention_until: dt.date = Field(description="新的保留期截止日")


class ExtendResponse(BaseModel):
    audio_id: str
    retention_until: dt.date
    consent_valid_until: dt.date | None = None
    effective_until: dt.date


class NoticeOut(BaseModel):
    id: str
    project_id: str
    notice_type: str
    due_date: dt.date
    status: str
    message: str


class PlaybackOut(BaseModel):
    audio_id: str
    playable: bool
    reason: str


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "task": "ip.purge_expired_audio"}


@app.post("/ip/tasks/purge-expired-audio")
def trigger_purge(
    run_date: dt.date | None = None,
    notice_days: int | None = None,
    caller: Caller = Depends(current_actor),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """每日定时任务入口：清理到期原始录音。幂等，可重复调用。"""
    storage = ObjectStorage()
    report = run_purge(
        session,
        storage,
        run_date=run_date,
        notice_days=notice_days if notice_days is not None else settings.ip_notice_days,
        actor=caller[0],
    )
    return report.as_dict()


@app.get("/ip/audios/{audio_id}/playback")
def playback_status(
    audio_id: str,
    session: Session = Depends(get_session),
) -> PlaybackOut:
    """工作台「播放原音」可用性：音频被清理后自动失效。"""
    audio = session.get(Audio, audio_id)
    if audio is None:
        raise HTTPException(status_code=404, detail="audio not found")
    stmt = select(AudioFile).where(
        AudioFile.audio_id == audio.id,
        AudioFile.deleted_at.is_(None),
        AudioFile.storage_deleted_at.is_(None),
    )
    live = list(session.execute(stmt).scalars())
    if live:
        return PlaybackOut(audio_id=audio_id, playable=True, reason="ok")
    reasons = sorted({f.purge_reason for f in session.execute(
        select(AudioFile).where(AudioFile.audio_id == audio.id)
    ).scalars() if f.purge_reason})
    reason = reasons[0] if reasons else "not_found"
    return PlaybackOut(audio_id=audio_id, playable=False, reason=reason)


@app.post("/ip/audios/{audio_id}/retention/extend")
def extend_audio_retention(
    audio_id: str,
    payload: ExtendRequest,
    caller: Caller = Depends(current_actor),
    session: Session = Depends(get_session),
) -> ExtendResponse:
    """主管延长保留期。

    权限：只有 supervisor 角色可调用，非主管返回 403 且库里的 retention_until 不变。
    上限：超过嘉宾授权有效期返回 422。
    """
    actor_id, role = caller
    try:
        require_supervisor(actor_id, role)
        audio = extend_retention(
            session, audio_id, payload.retention_until, actor=actor_id, role=role
        )
    except PermissionDeniedError as exc:
        raise HTTPException(
            status_code=403,
            detail={
                "message": exc.message,
                "actor_id": exc.actor,
                "role": exc.role,
                "required_role": exc.required,
            },
        ) from exc
    except ExtensionBeyondConsentError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "message": exc.message,
                "requested_retention_until": exc.requested.isoformat(),
                "consent_valid_until": exc.consent_until.isoformat(),
            },
        ) from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    consent_until = earliest_consent_until(session, audio.project_id)
    return ExtendResponse(
        audio_id=str(audio.id),
        retention_until=audio.retention_until,
        consent_valid_until=consent_until,
        effective_until=effective_until(audio.retention_until, consent_until),
    )


@app.get("/ip/projects/{project_id}/notices")
def list_notices(
    project_id: str,
    session: Session = Depends(get_session),
) -> list[NoticeOut]:
    """工作台提醒列表（到期前 7 天生成）。"""
    stmt = (
        select(Notice)
        .where(Notice.project_id == project_id, Notice.deleted_at.is_(None))
        .order_by(Notice.due_date.asc())
    )
    return [
        NoticeOut(
            id=str(n.id),
            project_id=str(n.project_id),
            notice_type=n.notice_type,
            due_date=n.due_date,
            status=n.status,
            message=n.message,
        )
        for n in session.execute(stmt).scalars()
    ]


@app.get("/ip/audios/{audio_id}/retention")
def audio_retention_plan(
    audio_id: str,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """有效截止日 = min(retention_until, 最早授权 valid_until)。"""
    audio = session.get(Audio, audio_id)
    if audio is None:
        raise HTTPException(status_code=404, detail="audio not found")
    consent_until = earliest_consent_until(session, audio.project_id)
    return {
        "audio_id": str(audio.id),
        "retention_until": audio.retention_until.isoformat(),
        "consent_valid_until": consent_until.isoformat() if consent_until else None,
        "effective_until": effective_until(audio.retention_until, consent_until).isoformat(),
        "notice_type": NOTICE_TYPE_AUDIO_EXPIRY,
    }


@app.get("/ip/audios/{audio_id}/transcript")
def audio_transcript(
    audio_id: str,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """转写稿在原音被清理后仍然可读（不随音频删除）。"""
    audio = session.get(Audio, audio_id)
    if audio is None:
        raise HTTPException(status_code=404, detail="audio not found")
    stmt = select(Transcript).where(
        Transcript.audio_id == audio.id, Transcript.deleted_at.is_(None)
    )
    items = list(session.execute(stmt).scalars())
    return {
        "audio_id": audio_id,
        "kept": len(items),
        "items": [
            {"id": str(t.id), "review_state": t.review_state, "body_chars": len(t.body)}
            for t in items
        ],
    }
