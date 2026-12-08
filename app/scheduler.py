"""每日定时任务调度器：ip.purge_expired_audio。

生产部署：把 scripts/run_daily_purge.sh（或等价入口）挂到 cron / Airflow 每日触发。
本模块提供纯 Python 的可嵌入调度入口，便于在容器内以 sidecar 方式运行：

    python -m app.scheduler --once          # 立即执行一次
    python -m app.scheduler --loop          # 常驻，每天在配置时刻执行一次

幂等：同一天重复执行不会报错，也不会重复记审计。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
import time
from zoneinfo import ZoneInfo

from app.config import settings
from app.db import get_session_factory
from app.purge import run_purge
from app.storage import ObjectStorage

log = logging.getLogger("ip.scheduler")


def run_once(run_date: dt.date | None = None) -> dict:
    """执行一次清理并返回报告。"""
    factory = get_session_factory()
    with factory() as session:
        report = run_purge(
            session,
            ObjectStorage(),
            run_date=run_date,
            notice_days=settings.ip_notice_days,
            actor="scheduler",
        )
        return report.as_dict()


def next_run_at(now: dt.datetime) -> dt.datetime:
    """下一个执行时刻（每天同一时刻）。"""
    tz = ZoneInfo(settings.ip_purge_timezone)
    local = now.astimezone(tz)
    target = local.replace(
        hour=settings.ip_purge_hour,
        minute=settings.ip_purge_minute,
        second=0,
        microsecond=0,
    )
    if target <= local:
        target = target + dt.timedelta(days=1)
    return target


def loop() -> int:
    tz = ZoneInfo(settings.ip_purge_timezone)
    while True:
        now = dt.datetime.now(tz)
        target = next_run_at(now)
        wait = max(0.0, (target - now).total_seconds())
        log.info("next run at %s (in %.0f s)", target.isoformat(), wait)
        time.sleep(wait)
        result = run_once()
        log.info("purge done: %s", json.dumps(result, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.scheduler")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--once", action="store_true", help="立即执行一次后退出")
    group.add_argument("--loop", action="store_true", help="常驻，每日定时执行")
    parser.add_argument("--run-date", type=dt.date.fromisoformat, default=None)
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if args.once:
        print(json.dumps(run_once(args.run_date), ensure_ascii=False, indent=2))
        return 0
    return loop()


if __name__ == "__main__":
    sys.exit(main())
