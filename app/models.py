"""业务模型。

约定：所有业务表统一含 id(UUID) / org_id / site_id / created_at / created_by / updated_at / deleted_at(软删除)。
金额类字段一律以「分」存整数（本模块无金额字段）。
"""
from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import BigInteger, Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    """统一的 7 字段骨架。"""

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    org_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False, default="default")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Project(TimestampMixin, Base):
    """个人 IP 内容项目（工作台的一个项目）。"""

    __tablename__ = "ip_projects"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    owner_actor_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class GuestConsent(TimestampMixin, Base):
    """嘉宾授权：嘉宾对项目内素材采集/使用的授权，valid_until 为授权有效期。"""

    __tablename__ = "ip_guest_consents"

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    guest_code: Mapped[str] = mapped_column(String(64), nullable=False)
    valid_until: Mapped[dt.date] = mapped_column(Date, nullable=False)


class Audio(TimestampMixin, Base):
    """一条原始录音（逻辑记录），retention_until 为业务侧保留期上限。"""

    __tablename__ = "ip_audios"

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    retention_until: Mapped[dt.date] = mapped_column(Date, nullable=False)

    files: Mapped[list["AudioFile"]] = relationship(back_populates="audio")


class AudioFile(TimestampMixin, Base):
    """对象存储中的一个实体文件：原始文件 / 预处理 WAV / 切块文件。"""

    __tablename__ = "ip_audio_files"

    audio_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_audios.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    file_role: Mapped[str] = mapped_column(String(32), nullable=False)
    bucket: Mapped[str] = mapped_column(String(128), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    storage_deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purge_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)

    audio: Mapped[Audio] = relationship(back_populates="files")

    @property
    def playback_available(self) -> bool:
        """工作台「播放原音」可用性：文件未被清理且未软删除时可用。"""
        return self.storage_deleted_at is None and self.deleted_at is None


class Transcript(TimestampMixin, Base):
    """转写稿：随音频清理保留，不删除。"""

    __tablename__ = "ip_transcripts"

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    audio_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_audios.id", ondelete="CASCADE"), nullable=False, index=True
    )
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    review_state: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")


class ReviewedOutput(TimestampMixin, Base):
    """已审核产出（成片稿/图文稿）：随音频清理保留，不删除。"""

    __tablename__ = "ip_reviewed_outputs"

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    audio_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_audios.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Notice(TimestampMixin, Base):
    """工作台提醒（到期前 N 天生成）。"""

    __tablename__ = "ip_notices"
    __table_args__ = (
        UniqueConstraint("org_id", "project_id", "notice_type", "due_date", name="uq_ip_notices_project_type_due"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    notice_type: Mapped[str] = mapped_column(String(64), nullable=False)
    due_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    message: Mapped[str] = mapped_column(String(500), nullable=False, default="")


class AuditLog(TimestampMixin, Base):
    """清理审计：只记文件数与字节数，不记内容。"""

    __tablename__ = "ip_audit_logs"
    __table_args__ = (
        UniqueConstraint("org_id", "audio_id", "action", "purge_date", name="uq_ip_audit_audio_action_date"),
    )

    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    audio_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ip_audios.id", ondelete="CASCADE"), nullable=False, index=True
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    purge_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    purge_reason: Mapped[str] = mapped_column(String(32), nullable=False, default="retention")

    @property
    def contains_content(self) -> bool:
        """审计表永远不承载内容字段；此属性用于自检。"""
        return False
