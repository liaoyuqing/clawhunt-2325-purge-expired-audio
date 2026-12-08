"""数据库会话工厂（SQLAlchemy 2.x 同步引擎）。"""
from __future__ import annotations

from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

_ENGINE: Engine | None = None
_FACTORY: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    """返回进程级单例引擎；连接串只来自环境变量 DATABASE_URL。"""
    global _ENGINE
    if _ENGINE is None:
        dsn = settings.database_url
        if not dsn:
            raise RuntimeError("DATABASE_URL is not set: export it before using the data layer")
        _ENGINE = create_engine(dsn, pool_pre_ping=True, future=True)
    return _ENGINE


def get_session_factory() -> sessionmaker[Session]:
    global _FACTORY
    if _FACTORY is None:
        _FACTORY = sessionmaker(bind=get_engine(), expire_on_commit=False, class_=Session, future=True)
    return _FACTORY


def get_session() -> Session:
    """FastAPI 依赖：每请求一个会话。"""
    return get_session_factory()()
