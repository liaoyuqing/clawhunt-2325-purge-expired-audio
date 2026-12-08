"""命令行入口：演示 / 运维触发 ip.purge_expired_audio。

用法：
    python -m app.cli purge                 # 执行一次清理（幂等）
    python -m app.cli purge --run-date 2026-12-01
    python -m app.cli plan                  # 只看有效截止日判定，不删除
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys

from app.db import get_session_factory
from app.purge import plan_audios, run_purge
from app.storage import ObjectStorage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.cli", description="ip.purge_expired_audio CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_purge = sub.add_parser("purge", help="执行一次到期清理")
    p_purge.add_argument("--run-date", type=dt.date.fromisoformat, default=None)
    p_purge.add_argument("--notice-days", type=int, default=7)

    p_plan = sub.add_parser("plan", help="只打印有效截止日判定，不做任何删除")
    p_plan.add_argument("--run-date", type=dt.date.fromisoformat, default=None)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    factory = get_session_factory()
    with factory() as session:
        if args.cmd == "plan":
            run_date = args.run_date or dt.date.today()
            plans = plan_audios(session, run_date)
            rows = [
                {
                    "audio_id": p.audio_id,
                    "project_id": p.project_id,
                    "retention_until": p.retention_until.isoformat(),
                    "consent_valid_until": p.consent_until.isoformat() if p.consent_until else None,
                    "effective_until": p.effective_until.isoformat(),
                    "expired": p.expired,
                    "purge_reason": p.purge_reason,
                }
                for p in plans
            ]
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return 0

        storage = ObjectStorage()
        report = run_purge(
            session,
            storage,
            run_date=args.run_date,
            notice_days=args.notice_days,
        )
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
        return 0


if __name__ == "__main__":
    sys.exit(main())
