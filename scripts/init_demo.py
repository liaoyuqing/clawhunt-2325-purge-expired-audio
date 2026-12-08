"""一键演示：造一批虚构数据 + 真实上传三个副本 + 执行一次清理（可重复执行）。

用于手工验证与演示；不参与生产流程。所有数据均为虚构。

    python scripts/init_demo.py
"""
from __future__ import annotations

import datetime as dt
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.config import settings  # noqa: E402
from app.models import (  # noqa: E402
    Audio,
    AudioFile,
    GuestConsent,
    Project,
    ReviewedOutput,
    Transcript,
)
from app.purge import run_purge  # noqa: E402
from app.storage import ObjectStorage  # noqa: E402

ORG_ID = "ORG-DEMO"
SITE_ID = "SITE-DEMO"
ROLES = ["original", "preprocessed_wav", "chunk"]
SIZES = [2048, 4096, 1024]


def main() -> int:
    dsn = settings.database_url
    if not dsn:
        print("DATABASE_URL is required")
        return 2
    eng = create_engine(dsn, pool_pre_ping=True, future=True)
    with eng.begin() as conn:
        conn.execute(text("SELECT 1"))
    session = sessionmaker(bind=eng, expire_on_commit=False, class_=Session, future=True)()
    storage = ObjectStorage()
    storage.ensure_bucket()

    today = dt.date.today()
    p = Project(org_id=ORG_ID, site_id=SITE_ID, name="示例项目",
                owner_actor_id="supervisor-demo", created_by="demo")
    session.add(p)
    session.flush()
    # 授权昨天到期，保留期一年后到期 -> 有效截止日取授权日
    session.add(GuestConsent(org_id=ORG_ID, site_id=SITE_ID, project_id=p.id,
                              guest_code="GUEST-DEMO-01",
                              valid_until=today - dt.timedelta(days=1), created_by="demo"))
    a = Audio(org_id=ORG_ID, site_id=SITE_ID, project_id=p.id, title="示例录音",
              retention_until=today + dt.timedelta(days=365), created_by="demo")
    session.add(a)
    session.flush()
    for role, size in zip(ROLES, SIZES):
        key = f"ip/{ORG_ID}/{a.id}/{role}-{uuid.uuid4().hex}.bin"
        data = b"demo-audio-bytes-" + role.encode() + b"-" * max(0, size - 20)
        real = storage.put_bytes(key, data)
        session.add(AudioFile(org_id=ORG_ID, site_id=SITE_ID, audio_id=a.id, project_id=p.id,
                              file_role=role, bucket=storage.bucket, storage_key=key,
                              size_bytes=real, created_by="demo"))
    session.add(Transcript(org_id=ORG_ID, site_id=SITE_ID, project_id=p.id, audio_id=a.id,
                            body="示例转写稿正文", review_state="approved", created_by="demo"))
    session.add(ReviewedOutput(org_id=ORG_ID, site_id=SITE_ID, project_id=p.id, audio_id=a.id,
                                title="示例已审核产出", body="示例已审核产出内容", created_by="demo"))
    session.commit()

    report = run_purge(session, storage, today=today)
    print(report.as_dict())
    session.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
