#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期权链库 → 业务时序库 的桥接（一次性/按日增量）

## 为什么需要

`data/options.db` 的 `series_store` 里 `oi_history` / `volume_history` /
`pcr_history` 三种数据类型，原本由 `calc/oi_backfill.py`、
`alert/tasks/pcr_macd_task.py --backfill` 各自用 tushare `opt_daily`
现场拉取后写入。一旦这两个入口没跑（例如服务器只跑预警、没跑回填），
业务侧 `load_series` 读到空字典：
  - `oi_daily` / `oi_volume` 判不出异常（无昨日基数）
  - `pcr_macd` 算不出 MACD（PCR 历史不足）
页面上的期权格随之整片空白。

数据其实已经在 DataHub 的 `chain_daily`（逐合约日频快照，含 oi/vol/iv/close）。
本模块只做「同一份数据换个存放位置」，不重新取数、不补零、不插值：

    chain_daily(trade_date, underlying, maturity, call_put, strike, oi, vol)
        → oi_history[date][{maturity}_{call_put}_{strike}] = oi
        → volume_history[date][key] = {'volume': vol, 'oi': oi}
        → pcr_history[date] = {pcr, near_pcr, call_oi, put_oi, total_oi, near_expiry}

口径与 `calc/oi_backfill.py` / `pcr_macd_task.backfill_pcr_history` 完全对齐，
所以写进去之后上游无需改动即可读取。

## 用法

    python3 calc/chain_bridge.py --dry-run          # 只统计，不写库
    python3 calc/chain_bridge.py                    # 写入 series_store
    python3 calc/chain_bridge.py --targets 588000,510300 --series oi,pcr

约定：`oi` 为 NULL 的日不下发（akshare 盘中快照无持仓），避免把空值当 0 写进
历史，污染「昨日持仓」基数与 PCR。
"""

import argparse
import os
import sqlite3
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import config.opt_store as _store  # noqa: E402
from config.targets import MONITOR_TARGETS, TARGET_CONFIG  # noqa: E402

DEFAULT_CHAIN_DB = os.path.expanduser('~/.local/share/datahub/datahub.db')

# chain_daily.underlying → 标的展示名（与 config/targets.py 对齐）
UNDERLYING_TO_TARGET = {
    cfg['code']: name for name, cfg in TARGET_CONFIG.items()
}
# 额外纳入 沪深300(IO)：它不在 MONITOR_TARGETS 里，但 basis/oi 历史里有它
UNDERLYING_TO_TARGET.setdefault('IO', '沪深300')


def load_chain(db_path, start=None, end=None, underlyings=None):
    """读 chain_daily，返回 [(underlying, trade_date, maturity, call_put, strike, oi, vol)]。"""
    if not os.path.exists(db_path):
        raise SystemExit(f'[bridge] chain 库不存在: {db_path}')
    conn = sqlite3.connect(db_path)
    sql = ('SELECT underlying, trade_date, maturity, call_put, strike, oi, vol '
           'FROM chain_daily WHERE 1=1')
    args = []
    if start:
        sql += ' AND trade_date>=?'; args.append(str(start))
    if end:
        sql += ' AND trade_date<=?'; args.append(str(end))
    if underlyings:
        ph = ','.join('?' * len(underlyings))
        sql += f' AND underlying IN ({ph})'; args.extend(underlyings)
    sql += ' ORDER BY trade_date'
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return rows


def build_series(rows):
    """把链行折叠成 {target: {'oi': {...}, 'vol': {...}, 'pcr': {...}}}。"""
    out = {}
    for underlying, td, maturity, cp, strike, oi, vol in rows:
        target = UNDERLYING_TO_TARGET.get(underlying)
        if not target:
            continue
        key = f'{maturity}_{cp}_{strike}'
        slot = out.setdefault(target, {'oi': {}, 'vol': {}, 'pcr': {}})

        if oi is not None:
            slot['oi'].setdefault(str(td), {})[key] = int(oi)
            slot['vol'].setdefault(str(td), {})[key] = {
                'volume': int(vol or 0), 'oi': int(oi)}
            agg = slot['pcr'].setdefault(str(td), {
                'call_oi': 0, 'put_oi': 0, 'near_c': {}, 'near_p': {}})
            if cp == 'C':
                agg['call_oi'] += int(oi)
            elif cp == 'P':
                agg['put_oi'] += int(oi)
            if cp in ('C', 'P'):
                side = 'near_c' if cp == 'C' else 'near_p'
                agg[side].setdefault(str(maturity), 0)
                agg[side][str(maturity)] += int(oi)
    return out


def finalize_pcr(raw_pcr):
    """{date: {call_oi, put_oi, near_c, near_p}} → 上游 payload 结构。"""
    out = {}
    for td, agg in raw_pcr.items():
        call_oi, put_oi = agg['call_oi'], agg['put_oi']
        if call_oi <= 0:
            continue
        pcr = round(float(put_oi) / float(call_oi), 6)
        expiries = sorted(set(agg['near_c']) | set(agg['near_p']))
        near_expiry = expiries[0] if expiries else None
        if near_expiry:
            near_call = agg['near_c'].get(near_expiry, 0)
            near_put = agg['near_p'].get(near_expiry, 0)
            near_pcr = round(float(near_put) / float(near_call), 6) if near_call > 0 else pcr
        else:
            near_pcr = pcr
        out[td] = {
            'pcr': pcr,
            'near_pcr': near_pcr,
            'call_oi': int(call_oi),
            'put_oi': int(put_oi),
            'total_oi': int(call_oi + put_oi),
            'near_expiry': near_expiry,
        }
    return out


def bridge(db_path, targets=None, series=('oi', 'vol', 'pcr'), dry_run=False, verbose=True):
    rows = load_chain(db_path)
    if targets:
        allow = {UNDERLYING_TO_TARGET.get(cfg['code'], name)
                 for name, cfg in TARGET_CONFIG.items() if name in targets}
        allow |= {name for name in targets}
    else:
        allow = None

    built = build_series(rows)
    report = []
    for target, slot in sorted(built.items()):
        if allow is not None and target not in allow:
            continue
        dates_oi = sorted(slot['oi'])
        if not dry_run:
            if 'oi' in series and slot['oi']:
                _store.upsert_days(_store.SERIES_OI, target, slot['oi'])
            if 'vol' in series and slot['vol']:
                _store.upsert_days(_store.SERIES_VOLUME, target, slot['vol'])
            if 'pcr' in series and slot['pcr']:
                pcr_payload = finalize_pcr(slot['pcr'])
                if pcr_payload:
                    _store.upsert_days(_store.SERIES_PCR, target, pcr_payload)
        report.append({
            'target': target,
            'days': len(dates_oi),
            'first': dates_oi[0] if dates_oi else None,
            'last': dates_oi[-1] if dates_oi else None,
            'contracts_last': len(slot['oi'].get(dates_oi[-1], {})) if dates_oi else 0,
        })

    if verbose:
        print(f"[bridge] 链行 {len(rows)} 条 → {len(built)} 个标的"
              f"{'（dry-run 不写库）' if dry_run else ''}")
        for r in report:
            print(f"  {r['target']}: {r['days']} 天 "
                  f"({r['first']} ~ {r['last']})，末日合约 {r['contracts_last']}")
        if not dry_run:
            print(f"[bridge] 已写入 {_store.DB_PATH}")
    return report


def main():
    ap = argparse.ArgumentParser(description='期权链库桥接到 series_store')
    ap.add_argument('--db', default=DEFAULT_CHAIN_DB, help='chain_daily 所在库')
    ap.add_argument('--targets', default='', help='逗号分隔标的，缺省全部')
    ap.add_argument('--series', default='oi,vol,pcr', help='oi,vol,pcr 组合')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()
    targets = [t for t in a.targets.split(',') if t] or None
    series = tuple(s for s in a.series.split(',') if s)
    bridge(a.db, targets=targets, series=series, dry_run=a.dry_run)


if __name__ == '__main__':
    main()