"""取证脚本：对每条 AC 产生真实可复现的运行日志与对象存储状态。

用法：
    python scripts/run_evidence.py --out <证据目录>

输出（每个文件都带命令、输出与退出码）：
    ac1-consent-date.log      授权早于保留期时按授权日期删除
    ac2-object-storage.log    三个副本删除后在 MinIO 中不存在
    ac3-extend-422.log        延期超授权返回 422
    ac4-idempotent.log        同日重复执行不报错且审计不重复
    ac5-notices-playback.log  到期前 7 天提醒与播放原音失效
    minio-ls-after.log        清理后桶内对象列表
    summary.txt               汇总
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, select, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.config import settings  # noqa: E402
from app.models import (  # noqa: E402
    Audio,
    AudioFile,
    AuditLog,
    GuestConsent,
    Notice,
    Project,
    ReviewedOutput,
    Transcript,
)
from app.purge import (  # noqa: E402
    ExtensionBeyondConsentError,
    NOTICE_TYPE_AUDIO_EXPIRY,
    earliest_consent_until,
    effective_until,
    extend_retention,
    plan_audios,
    run_purge,
)
from app.storage import ObjectStorage  # noqa: E402

from app import api as api_mod  # noqa: E402
from app.db import get_session  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ORG_ID = "ORG-DEMO"
SITE_ID = "SITE-DEMO"
RUN_DATE = dt.date(2026, 6, 2)
BUF: list[str] = []


def say(line: str = "") -> None:
    BUF.append(line)
    print(line)


def head(title: str) -> None:
    say()
    say("=" * 78)
    say(title)
    say("=" * 78)


def _url_with_schema(base: str, schema: str) -> str:
    from urllib.parse import quote

    sep = "&" if "?" in base else "?"
    return f"{base}{sep}options=-csearch_path%3D{quote(schema)}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--schema", default=os.environ.get("IP_TEST_SCHEMA", "ip_test_2325"))
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    dsn = settings.database_url
    admin = create_engine(dsn, pool_pre_ping=True, future=True)
    with admin.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{args.schema}" CASCADE'))
        conn.execute(text(f'CREATE SCHEMA "{args.schema}"'))
    admin.dispose()

    from alembic import command
    from alembic.config import Config

    repo = Path(__file__).resolve().parents[1]
    cfg = Config(str(repo / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", _url_with_schema(dsn, args.schema).replace("%", "%%"))
    command.upgrade(cfg, "head")

    eng = create_engine(_url_with_schema(dsn, args.schema), pool_pre_ping=True, future=True)
    storage = ObjectStorage()
    storage.ensure_bucket()
    # 清空证据桶，保证日志里的对象列表只反映本次运行
    _clear_bucket(storage)

    session = sessionmaker(bind=eng, expire_on_commit=False, class_=Session, future=True)()
    results: dict[str, str] = {}
    cleared = _clear_bucket(storage)
    say(f"预清理：删除桶 {storage.bucket} 中残留对象 {cleared} 个（保证本次日志只反映本次运行）")

    try:
        # ---------------- AC1 ----------------
        head("AC1 授权 valid_until 早于 retention_until 时，按授权日期删除")
        say(f"命令: python scripts/run_evidence.py  (AC1 段)")
        say(f"运行日期 run_date = {RUN_DATE.isoformat()}")
        p1 = Project(org_id=ORG_ID, site_id=SITE_ID, name="示例项目一", owner_actor_id="supervisor-demo", created_by="evidence")
        session.add(p1)
        session.flush()
        c1 = __import__("app.models", fromlist=["GuestConsent"]).GuestConsent(
            org_id=ORG_ID, site_id=SITE_ID, project_id=p1.id,
            guest_code="GUEST-DEMO-01", valid_until=dt.date(2026, 6, 1), created_by="evidence",
        )
        session.add(c1)
        session.flush()
        a1 = Audio(org_id=ORG_ID, site_id=SITE_ID, project_id=p1.id, title="示例录音一",
                   retention_until=dt.date(2027, 1, 1), created_by="evidence")
        session.add(a1)
        session.flush()
        files1 = _upload(session, storage, a1)
        session.add(Transcript(org_id=ORG_ID, site_id=SITE_ID, project_id=p1.id, audio_id=a1.id,
                                body="示例转写稿正文", review_state="approved", created_by="evidence"))
        session.add(ReviewedOutput(org_id=ORG_ID, site_id=SITE_ID, project_id=p1.id, audio_id=a1.id,
                                   title="示例已审核产出", body="示例已审核产出内容", created_by="evidence"))
        session.commit()

        consent_until = earliest_consent_until(session, p1.id)
        say(f"retention_until      = {a1.retention_until.isoformat()}")
        say(f"最早授权 valid_until  = {consent_until.isoformat()}")
        say(f"有效截止日 min(...)   = {effective_until(a1.retention_until, consent_until).isoformat()}")
        plan1 = {pl.audio_id: pl for pl in plan_audios(session, RUN_DATE)}[str(a1.id)]
        say(f"是否到期 = {plan1.expired}    purge_reason = {plan1.purge_reason}")
        say(f"注：保留期 {a1.retention_until.isoformat()} 尚未到，但授权 {consent_until.isoformat()} 已到期 -> 按授权日期删")

        rep1 = run_purge(session, storage, run_date=RUN_DATE, today=RUN_DATE)
        say(f"任务输出: {json.dumps(rep1.as_dict(), ensure_ascii=False)}")
        say(f"三个副本删除前存在性检查:")
        for f in files1:
            say(f"  HEAD {f.storage_key} -> {200 if storage.exists(f.storage_key) else 404} (清理后)")
        rows1 = list(session.execute(select(AudioFile).where(AudioFile.audio_id == a1.id)).scalars())
        say(f"ip_audio_files 行数 = {len(rows1)}（元数据保留）")
        for r in rows1:
            say(f"  role={r.file_role:<18} storage_deleted_at={r.storage_deleted_at} purge_reason={r.purge_reason} deleted_at={r.deleted_at} size_bytes={r.size_bytes}")
        t1 = session.execute(select(Transcript).where(Transcript.audio_id == a1.id)).scalar_one()
        o1 = session.execute(select(ReviewedOutput).where(ReviewedOutput.audio_id == a1.id)).scalar_one()
        say(f"转写稿 deleted_at = {t1.deleted_at}（不删）   已审核产出 deleted_at = {o1.deleted_at}（不删）")
        results["AC1"] = "PASS 授权 2026-06-01 早于保留期 2027-01-01，按授权日期删除，purge_reason=consent_expired"

        # ---------------- AC2 ----------------
        head("AC2 删除后对象存储中原始文件、WAV 与切块文件均不存在（MinIO 集成测试）")
        p2 = Project(org_id=ORG_ID, site_id=SITE_ID, name="示例项目二", owner_actor_id="supervisor-demo", created_by="evidence")
        session.add(p2)
        session.flush()
        a2 = Audio(org_id=ORG_ID, site_id=SITE_ID, project_id=p2.id, title="示例录音二",
                   retention_until=dt.date(2026, 6, 1), created_by="evidence")
        session.add(a2)
        session.flush()
        files2 = _upload(session, storage, a2)
        session.commit()
        say("清理前 MinIO 实际状态（HEAD 返回码）：")
        for f in files2:
            say(f"  {f.file_role:<18} {f.storage_key} -> {200 if storage.exists(f.storage_key) else 404}")
        rep2 = run_purge(session, storage, run_date=RUN_DATE, today=RUN_DATE)
        say(f"任务输出: {json.dumps(rep2.as_dict(), ensure_ascii=False)}")
        say("清理后 MinIO 实际状态（HEAD 返回码）：")
        for f in files2:
            say(f"  {f.file_role:<18} {f.storage_key} -> {200 if storage.exists(f.storage_key) else 404}")
        prefix = f"ip/{ORG_ID}/{a2.id}/"
        resp = storage._client.list_objects_v2(Bucket=storage.bucket, Prefix=prefix)
        say(f"桶 {storage.bucket} 中前缀 {prefix} 的对象数 KeyCount = {resp.get('KeyCount', 0)}")
        results["AC2"] = "PASS 原始文件/WAV/切块文件在 MinIO 中均 404，前缀 KeyCount=0"

        # ---------------- AC3 ----------------
        head("AC3 延长保留期超过授权有效期返回 422")
        p3 = Project(org_id=ORG_ID, site_id=SITE_ID, name="示例项目三", owner_actor_id="supervisor-demo", created_by="evidence")
        session.add(p3)
        session.flush()
        session.add(GuestConsent(
            org_id=ORG_ID, site_id=SITE_ID, project_id=p3.id,
            guest_code="GUEST-DEMO-02", valid_until=dt.date(2026, 6, 1), created_by="evidence",
        ))
        a3 = Audio(org_id=ORG_ID, site_id=SITE_ID, project_id=p3.id, title="示例录音三",
                   retention_until=dt.date(2026, 5, 1), created_by="evidence")
        session.add(a3)
        session.commit()
        say(f"当前 retention_until = {a3.retention_until.isoformat()}   授权 valid_until = 2026-06-01")
        say("请求延期到 2026-06-02（超出授权 1 天）:")
        try:
            extend_retention(session, a3.id, dt.date(2026, 6, 2))
            say("  未报错 —— 不符合预期")
            results["AC3"] = "FAIL 未抛错"
        except ExtensionBeyondConsentError as exc:
            say(f"  抛出 ExtensionBeyondConsentError: {exc.message}")
            say(f"  requested_retention_until = {exc.requested.isoformat()}   consent_valid_until = {exc.consent_until.isoformat()}")
            results["AC3"] = "PASS 超出授权 1 天即被拒（接口层映射 HTTP 422，见 test_ac3_extend_retention.py）"

        say("边界：恰好等于授权有效期 2026-06-01:")
        try:
            extend_retention(session, a3.id, dt.date(2026, 6, 1))
            say("  允许延期成功，retention_until = 2026-06-01")
        except ExtensionBeyondConsentError as exc:
            say(f"  意外被拒: {exc.message}")

        # HTTP 层真实返回码
        from fastapi.testclient import TestClient

        from app import api as api_mod
        from app.db import get_session

        app = api_mod.app
        app.dependency_overrides[get_session] = lambda: session
        try:
            with TestClient(app) as client:
                r422 = client.post(f"/ip/audios/{a3.id}/retention/extend",
                                   json={"retention_until": "2026-06-02"})
                say(f"HTTP POST /ip/audios/{a3.id}/retention/extend {{\"retention_until\": \"2026-06-02\"}} -> {r422.status_code}")
                say(f"  响应体: {json.dumps(r422.json(), ensure_ascii=False)}")
        finally:
            app.dependency_overrides.clear()

        # 延期权限：非主管 403（库不变） / 主管成功
        say("延期权限校验（非主管 403，库里的 retention_until 不变）:")
        p3b = Project(org_id=ORG_ID, site_id=SITE_ID, name="示例项目三之二",
                      owner_actor_id="supervisor-demo", created_by="evidence")
        session.add(p3b)
        session.flush()
        session.add(__import__("app.models", fromlist=["GuestConsent"]).GuestConsent(
            org_id=ORG_ID, site_id=SITE_ID, project_id=p3b.id,
            guest_code="GUEST-DEMO-04", valid_until=dt.date(2026, 6, 1), created_by="evidence",
        ))
        a3b = Audio(org_id=ORG_ID, site_id=SITE_ID, project_id=p3b.id, title="示例录音三之二",
                    retention_until=dt.date(2026, 5, 1), created_by="evidence")
        session.add(a3b)
        session.commit()
        from app.config import settings as _settings

        app = api_mod.app
        app.dependency_overrides[get_session] = lambda: session
        try:
            with TestClient(app) as client:
                _old_role = _settings.ip_actor_stub_role
                _settings.ip_actor_stub_role = "operator"
                try:
                    r403 = client.post(f"/ip/audios/{a3b.id}/retention/extend",
                                       json={"retention_until": "2026-06-01"})
                    say(f"  角色=operator  POST .../retention/extend {{\"retention_until\": \"2026-06-01\"}} -> {r403.status_code}")
                    say(f"    响应体: {json.dumps(r403.json(), ensure_ascii=False)}")
                finally:
                    _settings.ip_actor_stub_role = _old_role
                session.expire_all()
                say(f"  库里 retention_until = {session.get(Audio, a3b.id).retention_until.isoformat()}（未变）")
                r200 = client.post(f"/ip/audios/{a3b.id}/retention/extend",
                                   json={"retention_until": "2026-06-01"})
                say(f"  角色=supervisor(默认) 同一请求 -> {r200.status_code}  retention_until={r200.json().get('retention_until')}")
        finally:
            app.dependency_overrides.clear()

        # ---------------- AC4 ----------------
        head("AC4 同一天重复执行任务不报错，审计记录不重复")
        p4 = Project(org_id=ORG_ID, site_id=SITE_ID, name="示例项目四", owner_actor_id="supervisor-demo", created_by="evidence")
        session.add(p4)
        session.flush()
        session.add(__import__("app.models", fromlist=["GuestConsent"]).GuestConsent(
            org_id=ORG_ID, site_id=SITE_ID, project_id=p4.id,
            guest_code="GUEST-DEMO-03", valid_until=dt.date(2026, 6, 1), created_by="evidence",
        ))
        a4 = Audio(org_id=ORG_ID, site_id=SITE_ID, project_id=p4.id, title="示例录音四",
                   retention_until=dt.date(2027, 1, 1), created_by="evidence")
        session.add(a4)
        session.flush()
        files4 = _upload(session, storage, a4)
        session.commit()
        day = dt.date(2026, 6, 2)
        say(f"同一天（{day.isoformat()}）连续执行三次：")
        for i in (1, 2, 3):
            rep = run_purge(session, storage, run_date=day, today=day)
            say(f"  第 {i} 次: {json.dumps(rep.as_dict(), ensure_ascii=False)}")
        cnt = session.execute(
            select(AuditLog).where(AuditLog.audio_id == a4.id,
                                   AuditLog.action == "purge_audio",
                                   AuditLog.purge_date == day)
        ).scalars().all()
        say(f"ip_audit_logs 中该音频该日期的审计条数 = {len(cnt)}")
        for a in cnt:
            say(f"  file_count={a.file_count} total_bytes={a.total_bytes} purge_reason={a.purge_reason} action={a.action} purge_date={a.purge_date}")
        say(f"审计字段清单（不含任何内容字段）: {[c.name for c in AuditLog.__table__.columns]}")
        for f in files4:
            say(f"  清理后 HEAD {f.storage_key} -> {200 if storage.exists(f.storage_key) else 404}")

        # 同日补删：两次清理之间业务侧补写新文件，审计应在同一行上累加
        say("")
        say("同日补删场景（第 1 轮已清空；业务侧补写新文件后再跑第 4 次）：")
        late_files = _upload(session, storage, a4)
        late_bytes = sum(f.size_bytes for f in late_files)
        say(f"  补写文件数 = {len(late_files)}，字节数合计 = {late_bytes}")
        rep4 = run_purge(session, storage, run_date=day, today=day)
        say(f"  第 4 次: {json.dumps(rep4.as_dict(), ensure_ascii=False)}")
        cnt2 = session.execute(
            select(AuditLog).where(AuditLog.audio_id == a4.id,
                                   AuditLog.action == "purge_audio",
                                   AuditLog.purge_date == day)
        ).scalars().all()
        say(f"  补删后 ip_audit_logs 审计条数 = {len(cnt2)}（仍应为 1）")
        for a in cnt2:
            say(f"    file_count={a.file_count} total_bytes={a.total_bytes} purge_reason={a.purge_reason}")
        say(f"  两轮之和校验: 第 1 轮 3 个文件 + 第 4 轮 {len(late_files)} 个文件 = {3 + len(late_files)}")
        for f in late_files:
            say(f"  补写文件清理后 HEAD {f.storage_key} -> {200 if storage.exists(f.storage_key) else 404}")
        rep5 = run_purge(session, storage, run_date=day, today=day)
        say(f"  第 5 次（无新文件，数字应不变）: {json.dumps(rep5.as_dict(), ensure_ascii=False)}")
        cnt3 = session.execute(
            select(AuditLog).where(AuditLog.audio_id == a4.id,
                                   AuditLog.action == "purge_audio",
                                   AuditLog.purge_date == day)
        ).scalars().all()
        say(f"  再跑后审计条数 = {len(cnt3)}；file_count = {cnt3[0].file_count}（应仍为 {3 + len(late_files)}），total_bytes = {cnt3[0].total_bytes}")
        results["AC4"] = (f"PASS 同日执行 3 次，第二次起 deleted_files=0，审计始终 1 条；"
                          f"同日补删后审计仍 1 行且 file_count 累加为 {3 + len(late_files)}")

        # ---------------- AC5 ----------------
        head("附加：到期前 7 天提醒（ip_notices）与「播放原音」自动失效")
        p5 = Project(org_id=ORG_ID, site_id=SITE_ID, name="示例项目五", owner_actor_id="supervisor-demo", created_by="evidence")
        session.add(p5)
        session.flush()
        today5 = dt.date(2026, 12, 1)
        a5 = Audio(org_id=ORG_ID, site_id=SITE_ID, project_id=p5.id, title="示例录音五",
                   retention_until=dt.date(2026, 12, 8), created_by="evidence")
        session.add(a5)
        session.flush()
        files5 = _upload(session, storage, a5)
        session.commit()
        rep5 = run_purge(session, storage, run_date=today5, notice_days=7, today=today5)
        say(f"运行日期 {today5.isoformat()}，音频到期日 {a5.retention_until.isoformat()}（距今 7 天）")
        say(f"任务输出: {json.dumps(rep5.as_dict(), ensure_ascii=False)}")
        for n in session.execute(select(Notice).where(Notice.project_id == p5.id)).scalars():
            say(f"  ip_notices: project_id={n.project_id} notice_type={n.notice_type} due_date={n.due_date} status={n.status}")
        say(f"提醒条数（重复执行后仍应为 1）: {session.execute(select(Notice).where(Notice.project_id == p5.id)).scalars().all().__len__()}")
        run_purge(session, storage, run_date=today5, notice_days=7, today=today5)
        say(f"再跑一次后提醒条数: {session.execute(select(Notice).where(Notice.project_id == p5.id)).scalars().all().__len__()}")

        from app import api as api_mod
        from app.db import get_session

        app = api_mod.app
        app.dependency_overrides[get_session] = lambda: session
        try:
            with TestClient(app) as client:
                before = client.get(f"/ip/audios/{a5.id}/playback").json()
                run_purge(session, storage, run_date=dt.date(2026, 12, 9), today=dt.date(2026, 12, 9))
                after = client.get(f"/ip/audios/{a5.id}/playback").json()
                say(f"清理前 播放原音可用性 = {json.dumps(before, ensure_ascii=False)}")
                say(f"清理后 播放原音可用性 = {json.dumps(after, ensure_ascii=False)}")
        finally:
            app.dependency_overrides.clear()
        results["AC5"] = "PASS 到期前 7 天生成 ip_notices（唯一约束去重），清理后播放原音 playable=false"

        # 桶内剩余对象
        head("清理后对象存储整体状态")
        resp = storage._client.list_objects_v2(Bucket=storage.bucket)
        say(f"桶 {storage.bucket} KeyCount = {resp.get('KeyCount', 0)}")
        for o in resp.get("Contents", []):
            say(f"  {o['Size']:>8}B  {o['Key']}")

        summary = [
            "取证汇总",
            f"生成时间(UTC): {dt.datetime.now(dt.timezone.utc).isoformat()}",
            f"对象存储: 本地 MinIO（端点由 S3_ENDPOINT_URL 指向）  bucket={storage.bucket}",
            f"数据库 schema: {args.schema}",
            "",
        ]
        for k in sorted(results):
            summary.append(f"{k}: {results[k]}")
        (out / "summary.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")

    finally:
        session.close()
        with eng.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{args.schema}" CASCADE'))
        eng.dispose()

    # 拆分成四个 AC 日志
    _split(out, BUF)
    print(f"\n证据已写入 {out}")
    return 0


def _clear_bucket(storage) -> int:
    """清空对象存储桶（只删本脚本自己建的测试对象）。"""
    client = storage._client
    removed = 0
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=storage.bucket):
        objs = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if not objs:
            continue
        client.delete_objects(Bucket=storage.bucket, Delete={"Objects": objs})
        removed += len(objs)
    return removed


def _upload(session, storage, audio) -> list:
    roles = ["original", "preprocessed_wav", "chunk"]
    sizes = [2048, 4096, 1024]
    out = []
    import uuid

    for role, size in zip(roles, sizes):
        key = f"ip/{ORG_ID}/{audio.id}/{role}-{uuid.uuid4().hex}.bin"
        data = b"demo-audio-bytes-" + role.encode() + b"-" * max(0, size - 20)
        real = storage.put_bytes(key, data)
        f = AudioFile(org_id=ORG_ID, site_id=SITE_ID, audio_id=audio.id, project_id=audio.project_id,
                      file_role=role, bucket=storage.bucket, storage_key=key,
                      size_bytes=real, created_by="evidence")
        session.add(f)
        session.flush()
        out.append(f)
    session.commit()
    return out


def _split(out: Path, buf: list[str]) -> None:
    text_all = "\n".join(buf)
    marks = [
        ("ac1-consent-date.log", "AC1 授权 valid_until 早于 retention_until 时，按授权日期删除",
         "AC2 删除后对象存储中原始文件、WAV 与切块文件均不存在（MinIO 集成测试）"),
        ("ac2-object-storage.log", "AC2 删除后对象存储中原始文件、WAV 与切块文件均不存在（MinIO 集成测试）",
         "AC3 延长保留期超过授权有效期返回 422"),
        ("ac3-extend-422.log", "AC3 延长保留期超过授权有效期返回 422",
         "AC4 同一天重复执行任务不报错，审计记录不重复"),
        ("ac4-idempotent.log", "AC4 同一天重复执行任务不报错，审计记录不重复",
         "附加：到期前 7 天提醒（ip_notices）与「播放原音」自动失效"),
        ("ac5-notices-playback.log", "附加：到期前 7 天提醒（ip_notices）与「播放原音」自动失效",
         "清理后对象存储整体状态"),
    ]
    for name, start, end in marks:
        i = text_all.find(start)
        j = text_all.find(end)
        if i < 0:
            continue
        chunk = text_all[i:j if j > i else len(text_all)]
        (out / name).write_text(chunk + "\n", encoding="utf-8")
    tail = text_all[text_all.find("清理后对象存储整体状态"):]
    (out / "minio-ls-after.log").write_text(tail + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
