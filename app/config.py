"""配置：所有连接参数与密钥只从环境变量读取，不写入代码或仓库。"""
from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 数据库（PostgreSQL 16）
    database_url: str = Field(default="", validation_alias="DATABASE_URL")

    # 对象存储（MinIO / S3 兼容）
    s3_endpoint_url: str = Field(default="", validation_alias="S3_ENDPOINT_URL")
    s3_access_key_id: str = Field(default="", validation_alias="S3_ACCESS_KEY_ID")
    s3_secret_access_key: str = Field(default="", validation_alias="S3_SECRET_ACCESS_KEY")
    s3_region: str = Field(default="us-east-1", validation_alias="S3_REGION")
    s3_bucket: str = Field(default="ip-audio", validation_alias="S3_BUCKET")

    # 业务参数
    ip_notice_days: int = Field(default=7, validation_alias="IP_NOTICE_DAYS")
    ip_purge_hour: int = Field(default=3, validation_alias="IP_PURGE_HOUR")
    ip_purge_minute: int = Field(default=17, validation_alias="IP_PURGE_MINUTE")
    ip_purge_timezone: str = Field(default="UTC", validation_alias="IP_PURGE_TIMEZONE")

    # 身份对接点：stub = 内置桩（默认，便于独立跑通）；header = 读取请求头，等待平台 IAM 工单对接
    ip_auth_mode: str = Field(default="stub", validation_alias="IP_AUTH_MODE")
    ip_actor_stub_id: str = Field(default="actor-stub", validation_alias="IP_ACTOR_STUB_ID")
    # stub 模式下的调用者角色；延期接口只允许 supervisor 角色调用（防越权）
    ip_actor_stub_role: str = Field(default="supervisor", validation_alias="IP_ACTOR_STUB_ROLE")

    # HTTP 服务
    ip_serve_host: str = Field(default="", validation_alias="IP_SERVE_HOST")
    ip_serve_port: int = Field(default=8080, validation_alias="IP_SERVE_PORT")

    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")


settings = Settings()
