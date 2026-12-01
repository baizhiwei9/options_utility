#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.1Δ 偏度（skew10）按历史链回算 → 落 case 汇总 JSON

## 为什么需要

`alert/tasks/skew10.py` 是**当日盘中/收盘**跑的：它取实时链、用 `M.TODAY`
选月，再把 `{标的: skew10}` 交给 `case_summary.write_summary('skew10', ...)`。
只要当天没跑（或链里没有 IV），`outputs/<date>_skew10.json` 就是
`items: {}`，dashboard 的 5 个「0.1Δ偏度」格恒空。

而 DataHub 的 `chain_daily` 里有逐合约历史快照（close / iv / oi / spot），
偏度本身是可以按历史日回算的纯计算量。本模块就补这一层：

    chain_daily(某交易日) → prepare_chain(spot, 该日) → risk_layer.skew10()

口径完全复用 `calc/risk_layer.py`（选月 DTE>20、0.1Δ 插值、翼部货币性护栏），
不另写一套算法，避免「同一指标两个口径」。

## 用法

    python3 calc/skew10_backfill.py                # 用链里 IV 最全的最新一天
    python3 calc/skew10_backfill.py --date 20261130
    python3 calc/skew10_backfill.py --dry-run
"""

import argparse
import datetime
import os
import sqlite3
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import calc.risk_layer as M                      # noqa: E402
from alert.notifier.case_summary import write_summary  # noqa: E402

DEFAULT_CHAIN_DB = os.path.expanduser('~/.local/share/datahub/datahub.db')

# 五轨 + 沪深300（与 config/targets.py 对齐；dashboard 只用五轨）
TARGETS = [
    ('300ETF', '510300'), ('500ETF', '510500'), ('创业板ETF', '159915'),
    ('科创50ETF', '588000'), ('中证1000', 'MO'), ('沪深300', 'IO'),
]


def _latest_iv_date(db_path, underlying='510300'):
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        'SELECT MAX(trade_date) FROM chain_daily WHERE underlying=? AND iv IS NOT NULL',
        (underlying,)).fetchone()
    conn.close()
    return row[0] if row else None


def _chain_for(db_path, underlying, trade_date):
    """读某标的某日的链，返回 (chain, spot)。chain 结构同 risk_layer.prepare_chain。"""
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        'SELECT maturity, call_put, strike, close, iv, oi, vol, spot_price '
        'FROM chain_daily WHERE underlying=? AND trade_date=?',
        (underlying, trade_date)).fetchall()
    conn.close()
    chain, spots = {}, []
    for maturity, cp, strike, close, iv, oi, vol, spot in rows:
        bucket = chain.setdefault(str(maturity), {'calls': [], 'puts': []})
        item = {'k': strike, 'price': close, 'iv': iv, 'oi': oi, 'vol': vol}
        if cp == 'C':
            bucket['calls'].append(item)
        elif cp == 'P':
            bucket['puts'].append(item)
        if spot:
            spots.append(float(spot))
    spot = max(set(spots), key=spots.count) if spots else None
    return chain, spot


def compute(db_path, trade_date):
    today = datetime.datetime.strptime(trade_date, '%Y%m%d').date()
    out = {}
    for name, underlying in TARGETS:
        chain, spot = _chain_for(db_path, underlying, trade_date)
        if not chain or not spot:
            print(f'  {name}: 无链或无现价，跳过')
            continue
        months = M.prepare_chain(chain, spot, today)
        val, info = M.skew10(months, spot)
        out[name] = val
        print(f'  {name}: skew10={val}  spot={spot}  {info or ""}')
    return out


def main():
    ap = argparse.ArgumentParser(description='按历史链回算 0.1Δ 偏度')
    ap.add_argument('--db', default=DEFAULT_CHAIN_DB)
    ap.add_argument('--date', default=None)
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()

    dt = a.date or _latest_iv_date(a.db)
    if not dt:
        raise SystemExit('[skew10] 链库里没有任何带 IV 的交易日')
    print(f'[skew10] 回算 {dt}')
    vals = compute(a.db, dt)
    items = {k: v for k, v in vals.items() if v is not None}
    print(f'[skew10] 有效 {len(items)}/{len(vals)}: {items}')
    if a.dry_run:
        return
    if not items:
        raise SystemExit('[skew10] 无有效值，不写汇总')
    write_summary('skew10', items, dt)
    print(f'[skew10] 已写汇总 outputs/{dt}_skew10.json')


if __name__ == '__main__':
    main()