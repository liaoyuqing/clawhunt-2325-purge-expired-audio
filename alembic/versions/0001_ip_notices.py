"""ip_notices 等业务表迁移。

Revision ID: 0001_ip_notices
Revises:
Create Date: 2026-12-07

统一 7 字段骨架：id(UUID) / org_id / site_id / created_at / created_by / updated_at / deleted_at。
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_ip_notices"
down_revision = None
branch_labels = None
depends_on = None

UUID_T = postgresql.UUID(as_uuid=True)


def _skeleton() -> list:
    return [
        sa.Column("id", UUID_T, nullable=False),
        sa.Column("org_id", sa.String(length=64), nullable=False),
        sa.Column("site_id", sa.String(length=64), nullable=False, server_default="default"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_by", sa.String(length=64), nullable=False, server_default="system"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "ip_projects",
        *_skeleton(),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("owner_actor_id", sa.String(length=64), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ip_projects_org_id", "ip_projects", ["org_id"])

    op.create_table(
        "ip_guest_consents",
        *_skeleton(),
        sa.Column("project_id", UUID_T, nullable=False),
        sa.Column("guest_code", sa.String(length=64), nullable=False),
        sa.Column("valid_until", sa.Date, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["project_id"], ["ip_projects.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_ip_guest_consents_project_id", "ip_guest_consents", ["project_id"])

    op.create_table(
        "ip_audios",
        *_skeleton(),
        sa.Column("project_id", UUID_T, nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("retention_until", sa.Date, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["project_id"], ["ip_projects.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_ip_audios_project_id", "ip_audios", ["project_id"])

    op.create_table(
        "ip_audio_files",
        *_skeleton(),
        sa.Column("audio_id", UUID_T, nullable=False),
        sa.Column("project_id", UUID_T, nullable=False),
        sa.Column("file_role", sa.String(length=32), nullable=False),
        sa.Column("bucket", sa.String(length=128), nullable=False),
        sa.Column("storage_key", sa.String(length=512), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("storage_deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purge_reason", sa.String(length=32), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["audio_id"], ["ip_audios.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["project_id"], ["ip_projects.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_ip_audio_files_audio_id", "ip_audio_files", ["audio_id"])
    op.create_index("ix_ip_audio_files_project_id", "ip_audio_files", ["project_id"])

    op.create_table(
        "ip_transcripts",
        *_skeleton(),
        sa.Column("project_id", UUID_T, nullable=False),
        sa.Column("audio_id", UUID_T, nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("review_state", sa.String(length=16), nullable=False, server_default="draft"),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["project_id"], ["ip_projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["audio_id"], ["ip_audios.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_ip_transcripts_audio_id", "ip_transcripts", ["audio_id"])

    op.create_table(
        "ip_reviewed_outputs",
        *_skeleton(),
        sa.Column("project_id", UUID_T, nullable=False),
        sa.Column("audio_id", UUID_T, nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["project_id"], ["ip_projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["audio_id"], ["ip_audios.id"], ondelete="CASCADE"),
    )
    op.create_index("ix_ip_reviewed_outputs_audio_id", "ip_reviewed_outputs", ["audio_id"])

    op.create_table(
        "ip_notices",
        *_skeleton(),
        sa.Column("project_id", UUID_T, nullable=False),
        sa.Column("notice_type", sa.String(length=64), nullable=False),
        sa.Column("due_date", sa.Date, nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="open"),
        sa.Column("message", sa.String(length=500), nullable=False, server_default=""),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["project_id"], ["ip_projects.id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "org_id", "project_id", "notice_type", "due_date",
            name="uq_ip_notices_project_type_due",
        ),
    )
    op.create_index("ix_ip_notices_project_id", "ip_notices", ["project_id"])
    op.create_index("ix_ip_notices_due_date", "ip_notices", ["due_date"])

    op.create_table(
        "ip_audit_logs",
        *_skeleton(),
        sa.Column("project_id", UUID_T, nullable=False),
        sa.Column("audio_id", UUID_T, nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("purge_date", sa.Date, nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("purge_reason", sa.String(length=32), nullable=False, server_default="retention"),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["project_id"], ["ip_projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["audio_id"], ["ip_audios.id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "org_id", "audio_id", "action", "purge_date",
            name="uq_ip_audit_audio_action_date",
        ),
    )
    op.create_index("ix_ip_audit_logs_audio_id", "ip_audit_logs", ["audio_id"])
    op.create_index("ix_ip_audit_logs_project_id", "ip_audit_logs", ["project_id"])


def downgrade() -> None:
    op.drop_table("ip_audit_logs")
    op.drop_table("ip_notices")
    op.drop_table("ip_reviewed_outputs")
    op.drop_table("ip_transcripts")
    op.drop_table("ip_audio_files")
    op.drop_table("ip_audios")
    op.drop_table("ip_guest_consents")
    op.drop_table("ip_projects")
