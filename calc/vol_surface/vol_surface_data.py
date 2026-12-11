#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
波动率曲面数据模块 — 5个标的期权 IV 曲面构建

标的:
  沪深300(IO) / 中证1000(MO) / 科创50(588000) / 中证500(510500) / 创业板(159915)

数据源:
  IO/MO: option_cffex_hs300/zz1000_spot_sina (CFFEX Sina)
  588000/510500: option_finance_board (SSE)
  159915: option_current_day_szse (SZSE)
  VIX: data_hub 自算（vix_history，CBOE 法；不取第三方 QVIX）
"""

import os
import sys
import json
import math
import traceback
from datetime import datetime, date
from statistics import mean, stdev

import numpy as np
import pandas as pd
import akshare as ak

# 降级数据源
try:
    import tushare as ts
except ImportError:
    ts = None
try:
    import requests as _requests
except ImportError:
    _requests = None

# 运行期状态目录：case 框架下用 CASE_DATA_DIR（持久、gitignore），否则就地
DATA_DIR = os.environ.get('CASE_DATA_DIR') or os.path.dirname(os.path.abspath(__file__))

# ================================================================
# VIX（自算 CBOE 法）—— 唯一真源：data_hub.collectors.misc.vix_history
# ================================================================
# 2026-11-20 主人明确：报告里应是 VIX，不是 QVIX。
# 原 QVIX 走 akshare index_option_*_qvix，接口不稳且单位混乱
# （akshare 返回「点」，旧展示又 ×100，曾出现 7550% 这种荒谬值）。
# 这里统一改为 data_hub 自算 VIX（与 14:30 顶底监控同一真源）。
DATAHUB_ROOT = os.environ.get(
    'DATAHUB_ROOT', '/opt/coze/.fuse_drive/dataHub_三级体系')

# vol_surface 标的 → data_hub VIX_KEYS
VIX_KEY_MAP = {
    'IO': '300ETF',
    'MO': 'MO',
    'KCB': '科创50ETF',
    '500ETF': '500ETF',
    'CYB': '创业板ETF',
}


HISTORY_FILE = os.path.join(DATA_DIR, 'vol_surface_history.json')


def fetch_selfcalc_vix():
    """取五宽基自算 VIX（CBOE 法）。

    先走实时链（收盘后取到的是当日收盘快照），失败的标的再退回收盘库。
    返回 {underlying: {'value': 19.69, 'trade_date': '...', 'source': ...}}
    value 单位为「点」（与 VIX 惯例一致，19.69 表示 19.69%）。
    任何标的取不到就不出现在结果里 —— 不估算、不编造。
    """
    out = {}
    try:
        if DATAHUB_ROOT not in sys.path:
            sys.path.insert(0, DATAHUB_ROOT)
        from data_hub.collectors.misc import vix_history as _vh
        keys = list(VIX_KEY_MAP.values())
        data = _vh.get_all_vix_percentiles(
            keys=keys, realtime=True, time_budget_sec=90) or {}
        missing = [k for k in keys
                   if not (data.get(k) or {}).get('vix')]
        if missing:
            try:
                fallback = _vh.get_all_vix_percentiles_close_only(
                    keys=missing) or {}
                data.update(fallback)
            except Exception as e:
                print(f"    [VIX] 收盘库兜底失败: {e}")
        for u, key in VIX_KEY_MAP.items():
            d = data.get(key) or {}
            v = d.get('vix')
            if v is None:
                print(f"    [VIX] {u}({key}) 无数据")
                continue
            out[u] = {
                'value': float(v),
                'trade_date': d.get('trade_date'),
                'source': d.get('source'),
                'stale': d.get('stale'),
            }
            print(f"    [VIX] {u}({key}) = {float(v):.2f} "
                  f"({d.get('trade_date')}, {d.get('source')})")
    except Exception as e:
        print(f"    [VIX] 自算 VIX 获取失败: {e}")
    return out

# ================================================================
# 标的配置
# ================================================================
UNDERLYINGS = {
    'IO': {
        'name': '沪深300',
        'type': 'index_option',
        'board_symbol': '沪深300股指期权',
        # 2026-11-30 重校准：原 (0.12, 0.20) 上沿过窄。沪深300 IV 常规
        # 15%~22%，2024-02 极端 40%+，上沿放到 32% 只留真正极端
        'iv_range': (0.10, 0.32),
        'rf': 0.015,
        'div_yield': 0.0,
        'index_symbol': 'sh000300',
    },
    'MO': {
        'name': '中证1000',
        'type': 'index_option',
        'board_symbol': '中证1000股指期权',
        # 2026-11-30 重校准：原上限 35% 压在常态上沿（近 11 日中位 30.4%、
        # 区间 19.4%~39.0%），导致 35.3% 这种正常偏高也被判越界
        'iv_range': (0.14, 0.45),
        'rf': 0.015,
        'div_yield': 0.0,
        'index_symbol': 'sh000852',
    },
    'KCB': {
        'name': '科创50',
        'type': 'etf_option',
        'exchange': 'sse',
        'board_symbol': '华夏科创50ETF期权',
        'etf_symbol': 'sh588000',
        # 2026-11-30 重校准：原上限 40% 比该标的近 11 日最低值(42.3%)还低，
        # 等于永久告警；科创50 IV 中枢 45%~55%，上沿放到 65%
        'iv_range': (0.25, 0.65),
        'rf': 0.015,
        'div_yield': 0.01,
    },
    '500ETF': {
        'name': '中证500',
        'type': 'etf_option',
        'exchange': 'sse',
        'board_symbol': '南方中证500ETF期权',
        'etf_symbol': 'sh510500',
        # 2026-11-30 重校准：与中证1000 同档重设
        'iv_range': (0.14, 0.42),
        'rf': 0.015,
        'div_yield': 0.01,
    },
    'CYB': {
        'name': '创业板',
        'type': 'etf_option',
        'exchange': 'szse',
        'etf_symbol': 'sz159915',
        # 2026-11-30 重校准：创业板 IV 中枢 40%~50%（近 7 日中位 48.2%、
        # 区间 39.5%~81.2%），原上限 40% 造成 7 天里 6 天误报
        'iv_range': (0.22, 0.68),
        'rf': 0.015,
        'div_yield': 0.01,
    },
}


# ================================================================
# 数据源降级配置 (4级)
# ================================================================
# Level 1: akshare (默认)
# Level 2: tushare (需要 token)
# Level 3: 本地金融数据技能 (data_fetcher_multi_source / 本地缓存)
# Level 4: 网页抓取 (直接 HTTP 请求交易所/财经网站)

def _init_tushare():
    """初始化 tushare，返回 pro API 或 None。

    token 以统一 secrets 配置为准（app_secrets 已过滤占位值）；库不可用时
    才回退环境变量，并按同一口径挡掉占位/短值。不调用 ts.set_token()：
    它会把 token 明文写进 ~/tk.csv（0644）。
    """
    if ts is None:
        return None
    try:
        try:
            _lib = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '_lib'))
            if _lib not in sys.path:
                sys.path.insert(0, _lib)
            import app_secrets
            token = app_secrets.get('tushare.token', default='') or ''
            valid = bool(token) and not app_secrets.is_placeholder(token)
        except Exception:
            token = os.environ.get('TUSHARE_TOKEN', '') or ''
            valid = len(token) >= 32 and 'YOUR' not in token.upper()
        if not valid:
            return None
        return ts.pro_api(token)
    except Exception:
        return None

# 标的 → tushare 映射
_TUSHARE_UNDERLYING_MAP = {
    'IO': {'index_code': '399300.SH', 'exchange': 'CFFEX', 'opt_prefix': 'IO'},
    'MO': {'index_code': '000852.SH', 'exchange': 'CFFEX', 'opt_prefix': 'MO'},
    'KCB': {'index_code': '588000.SH', 'exchange': 'SSE', 'opt_prefix': 'KCB'},
    '500ETF': {'index_code': '510500.SH', 'exchange': 'SSE', 'opt_prefix': '500ETF'},
    'CYB': {'index_code': '159915.SZ', 'exchange': 'SZSE', 'opt_prefix': 'CYB'},
}

# 标的 → 网页抓取映射
_WEB_SPOT_URLS = {
    'IO': 'https://stock2.finance.sina.com.cn/futures/api/openapi.php/CffexIndexService.getInnerData?symbol=IF0',
    'MO': 'https://stock2.finance.sina.com.cn/futures/api/openapi.php/CffexIndexService.getInnerData?symbol=IM0',
    'KCB': 'https://hq.sinajs.cn/list=sh588000',
    '500ETF': 'https://hq.sinajs.cn/list=sh510500',
    'CYB': 'https://hq.sinajs.cn/list=sz159915',
}


def _parse_sina_hq(text):
    """解析新浪行情字符串，返回现价"""
    try:
        parts = text.split(',')
        if len(parts) >= 4:
            # ETF: 名称,开盘价,昨收,最新价,...
            price = float(parts[3])
            if price > 0:
                return price
            # 尝试其他位置
            for p in parts[1:8]:
                try:
                    v = float(p)
                    if v > 10:  # 合理的价格
                        return v
                except ValueError:
                    continue
    except Exception:
        pass
    return None


# ================================================================
# Black-Scholes IV
# ================================================================
def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_price(S, K, T, r, sigma, cp='call', q=0.0):
    """BS 欧式期权理论价"""
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        return 0.0
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if cp == 'call':
        return S * math.exp(-q * T) * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    else:
        return K * math.exp(-r * T) * _norm_cdf(-d2) - S * math.exp(-q * T) * _norm_cdf(-d1)


def bs_vega(S, K, T, r, sigma, q=0.0):
    if T <= 0 or sigma <= 0 or S <= 0:
        return 1e-8
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    return S * math.exp(-q * T) * _norm_pdf(d1) * math.sqrt(T)


def calc_iv(price, S, K, T, r, cp='call', q=0.0, lo=0.01, hi=5.0, tol=1e-6, max_iter=100):
    """Newton 法求 IV"""
    if price <= 0 or T <= 0 or S <= 0:
        return None
    intrinsic = max(S * math.exp(-q * T) - K * math.exp(-r * T), 0) if cp == 'call' \
        else max(K * math.exp(-r * T) - S * math.exp(-q * T), 0)
    if price < intrinsic * 0.95:
        return None
    sigma = 0.3
    for _ in range(max_iter):
        p = bs_price(S, K, T, r, sigma, cp, q)
        v = bs_vega(S, K, T, r, sigma, q)
        if v < 1e-10:
            break
        sigma = sigma - (p - price) / v
        sigma = max(lo, min(hi, sigma))
        if abs(p - price) < tol:
            return sigma
    # 二分法兜底
    lo_b, hi_b = lo, hi
    for _ in range(60):
        mid = (lo_b + hi_b) / 2
        p = bs_price(S, K, T, r, mid, cp, q)
        if p < price:
            lo_b = mid
        else:
            hi_b = mid
        if hi_b - lo_b < tol:
            return (lo_b + hi_b) / 2
    return (lo_b + hi_b) / 2


def _years_to_expiry(expiry_str, ref_date=None):
    """expiry_str: '2026-08-25' 或 '20260825' → 年化"""
    if ref_date is None:
        ref_date = date.today()
    if isinstance(expiry_str, str):
        expiry_str = expiry_str.replace('-', '')
        try:
            exp = datetime.strptime(expiry_str[:8], '%Y%m%d').date()
        except Exception:
            return 30 / 365.0
    else:
        exp = expiry_str
    days = max((exp - ref_date).days, 1)
    return days / 365.0


# ================================================================
# 标的现价（4级降级）
# ================================================================
def _get_spot_akshare(underlying, data_cache=None):
    """Level 1: akshare 获取现价"""
    cfg = UNDERLYINGS[underlying]
    if cfg['type'] == 'etf_option':
        sym = cfg.get('etf_symbol', '')
        if data_cache:
            df = data_cache.get('15m', sym)
            if df is not None and len(df) > 0:
                return float(df['close'].iloc[-1])
        try:
            q = ak.option_finance_sse_underlying(cfg['board_symbol'])
            if q is not None and len(q) > 0:
                for c in ['当前价', '最新价', 'close', 'lastprice']:
                    if c in q.columns:
                        v = float(q[c].iloc[0])
                        if v > 0:
                            return v
        except Exception:
            pass
        if sym and data_cache:
            df = data_cache.get('daily', sym)
            if df is not None and len(df) > 0:
                return float(df['close'].iloc[-1])
    else:
        sym = cfg.get('index_symbol', '')
        if data_cache and sym:
            df = data_cache.get('daily', sym)
            if df is not None and len(df) > 0:
                return float(df['close'].iloc[-1])
        try:
            df = ak.stock_zh_index_daily(symbol=sym)
            if df is not None and len(df) > 0:
                return float(df['close'].iloc[-1])
        except Exception:
            pass
    return None


def _get_spot_tushare(underlying, data_cache=None):
    """Level 2: tushare 获取现价"""
    pro = _init_tushare()
    if not pro:
        return None
    cfg = UNDERLYINGS[underlying]
    ts_map = _TUSHARE_UNDERLYING_MAP.get(underlying, {})
    try:
        if cfg['type'] == 'etf_option':
            sym = ts_map.get('index_code', cfg.get('etf_symbol', ''))
            df = pro.fund_daily(ts_code=sym, start_date=date.today().strftime('%Y%m%d'))
            if df is not None and len(df) > 0:
                return float(df['close'].iloc[0])
            # 尝试最近几天
            df = pro.fund_daily(ts_code=sym)
            if df is not None and len(df) > 0:
                return float(df['close'].iloc[0])
        else:
            sym = ts_map.get('index_code', cfg.get('index_symbol', ''))
            df = pro.index_daily(ts_code=sym, start_date=date.today().strftime('%Y%m%d'))
            if df is not None and len(df) > 0:
                return float(df['close'].iloc[0])
            df = pro.index_daily(ts_code=sym)
            if df is not None and len(df) > 0:
                return float(df['close'].iloc[0])
    except Exception:
        pass
    return None


def _get_spot_local(underlying, data_cache=None):
    """Level 3: 本地金融数据技能 — 尝试本地缓存 / data_fetcher_multi_source"""
    # 尝试从本地历史数据文件获取
    try:
        history = load_history()
        if underlying in history:
            dates = sorted(history[underlying].keys())
            if dates:
                # 从最近的曲面数据中获取 spot (如果有缓存)
                pass
    except Exception:
        pass
    # 本地数据模块（只有指数期权能用指数收盘价兜底；ETF 现价走 tushare/网页）
    try:
        _here = os.path.dirname(os.path.abspath(__file__))
        if _here not in sys.path:
            sys.path.insert(0, _here)
        import data_fetcher_multi_source as dfms
        cfg = UNDERLYINGS[underlying]
        if cfg.get('type') != 'etf_option':
            sym = cfg.get('index_symbol', '')
            res = dfms.fetch_index_daily(sym) if sym else None
            df = res[0] if isinstance(res, tuple) else res
            if df is not None and len(df) > 0:
                return float(df['close'].iloc[-1])
    except Exception:
        pass
    return None


def _get_spot_web(underlying, data_cache=None):
    """Level 4: 网页抓取 — 直接 HTTP 请求获取现价"""
    if _requests is None:
        return None
    cfg = UNDERLYINGS[underlying]
    url = _WEB_SPOT_URLS.get(underlying)
    if not url:
        return None
    try:
        headers = {'Referer': 'https://finance.sina.com.cn', 'User-Agent': 'Mozilla/5.0'}
        resp = _requests.get(url, headers=headers, timeout=5)
        if resp.status_code == 200:
            text = resp.text
            # 新浪 ETF 行情格式: var hq_str_sh588000="名称,开盘,昨收,最新,..."
            if 'hq_str' in text:
                return _parse_sina_hq(text)
            # JSON 格式 (CFFEX)
            try:
                data = resp.json()
                if isinstance(data, dict):
                    for key in ['data', 'result']:
                        if key in data and isinstance(data[key], dict):
                            for pk in ['close', 'lastprice', 'last', 'price']:
                                if pk in data[key]:
                                    v = float(data[key][pk])
                                    if v > 0:
                                        return v
            except (ValueError, KeyError):
                pass
    except Exception:
        pass
    return None


def _get_spot(underlying, data_cache=None):
    """4级降级获取标的现价: akshare → tushare → 本地技能 → 网页抓取"""
    cfg = UNDERLYINGS[underlying]
    # Level 1: akshare
    try:
        price = _get_spot_akshare(underlying, data_cache)
        if price and price > 0:
            return price
    except Exception:
        pass
    # Level 2: tushare
    try:
        price = _get_spot_tushare(underlying, data_cache)
        if price and price > 0:
            print(f"    [{underlying}] 现价来自 tushare")
            return price
    except Exception:
        pass
    # Level 3: 本地金融数据技能
    try:
        price = _get_spot_local(underlying, data_cache)
        if price and price > 0:
            print(f"    [{underlying}] 现价来自本地数据技能")
            return price
    except Exception:
        pass
    # Level 4: 网页抓取
    try:
        price = _get_spot_web(underlying, data_cache)
        if price and price > 0:
            print(f"    [{underlying}] 现价来自网页抓取")
            return price
    except Exception:
        pass
    print(f"    [{underlying}] ⚠ 4级数据源均无法获取现价 — 获取失败")
    return None


# ================================================================
# 期权链获取
# ================================================================
def _safe_float(v, default=0.0):
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except Exception:
        return default


def _discover_expiries_sse(board_df):
    """从 SSE board 数据中发现到期月

    SSE 合约代码格式如 510500C2612A07500，其中 2612 是 YYMM 到期月。
    """
    months = set()
    for col in ['合约交易代码', '合约代码']:
        if col in board_df.columns:
            for code in board_df[col].dropna().astype(str):
                # 先尝试 6 位 YYYYMM 格式（如 202612）
                for i in range(len(code) - 5):
                    seg = code[i:i + 6]
                    if seg.isdigit() and 200000 <= int(seg) <= 209912:
                        months.add(seg)
                # 再尝试 4 位 YYMM 格式（如 2612），位于 C/P 之后
                import re
                for m in re.finditer(r'[CP](\d{4})[A-Z]', code):
                    ym = m.group(1)
                    mm = int(ym[2:4])
                    if 1 <= mm <= 12:
                        months.add(ym)
            break
    return sorted(months)


def _candidate_expiry_months(today):
    """生成上交所 ETF 期权的候选到期月（YYMM）：当月、次月、当季、下季。

    2026-11-30 修复：原实现把 end_month 硬编码成 '2612'，只抓一个到期月，
    导致 588000/510500 的 expiries 永远只有 1 个 → 期限结构恒为 None，
    倒挂判定对这两个标的完全失效（同期 159915 走深交所接口有 4 个月）。
    """
    y, m = today.year, today.month
    out = []
    for k in (0, 1):  # 当月、次月
        mm = m + k
        yy = y + (mm - 1) // 12
        mm = (mm - 1) % 12 + 1
        out.append('%02d%02d' % (yy % 100, mm))
    q = (m - 1) // 3 * 3 + 1  # 当季首月
    for k in (0, 3):  # 当季、下季
        qq = q + k
        yy = y + (qq - 1) // 12
        qq = (qq - 1) % 12 + 1
        out.append('%02d%02d' % (yy % 100, qq))
    seen, res = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            res.append(x)
    return res


def fetch_chain_sse_etf(underlying, data_cache=None):
    """SSE ETF 期权链: 588000 / 510500（覆盖当月/次月/当季/下季 4 个到期月）"""
    cfg = UNDERLYINGS[underlying]
    spot = _get_spot(underlying, data_cache)
    if not spot:
        print(f"  [{underlying}] 无法获取标的现价")
        return None

    today_dt = date.today()
    frames = []
    got_months = []
    for ym in _candidate_expiry_months(today_dt):
        try:
            b = ak.option_finance_board(symbol=cfg['board_symbol'], end_month=ym)
        except Exception as e:
            print(f"  [{underlying}] option_finance_board({ym}) 失败: {e}")
            continue
        if b is not None and len(b) > 0:
            frames.append(b)
            got_months.append(ym)
    if not frames:
        return None
    board = pd.concat(frames, ignore_index=True)
    # 接口若对多个 end_month 返回重叠行，按合约代码去重
    for _col in ('合约交易代码', '合约代码'):
        if _col in board.columns:
            board = board.drop_duplicates(subset=[_col], keep='first')
            break
    if len(got_months) < 2:
        print(f"  [{underlying}] 仅取到 {got_months} 个到期月，期限结构不可用")

    # 发现到期月
    exp_months = _discover_expiries_sse(board)
    if not exp_months:
        return None

    today = today_dt
    rf, q = cfg['rf'], cfg['div_yield']
    chain = {'underlying': underlying, 'name': cfg['name'], 'spot': spot,
             'date': today.isoformat(), 'expiries': {}}

    for ym in exp_months:
        exp_date = f"20{ym[:2]}-{ym[2:]}-25"
        T = _years_to_expiry(exp_date, today)
        calls_s, puts_s = {}, {}
        for _, row in board.iterrows():
            code = str(row.get('合约交易代码', row.get('合约代码', '')))
            if ym not in code:
                continue
            strike = _safe_float(row.get('行权价'))
            if strike <= 0:
                continue
            price = _safe_float(row.get('当前价', row.get('lastprice', 0)))
            vol = _safe_float(row.get('数量', row.get('volume', 0)))
            is_call = 'C' in code.upper() or '购' in code
            target = calls_s if is_call else puts_s
            if strike not in target or price > target[strike]['price']:
                target[strike] = {'price': price, 'volume': vol}

        if calls_s or puts_s:
            chain['expiries'][exp_date] = {
                'T': T,
                'strikes': sorted(set(list(calls_s.keys()) + list(puts_s.keys()))),
                'calls': {k: {'price': v['price'], 'volume': v['volume']} for k, v in calls_s.items()},
                'puts': {k: {'price': v['price'], 'volume': v['volume']} for k, v in puts_s.items()},
            }
    return chain if chain['expiries'] else None


def fetch_chain_cffex(underlying, data_cache=None):
    """CFFEX 股指期权链: IO / MO"""
    cfg = UNDERLYINGS[underlying]
    spot = _get_spot(underlying, data_cache)
    if not spot:
        print(f"  [{underlying}] 无法获取标的现价")
        return None

    list_func = ak.option_cffex_hs300_list_sina if underlying == 'IO' else ak.option_cffex_zz1000_list_sina
    spot_func = ak.option_cffex_hs300_spot_sina if underlying == 'IO' else ak.option_cffex_zz1000_spot_sina

    try:
        contracts = list_func()
    except Exception as e:
        print(f"  [{underlying}] list 失败: {e}")
        return None
    if not contracts:
        return None

    # 解析合约月份
    months = []
    for key, vals in contracts.items():
        for v in vals:
            v_lower = v.lower()
            prefix = 'io' if underlying == 'IO' else 'mo'
            if v_lower.startswith(prefix) and len(v_lower) >= 6:
                ym = v_lower[len(prefix):]
                if ym.isdigit() and len(ym) == 4:
                    months.append(ym)
    months = sorted(set(months))
    if not months:
        return None

    today = date.today()
    rf, q = cfg['rf'], cfg['div_yield']
    chain = {'underlying': underlying, 'name': cfg['name'], 'spot': spot,
             'date': today.isoformat(), 'expiries': {}}

    for ym in months[:6]:
        exp_date = f"20{ym[:2]}-{ym[2:]}-25"
        T = _years_to_expiry(exp_date, today)
        contract_month = f"{'io' if underlying == 'IO' else 'mo'}{ym}"
        try:
            month_data = spot_func(symbol=contract_month)
        except Exception as e:
            print(f"    {contract_month} 获取失败: {e}")
            continue
        if month_data is None or len(month_data) == 0:
            continue

        calls_s, puts_s = {}, {}
        cols_lower = {c.lower(): c for c in month_data.columns}

        # 检测是否为宽表格式（CFFEX 新浪数据：每行同时包含看涨和看跌）
        is_wide = '看涨合约-最新价' in month_data.columns or '看涨合约-标识' in month_data.columns

        if is_wide:
            # 宽表格式：每行一个行权价，同时有看涨/看跌数据
            for _, row in month_data.iterrows():
                strike = _safe_float(row.get('行权价'))
                if not strike or strike <= 0:
                    continue

                # 看涨（Call）
                call_price = _safe_float(row.get('看涨合约-最新价'))
                if call_price <= 0:
                    call_price = _safe_float(row.get('看涨合约-买价'))
                if call_price <= 0:
                    call_price = _safe_float(row.get('看涨合约-卖价'))
                call_vol = _safe_float(row.get('看涨合约-持仓量'))
                if call_price > 0:
                    calls_s[strike] = {'price': call_price, 'volume': call_vol}

                # 看跌（Put）
                put_price = _safe_float(row.get('看跌合约-最新价'))
                if put_price <= 0:
                    put_price = _safe_float(row.get('看跌合约-买价'))
                if put_price <= 0:
                    put_price = _safe_float(row.get('看跌合约-卖价'))
                put_vol = _safe_float(row.get('看跌合约-持仓量'))
                if put_price > 0:
                    puts_s[strike] = {'price': put_price, 'volume': put_vol}
        else:
            # 窄表格式：每行一个期权（兼容旧逻辑）
            for _, row in month_data.iterrows():
                # 找行权价
                strike = None
                for cn in ['行权价', 'strike', '行权价格']:
                    if cn in row.index:
                        strike = _safe_float(row[cn])
                        break
                if not strike or strike <= 0:
                    contract_name = str(row.get('合约', row.get('contract', '')))
                    for sep in ['P', 'p', 'C', 'c']:
                        if sep in contract_name:
                            parts = contract_name.split(sep)
                            if len(parts) >= 2:
                                strike = _safe_float(parts[-1])
                    if not strike or strike <= 0:
                        continue

                # 找期权价格
                price = None
                for cn in ['lastprice', 'last_price', '最新价', '收盘价', 'close']:
                    if cn in row.index or cn.lower() in cols_lower:
                        actual_col = cols_lower.get(cn.lower(), cn)
                        price = _safe_float(row[actual_col])
                        break
                if price is None or price <= 0:
                    for cn in ['settlement', '结算价', '前结算价']:
                        if cn in row.index:
                            price = _safe_float(row[cn])
                            break

                # 找成交量
                vol = 0
                for cn in ['volume', '成交量', 'vol']:
                    if cn in row.index or cn.lower() in cols_lower:
                        actual_col = cols_lower.get(cn.lower(), cn)
                        vol = _safe_float(row[actual_col])
                        break

                # 判断 call/put
                contract_name = str(row.get('合约', row.get('contract', '')))
                is_call = None
                if 'C' in contract_name.upper():
                    is_call = True
                elif 'P' in contract_name.upper():
                    is_call = False
                if is_call is None:
                    pos = str(row.get('position', ''))
                    if 'call' in pos.lower() or '购' in pos:
                        is_call = True
                    elif 'put' in pos.lower() or '沽' in pos:
                        is_call = False

                if is_call is None or price is None:
                    continue

                target = calls_s if is_call else puts_s
                if strike not in target or (price > 0 and target[strike]['price'] <= 0):
                    target[strike] = {'price': price, 'volume': vol}

        if calls_s or puts_s:
            chain['expiries'][exp_date] = {
                'T': T,
                'strikes': sorted(set(list(calls_s.keys()) + list(puts_s.keys()))),
                'calls': {k: {'price': v['price'], 'volume': v['volume']} for k, v in calls_s.items()},
                'puts': {k: {'price': v['price'], 'volume': v['volume']} for k, v in puts_s.items()},
            }
    return chain if chain['expiries'] else None


def fetch_chain_szse_etf(underlying, data_cache=None):
    """SZSE ETF 期权链: 159915"""
    cfg = UNDERLYINGS[underlying]
    spot = _get_spot(underlying, data_cache)
    if not spot:
        print(f"  [{underlying}] 无法获取标的现价")
        return None
    try:
        all_opts = ak.option_current_day_szse()
    except Exception as e:
        print(f"  [{underlying}] option_current_day_szse 失败: {e}")
        return None
    if all_opts is None or len(all_opts) == 0:
        return None

    # 过滤标的
    etf_code = cfg['etf_symbol'][-6:]  # '159915'
    mask = all_opts.apply(lambda r: etf_code in str(r.values), axis=1)
    df = all_opts[mask]
    if len(df) == 0:
        return None

    today = date.today()
    rf, q = cfg['rf'], cfg['div_yield']
    chain = {'underlying': underlying, 'name': cfg['name'], 'spot': spot,
             'date': today.isoformat(), 'expiries': {}}

    # 按到期日分组
    expiry_groups = {}
    for _, row in df.iterrows():
        exp_str = None
        for cn in ['到期日', '行权日', '最后交易日']:
            if cn in row.index:
                v = str(row[cn])
                if len(v) >= 8:
                    exp_str = v[:10] if '-' in v else f"{v[:4]}-{v[4:6]}-{v[6:8]}"
                    break
        if not exp_str:
            continue
        strike = _safe_float(row.get('行权价'))
        if strike <= 0:
            continue
        # 判断 call/put
        is_call = None
        for cn in ['合约类型', '类型']:
            if cn in row.index:
                t = str(row[cn])
                is_call = '购' in t or 'call' in t.lower() or 'C' in t
                break
        if is_call is None:
            code = str(row.get('合约代码', row.get('合约编码', '')))
            is_call = 'C' in code.upper() or '购' in code

        price = _safe_float(row.get('前结算价', row.get('最新价', 0)))
        vol = _safe_float(row.get('合约总持仓', row.get('成交量', 0)))

        if exp_str not in expiry_groups:
            expiry_groups[exp_str] = {'calls': {}, 'puts': {}}
        target = expiry_groups[exp_str]['calls'] if is_call else expiry_groups[exp_str]['puts']
        if strike not in target or (price > 0 and target[strike]['price'] <= 0):
            target[strike] = {'price': price, 'volume': vol}

    for exp_str, data in expiry_groups.items():
        T = _years_to_expiry(exp_str, today)
        all_strikes = sorted(set(list(data['calls'].keys()) + list(data['puts'].keys())))
        if all_strikes:
            chain['expiries'][exp_str] = {
                'T': T,
                'strikes': all_strikes,
                'calls': data['calls'],
                'puts': data['puts'],
            }
    return chain if chain['expiries'] else None


# ================================================================
# 期权链降级: Level 2 (tushare) / Level 3 (本地) / Level 4 (网页)
# ================================================================

def _fetch_chain_tushare(underlying, data_cache):
    """Level 2: tushare 获取期权链"""
    pro = _init_tushare()
    if pro is None:
        return None

    today = date.today().strftime('%Y%m%d')
    cfg = UNDERLYINGS[underlying]
    ts_info = _TUSHARE_UNDERLYING_MAP.get(underlying, {})
    exchange = ts_info.get('exchange', '')

    try:
        # 获取期权合约列表
        calls_df = pro.option_basic(exchange=exchange, opt_type='C',
                                     fields='ts_code,name,exercise_price,maturity_date,call_put,exercise_type,list_date,delist_date')
        puts_df = pro.option_basic(exchange=exchange, opt_type='P',
                                    fields='ts_code,name,exercise_price,maturity_date,call_put,exercise_type,list_date,delist_date')

        if calls_df is None or puts_df is None:
            return None
        if len(calls_df) == 0 or len(puts_df) == 0:
            return None

        # 过滤：只保留未到期合约
        calls_df = calls_df[calls_df['maturity_date'] >= today]
        puts_df = puts_df[puts_df['maturity_date'] >= today]
        if len(calls_df) == 0 or len(puts_df) == 0:
            return None

        # 获取日线行情
        all_codes = list(set(calls_df['ts_code'].tolist() + puts_df['ts_code'].tolist()))
        daily_dfs = []
        # tushare 每次最多查一个合约或一天，批量按日期查
        try:
            daily_df = pro.option_daily(trade_date=today,
                                         fields='ts_code,close,settle,vol,oi')
            if daily_df is not None and len(daily_df) > 0:
                daily_dfs.append(daily_df)
        except Exception:
            pass

        daily_map = {}
        if daily_dfs:
            combined = pd.concat(daily_dfs, ignore_index=True)
            for _, row in combined.iterrows():
                daily_map[row['ts_code']] = {
                    'close': float(row.get('close', 0) or 0),
                    'settle': float(row.get('settle', 0) or 0),
                    'vol': int(row.get('vol', 0) or 0),
                    'oi': int(row.get('oi', 0) or 0),
                }

        chain = {'underlying': underlying, 'name': cfg['name'], 'spot': 0.0,
                 'date': date.today().isoformat(), 'expiries': {}}

        for df, is_call in [(calls_df, True), (puts_df, False)]:
            for _, row in df.iterrows():
                ts_code = str(row.get('ts_code', ''))
                strike = float(row.get('exercise_price', 0))
                maturity = str(row.get('maturity_date', ''))
                if not ts_code or strike <= 0 or not maturity:
                    continue

                # 到期日格式: 20250723 → 2025-07-23
                if len(maturity) == 8 and '-' not in maturity:
                    exp_str = f"{maturity[:4]}-{maturity[4:6]}-{maturity[6:8]}"
                else:
                    exp_str = maturity[:10]

                if exp_str not in chain['expiries']:
                    T = _years_to_expiry(exp_str, date.today())
                    chain['expiries'][exp_str] = {'T': T, 'strikes': [], 'calls': {}, 'puts': {}}

                d = daily_map.get(ts_code, {})
                price = d.get('close', 0) or d.get('settle', 0)
                vol = d.get('vol', 0)
                oi = d.get('oi', 0)

                target = chain['expiries'][exp_str]['calls'] if is_call else chain['expiries'][exp_str]['puts']
                if strike not in target or (price > 0 and target[strike].get('price', 0) <= 0):
                    target[strike] = {'price': price, 'volume': vol, 'oi': oi}

        # 整理 strikes 列表
        for exp_str in chain['expiries']:
            exp_data = chain['expiries'][exp_str]
            all_strikes = sorted(set(list(exp_data['calls'].keys()) + list(exp_data['puts'].keys())))
            exp_data['strikes'] = all_strikes

        return chain if chain['expiries'] else None
    except Exception as e:
        print(f"  [{underlying}] tushare 期权链异常: {e}")
        return None


def _fetch_chain_local(underlying, data_cache):
    """Level 3: 本地缓存/数据技能获取期权链"""
    # 尝试从本地缓存文件读取今日已保存的期权链
    today = date.today().isoformat()
    cache_dir = os.path.join(DATA_DIR, '.vol_cache')
    os.makedirs(cache_dir, exist_ok=True)
    cache_file = os.path.join(cache_dir, f'chain_{underlying}_{today}.json')

    if os.path.exists(cache_file):
        try:
            with open(cache_file, 'r') as f:
                chain = json.load(f)
            if chain and chain.get('expiries'):
                return chain
        except Exception:
            pass

    # data_fetcher_multi_source 只有行情日线/收益率接口，没有期权链；
    # 原先在这里调用的 DataFetcherMultiSource 类并不存在，属于死代码，已移除。
    return None


def _fetch_chain_web(underlying, data_cache):
    """Level 4: 网页抓取期权链（Sina Finance HTTP API）"""
    if _requests is None:
        return None

    cfg = UNDERLYINGS[underlying]
    today = date.today()

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'Referer': 'https://finance.sina.com.cn/',
    }

    try:
        if cfg['type'] == 'etf_option' and cfg.get('exchange') == 'sse':
            return _fetch_chain_web_sse_etf(underlying, cfg, today, headers)
        elif cfg['type'] == 'index_option':
            return _fetch_chain_web_cffex(underlying, cfg, today, headers)
        elif cfg['type'] == 'etf_option' and cfg.get('exchange') == 'szse':
            return _fetch_chain_web_szse_etf(underlying, cfg, today, headers)
    except Exception as e:
        print(f"  [{underlying}] 网页抓取期权链异常: {e}")

    return None


def _fetch_chain_web_sse_etf(underlying, cfg, today, headers):
    """SSE ETF 期权链 — 网页抓取"""
    etf_code = cfg['etf_symbol'].replace('.', '')
    # 获取合约列表
    url = (f"https://stock2.finance.sina.com.cn/futures/api/openapi.php/"
           f"OptionService.getRemainderDay?exchange=null&cate=50ETF")
    if etf_code == '510500':
        url = (f"https://stock2.finance.sina.com.cn/futures/api/openapi.php/"
               f"OptionService.getRemainderDay?exchange=null&cate=500ETF")
    elif etf_code == '588000':
        url = (f"https://stock2.finance.sina.com.cn/futures/api/openapi.php/"
               f"OptionService.getRemainderDay?exchange=null&cate=510050")

    try:
        resp = _requests.get(url, headers=headers, timeout=15)
        resp.encoding = 'utf-8'
        data = resp.json()

        if data.get('code') != 0 or not data.get('result', {}).get('data'):
            return None

        contract_list = data['result']['data']
    except Exception:
        return None

    chain = {'underlying': underlying, 'name': cfg['name'], 'spot': 0.0,
             'date': today.isoformat(), 'expiries': {}}

    # 逐个获取合约行情
    for contract in contract_list:
        if isinstance(contract, dict):
            code = contract.get('contractCode', contract.get('CONTRACT_CODE', ''))
        else:
            code = str(contract)
        if not code:
            continue

        is_call = '购' in code or 'C' in code.upper()[:6]

        # 通过新浪 list API 获取行情
        symbol = f"OP_UP_{code}" if is_call else f"OP_DOWN_{code}"
        try:
            quote_url = f"https://hq.sinajs.cn/list={symbol}"
            resp = _requests.get(quote_url, headers=headers, timeout=10)
            resp.encoding = 'gbk'
            text = resp.text.strip()

            if '=""' in text:
                continue

            content = text.split('="')[1].rstrip('";')
            fields = content.split(',')
            if len(fields) < 32:
                continue

            # 解析字段（SSE 期权新浪行情格式）
            option_name = fields[0]
            # 从名称中提取到期日和行权价
            # 格式示例: 50ETF购7月4200 / 500ETF沽8月6200
            strike = _safe_float(fields[20])  # 行权价
            exp_date_str = fields[2] if len(fields) > 2 else ''  # 到期日

            if strike <= 0:
                continue

            # 解析到期日
            if exp_date_str and len(exp_date_str) >= 10:
                exp_str = exp_date_str[:10]
            elif exp_date_str and len(exp_date_str) == 8:
                exp_str = f"{exp_date_str[:4]}-{exp_date_str[4:6]}-{exp_date_str[6:8]}"
            else:
                continue

            price = _safe_float(fields[8])    # 最新价
            settle = _safe_float(fields[9])   # 结算价
            vol = int(_safe_float(fields[11]))  # 成交量
            oi = int(_safe_float(fields[12]))   # 持仓量

            if exp_str not in chain['expiries']:
                T = _years_to_expiry(exp_str, today)
                chain['expiries'][exp_str] = {'T': T, 'strikes': [], 'calls': {}, 'puts': {}}

            target = chain['expiries'][exp_str]['calls'] if is_call else chain['expiries'][exp_str]['puts']
            if strike not in target or (price > 0 and target[strike].get('price', 0) <= 0):
                target[strike] = {'price': price or settle, 'volume': vol, 'oi': oi}

        except Exception:
            continue

    for exp_str in chain['expiries']:
        exp_data = chain['expiries'][exp_str]
        all_strikes = sorted(set(list(exp_data['calls'].keys()) + list(exp_data['puts'].keys())))
        exp_data['strikes'] = all_strikes

    return chain if chain['expiries'] else None


def _fetch_chain_web_cffex(underlying, cfg, today, headers):
    """CFFEX 股指期权链 — 网页抓取"""
    prefix = 'IO' if underlying == 'IO' else 'MO'

    # 获取合约列表
    try:
        if underlying == 'IO':
            url = "https://stock2.finance.sina.com.cn/futures/api/openapi.php/CffexIndexService.getInnerData?symbol=IF0"
        else:
            url = "https://stock2.finance.sina.com.cn/futures/api/openapi.php/CffexIndexService.getInnerData?symbol=IM0"
        resp = _requests.get(url, headers=headers, timeout=15)
        resp.encoding = 'utf-8'
        data = resp.json()
    except Exception:
        return None

    # 尝试从新浪获取期权合约列表
    try:
        list_url = f"https://stock2.finance.sina.com.cn/futures/api/openapi.php/OptionService.getRemainderDay?exchange=null&cate={prefix}"
        resp = _requests.get(list_url, headers=headers, timeout=15)
        resp.encoding = 'utf-8'
        opt_data = resp.json()

        if opt_data.get('code') != 0 or not opt_data.get('result', {}).get('data'):
            return None

        contract_list = opt_data['result']['data']
    except Exception:
        return None

    chain = {'underlying': underlying, 'name': cfg['name'], 'spot': 0.0,
             'date': today.isoformat(), 'expiries': {}}

    for contract in contract_list:
        if isinstance(contract, dict):
            code = contract.get('contractCode', contract.get('CONTRACT_CODE', ''))
        else:
            code = str(contract)
        if not code:
            continue

        is_call = '购' in code or 'C' in code.upper()[:6]

        try:
            symbol = f"OP_UP_{code}" if is_call else f"OP_DOWN_{code}"
            quote_url = f"https://hq.sinajs.cn/list={symbol}"
            resp = _requests.get(quote_url, headers=headers, timeout=10)
            resp.encoding = 'gbk'
            text = resp.text.strip()

            if '=""' in text:
                continue

            content = text.split('="')[1].rstrip('";')
            fields = content.split(',')
            if len(fields) < 32:
                continue

            strike = _safe_float(fields[20])
            exp_date_str = fields[2] if len(fields) > 2 else ''

            if strike <= 0:
                continue

            if exp_date_str and len(exp_date_str) >= 10:
                exp_str = exp_date_str[:10]
            elif exp_date_str and len(exp_date_str) == 8:
                exp_str = f"{exp_date_str[:4]}-{exp_date_str[4:6]}-{exp_date_str[6:8]}"
            else:
                continue

            price = _safe_float(fields[8])
            settle = _safe_float(fields[9])
            vol = int(_safe_float(fields[11]))
            oi = int(_safe_float(fields[12]))

            if exp_str not in chain['expiries']:
                T = _years_to_expiry(exp_str, today)
                chain['expiries'][exp_str] = {'T': T, 'strikes': [], 'calls': {}, 'puts': {}}

            target = chain['expiries'][exp_str]['calls'] if is_call else chain['expiries'][exp_str]['puts']
            if strike not in target or (price > 0 and target[strike].get('price', 0) <= 0):
                target[strike] = {'price': price or settle, 'volume': vol, 'oi': oi}

        except Exception:
            continue

    for exp_str in chain['expiries']:
        exp_data = chain['expiries'][exp_str]
        all_strikes = sorted(set(list(exp_data['calls'].keys()) + list(exp_data['puts'].keys())))
        exp_data['strikes'] = all_strikes

    return chain if chain['expiries'] else None


def _fetch_chain_web_szse_etf(underlying, cfg, today, headers):
    """SZSE ETF 期权链 — 网页抓取（创业板ETF 159915）"""
    # SZSE 期权通过 SZSE API 获取
    try:
        market_id = 'KCB' if underlying == 'KCB' else 'CYB'
        url = (f"https://www.szse.cn/api/report/ShowReport/data?"
               f"SHOWTYPE=JSON&CATALOGID=1913_options&TABKEY=tab1"
               f"&PAGENO=1&PAGECOUNT=200")
        resp = _requests.get(url, headers=headers, timeout=15)
        data = resp.json()

        if not data or not isinstance(data, list) or len(data) == 0:
            return None

        contract_data = data[0]
        if not contract_data.get('data'):
            return None

        chain = {'underlying': underlying, 'name': cfg['name'], 'spot': 0.0,
                 'date': today.isoformat(), 'expiries': {}}

        for item in contract_data['data']:
            code = str(item.get('hydm', item.get('KCBDM', item.get('bqdm', ''))))
            if not code:
                continue

            is_call = item.get('cplb', item.get('CPLB', '')) == '认购'
            strike = _safe_float(item.get('cxj', item.get('EXECPRICE', 0)))
            exp_str_raw = str(item.get('dqyr', item.get('ENDDATE', '')))

            if strike <= 0 or not exp_str_raw:
                continue

            # 解析到期日
            if len(exp_str_raw) >= 10:
                exp_str = exp_str_raw[:10]
            elif len(exp_str_raw) == 8:
                exp_str = f"{exp_str_raw[:4]}-{exp_str_raw[4:6]}-{exp_str_raw[6:8]}"
            else:
                continue

            price = _safe_float(item.get('zxj', item.get('CLOSE', 0)))
            vol = int(_safe_float(item.get('cjl', item.get('VOLUME', 0))))
            oi = int(_safe_float(item.get('ccl', item.get('OPENINTEREST', 0))))

            if exp_str not in chain['expiries']:
                T = _years_to_expiry(exp_str, today)
                chain['expiries'][exp_str] = {'T': T, 'strikes': [], 'calls': {}, 'puts': {}}

            target = chain['expiries'][exp_str]['calls'] if is_call else chain['expiries'][exp_str]['puts']
            if strike not in target or (price > 0 and target[strike].get('price', 0) <= 0):
                target[strike] = {'price': price, 'volume': vol, 'oi': oi}

        for exp_str in chain['expiries']:
            exp_data = chain['expiries'][exp_str]
            all_strikes = sorted(set(list(exp_data['calls'].keys()) + list(exp_data['puts'].keys())))
            exp_data['strikes'] = all_strikes

        return chain if chain['expiries'] else None

    except Exception as e:
        print(f"  [{underlying}] SZSE 网页抓取异常: {e}")
        return None


def fetch_option_chain(underlying, data_cache=None):
    """统一入口 — 4级降级: akshare → tushare → 本地缓存 → 网页抓取"""
    cfg = UNDERLYINGS[underlying]

    # Level 1: akshare
    try:
        if cfg['type'] == 'index_option':
            chain = fetch_chain_cffex(underlying, data_cache)
        elif cfg.get('exchange') == 'szse':
            chain = fetch_chain_szse_etf(underlying, data_cache)
        else:
            chain = fetch_chain_sse_etf(underlying, data_cache)
        if chain:
            chain['source_level'] = 1
            print(f"  [{underlying}] 期权链来源: Level 1 (akshare)")
            return chain
    except Exception as e:
        print(f"  [{underlying}] akshare 期权链失败: {e}")

    # Level 2: tushare
    try:
        chain = _fetch_chain_tushare(underlying, data_cache)
        if chain:
            chain['source_level'] = 2
            print(f"  [{underlying}] 期权链来源: Level 2 (tushare)")
            return chain
    except Exception as e:
        print(f"  [{underlying}] tushare 期权链失败: {e}")

    # Level 3: 本地缓存
    try:
        chain = _fetch_chain_local(underlying, data_cache)
        if chain:
            chain['source_level'] = 3
            print(f"  [{underlying}] 期权链来源: Level 3 (本地缓存)")
            return chain
    except Exception as e:
        print(f"  [{underlying}] 本地缓存期权链失败: {e}")

    # Level 4: 网页抓取
    try:
        chain = _fetch_chain_web(underlying, data_cache)
        if chain:
            chain['source_level'] = 4
            print(f"  [{underlying}] 期权链来源: Level 4 (网页抓取)")
            return chain
    except Exception as e:
        print(f"  [{underlying}] 网页抓取期权链失败: {e}")

    print(f"  ⚠ [{underlying}] 4级数据源均无法获取期权链 — 获取失败")
    return None


# ================================================================
# IV 曲面构建
# ================================================================
def build_iv_surface(chain):
    """从期权链计算 IV 曲面"""
    if not chain:
        return None
    spot = chain['spot']
    underlying = chain['underlying']
    cfg = UNDERLYINGS[underlying]
    rf, q, iv_range = cfg['rf'], cfg['div_yield'], cfg['iv_range']

    surface = {
        'underlying': underlying, 'name': chain['name'], 'spot': spot,
        'date': chain['date'], 'expiries': {},
    }

    for exp_date, exp_data in chain['expiries'].items():
        T = exp_data['T']
        if T <= 0.005:
            continue
        exp_iv = {'T': T, 'strikes': {}}
        for strike in exp_data['strikes']:
            si = {}
            if strike in exp_data.get('calls', {}):
                cp = exp_data['calls'][strike]
                p = cp['price']
                if p > 0:
                    iv = calc_iv(p, spot, strike, T, rf, 'call', q)
                    if iv is not None and iv > 0.01:
                        si['call_iv'] = round(iv, 6)
                        si['call_price'] = p
                        si['call_vol'] = cp.get('volume', 0)
                        si['call_iv_in_range'] = iv_range[0] <= iv <= iv_range[1]
            if strike in exp_data.get('puts', {}):
                pp = exp_data['puts'][strike]
                p = pp['price']
                if p > 0:
                    iv = calc_iv(p, spot, strike, T, rf, 'put', q)
                    if iv is not None and iv > 0.01:
                        si['put_iv'] = round(iv, 6)
                        si['put_price'] = p
                        si['put_vol'] = pp.get('volume', 0)
                        si['put_iv_in_range'] = iv_range[0] <= iv <= iv_range[1]
            if si:
                exp_iv['strikes'][strike] = si
        if exp_iv['strikes']:
            surface['expiries'][exp_date] = exp_iv
    return surface if surface['expiries'] else None


# ================================================================
# 日度指标
# ================================================================
def compute_daily_metrics(surface):
    """从 IV 曲面提取日度指标: ATM IV / Skew / TermStructure / Bump / PCR"""
    if not surface:
        return None
    spot = surface['spot']
    expiries = surface.get('expiries', {})
    if not expiries:
        return None

    metrics = {'atm_iv': {}, 'skew': {}, 'term_structure': {}, 'bumps': {}, 'pcr': {}}

    sorted_exps = sorted(expiries.keys(), key=lambda e: expiries[e]['T'])
    near_exp = sorted_exps[0] if sorted_exps else None

    for exp_date, exp_data in expiries.items():
        strikes_data = exp_data.get('strikes', {})
        if not strikes_data:
            continue
        sorted_strikes = sorted(strikes_data.keys())

        # ATM IV
        atm_strike = min(sorted_strikes, key=lambda k: abs(k - spot))
        sd = strikes_data.get(atm_strike, {})
        civ = sd.get('call_iv')
        piv = sd.get('put_iv')
        if civ and piv:
            metrics['atm_iv'][exp_date] = round((civ + piv) / 2, 6)
        elif civ:
            metrics['atm_iv'][exp_date] = civ
        elif piv:
            metrics['atm_iv'][exp_date] = piv

        # Skew: OTM Put IV − OTM Call IV (近似 25-delta)
        otm_put_strike = min(sorted_strikes, key=lambda k: abs(k - spot * 0.95))
        otm_call_strike = min(sorted_strikes, key=lambda k: abs(k - spot * 1.05))
        psd = strikes_data.get(otm_put_strike, {})
        csd = strikes_data.get(otm_call_strike, {})
        piv_otm = psd.get('put_iv')
        civ_otm = csd.get('call_iv')
        if piv_otm and civ_otm:
            metrics['skew'][exp_date] = round(piv_otm - civ_otm, 6)

        # PCR
        cv = sum(strikes_data[k].get('call_vol', 0) for k in sorted_strikes)
        pv = sum(strikes_data[k].get('put_vol', 0) for k in sorted_strikes)
        if cv > 0:
            metrics['pcr'][exp_date] = round(pv / cv, 4)

        # Bumps: 每个行权价 IV 与左右邻居均值的差异 > 2.5 vol points
        # 记录: strike, iv, adjacent_mean, diff, direction(隆起/凹陷), option_side(Call/Put/Both)
        bumps_list = []
        strike_ivs = []  # [(strike, call_iv, put_iv, avg_iv), ...]
        for k in sorted_strikes:
            sd = strikes_data[k]
            ci, pi = sd.get('call_iv'), sd.get('put_iv')
            avg_iv = None
            if ci and pi:
                avg_iv = (ci + pi) / 2
            elif ci:
                avg_iv = ci
            elif pi:
                avg_iv = pi
            strike_ivs.append((k, ci, pi, avg_iv))

        for idx, (k, ci, pi, avg_iv) in enumerate(strike_ivs):
            if avg_iv is None:
                continue
            # 收集左右邻居的 IV（保留行权价信息）
            neighbor_details = []  # [(strike, iv), ...]
            neighbor_ivs = []
            if idx > 0 and strike_ivs[idx - 1][3] is not None:
                neighbor_details.append((strike_ivs[idx - 1][0], strike_ivs[idx - 1][3]))
                neighbor_ivs.append(strike_ivs[idx - 1][3])
            if idx < len(strike_ivs) - 1 and strike_ivs[idx + 1][3] is not None:
                neighbor_details.append((strike_ivs[idx + 1][0], strike_ivs[idx + 1][3]))
                neighbor_ivs.append(strike_ivs[idx + 1][3])
            if len(neighbor_ivs) < 1:
                continue
            adj_mean = sum(neighbor_ivs) / len(neighbor_ivs)
            diff = (avg_iv - adj_mean) * 100  # vol points, 正=隆起 负=凹陷
            if abs(diff) > 2.5:
                # 判断是 Call 端还是 Put 端异常
                call_diff = (ci - strike_ivs[idx - 1][1] if ci is not None and idx > 0 and strike_ivs[idx - 1][1] else None)
                put_diff = (pi - strike_ivs[idx - 1][2] if pi is not None and idx > 0 and strike_ivs[idx - 1][2] else None)
                # 简化：看 Call IV 和 Put IV 各自偏离邻居的程度
                side = 'Both'
                if ci and not pi:
                    side = 'Call'
                elif pi and not ci:
                    side = 'Put'
                elif ci and pi:
                    # 看哪边偏离更大
                    c_dev = abs(ci - (strike_ivs[idx-1][1] if idx > 0 and strike_ivs[idx-1][1] else ci))
                    p_dev = abs(pi - (strike_ivs[idx-1][2] if idx > 0 and strike_ivs[idx-1][2] else pi))
                    if c_dev > p_dev * 1.5:
                        side = 'Call'
                    elif p_dev > c_dev * 1.5:
                        side = 'Put'

                bumps_list.append({
                    'strike': k,
                    'iv': round(avg_iv, 4),
                    'adj_mean': round(adj_mean, 4),
                    'diff': round(abs(diff), 2),
                    'direction': 'up' if diff > 0 else 'down',
                    'side': side,
                    'neighbors': [(s, round(iv, 4)) for s, iv in neighbor_details],
                })
        if bumps_list:
            metrics['bumps'][exp_date] = bumps_list

    # Term structure: near - next
    if len(sorted_exps) >= 2:
        near_iv = metrics['atm_iv'].get(sorted_exps[0])
        next_iv = metrics['atm_iv'].get(sorted_exps[1])
        if near_iv and next_iv:
            metrics['term_structure']['near_next'] = round(near_iv - next_iv, 6)
            metrics['term_structure']['near_exp'] = sorted_exps[0]
            metrics['term_structure']['next_exp'] = sorted_exps[1]

    return metrics


# ================================================================
# 历史数据
# ================================================================
def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, 'r') as f:
                data = json.load(f)
            # 历史一律不裁剪、更不回写：60/120 日窗口（vol_surface_strategy 的
            # HISTORY_WINDOW / CROSS_HISTORY_WINDOW）要的就是长历史。
            # 曾把历史上限照搬成「告警日志保留 14 天」，每次启动裁到 14 个自然日并
            # 覆盖落盘 → Signal D（≥20 点）永远出不来、14 天前的历史被物理删除
            # （issue #49）。14 天清理只作用于信号去重日志（_load_signal_log）。
            return data
        except Exception:
            pass
    return {}


def save_history(history):
    with open(HISTORY_FILE, 'w') as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def update_history(history, underlying, today_str, metrics):
    if underlying not in history:
        history[underlying] = {}
    if today_str not in history[underlying]:
        history[underlying][today_str] = {}
    h = history[underlying][today_str]
    for k, v in metrics.items():
        if k in ('atm_iv', 'skew', 'pcr'):
            if isinstance(v, dict):
                for exp, val in v.items():
                    h[f"{k}_{exp}"] = val
        elif k == 'term_structure':
            if isinstance(v, dict) and 'near_next' in v:
                h['term_structure'] = v['near_next']
        elif k == 'bumps':
            if isinstance(v, dict):
                total = sum(len(blist) for blist in v.values())
                h['bump_count'] = total
    return history


def get_hist_values(history, underlying, metric_key, n_days=60):
    """获取最近 n 天的某指标值列表"""
    if underlying not in history:
        return []
    dates = sorted(history[underlying].keys())
    vals = []
    for d in dates[-n_days:]:
        v = history[underlying][d].get(metric_key)
        if v is not None:
            vals.append(v)
    return vals


# ================================================================
# HV
# ================================================================
def compute_hv(data_cache, underlying, window=20):
    cfg = UNDERLYINGS[underlying]
    sym = cfg.get('etf_symbol', cfg.get('index_symbol', ''))
    if not sym or not data_cache:
        return None
    try:
        df = data_cache.get('daily', sym)
        if df is None or len(df) < window + 1:
            return None
        closes = df['close'].values[-(window + 1):]
        rets = np.diff(np.log(closes))
        return float(np.std(rets) * np.sqrt(252))
    except Exception:
        return None


# ================================================================
# 主入口
# ================================================================
def fetch_all_vol_data(data_cache=None):
    """获取所有标的 IV 曲面 + 日度指标 + 自算 VIX
    返回 dict 包含:
      - date, surfaces, metrics, vix, vix_meta, hv, history
      - source_levels: {underlying: {'chain': int, 'vix': int}} 数据源级别
    """
    today = date.today().isoformat()
    history = load_history()

    # 自算 VIX 只取一次（底层是一次链式/DB 查询，不按标的重复拉）
    vix_snapshot = fetch_selfcalc_vix()

    surfaces, all_metrics, vix_data, hv_data = {}, {}, {}, {}
    source_levels = {}  # {underlying: {'chain': int|None, 'vix': int|None}}

    for underlying in UNDERLYINGS:
        cfg = UNDERLYINGS[underlying]
        print(f"  [{underlying}] {cfg['name']}...")
        src = {'chain': None, 'vix': None}

        try:
            chain = fetch_option_chain(underlying, data_cache)
            if chain:
                src['chain'] = chain.get('source_level')
                surface = build_iv_surface(chain)
                if surface:
                    surfaces[underlying] = surface
                    metrics = compute_daily_metrics(surface)
                    if metrics:
                        all_metrics[underlying] = metrics
                        history = update_history(history, underlying, today, metrics)
                        print(f"    ✓ 曲面 {len(surface['expiries'])} 个到期月")
                    else:
                        print(f"    ✗ 指标计算失败")
                else:
                    print(f"    ✗ IV 曲面构建失败")
            else:
                print(f"    ✗ 期权链获取失败")
        except Exception as e:
            print(f"    ✗ 异常: {e}")
            traceback.print_exc()

        # VIX —— 自算 CBOE 法（data_hub vix_history），缺失则留空，绝不填估算值
        vd = vix_snapshot.get(underlying)
        vix_data[underlying] = vd['value'] if vd else None
        if vd:
            src['vix'] = 4  # 4 = data_hub 自算（区别于旧 QVIX 的 1/2/3）

        # HV
        hv_data[underlying] = compute_hv(data_cache, underlying)

        source_levels[underlying] = src

    save_history(history)

    return {
        'date': today,
        'surfaces': surfaces,
        'metrics': all_metrics,
        'vix': vix_data,
        'vix_meta': vix_snapshot,
        'hv': hv_data,
        'history': history,
        'source_levels': source_levels,
    }


if __name__ == '__main__':
    print("=" * 60)
    print("波动率曲面数据模块 — 测试")
    print("=" * 60)
    result = fetch_all_vol_data()
    print(f"\n日期: {result['date']}")
    for u, s in result['surfaces'].items():
        print(f"\n{u} ({s['name']}) spot={s['spot']:.4f}")
        for exp, ed in sorted(s['expiries'].items()):
            n_strikes = len(ed['strikes'])
            n_iv = sum(1 for k in ed['strikes'] if ed['strikes'][k].get('call_iv') or ed['strikes'][k].get('put_iv'))
            print(f"  {exp} T={ed['T']:.3f}: {n_strikes} strikes, {n_iv} with IV")
    print(f"\nVIX: {result['vix']}")
    print(f"HV: {result['hv']}")
    print(f"\n数据源级别:")
    for u, src in result.get('source_levels', {}).items():
        chain_lv = src.get('chain', '-')
        vix_lv = src.get('vix', '-')
        print(f"  {u}: 期权链=L{chain_lv}, VIX=L{vix_lv}")
    print(f"\n历史数据天数: { {u: len(d) for u, d in result['history'].items()} }")
