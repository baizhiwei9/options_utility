#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
三级数据源回退获取器
akshare → tushare → 网页抓取

每个数据维度都有三级回退，确保数据不缺失。
"""

import os
import sys

import pandas as pd
import numpy as np
from datetime import datetime, timedelta
import warnings


def _tushare_token():
    """tushare token：统一 secrets 配置；读不到就是没有。

    子进程不继承调度器 sys.path，这里自行把 case/_lib 注入后再读 secrets。
    app_secrets 已按 COZE_SEC_* → 环境别名 → 配置文件查过并过滤占位值，
    所以库能 import 时不再回读环境变量（否则占位 token 会被当成真凭据）。
    只有库整体不可用时才退回环境变量，并按 token 长度再挡一次占位。
    """
    try:
        lib = os.path.abspath(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), '..', '_lib'))
        if os.path.isdir(lib) and lib not in sys.path:
            sys.path.insert(0, lib)
    except Exception:
        pass

    try:
        import app_secrets
    except Exception:
        tok = os.environ.get('TUSHARE_TOKEN', '') or ''
        return tok if len(tok) >= 32 and 'YOUR' not in tok.upper() else ''

    try:
        return app_secrets.get('tushare.token', default='') or ''
    except Exception as e:
        print(f"⚠️ 读取 tushare token 失败：{e}")
        return ''


# ========== 指数日线数据 ==========

def fetch_index_daily(symbol="sh000300", start_date="20140101"):
    """
    获取指数日线数据（三级回退）
    symbol: sh000300(沪深300), sh000905(中证500), sh000852(中证1000)
    """
    # Tier 1: akshare
    try:
        import akshare as ak
        df = ak.stock_zh_index_daily(symbol=symbol)
        df['date'] = pd.to_datetime(df['date'])
        df = df.set_index('date').sort_index()
        if len(df) > 100:
            print(f"    [akshare] {symbol}: {len(df)}条 ✓")
            return df, 'akshare'
    except Exception as e:
        print(f"    [akshare] {symbol} 失败: {e}")

    # Tier 2: tushare
    try:
        import tushare as ts
        token = _tushare_token()
        if not token:
            raise RuntimeError('未配置 tushare token')
        # 不调用 ts.set_token()：它会把 token 明文写进 ~/tk.csv（0644）。
        pro = ts.pro_api(token)
        ts_symbol = symbol.replace('sh', '').replace('sz', '')
        # tushare 指数代码格式: 000300.SH
        ts_code = ts_symbol + '.SH' if symbol.startswith('sh') else ts_symbol + '.SZ'
        df = pro.index_daily(ts_code=ts_code, start_date=start_date)
        if df is not None and len(df) > 0:
            df['trade_date'] = pd.to_datetime(df['trade_date'])
            df = df.set_index('trade_date').sort_index()
            df = df.rename(columns={'vol': 'volume'})
            if len(df) > 100:
                print(f"    [tushare] {symbol}: {len(df)}条 ✓")
                return df, 'tushare'
    except Exception as e:
        print(f"    [tushare] {symbol} 失败: {e}")

    # Tier 3: 网页抓取 (东方财富)
    try:
        df = _scrape_index_eastmoney(symbol)
        if df is not None and len(df) > 100:
            print(f"    [web] {symbol}: {len(df)}条 ✓")
            return df, 'web'
    except Exception as e:
        print(f"    [web] {symbol} 失败: {e}")

    print(f"    ✗ {symbol}: 所有数据源均失败!")
    return None, None


def _scrape_index_eastmoney(symbol):
    """从东方财富抓取指数历史数据"""
    import requests
    # 东方财富 API (公开接口，非官方文档)
    code_map = {
        'sh000300': '1.000300',
        'sh000905': '1.000905',
        'sh000852': '1.000852',
    }
    secid = code_map.get(symbol, '1.000300')
    url = (
        f"https://push2his.eastmoney.com/api/qt/stock/kline/get?"
        f"secid={secid}&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57"
        f"&klt=101&fqt=0&beg=20140101&end=20500101"
    )
    resp = requests.get(url, timeout=15)
    data = resp.json()
    klines = data.get('data', {}).get('klines', [])
    if not klines:
        return None
    rows = [k.split(',') for k in klines]
    df = pd.DataFrame(rows, columns=['date', 'open', 'close', 'high', 'low', 'volume', 'amount'])
    df['date'] = pd.to_datetime(df['date'])
    df = df.set_index('date').sort_index()
    for col in ['open', 'close', 'high', 'low', 'volume', 'amount']:
        df[col] = pd.to_numeric(df[col], errors='coerce')
    return df


# ========== 债券收益率数据 ==========

def fetch_bond_rate(start_date="20140101"):
    """
    获取中美国债收益率数据（三级回退）
    """
    # Tier 1: akshare
    try:
        import akshare as ak
        df = ak.bond_zh_us_rate(start_date=start_date)
        if df is not None and len(df) > 100:
            df['date'] = pd.to_datetime(df.iloc[:, 0])
            df = df.set_index('date').sort_index()
            print(f"    [akshare] bond: {len(df)}条 ✓")
            return df, 'akshare'
    except Exception as e:
        print(f"    [akshare] bond 失败: {e}")

    # Tier 2: tushare
    try:
        import tushare as ts
        token = _tushare_token()
        if not token:
            raise RuntimeError('未配置 tushare token')
        # 不调用 ts.set_token()：它会把 token 明文写进 ~/tk.csv（0644）。
        pro = ts.pro_api(token)
        # 中国国债收益率
        df_cn = pro.cn_cbond_yield(ts_code='1001.CB', start_date=start_date,
                                    fields='trade_date,curve_yield_10y')
        # 美国国债收益率 (通过 akshare 的备选接口)
        if df_cn is not None and len(df_cn) > 0:
            df_cn['trade_date'] = pd.to_datetime(df_cn['trade_date'])
            df_cn = df_cn.set_index('trade_date').sort_index()
            df_cn = df_cn.rename(columns={'curve_yield_10y': '中国国债收益率10年'})
            # 美国国债用 akshare 备选
            try:
                import akshare as ak
                df_us = ak.bond_investing_global(country="美国", index_name="美国10年期国债",
                                                  period="每日", start_date=start_date)
                if df_us is not None and len(df_us) > 0:
                    df_us['日期'] = pd.to_datetime(df_us['日期'])
                    df_us = df_us.set_index('日期').sort_index()
                    df_us = df_us.rename(columns={'收盘': '美国国债收益率10年'})
                    df = df_cn.join(df_us[['美国国债收益率10年']], how='left')
                    print(f"    [tushare+akshare备选] bond: {len(df)}条 ✓")
                    return df, 'tushare'
            except Exception:
                pass
    except Exception as e:
        print(f"    [tushare] bond 失败: {e}")

    # Tier 3: 网页抓取 ( investing.com 或 中国债券信息网)
    try:
        df = _scrape_bond_rate_chinabond()
        if df is not None and len(df) > 100:
            print(f"    [web] bond: {len(df)}条 ✓")
            return df, 'web'
    except Exception as e:
        print(f"    [web] bond 失败: {e}")

    print(f"    ✗ bond: 所有数据源均失败!")
    return None, None


def _scrape_bond_rate_chinabond():
    """从中国债券信息网抓取国债收益率"""
    import requests
    # 中国债券信息网 API (公开)
    url = "https://yield.chinabond.com.cn/cbweb-mn/yc/searchYc"
    params = {
        'xyzSelect': 'txy',
        'dession': '10',
        'startWorkDay': (datetime.now() - timedelta(days=3650)).strftime('%Y-%m-%d'),
        'endWorkDay': datetime.now().strftime('%Y-%m-%d'),
        'queryType': '1',
        'locale': 'cn_ZH',
    }
    try:
        resp = requests.post(url, data=params, timeout=15)
        data = resp.json()
        if 'ycList' in data:
            records = []
            for item in data['ycList']:
                records.append({
                    'date': pd.to_datetime(item.get('workDay', '')),
                    '中国国债收益率10年': float(item.get('yc', 0)) if item.get('yc') else np.nan,
                })
            df = pd.DataFrame(records)
            df = df.set_index('date').sort_index()
            return df
    except Exception:
        pass
    return None


# ========== 北向资金数据（已废弃，保留接口） ==========

def fetch_northbound():
    """
    获取北向资金数据（三级回退）
    注意：自2024-08-19起，北向资金数据已停披。
    此函数保留接口，但 D10 维度已改用 MFI 代理指标。
    """
    # Tier 1: akshare
    try:
        import akshare as ak
        df = ak.stock_hsgt_hist_em(symbol="沪股通")
        if df is not None and len(df) > 0:
            df['date'] = pd.to_datetime(df.iloc[:, 0])
            df = df.set_index('date').sort_index()
            # 检查数据是否有效（非全NaN）
            if '当日成交净买额' in df.columns:
                valid = df['当日成交净买额'].notna().sum()
                if valid > 100:
                    print(f"    [akshare] northbound: {len(df)}条 ({valid}有效) ✓")
                    return df, 'akshare'
                else:
                    print(f"    [akshare] northbound: 仅{valid}条有效，数据已停披")
    except Exception as e:
        print(f"    [akshare] northbound 失败: {e}")

    # Tier 2: tushare
    try:
        import tushare as ts
        token = _tushare_token()
        if not token:
            raise RuntimeError('未配置 tushare token')
        # 不调用 ts.set_token()：它会把 token 明文写进 ~/tk.csv（0644）。
        pro = ts.pro_api(token)
        df = pro.moneyflow_hsgt(start_date='20141101')
        if df is not None and len(df) > 0:
            df['trade_date'] = pd.to_datetime(df['trade_date'])
            df = df.set_index('trade_date').sort_index()
            print(f"    [tushare] northbound: {len(df)}条 ✓")
            return df, 'tushare'
    except Exception as e:
        print(f"    [tushare] northbound 失败: {e}")

    print(f"    ✗ northbound: 所有数据源均失败 (数据已停披)")
    return None, None


# ========== 统一接口 ==========

def fetch_all_data():
    """
    获取所有数据，返回 dict:
    {
        'index_300': (df, source),
        'index_500': (df, source),
        'index_1000': (df, source),
        'northbound': (df, source),
        'bond': (df, source),
    }
    """
    print("\n" + "=" * 70)
    print("三级数据源加载 (akshare → tushare → web)")
    print("=" * 70)

    result = {}

    print("\n  [1/4] 沪深300...")
    result['index_300'] = fetch_index_daily("sh000300")

    print("\n  [2/4] 中证500...")
    result['index_500'] = fetch_index_daily("sh000905")

    print("\n  [3/4] 中证1000...")
    result['index_1000'] = fetch_index_daily("sh000852")

    print("\n  [4/4] 债券收益率...")
    result['bond'] = fetch_bond_rate()

    # 打印数据源汇总
    print("\n  数据源汇总:")
    for key, (df, source) in result.items():
        if df is not None:
            print(f"    {key}: {source} ({len(df)}条)")
        else:
            print(f"    {key}: ✗ 失败")

    return result


if __name__ == "__main__":
    warnings.filterwarnings('ignore')
    data = fetch_all_data()
