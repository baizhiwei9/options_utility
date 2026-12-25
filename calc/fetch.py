#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期权合约采集兼容层（统一走 DataHub / AKData）。

所有降级、数据源调度都在 DataHub 统一层完成；本模块不再直连
AKShare / Tushare / 新浪 / 东方财富 / iFinD。保留旧函数签名与输出字段。
"""

import os

from calc import option_hub

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# 采集源名称（兼容旧引用）
SOURCE_AKSHARE = 'akshare'
SOURCE_TUSHARE = 'tushare'
SOURCE_SINA = 'sina_web'
SOURCE_EASTMONEY = 'eastmoney'
SOURCE_IFIND = 'ifind'
SOURCE_DATAHUB = 'datahub'

# 标的代码映射表
TARGET_MAP = {
    '300ETF': {
        'sina_code': '510300', 'sina_exchange': 'SSE',
        'ts_exchange': 'SSE', 'ts_opt_code': '510300',
        'ak_symbol': '510300',
    },
    '500ETF': {
        'sina_code': '510500', 'sina_exchange': 'SSE',
        'ts_exchange': 'SSE', 'ts_opt_code': '510500',
        'ak_symbol': '510500',
    },
    '创业板ETF': {
        'sina_code': '159915', 'sina_exchange': 'SZSE',
        'ts_exchange': 'SZSE', 'ts_opt_code': '159915',
        'ak_symbol': '159915',
    },
    '科创50ETF': {
        'sina_code': '588000', 'sina_exchange': 'SSE',
        'ts_exchange': 'SSE', 'ts_opt_code': '588000',
        'ak_symbol': '588000',
    },
    '沪深300': {
        'sina_code': 'IO', 'sina_exchange': 'CFFEX',
        'ts_exchange': 'CFFEX', 'ts_opt_code': 'IO',
        'ak_symbol': 'IO',
    },
    '中证1000': {
        'sina_code': 'MO', 'sina_exchange': 'CFFEX',
        'ts_exchange': 'CFFEX', 'ts_opt_code': 'MO',
        'ak_symbol': 'MO',
    },
}


def _normalize_contracts(contracts, source=None):
    """把 option_hub 合约转换成旧结构（option_type/strike），并保留扩展字段。"""
    normalized = []
    for c in contracts or []:
        if c.get('oi', 0) == 0 and c.get('volume', 0) == 0:
            continue
        norm = {
            'ts_code': c.get('ts_code', ''),
            'option_type': c.get('call_put', ''),
            'strike': float(c.get('exercise_price', c.get('strike', 0)) or 0),
            'maturity_date': str(c.get('maturity_date', '')).replace('-', ''),
            'close': float(c.get('close', 0) or 0),
            'volume': int(c.get('volume', 0) or 0),
            'oi': int(c.get('oi', 0) or 0),
            'amount': float(c.get('amount', 0) or 0),
        }
        for key in ('iv', 'bid', 'ask', 'bid_vol', 'ask_vol', 'prev_settle',
                    'quote_time', '_data_source', '_row_source', '_hist',
                    '_realtime', '_price_basis'):
            if key in c:
                norm[key] = c[key]
        if norm['option_type'] in ('C', 'P'):
            normalized.append(norm)
    return normalized


def get_option_chain(target_name, trade_date=None, levels=None):
    """获取期权合约链（统一 DataHub / AKData）。

    Returns:
        (contracts_list, source_name, error_msg)
    """
    if target_name not in TARGET_MAP:
        return [], None, f'未知标的: {target_name}'
    cfg = TARGET_MAP[target_name]
    contracts, err, meta = option_hub.get_contracts(
        cfg['sina_code'], trade_date=trade_date, exchange=cfg['sina_exchange'],
        nearest=None, mode='auto')
    if not contracts:
        return [], None, err or 'DataHub 无期权数据'
    normalized = _normalize_contracts(contracts)
    n_call = sum(1 for c in normalized if c['option_type'] == 'C')
    n_put = sum(1 for c in normalized if c['option_type'] == 'P')
    if not normalized or n_call == 0 or n_put == 0:
        return [], None, f'datahub: Call={n_call}/Put={n_put} 不完整'
    source = option_hub.source_label(meta) if meta else SOURCE_DATAHUB
    return normalized, source, ''


def get_all_targets(trade_date=None, levels=None):
    """获取全部标的的合约链，返回 dict {target_name: contracts} 及各源/错误。"""
    results = {}
    sources = {}
    errors = {}
    failed_count = 0

    for name in TARGET_MAP:
        contracts, source, error = get_option_chain(name, trade_date, levels)
        results[name] = contracts
        sources[name] = source
        errors[name] = error
        if not contracts:
            failed_count += 1

    all_failed = failed_count == len(TARGET_MAP)
    return results, sources, errors, all_failed


if __name__ == '__main__':
    print('测试 DataHub 期权数据采集...')
    test_target = '300ETF'
    contracts, source, error = get_option_chain(test_target)
    if contracts:
        print(f'✅ {test_target}: {source} 源, {len(contracts)} 个合约')
        print(f'   Call: {sum(1 for c in contracts if c["option_type"]=="C")}')
        print(f'   Put:  {sum(1 for c in contracts if c["option_type"]=="P")}')
        print(f'   样例: {contracts[0]}')
    else:
        print(f'❌ {test_target}: 失败, {error}')
