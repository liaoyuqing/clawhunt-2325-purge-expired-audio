"""核心领域逻辑：ip.purge_expired_audio。

有效截止日 = min(retention_until, 项目内嘉宾授权最早 valid_until)。
到期后删除对象存储中的原始文件 / 预处理 WAV / 切块文件，
ip_audio_files 写 storage_deleted_at 与 purge_reason 并软删除（保留元数据）。
转写稿与已审核产出不删除，但工作台「播放原音」自动失效。
每次删除写审计（文件数、字节数，不含内容）；任务幂等，重复执行不报错也不重复记审计。
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field

from sqlalchemy import Select, select, update
from sqlalchemy.orm import Session

from app.models import (
    Audio,
    AudioFile,
    AuditLog,
    GuestConsent,
    Notice,
    Project,
    ReviewedOutput,
    Transcript,
)
from app.storage import ObjectStorage

log = logging.getLogger(__name__)

REASON_RETENTION = "retention"
REASON_CONSENT_EXPIRED = "consent_expired"
NOTICE_TYPE_AUDIO_EXPIRY = "audio_retention_expiry"
ACTION_PURGE_AUDIO = "purge_audio"


class ExtensionBeyondConsentError(Exception):
    """延期超过授权有效期 —— 接口层应返回 422。"""

    def __init__(self, message: str, *, requested: dt.date, consent_until: dt.date) -> None:
        super().__init__(message)
        self.message = message
        self.requested = requested
        self.consent_until = consent_until


@dataclass
class AudioPlan:
    """单个音频的到期判定结果。"""

    audio_id: str
    project_id: str
    retention_until: dt.date
    consent_until: dt.date | None
    effective_until: dt.date
    expired: bool
    purge_reason: str


@dataclass
class PurgeReport:
    """一次任务运行的汇总（不含任何音频内容）。"""

    run_date: dt.date
    scanned: int = 0
    purged_audios: int = 0
    deleted_files: int = 0
    deleted_bytes: int = 0
    skipped_already_purged: int = 0
    audited_without_files: int = 0
    notices_created: int = 0
    notices_existing: int = 0
    plans: list[AudioPlan] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "run_date": self.run_date.isoformat(),
            "scanned": self.scanned,
            "purged_audios": self.purged_audios,
            "deleted_files": self.deleted_files,
            "deleted_bytes": self.deleted_bytes,
            "skipped_already_purged": self.skipped_already_purged,
            "audited_without_files": self.audited_without_files,
            "notices_created": self.notices_created,
            "notices_existing": self.notices_existing,
        }


def earliest_consent_until(session: Session, project_id) -> dt.date | None:
    """项目内嘉宾授权的最早 valid_until；无授权返回 None。"""
    stmt: Select = (
        select(GuestConsent.valid_until)
        .where(
            GuestConsent.project_id == project_id,
            GuestConsent.deleted_at.is_(None),
        )
        .order_by(GuestConsent.valid_until.asc())
        .limit(1)
    )
    return session.execute(stmt).scalar_one_or_none()


def effective_until(retention_until: dt.date, consent_until: dt.date | None) -> dt.date:
    """有效截止日 = min(retention_until, 最早授权 valid_until)。"""
    if consent_until is None:
        return retention_until
    return min(retention_until, consent_until)


def pick_reason(retention_until: dt.date, consent_until: dt.date | None) -> str:
    """授权早于保留期时记 consent_expired，否则记 retention。"""
    if consent_until is not None and consent_until < retention_until:
        return REASON_CONSENT_EXPIRED
    return REASON_RETENTION


def plan_audios(session: Session, run_date: dt.date) -> list[AudioPlan]:
    """计算每个音频的有效截止日与到期状态（只读）。"""
    consent_cache: dict[str, dt.date | None] = {}
    plans: list[AudioPlan] = []
    stmt: Select = select(Audio).where(Audio.deleted_at.is_(None)).order_by(Audio.created_at.asc())
    for audio in session.execute(stmt).scalars():
        pid = str(audio.project_id)
        if pid not in consent_cache:
            consent_cache[pid] = earliest_consent_until(session, audio.project_id)
        consent_until = consent_cache[pid]
        eff = effective_until(audio.retention_until, consent_until)
        expired = eff < run_date
        plans.append(
            AudioPlan(
                audio_id=str(audio.id),
                project_id=pid,
                retention_until=audio.retention_until,
                consent_until=consent_until,
                effective_until=eff,
                expired=expired,
                purge_reason=pick_reason(audio.retention_until, consent_until) if expired else "",
            )
        )
    return plans


def _files_of(session: Session, audio_id) -> list[AudioFile]:
    stmt: Select = select(AudioFile).where(
        AudioFile.audio_id == audio_id,
        AudioFile.deleted_at.is_(None),
        AudioFile.storage_deleted_at.is_(None),
    )
    return list(session.execute(stmt).scalars())


def _has_audit(session: Session, audio_id, run_date: dt.date) -> bool:
    stmt: Select = select(AuditLog.id).where(
        AuditLog.audio_id == audio_id,
        AuditLog.action == ACTION_PURGE_AUDIO,
        AuditLog.purge_date == run_date,
        AuditLog.deleted_at.is_(None),
    ).limit(1)
    return session.execute(stmt).first() is not None


def purge_audio(
    session: Session,
    storage: ObjectStorage,
    audio_id,
    run_date: dt.date,
    reason: str,
    actor: str = "system",
) -> tuple[int, int]:
    """清理单个音频的对象存储副本，返回 (删除文件数, 字节数)。

    幂等：已软删除或 storage_deleted_at 非空的文件不会被重复删除，
    审计按 (org_id, audio_id, action, purge_date) 唯一，重复执行不重复记。
    """
    audio = session.get(Audio, audio_id)
    if audio is None:
        return 0, 0

    files = _files_of(session, audio_id)
    keys = [(f.storage_key, f.size_bytes) for f in files]
    result = storage.purge_keys(keys)

    now = dt.datetime.now(dt.timezone.utc)
    for f in files:
        f.storage_deleted_at = now
        f.purge_reason = reason
        f.deleted_at = now
        f.updated_at = now

    # 转写稿与已审核产出不删：显式保持其未软删除状态
    session.execute(
        update(Transcript)
        .where(Transcript.audio_id == audio_id, Transcript.deleted_at.is_(None))
        .values(deleted_at=None)
    )
    session.execute(
        update(ReviewedOutput)
        .where(ReviewedOutput.audio_id == audio_id, ReviewedOutput.deleted_at.is_(None))
        .values(deleted_at=None)
    )

    write_audit(
        session,
        audio,
        run_date,
        reason,
        result.deleted_count,
        result.deleted_bytes,
        actor=actor,
    )
    return result.deleted_count, result.deleted_bytes


def write_audit(
    session: Session,
    audio: Audio,
    run_date: dt.date,
    reason: str,
    file_count: int,
    total_bytes: int,
    actor: str = "system",
) -> bool:
    """写一条清理审计（只含文件数与字节数，不含内容）。

    幂等：同一天同一音频同一动作只写一条；已存在时直接返回 False。
    """
    if _has_audit(session, audio.id, run_date):
        return False
    session.add(
        AuditLog(
            org_id=audio.org_id,
            site_id=audio.site_id,
            project_id=audio.project_id,
            audio_id=audio.id,
            action=ACTION_PURGE_AUDIO,
            purge_date=run_date,
            file_count=file_count,
            total_bytes=total_bytes,
            purge_reason=reason,
            created_by=actor,
        )
    )
    return True


def _notice_exists(session: Session, project_id, notice_type: str, due_date: dt.date) -> bool:
    stmt: Select = (
        select(Notice.id)
        .where(
            Notice.project_id == project_id,
            Notice.notice_type == notice_type,
            Notice.due_date == due_date,
            Notice.deleted_at.is_(None),
        )
        .limit(1)
    )
    return session.execute(stmt).first() is not None


def ensure_notice(
    session: Session,
    plan: AudioPlan,
    notice_days: int,
    today: dt.date | None = None,
) -> bool:
    """到期前 notice_days 天生成提醒；同项目同类型同到期日只生成一条。"""
    due = plan.effective_until
    today = today or dt.date.today()
    if not (today <= due <= today + dt.timedelta(days=notice_days)):
        return False
    if _notice_exists(session, plan.project_id, NOTICE_TYPE_AUDIO_EXPIRY, due):
        return False
    project = session.get(Project, plan.project_id)
    org_id = project.org_id if project is not None else "default-org"
    site_id = project.site_id if project is not None else "default"
    text = (
        f"音频 {plan.audio_id} 将于 {due.isoformat()} 到期自动清理"
        f"（保留期 {plan.retention_until.isoformat()}）"
    )
    session.add(
        Notice(
            org_id=org_id,
            site_id=site_id,
            project_id=plan.project_id,
            notice_type=NOTICE_TYPE_AUDIO_EXPIRY,
            due_date=due,
            status="open",
            message=text,
            created_by="system",
        )
    )
    return True


def run_purge(
    session: Session,
    storage: ObjectStorage,
    run_date: dt.date | None = None,
    notice_days: int = 7,
    actor: str = "system",
    today: dt.date | None = None,
) -> PurgeReport:
    """每日定时任务入口：ip.purge_expired_audio。

    幂等：同一天重复执行不报错，且审计不重复。
    """
    run_date = run_date or dt.date.today()
    today = today or run_date
    report = PurgeReport(run_date=run_date)
    plans = plan_audios(session, run_date)
    report.scanned = len(plans)
    report.plans = plans

    for plan in plans:
        if not plan.expired:
            created = ensure_notice(session, plan, notice_days, today=today)
            if created:
                report.notices_created += 1
            else:
                report.notices_existing += 1
            continue
        audio = session.get(Audio, plan.audio_id)
        if audio is None:
            continue
        remaining = _files_of(session, plan.audio_id)
        if not remaining:
            # 本次没有可删的对象：要么今天已经清理过（审计在），要么该音频本来就没有登记文件
            if _has_audit(session, plan.audio_id, run_date):
                # 已清理过：不重复删除对象，也不重复记审计
                report.skipped_already_purged += 1
            else:
                # 无登记文件：记一条 0 文件 / 0 字节的审计，覆盖本次运行，重复执行不会重复记
                write_audit(
                    session, audio, run_date, plan.purge_reason, 0, 0, actor=actor
                )
                report.audited_without_files += 1
            continue
        n, b = purge_audio(session, storage, plan.audio_id, run_date, plan.purge_reason, actor=actor)
        report.purged_audios += 1
        report.deleted_files += n
        report.deleted_bytes += b

    session.commit()
    return report


def extend_retention(
    session: Session,
    audio_id,
    new_retention_until: dt.date,
    actor: str = "system",
) -> Audio:
    """主管延长保留期：不得超过项目内嘉宾授权最早 valid_until，超出抛 ExtensionBeyondConsentError（422）。"""
    audio = session.get(Audio, audio_id)
    if audio is None:
        raise LookupError("audio not found")
    consent_until = earliest_consent_until(session, audio.project_id)
    if consent_until is not None and new_retention_until > consent_until:
        raise ExtensionBeyondConsentError(
            "延长后的保留期超过嘉宾授权有效期，不能延长",
            requested=new_retention_until,
            consent_until=consent_until,
        )
    audio.retention_until = new_retention_until
    audio.updated_at = dt.datetime.now(dt.timezone.utc)
    session.commit()
    return audio
