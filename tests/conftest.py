"""pytest 夹具：在独立 schema 上跑真实 Alembic 迁移 + 真实本地 MinIO。

- 数据库：PostgreSQL 16，测试 schema 由 IP_TEST_SCHEMA 指定（默认 ip_test_2325）。
  夹具会先跑真实的 `alembic upgrade head`，测试跑的就是迁移产物，而不是另建一套表。
- 对象存储：本地 MinIO（S3 兼容），通过 S3_ENDPOINT_URL 指向。
- 所有测试数据都是虚构的（示例租户用 "ORG-DEMO" / "SITE-DEMO"），不含任何真实个人信息或企业信息。
"""
from __future__ import annotations

import datetime as dt
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import (
    Audio,
    AudioFile,
    GuestConsent,
    Project,
    ReviewedOutput,
    Transcript,
)
from app.storage import ObjectStorage

ORG_ID = "ORG-DEMO"
SITE_ID = "SITE-DEMO"
TEST_SCHEMA = os.environ.get("IP_TEST_SCHEMA", "ip_test_2325")


def _url_with_schema(base: str) -> str:
    """把连接串指向测试 schema（不改原 URL 的其它部分）。"""
    sep = "&" if "?" in base else "?"
    from urllib.parse import quote

    return f"{base}{sep}options=-csearch_path%3D{quote(TEST_SCHEMA)}"


@pytest.fixture(scope="session")
def engine():
    dsn = settings.database_url
    if not dsn:
        pytest.skip("DATABASE_URL not set")
    admin = create_engine(dsn, pool_pre_ping=True, future=True)
    with admin.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE'))
        conn.execute(text(f'CREATE SCHEMA "{TEST_SCHEMA}"'))
    admin.dispose()

    # 用真实迁移建表：测试跑的就是交付的迁移产物
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", _url_with_schema(dsn).replace("%", "%%"))
    command.upgrade(cfg, "head")

    eng = create_engine(_url_with_schema(dsn), pool_pre_ping=True, future=True)
    with eng.connect() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                text(
                    "select table_name from information_schema.tables "
                    "where table_schema = :s"
                ),
                {"s": TEST_SCHEMA},
            )
        }
    required = {
        "ip_notices",
        "ip_audios",
        "ip_audio_files",
        "ip_guest_consents",
        "ip_audit_logs",
        "ip_transcripts",
        "ip_reviewed_outputs",
        "ip_projects",
    }
    missing = required - tables
    assert not missing, f"migrated schema missing tables: {sorted(missing)}"

    yield eng

    with eng.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{TEST_SCHEMA}" CASCADE'))
    eng.dispose()


@pytest.fixture()
def session(engine) -> Session:
    # 每个用例前清空业务表，保证用例之间互不影响（alembic_version 保留）
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE ip_audit_logs, ip_notices, ip_reviewed_outputs, "
                "ip_transcripts, ip_audio_files, ip_audios, ip_guest_consents, "
                "ip_projects RESTART IDENTITY CASCADE"
            )
        )
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session, future=True)
    s = factory()
    try:
        yield s
    finally:
        s.rollback()
        s.close()


@pytest.fixture(scope="session")
def storage() -> ObjectStorage:
    st = ObjectStorage()
    st.ensure_bucket()
    return st


def _make_project(session: Session, name: str = "示例项目") -> Project:
    p = Project(
        org_id=ORG_ID,
        site_id=SITE_ID,
        name=name,
        owner_actor_id="supervisor-demo",
        created_by="tester",
    )
    session.add(p)
    session.flush()
    return p


def _make_audio(
    session: Session,
    project: Project,
    retention_until: dt.date,
    title: str = "示例录音",
) -> Audio:
    a = Audio(
        org_id=ORG_ID,
        site_id=SITE_ID,
        project_id=project.id,
        title=title,
        retention_until=retention_until,
        created_by="tester",
    )
    session.add(a)
    session.flush()
    return a


def _upload_files(
    session: Session,
    storage: ObjectStorage,
    audio: Audio,
    sizes: tuple = (2048, 4096, 1024),
) -> list:
    """往 MinIO 真实上传 原始文件 / 预处理 WAV / 切块文件 三个副本，并登记 ip_audio_files。"""
    roles = ["original", "preprocessed_wav", "chunk"]
    out = []
    for role, size in zip(roles, sizes):
        key = f"ip/{ORG_ID}/{audio.id}/{role}-{uuid.uuid4().hex}.bin"
        data = b"demo-audio-bytes-" + role.encode() + b"-" * max(0, size - 20)
        real = storage.put_bytes(key, data)
        f = AudioFile(
            org_id=ORG_ID,
            site_id=SITE_ID,
            audio_id=audio.id,
            project_id=audio.project_id,
            file_role=role,
            bucket=storage.bucket,
            storage_key=key,
            size_bytes=real,
            created_by="tester",
        )
        session.add(f)
        session.flush()
        out.append(f)
    session.commit()
    return out


@pytest.fixture()
def factory(session, storage):
    """造数门面（所有测试数据均为虚构）。"""

    class F:
        def make_project(self, name: str = "示例项目") -> Project:
            return _make_project(session, name)

        def make_audio(
            self, project: Project, retention_until: dt.date, title: str = "示例录音"
        ) -> Audio:
            return _make_audio(session, project, retention_until, title)

        def upload_files(self, audio: Audio, sizes: tuple = (2048, 4096, 1024)):
            return _upload_files(session, storage, audio, sizes)

        def consent(self, project: Project, valid_until: dt.date, code: str = "GUEST-01"):
            c = GuestConsent(
                org_id=ORG_ID,
                site_id=SITE_ID,
                project_id=project.id,
                guest_code=code,
                valid_until=valid_until,
                created_by="tester",
            )
            session.add(c)
            session.commit()
            return c

        def transcript(self, audio: Audio, body: str = "示例转写稿"):
            t = Transcript(
                org_id=ORG_ID,
                site_id=SITE_ID,
                project_id=audio.project_id,
                audio_id=audio.id,
                body=body,
                review_state="approved",
                created_by="tester",
            )
            session.add(t)
            session.commit()
            return t

        def output(self, audio: Audio, title: str = "示例产出"):
            o = ReviewedOutput(
                org_id=ORG_ID,
                site_id=SITE_ID,
                project_id=audio.project_id,
                audio_id=audio.id,
                title=title,
                body="示例已审核产出内容",
                created_by="tester",
            )
            session.add(o)
            session.commit()
            return o

    return F()
