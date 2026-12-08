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

# write_audit 的三态返回值
AUDIT_CREATED = "created"   # 当天还没有该音频的审计行 -> 新建
AUDIT_UPDATED = "updated"   # 当天已有审计行且本次确实删了文件 -> 累加到该行
AUDIT_SKIPPED = "skipped"   # 当天已有审计行且本次没删任何文件 -> 什么都不做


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
    audits_created: int = 0
    audits_updated: int = 0
    audits_skipped: int = 0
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
            "audits_created": self.audits_created,
            "audits_updated": self.audits_updated,
            "audits_skipped": self.audits_skipped,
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


def _find_audit(session: Session, audio_id, run_date: dt.date) -> AuditLog | None:
    """取当天该音频的审计行（没有则 None）。"""
    stmt: Select = select(AuditLog).where(
        AuditLog.audio_id == audio_id,
        AuditLog.action == ACTION_PURGE_AUDIO,
        AuditLog.purge_date == run_date,
        AuditLog.deleted_at.is_(None),
    ).limit(1)
    return session.execute(stmt).scalar_one_or_none()


def _has_audit(session: Session, audio_id, run_date: dt.date) -> bool:
    return _find_audit(session, audio_id, run_date) is not None


def purge_audio(
    session: Session,
    storage: ObjectStorage,
    audio_id,
    run_date: dt.date,
    reason: str,
    actor: str = "system",
) -> tuple[int, int, str]:
    """清理单个音频的对象存储副本，返回 (删除文件数, 字节数, 审计状态)。

    幂等：已软删除或 storage_deleted_at 非空的文件不会被重复删除，
    审计按 (org_id, audio_id, action, purge_date) 唯一，重复执行不重复记。

    崩溃窗口（删对象与写库不在同一个事务里，顺序是
    purge_keys 删对象 -> 更新 ip_audio_files -> commit）：
    ① 删了部分对象就崩了、库还没写：已删的 key 下次重跑是幂等 no-op
       （S3 删除不报错，head_object 返回 404），没删到的 key 继续删，最终一致。
    ② 对象全部删成功但还没 commit：同上，重删全部是 no-op，
       库里的 storage_deleted_at 仍是旧值，下次重跑会把它们再标一次并补审计。
    ③ commit 成功之后没有残留窗口：库与对象存储已一致，
       下次重跑既不会重删也不会重复记审计。
    单个 key 删除失败时：ObjectStorage.delete 只吞掉「对象不存在」
    （NoSuchKey/404/NoSuchBucket），其余 ClientError 直接抛出，
    不会静默吞掉真实错误；已删成功的那部分不回滚。
    """
    audio = session.get(Audio, audio_id)
    if audio is None:
        return 0, 0, AUDIT_SKIPPED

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

    status = write_audit(
        session,
        audio,
        run_date,
        reason,
        result.deleted_count,
        result.deleted_bytes,
        actor=actor,
    )
    return result.deleted_count, result.deleted_bytes, status


def write_audit(
    session: Session,
    audio: Audio,
    run_date: dt.date,
    reason: str,
    file_count: int,
    total_bytes: int,
    actor: str = "system",
) -> str:
    """写清理审计（只含文件数与字节数，不含内容），返回 created / updated / skipped。

    幂等：同一天同一音频同一动作只有一行（数据库唯一约束
    `uq_ip_audit_audio_action_date` 兜底）。

    - created：当天还没有该音频的审计行 -> 新建一行。
    - updated：当天已有审计行且本次确实删了文件（file_count > 0） ->
      在同一行上累加 file_count += file_count、total_bytes += total_bytes，
      并刷新 updated_at。不新建第二行。
    - skipped：当天已有审计行且本次没删任何文件（file_count == 0） ->
      什么都不做，数字保持上一轮的值。
    """
    existing = _find_audit(session, audio.id, run_date)
    if existing is None:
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
        return AUDIT_CREATED
    if file_count <= 0 and total_bytes <= 0:
        return AUDIT_SKIPPED
    existing.file_count = existing.file_count + file_count
    existing.total_bytes = existing.total_bytes + total_bytes
    existing.updated_at = dt.datetime.now(dt.timezone.utc)
    return AUDIT_UPDATED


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

    幂等：同一天重复执行不报错，且审计不重复记行；
    同日补删（清理后业务侧又补写了新文件）时，审计行的
    file_count / total_bytes 会在同一行上累加，不会静默丢弃。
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
                # 已清理过：不重复删除对象；审计行保持上一轮的数字不变
                report.skipped_already_purged += 1
                report.audits_skipped += 1
            else:
                # 无登记文件：记一条 0 文件 / 0 字节的审计，覆盖本次运行，重复执行不会重复记
                status = write_audit(
                    session, audio, run_date, plan.purge_reason, 0, 0, actor=actor
                )
                report.audited_without_files += 1
                _count_audit_status(report, status)
            continue
        n, b, status = purge_audio(
            session, storage, plan.audio_id, run_date, plan.purge_reason, actor=actor
        )
        report.purged_audios += 1
        report.deleted_files += n
        report.deleted_bytes += b
        _count_audit_status(report, status)

    session.commit()
    return report


def _count_audit_status(report: PurgeReport, status: str) -> None:
    """把 write_audit 的三态累加进报告。"""
    if status == AUDIT_CREATED:
        report.audits_created += 1
    elif status == AUDIT_UPDATED:
        report.audits_updated += 1
    else:
        report.audits_skipped += 1


ROLE_SUPERVISOR = "supervisor"
ROLE_OPERATOR = "operator"


class PermissionDeniedError(Exception):
    """调用者角色不是主管，不允许修改保留期（HTTP 403）。"""

    def __init__(self, actor: str, role: str, required: str) -> None:
        self.actor = actor
        self.role = role
        self.required = required
        self.message = "只有主管可以延长保留期"
        super().__init__(self.message)


def require_supervisor(actor: str, role: str) -> None:
    """延期权限校验：角色不是 supervisor 一律拒绝（403）。

    角色大小写不敏感；空角色视为无权限，不做任何隐含放行。
    """
    normalized = (role or "").strip().lower()
    if normalized != ROLE_SUPERVISOR:
        raise PermissionDeniedError(actor=actor, role=normalized, required=ROLE_SUPERVISOR)


def extend_retention(
    session: Session,
    audio_id,
    new_retention_until: dt.date,
    actor: str = "system",
    role: str = ROLE_SUPERVISOR,
) -> Audio:
    """主管延长保留期，超过授权有效期抛 ExtensionBeyondConsentError（422）。

    权限：只有 supervisor 角色可以延长，其余角色抛 PermissionDeniedError（403），
    且在读取数据之前就拒绝，库里的 retention_until 保持原值。
    上限：不得超过项目内嘉宾授权最早 valid_until（无授权记录时只受保留期本身约束）。
    """
    require_supervisor(actor, role)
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
