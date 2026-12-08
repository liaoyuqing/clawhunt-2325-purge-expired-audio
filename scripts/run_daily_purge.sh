#!/usr/bin/env bash
# 每日定时任务入口：ip.purge_expired_audio
# 挂到 cron：0 3 * * *  /path/to/scripts/run_daily_purge.sh
set -euo pipefail

cd "$(dirname "$0")/.."

: "${DATABASE_URL:?DATABASE_URL is required}"
: "${S3_ENDPOINT_URL:?S3_ENDPOINT_URL is required}"
: "${S3_ACCESS_KEY_ID:?S3_ACCESS_KEY_ID is required}"
: "${S3_SECRET_ACCESS_KEY:?S3_SECRET_ACCESS_KEY is required}"
: "${S3_BUCKET:?S3_BUCKET is required}"

exec python -m app.scheduler --once
