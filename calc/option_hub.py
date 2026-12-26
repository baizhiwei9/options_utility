#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期权统一数据网关（只做适配，不做直连）

所有期权原始数据统一从 DataHub / AKData 取：
  - 日线期权链       data_hub.api.options.get_option_chain
  - 实时期权链       data_hub.api.options.get_realtime_option_chain
  - IO 历史日线      hub_option_api.fetch_exchange_daily（CFFEX，DataHub 托管 Tushare）
  - ETF 历史收盘     data_hub.get_etf_close
  - 指数历史/实时     data_hub.get_index_daily / get_realtime_spot

本模块只负责：
  1. options_utility 旧字段名/旧结构（chain dict / contract list）的适配；
  2. 历史日期保护（回退前结算价的数据拒绝冒充实时/历史真值）；
  3. 进程内短期缓存，避免同一份报告重复拉 Tushare。
禁止在这里新增任何新浪/东财/AKShare 直连或自定义多源降级逻辑。
"""

from __future__ import annotations

import datetime as _dt
import os
import sys
import time

import pandas as pd

# ---- DataHub 路径注入（复用项目已有解析） ----
try:
    import hub_option_api as _hub_api  # noqa: F401  (import 时注入 data_hub 路径)
except Exception:  # noqa: BLE001
    _hub_api = None

try:
    from zoneinfo import ZoneInfo
    _BJ_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # noqa: BLE001
    _BJ_TZ = None


def _today_str() -> str:
    if _BJ_TZ is not None:
        return _dt.datetime.now(_BJ_TZ).strftime("%Y%m%d")
    return (_dt.datetime.utcnow() + _dt.timedelta(hours=8)).strftime("%Y%m%d")


def _norm_date(trade_date) -> str:
    if not trade_date:
        return _today_str()
    return str(trade_date).replace("-", "")[:8]


def is_historical(trade_date) -> bool:
    td = _norm_date(trade_date)
    return td < _today_str()


# ---- 标的配置 ----
# daily/realtime 为 DataHub 的 target key；quote 为 data_hub.get_realtime_spot 的代码
_SYMBOLS = {
    "510300": {
        "name": "300ETF", "exchange": "SSE", "kind": "ETF",
        "daily": "300ETF", "realtime": "300ETF",
        "quote": "sh510300", "ts_code": "510300.SH",
    },
    "510500": {
        "name": "500ETF", "exchange": "SSE", "kind": "ETF",
        "daily": "500ETF", "realtime": "500ETF",
        "quote": "sh510500", "ts_code": "510500.SH",
    },
    "159915": {
        "name": "创业板ETF", "exchange": "SZSE", "kind": "ETF",
        "daily": "创业板ETF", "realtime": "创业板ETF",
        "quote": "sz159915", "ts_code": "159915.SZ",
    },
    "588000": {
        "name": "科创50ETF", "exchange": "SSE", "kind": "ETF",
        "daily": "科创50ETF", "realtime": "科创50ETF",
        "quote": "sh588000", "ts_code": "588000.SH",
    },
    "MO": {
        "name": "中证1000", "exchange": "CFFEX", "kind": "IDX",
        "daily": "中证1000", "realtime": "MO",
        "quote": "sh000852", "index_code": "000852", "ts_code": "000852.SH",
    },
    "IO": {
        "name": "沪深300", "exchange": "CFFEX", "kind": "IDX",
        "daily": None, "realtime": "IO",
        "cffex_daily_prefix": "IO",
        "quote": "sh000300", "index_code": "000300", "ts_code": "000300.SH",
    },
    # 指数行情代理（RND 折算比例用）
    "000300": {"name": "沪深300", "exchange": "SSE", "kind": "INDEX", "index_code": "000300", "ts_code": "000300.SH"},
    "000852": {"name": "中证1000", "exchange": "SSE", "kind": "INDEX", "index_code": "000852", "ts_code": "000852.SH"},
    "000905": {"name": "中证500", "exchange": "SSE", "kind": "INDEX", "index_code": "000905", "ts_code": "000905.SH"},
    "000688": {"name": "科创50", "exchange": "SSE", "kind": "INDEX", "index_code": "000688", "ts_code": "000688.SH"},
    "399006": {"name": "创业板指", "exchange": "SZSE", "kind": "INDEX", "index_code": "399006", "ts_code": "399006.SZ"},
}

_ALIASES = {
    "300ETF": "510300", "510300.SH": "510300", "OP510300.SH": "510300",
    "500ETF": "510500", "510500.SH": "510500", "OP510500.SH": "510500",
    "创业板ETF": "159915", "创业板": "159915", "159915.SZ": "159915", "OP159915.SZ": "159915",
    "科创50ETF": "588000", "科创50": "588000", "588000.SH": "588000", "OP588000.SH": "588000",
    "中证1000": "MO", "中证1000指数": "MO", "1000": "MO", "MO": "MO",
    "OP000852.SH": "MO", "000852.SH": "MO",
    "沪深300": "IO", "沪深300(IO)": "IO", "IO": "IO",
    "OP000300.SH": "IO",
    "sh510300": "510300", "sh510500": "510500", "sz159915": "159915", "sh588000": "588000",
    "sh000852": "MO", "sh000300": "IO",
}


def resolve_symbol(symbol) -> str:
    s = str(symbol or "").strip()
    if s in _SYMBOLS:
        return s
    if s in _ALIASES:
        return _ALIASES[s]
    return ""


def symbol_cfg(symbol) -> dict:
    key = resolve_symbol(symbol)
    return dict(_SYMBOLS.get(key, {}))


# ---- DataHub 懒加载 ----
def _datahub():
    try:
        import data_hub
        from data_hub.api import options as hub_options
        return data_hub, hub_options
    except Exception as e:  # noqa: BLE001
        print(f"  [option_hub] DataHub 不可用: {e}")
        return None, None


# ---- 进程内缓存 ----
_CACHE = {}
_CACHE_TTL = {
    "daily": 900.0,      # 收盘报告内复用；同日重跑短缓存
    "realtime": 15.0,
    "spot_rt": 60.0,
    "spot_hist": 3600.0,
}


def _cache_get(kind, key):
    item = _CACHE.get((kind, key))
    if not item:
        return None
    ts, value = item
    if time.time() - ts > _CACHE_TTL.get(kind, 60.0):
        return None
    return value


def _cache_set(kind, key, value):
    _CACHE[(kind, key)] = (time.time(), value)
    return value


def clear_cache():
    _CACHE.clear()


# ---- 通用转换 ----
def _f(v, default=0.0):
    try:
        if v is None or v == "" or v == "-" or pd.isna(v):
            return default
        return float(v)
    except Exception:  # noqa: BLE001
        return default


def _i(v, default=0):
    try:
        if v is None or v == "" or v == "-" or pd.isna(v):
            return default
        return int(float(v))
    except Exception:  # noqa: BLE001
        return default


def _rows_to_contracts(rows, source, is_hist, realtime=False):
    """DataHub 行 → options_utility 统一 contract dict。"""
    out = []
    for r in rows:
        if not isinstance(r, dict):
            # pandas Series / sqlite Row
            try:
                r = r.to_dict() if hasattr(r, "to_dict") else dict(r)
            except Exception:  # noqa: BLE001
                continue
        cp = str(r.get("call_put") or r.get("opt_type") or "").upper()
        if cp in ("CALL", "认购", "购"):
            cp = "C"
        elif cp in ("PUT", "认沽", "沽"):
            cp = "P"
        if cp not in ("C", "P"):
            continue
        strike = _f(r.get("exercise_price", r.get("strike", 0)))
        mat = str(r.get("maturity_date", r.get("maturity", "")) or "").replace("-", "")[:8]
        if strike <= 0 or not mat:
            continue
        close = _f(r.get("close", r.get("price", 0)))
        if close <= 0:
            # 有些实时源只给 bid/ask
            bid = _f(r.get("bid", 0))
            ask = _f(r.get("ask", 0))
            if bid > 0 and ask > 0:
                close = (bid + ask) / 2.0
            elif bid > 0:
                close = bid
            elif ask > 0:
                close = ask
        if close <= 0:
            continue
        c = {
            "ts_code": str(r.get("ts_code", r.get("code", "")) or ""),
            "call_put": cp,
            "exercise_price": strike,
            "maturity_date": mat,
            "close": close,
            "volume": _i(r.get("volume", r.get("vol", 0))),
            "oi": _i(r.get("oi", r.get("open_interest", 0))),
            "amount": _f(r.get("amount", 0)),
            "iv": _f(r.get("iv", 0)),
            "_data_source": source,
            "_hist": bool(is_hist),
        }
        if realtime:
            for k in ("bid", "ask", "bid_vol", "ask_vol", "prev_settle", "quote_time"):
                if k in r:
                    c[k] = r.get(k)
            c["_realtime"] = True
        if r.get("source"):
            c["_row_source"] = r.get("source")
        out.append(c)
    return out


def _filter_nearest(contracts, trade_date, nearest):
    if not nearest:
        return contracts
    td = _norm_date(trade_date)
    exps = sorted({c["maturity_date"] for c in contracts if c["maturity_date"] >= td})
    if not exps:
        exps = sorted({c["maturity_date"] for c in contracts})
    keep = set(exps[: int(nearest)])
    return [c for c in contracts if c["maturity_date"] in keep]


# ---- 日线期权链 ----
def _fetch_cffex_daily_contracts(symbol, cfg, td, nearest):
    """CFFEX 股指期权（IO）日线：经 hub_option_api 取 Tushare opt_daily。

    DataHub 的 OPTION_CHAIN_TARGETS 没有 IO（其别名「沪深300」指向 300ETF），
    这里用仓库已有的 hub_option_api（data_hub 托管的 Tushare 出口）按下单日
    取真日线，并校验返回日期，避免拿当前链冒充历史。
    """
    prefix = str(cfg.get("cffex_daily_prefix") or "")
    key = (f"cffex:{prefix}", td)
    cached = _cache_get("daily", key)
    if cached is None:
        if _hub_api is None:
            return [], "hub_option_api 不可用，无法取 CFFEX 日线", {}
        try:
            basic = _hub_api.fetch_exchange_contracts("CFFEX")
            df = _hub_api.fetch_exchange_daily("CFFEX", td, basic=basic)
        except Exception as e:  # noqa: BLE001
            return [], f"CFFEX 日线 fetch_exchange_daily({td}) 异常: {e}", {}
        rows = []
        if df is not None and len(df) > 0:
            raw = df.to_dict("records") if hasattr(df, "to_dict") else list(df)
            for r in raw:
                if not isinstance(r, dict):
                    continue
                rd = str(r.get("trade_date") or "").replace("-", "")[:8]
                if rd != td:
                    continue
                if prefix and not str(r.get("ts_code") or "").startswith(prefix):
                    continue
                rows.append(r)
        source = "cffex_opt_daily"
        error = "" if rows else f"CFFEX {prefix} {td} 日线无数据（opt_daily 未返回该日合约）"
        cached = _cache_set("daily", key, {"rows": rows, "source": source, "error": error})
    if cached.get("error"):
        return [], cached["error"], {"source": cached.get("source", ""), "trade_date": td}
    contracts = _rows_to_contracts(
        cached.get("rows", []), f"datahub:{cached.get('source', 'cffex_opt_daily')}", True)
    contracts = _filter_nearest(contracts, td, nearest)
    if not contracts:
        return [], f"CFFEX {prefix} {td} 无有效合约", {
            "source": cached.get("source", ""), "trade_date": td}
    meta = {"source": f"datahub:{cached.get('source', 'cffex_opt_daily')}",
            "trade_date": td, "target": f"cffex:{prefix}", "rows": len(contracts)}
    return contracts, "", meta


def fetch_daily_contracts(symbol, trade_date=None, nearest=None):
    """DataHub 日线期权链 → contracts；返回 (contracts, error, meta)。"""
    cfg = symbol_cfg(symbol)
    if not cfg:
        return [], f"未知期权标的: {symbol}", {}
    target = cfg.get("daily")
    if not target:
        if cfg.get("cffex_daily_prefix"):
            return _fetch_cffex_daily_contracts(
                symbol, cfg, _norm_date(trade_date), nearest)
        return [], f"DataHub 日线期权链不支持 {symbol}", {}
    td = _norm_date(trade_date)
    key = (target, td)
    cached = _cache_get("daily", key)
    if cached is None:
        dh, hub_options = _datahub()
        if dh is None:
            return [], "DataHub 不可用", {}
        try:
            df = hub_options.get_option_chain(target, td)
        except Exception as e:  # noqa: BLE001
            return [], f"DataHub get_option_chain({target},{td}) 异常: {e}", {}
        if df is None or len(df) == 0:
            cached = _cache_set("daily", key, {"rows": [], "source": "", "error": "DataHub 返回空"})
        else:
            rows = df.to_dict("records") if hasattr(df, "to_dict") else list(df)
            srcs = sorted({str(r.get("source", "")) for r in rows if isinstance(r, dict)})
            src = "+".join([s for s in srcs if s]) or "datahub"
            cached = _cache_set("daily", key, {"rows": rows, "source": src, "error": ""})
    if cached.get("error"):
        return [], cached["error"], {"source": cached.get("source", ""), "trade_date": td}
    source = cached.get("source", "datahub")
    # akshare_board 只是当前 T 型看板快照（仅沪市、单月、无 OI），
    # 任何日期都不能当正式日线；当日也应由调用方继续走实时链。
    if "akshare_board" in source:
        if td < _today_str():
            err = f"DataHub {td} 仅返回实时看板({source})，拒绝冒充历史"
        else:
            err = f"DataHub {td} 日线仅返回实时看板({source})，不作为正式日线"
        return [], err, {"source": source, "trade_date": td}
    contracts = _rows_to_contracts(cached.get("rows", []), f"datahub:{source}", True)
    contracts = _filter_nearest(contracts, td, nearest)
    if not contracts:
        return [], f"DataHub {target} {td} 无有效合约", {"source": source, "trade_date": td}
    meta = {"source": f"datahub:{source}", "trade_date": td, "target": target, "rows": len(contracts)}
    return contracts, "", meta


# ---- 实时期权链 ----
def fetch_realtime_contracts(symbol, trade_date=None, nearest=None, allow_degraded=False):
    """DataHub 实时期权链 → contracts；返回 (contracts, error, meta)。

    深市实时价缺失时 DataHub 会返回 degraded=True（全链回退前结算价），
    默认拒绝，避免拿前结算价当实时价算出反向信号。
    """
    cfg = symbol_cfg(symbol)
    if not cfg:
        return [], f"未知期权标的: {symbol}", {}
    key_target = cfg.get("realtime")
    if not key_target:
        return [], f"DataHub 实时期权链不支持 {symbol}", {}
    cache_key = (key_target, bool(allow_degraded))
    cached = _cache_get("realtime", cache_key)
    if cached is None:
        dh, hub_options = _datahub()
        if dh is None:
            return [], "DataHub 不可用", {}
        try:
            res = hub_options.get_realtime_option_chain(key_target)
        except Exception as e:  # noqa: BLE001
            return [], f"DataHub get_realtime_option_chain({key_target}) 异常: {e}", {}
        cached = _cache_set("realtime", cache_key, res or {})
    res = cached
    source = str(res.get("source") or "datahub")
    meta = {
        "source": f"datahub:{source}",
        "realtime": True,
        "degraded": bool(res.get("degraded")),
        "degraded_reason": res.get("degraded_reason"),
        "error": res.get("error"),
        "spot": res.get("spot"),
        "spot_name": res.get("spot_name"),
        "fetched_at": res.get("fetched_at"),
        "is_trading_hours": res.get("is_trading_hours"),
    }
    if res.get("error"):
        return [], f"DataHub 实时链错误: {res.get('error')}", meta
    chain_rows = res.get("chain") or []
    if hasattr(chain_rows, "to_dict"):
        chain_rows = chain_rows.to_dict("records")
    if not chain_rows:
        return [], "DataHub 实时链为空", meta
    if res.get("degraded") and not allow_degraded:
        return [], (res.get("degraded_reason") or "实时链降级为前结算价"), meta
    is_hist = False
    contracts = _rows_to_contracts(chain_rows, f"datahub:{source}", is_hist, realtime=True)
    if res.get("degraded"):
        for c in contracts:
            c["_price_basis"] = "prev_settle"
            c["_data_source"] = f"datahub:{source}:prev_settle"
    contracts = _filter_nearest(contracts, trade_date or _today_str(), nearest)
    if not contracts:
        return [], "DataHub 实时链无有效合约", meta
    meta["rows"] = len(contracts)
    return contracts, "", meta


def get_contracts(symbol, trade_date=None, exchange=None, nearest=None,
                  mode="auto", allow_degraded=False):
    """统一获取期权合约。

    mode:
      daily    → 只用 DataHub 日线（真历史/收盘）
      realtime → 只用 DataHub 实时链（盘中）
      auto     → 历史日期用日线；当日先实时后日线
    返回 (contracts, error, meta)。
    """
    td = _norm_date(trade_date)
    mode = (mode or "auto").lower()
    if mode == "daily" or (mode == "auto" and td < _today_str()):
        return fetch_daily_contracts(symbol, td, nearest=nearest)
    if mode == "close":
        # 收盘优先真日线；当日日线未落库时退到非降级实时链（仍拒绝 prev_settle）
        d_contracts, d_err, d_meta = fetch_daily_contracts(symbol, td, nearest=nearest)
        if d_contracts:
            return d_contracts, "", d_meta
        # 历史日期禁止回落实时链：实时链是今日快照，会与历史现货混用。
        if td < _today_str():
            return [], f"日线: {d_err}（历史日期 {td} 禁止回落实时链）", d_meta
        r_contracts, r_err, r_meta = fetch_realtime_contracts(
            symbol, td, nearest=nearest, allow_degraded=allow_degraded)
        if r_contracts:
            r_meta["fallback_from"] = d_err
            return r_contracts, "", r_meta
        return [], f"日线: {d_err}; 实时: {r_err}", d_meta

    contracts, err, meta = fetch_realtime_contracts(
        symbol, td, nearest=nearest, allow_degraded=allow_degraded)
    if contracts or mode == "realtime":
        return contracts, err, meta
    # auto 下实时无数据，尝试 DataHub 当日日线（若已落库/可取）
    d_contracts, d_err, d_meta = fetch_daily_contracts(symbol, td, nearest=nearest)
    if d_contracts:
        d_meta["fallback_from"] = err
        return d_contracts, "", d_meta
    return [], f"实时: {err}; 日线: {d_err}", meta


# ---- 旧 chain dict（RND / IV 期限结构兼容） ----
def contracts_to_chain(contracts):
    chain = {}
    for c in contracts:
        exp = str(c.get("maturity_date") or "")
        if not exp:
            continue
        slot = chain.setdefault(exp, {"calls": [], "puts": []})
        cp = str(c.get("call_put") or "").upper()
        item = {
            "k": float(c.get("exercise_price", 0) or 0),
            "code": c.get("ts_code", ""),
            "price": float(c.get("close", 0) or c.get("price", 0) or 0),
            "close": float(c.get("close", 0) or 0),
            "vol": int(c.get("volume", c.get("vol", 0)) or 0),
            "oi": int(c.get("oi", 0) or 0),
            "amount": float(c.get("amount", 0) or 0),
            "bid": float(c.get("bid", 0) or 0),
            "ask": float(c.get("ask", 0) or 0),
            "iv": float(c.get("iv", 0) or 0),
            "name": c.get("ts_code", ""),
            "_data_source": c.get("_data_source"),
            "_hist": c.get("_hist"),
        }
        if cp == "C":
            slot["calls"].append(item)
        elif cp == "P":
            slot["puts"].append(item)
    for slot in chain.values():
        slot["calls"].sort(key=lambda x: x["k"])
        slot["puts"].sort(key=lambda x: x["k"])
    return chain


def get_chain(symbol, trade_date=None, mode="daily", nearest=None, allow_degraded=False):
    """返回旧 chain dict + error。"""
    contracts, err, meta = get_contracts(
        symbol, trade_date, nearest=nearest, mode=mode, allow_degraded=allow_degraded)
    if not contracts:
        return {}, err or "无期权数据"
    return contracts_to_chain(contracts), ""


# ---- 现货价 ----
def _spot_from_daily(cfg, td, allow_prev=True):
    dh, _ = _datahub()
    if dh is None:
        return None
    kind = cfg.get("kind")
    if kind == "ETF":
        ts_code = cfg.get("ts_code")
        if not ts_code:
            return None
        try:
            r = dh.get_etf_close(ts_code, td, allow_prev=allow_prev)
        except Exception as e:  # noqa: BLE001
            print(f"  [option_hub] get_etf_close({ts_code},{td}) 异常: {e}")
            return None
        if r and r.get("close"):
            if not r.get("is_exact"):
                print(f"  [option_hub] {ts_code} {td} 无日线，回退 {r.get('trade_date')} 收盘 {r['close']}")
            return float(r["close"])
        return None

    # 指数（CFFEX 标的或裸指数）
    idx = cfg.get("index_code") or td
    ts_code = cfg.get("ts_code") or (f"{idx}.SH" if idx.startswith("000") else f"{idx}.SZ")
    end = td
    start = (_dt.datetime.strptime(end, "%Y%m%d") - _dt.timedelta(days=12)).strftime("%Y%m%d")
    try:
        # DataHub 指数日线默认先试 AKShare（本机常 60s 超时）；这里仍走
        # DataHub 自己的 IndexDailyCollector，只把源顺序收紧到 tushare/web。
        from data_hub.collectors.stocks.index_daily import IndexDailyCollector
        res = IndexDailyCollector(source_priority=["web", "tushare"]).collect(
            ts_code=ts_code, start_date=start, end_date=end)
        df = res.data if getattr(res, "success", False) else None
    except Exception as e:  # noqa: BLE001
        print(f"  [option_hub] get_index_daily({ts_code},{td}) 异常: {e}")
        return None
    if df is None or len(df) == 0 or "close" not in df.columns:
        return None
    d = df.copy()
    if "trade_date" in d.columns:
        d["_td"] = d["trade_date"].astype(str).str.replace("-", "").str[:8]
        hit = d[d["_td"] == end]
        if len(hit):
            return float(hit.iloc[0]["close"])
        if not allow_prev:
            return None
        d = d.sort_values("_td")
        if len(d):
            print(f"  [option_hub] {ts_code} {end} 无日线，回退 {d.iloc[-1]['_td']} 收盘 {d.iloc[-1]['close']}")
            return float(d.iloc[-1]["close"])
    return float(d.iloc[0]["close"])


def _spot_realtime(cfg):
    dh, _ = _datahub()
    if dh is None:
        return None, None
    quote = cfg.get("quote")
    if not quote and cfg.get("index_code"):
        idx = cfg["index_code"]
        quote = ("sh" if idx.startswith("000") else "sz") + idx
    if not quote:
        return None, None
    try:
        fn = getattr(dh, "get_realtime_spot", None)
        if fn is None:
            from data_hub.collectors.realtime_spot import get_realtime_spot as fn
        res = fn(quote, label=cfg.get("name", ""), verbose=True)
        if isinstance(res, tuple) and len(res) >= 2:
            p, src = res[0], res[1]
            return (float(p) if p else None), src
        return (float(res) if res else None), "datahub"
    except Exception as e:  # noqa: BLE001
        print(f"  [option_hub] get_realtime_spot({quote}) 异常: {e}")
        return None, None


def get_spot(symbol, trade_date=None, exchange=None, underlying_code=None,
             mode="auto", index_code=None):
    """统一取现货价（历史/当日安全）。

    symbol 可以是 510300/159915/MO/IO/000852/399006 等。
    index_code 可显式指定要取的指数（RND 折算比例用）。
    """
    if index_code:
        cfg = dict(_SYMBOLS.get(str(index_code), {}))
        if not cfg:
            idx = str(index_code).replace("-", "")[:6]
            cfg = {
                "name": idx, "kind": "INDEX", "index_code": idx,
                "ts_code": f"{idx}.SH" if idx.startswith("000") else f"{idx}.SZ",
                "quote": ("sh" if idx.startswith("000") else "sz") + idx,
            }
    else:
        cfg = symbol_cfg(symbol)
        if not cfg and underlying_code:
            return get_spot(underlying_code, trade_date=trade_date, mode=mode)
        if not cfg:
            return None
    td = _norm_date(trade_date or underlying_code)
    mode = (mode or "auto").lower()
    today = _today_str()
    hist = td < today

    def _from_realtime():
        ck = ("spot_rt", cfg.get("quote") or cfg.get("ts_code"), td)
        v = _cache_get("spot_rt", ck)
        if v is not None:
            return v if v > 0 else None
        p, _src = _spot_realtime(cfg)
        _cache_set("spot_rt", ck, p or 0.0)
        return p if p and p > 0 else None

    def _from_daily(allow_prev):
        ck = ("spot_hist", cfg.get("ts_code") or symbol, td, bool(allow_prev))
        if ck in _CACHE:
            ts, v = _CACHE[ck]
            if time.time() - ts <= _CACHE_TTL["spot_hist"]:
                return v if v and v > 0 else None
        p = _spot_from_daily(cfg, td, allow_prev=allow_prev)
        _cache_set("spot_hist", ck, p or 0.0)
        return p if p and p > 0 else None

    if hist:
        p = _from_daily(allow_prev=False)
        if p is not None:
            return p
        p = _from_daily(allow_prev=True)
        if p is not None:
            return p
        print(f"  [option_hub] [历史日期保护] {symbol} {td} 无历史收盘价，拒绝实时顶替")
        return None

    # 当日：mode=daily 先精确日线；mode=close 先实时（收盘后即收盘价，且快）
    # 再精确日线；mode=realtime/auto 实时优先。绝不拿昨日收盘冒充当日历史。
    if mode == "daily":
        p = _from_daily(allow_prev=False)
        if p is not None:
            return p
        p = _from_realtime()
        if p is not None:
            return p
        return _from_daily(allow_prev=True)
    if mode == "close":
        p = _from_realtime()
        if p is not None:
            return p
        p = _from_daily(allow_prev=False)
        if p is not None:
            return p
        return _from_daily(allow_prev=True)
    p = _from_realtime()
    if p is not None:
        return p
    p = _from_daily(allow_prev=False)
    if p is not None:
        return p
    return _from_daily(allow_prev=True)


def get_spot_with_source(symbol, trade_date=None, mode="auto"):
    """兼容旧调用；返回 (price, source)。"""
    p = get_spot(symbol, trade_date=trade_date, mode=mode)
    return p, ("datahub" if p else None)


def source_label(meta):
    """给报告展示的数据源标签。"""
    if not meta:
        return "DataHub/AKData"
    return str(meta.get("source") or "DataHub/AKData")


def _index_ts_code(code):
    s = str(code or "").strip().lower()
    if s.startswith(("sh", "sz")):
        num, mk = s[2:], "SH" if s.startswith("sh") else "SZ"
        return f"{num}.{mk}"
    if "." in s:
        return s.upper()
    num = s.zfill(6)
    return f"{num}.SH" if num.startswith(("000", "510", "588")) else f"{num}.SZ"


def get_index_daily_df(code, start_date=None, end_date=None, lookback=None):
    """指数日线（统一走 DataHub IndexDailyCollector）。

    code 可为 000300 / 000300.SH / sh000300。
    返回 pandas.DataFrame（列 trade_date/open/high/low/close/vol），失败返回 None。
    """
    ts_code = _index_ts_code(code)
    try:
        from data_hub.collectors.stocks.index_daily import IndexDailyCollector
        res = IndexDailyCollector(source_priority=["web", "tushare"]).collect(
            ts_code=ts_code, start_date=start_date, end_date=end_date, lookback=lookback)
        df = res.data if getattr(res, "success", False) else None
        if df is None or len(df) == 0 or "close" not in getattr(df, "columns", []):
            return None
        return df.copy()
    except Exception as e:  # noqa: BLE001
        print(f"  [option_hub] get_index_daily_df({code}) 异常: {e}")
        return None


def get_etf_daily_df(code, start_date=None, end_date=None, lookback=None):
    """ETF 日线（统一走 DataHub get_etf_daily）。失败返回 None。

    lookback 为从 end_date 往前回溯的自然日数（DataHub 会自动多取 10 天）；
    不传时 DataHub 默认只取 30 自然日，长假附近可能不够算 HV20。
    """
    dh, _ = _datahub()
    if dh is None:
        return None
    ts_code = str(code or "").strip().upper()
    if ts_code.startswith(("SH", "SZ")):
        ts_code = f"{ts_code[2:]}.{ts_code[:2]}"
    elif "." not in ts_code:
        ts_code = f"{ts_code}.SH" if ts_code.startswith(("5", "6")) else f"{ts_code}.SZ"
    try:
        df = dh.get_etf_daily(ts_code=ts_code, start_date=start_date,
                              end_date=end_date, lookback=lookback)
        if df is None or len(df) == 0 or "close" not in getattr(df, "columns", []):
            return None
        return df.copy()
    except Exception as e:  # noqa: BLE001
        print(f"  [option_hub] get_etf_daily_df({code}) 异常: {e}")
        return None
