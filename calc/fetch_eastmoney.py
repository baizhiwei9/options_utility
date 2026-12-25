#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期权行情兼容层（历史名沿用）

⚠️ 这里不再包含任何东方财富/新浪/交易所直连代码。
所有期权链与标的现货统一经 calc.option_hub → DataHub / AKData 获取。
保留旧文件名和函数名，仅供既有调用方无痛迁移。
"""

from __future__ import annotations

from datetime import datetime

from calc import option_hub

# 统一标的配置（保持既有键/字段，供旧调用方读取）
TARGET_CONFIG = {
    "510300": {"name": "300ETF", "exchange": "SSE", "type": "ETF", "mult": 10000},
    "510500": {"name": "500ETF", "exchange": "SSE", "type": "ETF", "mult": 10000},
    "588000": {"name": "科创50ETF", "exchange": "SSE", "type": "ETF", "mult": 10000},
    "159915": {"name": "创业板ETF", "exchange": "SZSE", "type": "ETF", "mult": 10000},
    "IO": {"name": "沪深300(IO)", "exchange": "CFFEX", "type": "IDX", "mult": 100, "idx": "000300.SH", "prefix": "IO"},
    "MO": {"name": "中证1000(MO)", "exchange": "CFFEX", "type": "IDX", "mult": 100, "idx": "000852.SH", "prefix": "MO"},
}

# 旧常量保留为空/占位，避免外部 import 报错；不得再用于直连
HEADERS = {}


def fetch_option_chain(symbol: str, exchange: str = None, trade_date: str = None,
                       mode: str = "auto", nearest: int = None) -> tuple:
    """返回 (chain_dict, error_msg)；数据来自 DataHub / AKData。"""
    cfg = TARGET_CONFIG.get(symbol)
    if not cfg and not option_hub.resolve_symbol(symbol):
        return {}, f"不支持的标的: {symbol}"
    try:
        chain, err = option_hub.get_chain(
            symbol, trade_date=trade_date, mode=mode, nearest=nearest)
        return (chain, None) if chain else ({}, err or "无期权数据")
    except Exception as e:  # noqa: BLE001
        print(f"[ERROR] fetch_option_chain({symbol}) 异常: {e}")
        return {}, str(e)


def get_spot_price(symbol: str, trade_date: str = None, mode: str = "auto") -> float:
    """标的现价（历史/当日安全）；失败返回 0.0。"""
    cfg = TARGET_CONFIG.get(symbol)
    if not cfg and not option_hub.resolve_symbol(symbol):
        return 0.0
    try:
        p = option_hub.get_spot(symbol, trade_date=trade_date, mode=mode)
        return float(p) if p else 0.0
    except Exception as e:  # noqa: BLE001
        print(f"[WARN] 获取标的现价失败 {symbol}: {e}")
        return 0.0


def fetch_all_options(trade_date: str = None, mode: str = "auto") -> dict:
    all_symbols = list(TARGET_CONFIG.keys())
    results = {}
    for sym in all_symbols:
        cfg = TARGET_CONFIG[sym]
        print(f"[INFO] 正在获取 {cfg['name']}({sym}) 期权链（DataHub/AKData）...")
        chain, err = fetch_option_chain(sym, trade_date=trade_date, mode=mode)
        if err:
            print(f"  [FAIL] {err}")
        else:
            total_contracts = sum(
                len(exp_data["calls"]) + len(exp_data["puts"])
                for exp_data in chain.values()
            )
            print(f"  [OK] {len(chain)}个到期月, 共{total_contracts}个合约")
        results[sym] = (chain, err)
    return results


def _smoke_test():
    print("=" * 70)
    print("期权统一数据网关 冒烟测试（DataHub / AKData）")
    print(f"测试时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 70)
    all_results = fetch_all_options()
    print()
    success = fail = 0
    for sym, (chain, err) in all_results.items():
        cfg = TARGET_CONFIG[sym]
        if err:
            print(f"  [FAIL] {cfg['name']}({sym}): {err}")
            fail += 1
            continue
        total = sum(len(v["calls"]) + len(v["puts"]) for v in chain.values())
        spot = get_spot_price(sym)
        print(f"  [ OK ] {cfg['name']}({sym}): {len(chain)}个到期月, {total}合约, 现价={spot:.4f}")
        success += 1
    print(f"总计: {success}成功, {fail}失败, 共{len(all_results)}个标的")
    return success == len(all_results)


if __name__ == "__main__":
    raise SystemExit(0 if _smoke_test() else 1)
