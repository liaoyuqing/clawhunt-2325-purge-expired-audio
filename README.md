# 原始录音保留期到期自动清理任务（ip.purge_expired_audio）

个人 IP 内容助手模块：每日定时清理已到保留期/授权期的原始录音。
交付物包含定时任务代码、`ip_notices` 模型与迁移、保留期延期接口、集成测试（本地 MinIO）与本 README。

## 1. 功能与规则

| 规则 | 实现位置 |
| --- | --- |
| 有效截止日 = min(`retention_until`, 项目内嘉宾授权最早 `valid_until`) | `app/purge.py::effective_until` / `earliest_consent_until` |
| 到期删除原始文件 / 预处理 WAV / 切块文件 | `app/purge.py::purge_audio` → `app/storage.py::ObjectStorage.purge_keys` |
| `ip_audio_files` 写 `storage_deleted_at` 与 `purge_reason`（retention / consent_expired），软删除、保留元数据 | `app/purge.py::purge_audio` |
| 转写稿与已审核产出不删 | `app/purge.py::purge_audio`（显式保持 `deleted_at IS NULL`） |
| 工作台「播放原音」自动失效 | `GET /ip/audios/{id}/playback`（`app/api.py`） |
| 到期前 7 天写提醒到 `ip_notices`（project_id / notice_type / due_date） | `app/purge.py::ensure_notice` + `GET /ip/projects/{id}/notices` |
| 主管延长保留期，不得超过授权有效期，超出返回 422 | `POST /ip/audios/{id}/retention/extend` |
| 每次删除写审计（文件数、字节数，不含内容） | `app/purge.py::write_audit` → `ip_audit_logs` |
| 任务幂等，重复执行不报错、不重复记审计 | 唯一约束 `uq_ip_audit_audio_action_date` + 软删除文件跳过逻辑 |

业务表统一 7 字段骨架：`id`(UUID) / `org_id` / `site_id` / `created_at` / `created_by` / `updated_at` / `deleted_at`(软删除)。
本模块无金额字段；如后续接入，一律以「分」存整数。

## 2. 运行环境

- Python 3.11+
- PostgreSQL 16
- 对象存储：MinIO（S3 兼容），本地集成测试用真实 MinIO 服务

依赖安装：

    pip install -r requirements.txt          # 运行依赖
    pip install -r requirements-dev.txt      # 运行依赖 + pytest

## 3. 配置（全部来自环境变量，不落盘、不进代码）

| 变量 | 说明 | 必填 |
| --- | --- | --- |
| `DATABASE_URL` | SQLAlchemy 连接串，如 `postgresql+psycopg://<user>:<password>@<host>:5432/<db>` | 是 |
| `S3_ENDPOINT_URL` | MinIO / S3 端点 | 是 |
| `S3_ACCESS_KEY_ID` | 对象存储访问 key | 是 |
| `S3_SECRET_ACCESS_KEY` | 对象存储访问 secret | 是 |
| `S3_BUCKET` | 存放录音副本的桶名 | 是 |
| `S3_REGION` | 区域，默认 `us-east-1` | 否 |
| `IP_NOTICE_DAYS` | 到期前几天生成提醒，默认 7 | 否 |
| `IP_PURGE_HOUR` / `IP_PURGE_MINUTE` | 每日执行时刻（配合 `IP_PURGE_TIMEZONE`） | 否 |
| `IP_AUTH_MODE` | `stub`（默认，内置桩）/ `header`（等平台 IAM 工单注入调用者标识） | 否 |
| `IP_ACTOR_STUB_ID` | stub 模式下的调用者标识 | 否 |
| `IP_ACTOR_STUB_ROLE` | stub 模式下的调用者角色，默认 `supervisor`；非 `supervisor` 调用延期接口返回 403 | 否 |

示例（下列值请按自己的环境替换）：

    export DATABASE_URL='postgresql+psycopg://<user>:<password>@<host>:5432/<db>'
    export S3_ENDPOINT_URL='http://<minio-host>:9000'
    export S3_ACCESS_KEY_ID='<access-key>'
    export S3_SECRET_ACCESS_KEY='<secret-key>'
    export S3_BUCKET='<bucket-name>'

## 4. 数据库迁移

迁移文件：`alembic/versions/0001_ip_notices.py`（一次建齐全部业务表，其中 `ip_notices` 为本单核心新增表）。

    alembic upgrade head
    alembic downgrade base

迁移连库串只从环境变量 `DATABASE_URL` 读取（`alembic.ini` 里 `sqlalchemy.url` 留空）。

## 5. 运行

本地演示（只做判定，不删除）：

    python -m app.cli plan

执行一次清理（幂等）：

    python -m app.cli purge
    python -m app.cli purge --run-date 2026-06-02

调度器入口：

    python -m app.scheduler --once        # 立即执行一次
    python -m app.scheduler --loop        # 常驻，每天在 IP_PURGE_HOUR:IP_PURGE_MINUTE 执行

HTTP 服务：

    uvicorn app.api:app --host <bind-host> --port 8080

主要接口：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/ip/tasks/purge-expired-audio` | 每日定时任务入口（幂等，可重复调用） |
| POST | `/ip/audios/{audio_id}/retention/extend` | 主管延期；超出授权有效期返回 422 |
| GET | `/ip/audios/{audio_id}/playback` | 「播放原音」可用性判断 |
| GET | `/ip/audios/{audio_id}/retention` | 有效截止日 = min(保留期, 最早授权) |
| GET | `/ip/projects/{project_id}/notices` | 工作台提醒列表 |
| GET | `/ip/audios/{audio_id}/transcript` | 转写稿（清理后仍可读） |
| GET | `/healthz` | 健康检查 |

延期接口的角色校验（本单范围第 5 条「主管可延长保留期」）：

- 调用者身份由 `app/api.py::current_actor` 解析，返回 `(actor_id, role)` 二元组。
- `IP_AUTH_MODE=stub`：`actor_id` 取 `IP_ACTOR_STUB_ID`，`role` 取 `IP_ACTOR_STUB_ROLE`（默认 `supervisor`）。
- `IP_AUTH_MODE=header`：从 `X-Actor-Id` 与 `X-Actor-Role` 两个请求头读取，缺任一返回 401。
- 角色判定 `app/purge.py::require_supervisor`：`role.strip().lower() != "supervisor"` 一律拒绝（空串/空白/OTHER 角色都拒绝），
  在读取任何业务数据**之前**抛出 `PermissionDeniedError`，接口层转成 **403**，响应体
  `{"detail": {"message": ..., "actor_id": ..., "role": ..., "required_role": "supervisor"}}`，库里 `retention_until` 保持原值。
- 主管调用后仍要过授权有效期校验：超过 `ip_guest_consents.valid_until` 返回 **422**（不受角色改动影响）。

## 6. 测试

集成测试需要真实 PostgreSQL 16 与本地 MinIO。测试夹具会在独立 schema 上跑**真实 Alembic 迁移**，
所以测的就是交付的迁移产物，而不是另建一套表。

    export DATABASE_URL='postgresql+psycopg://<user>:<password>@<host>:5432/<db>'
    export S3_ENDPOINT_URL='http://<minio-host>:9000'
    export S3_ACCESS_KEY_ID='<access-key>'
    export S3_SECRET_ACCESS_KEY='<secret-key>'
    export S3_BUCKET='<bucket-name>'
    export IP_TEST_SCHEMA='ip_test_2325'

    pytest -v

本地 MinIO 启动示例（社区版 MinIO Server，单机单盘）：

    minio server <data-dir> --address <minio-host>:9000 --console-address <minio-host>:9001

测试文件与覆盖的验收标准：

| 文件 | 覆盖 |
| --- | --- |
| `tests/test_ac1_consent_date.py` | AC1 授权早于保留期时按授权日期删除；保留期早于授权时按保留期删除；转写稿与产出保留 |
| `tests/test_ac2_object_storage.py` | AC2 三个副本删除后在 MinIO 中均不存在；桶内前缀对象数为 0 |
| `tests/test_ac3_extend_retention.py` | AC3 延期超授权 → 领域异常与 HTTP 422；边界（恰好等于授权日）允许；主管可延期 200；非主管 403 且库里 `retention_until` 不变；角色判定大小写不敏感、空角色不放行 |
| `tests/test_ac4_idempotent.py` | AC4 同日重复执行不报错、审计不重复；唯一约束兜底；同日补删时审计行累加 file_count / total_bytes；write_audit 三态返回 |
| `tests/test_ac5_notices_and_playback.py` | 到期前 7 天提醒、提醒唯一性、提醒列表接口、播放原音失效、有效期查询接口 |

取证脚本（生成逐条 AC 的真实运行日志）：

    python scripts/run_evidence.py --out ./evidence

## 7. 崩溃窗口与一致性

删除对象存储里的文件与更新数据库**不在同一个事务里**，实际顺序是：

    purge_keys 删对象  ->  更新 ip_audio_files 的 storage_deleted_at / purge_reason / deleted_at  ->  commit

对象存储没有事务，数据库有，所以两者之间存在窗口。下表逐条列出三种中断点及其后果。
前提：`app/storage.py::ObjectStorage.delete` **只吞掉「对象不存在」**（S3 返回 NoSuchKey / 404 / NoSuchBucket 时返回「未删除、0 字节」），其余 ClientError 一律**抛出**，不会被静默忽略；已经删成功的那一部分不回滚。

| 中断点 | 现象 | 下次重跑的行为 | 最终一致性 |
| --- | --- | --- | --- |
| ① 删了部分对象、还没写库就崩了 | 对象存储里一部分 key 已不存在，`ip_audio_files` 的 `storage_deleted_at` 仍是旧值 | 对已不存在的 key 再删是**幂等 no-op**（`delete` 返回「未删除、0 字节」，不报错）；没删到的 key 继续删；随后正常写 `storage_deleted_at` 并累加审计 | 一致。重跑补齐剩余删除，审计按当天唯一行累加，数字是各轮之和 |
| ② 对象全部删成功、还没 commit 就崩了 | 对象存储已空，库里的 `storage_deleted_at` / `deleted_at` 仍是旧值（事务回滚） | 重删全部 key 都是 no-op；库里的 `storage_deleted_at` 被重新标记一次；审计行因本轮 `file_count=0` 而保持上一轮数字不变 | 一致。对象已删 + 库标记已补，审计数字本就等于实际删除总量 |
| ③ commit 成功之后 | 库与对象存储都已更新，审计行已落库 | 无残留窗口：已软删除的文件不会再次进入删除集合（`_files_of` 过滤 `storage_deleted_at IS NOT NULL`），审计行存在且数字不变 | 一致 |

补充说明：

- **对象删成功但库写失败**时，唯一约束 `uq_ip_audit_audio_action_date` 与「按天唯一一行」的规则保证审计不会分裂成两行；
  同日补删会在同一行上累加 `file_count` / `total_bytes`（见 `app/purge.py::write_audit` 的 created / updated / skipped 三态）。
- **单个 key 删除失败**时，除「对象不存在」以外的错误会从 `ObjectStorage.delete` 抛出，该次 `purge_audio` 随之中断并抛出异常，
  不会把这一轮静默记成「已清理」。此时已删成功的那部分不回滚，重跑时按上表 ① 的路径收敛。
- 若需要「删除 + 写库」严格原子，只能把对象存储换成带版本标记的软删除 + 后台物理清理流程；
  本单按对象存储不可事务的常规做法实现，靠幂等重跑收敛。

## 8. 对接点（依赖其他工单的接口，用桩/mock 先行）

1. **身份与权限（平台 IAM 工单）**：默认 `IP_AUTH_MODE=stub`，调用者取 `IP_ACTOR_STUB_ID`。
   平台 IAM 就绪后切 `IP_AUTH_MODE=header`，由网关在请求头注入调用者标识；
   未注入时接口返回 401。切换点集中在 `app/api.py::current_actor`。
2. **嘉宾授权数据（嘉宾授权工单）**：本单读 `ip_guest_consents.valid_until`。
   正式环境由授权工单写入该表；当前迁移已建表，测试用夹具造虚构数据。
3. **录音与文件登记（音频入库工单）**：本单读 `ip_audios` / `ip_audio_files`。
   对象存储 key 约定为 `ip/{org_id}/{audio_id}/{role}-{uuid}.bin`，
   role 取 `original` / `preprocessed_wav` / `chunk`；若上游约定不同，只需改 key 生成处。
4. **工作台前端**：读 `GET /ip/audios/{id}/playback` 的 `playable` 决定「播放原音」按钮是否可用；
   读 `GET /ip/projects/{id}/notices` 渲染提醒。
5. **定时调度（部署侧）**：把 `POST /ip/tasks/purge-expired-audio` 挂到平台 cron / Airflow，
   或直接跑 `python -m app.scheduler --loop`。

## 9. 安全与数据

- 所有连接参数与密钥只从环境变量读取，仓库内不含任何真实凭据。
- 审计表只记文件数与字节数，不含任何音频内容、转写稿正文或文件内容。
- 测试数据全部虚构（`ORG-DEMO` / `SITE-DEMO` / `GUEST-DEMO-01`），不含真实个人信息或企业信息。
- 不引入向境外发送数据的第三方 SDK；对象存储与数据库均在客户自有环境内。
