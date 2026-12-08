#!/usr/bin/env bash
# 期权隐含上下行概率日更（5/20 交易日）
# 建议 crontab：工作日 16:40（日线落库后）
# 手动执行：bash run/tail_daily.sh [--days 3|--latest]
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
mkdir -p logs
exec /usr/bin/flock -n /tmp/tail_daily.lock /usr/bin/python3 cli.py tail-prob "$@" >> logs/tail_daily.log 2>&1
