#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""25Δ Risk Reversal 与 BS 反解的本地实现 —— options_utility 为唯一真源。

背景（2026-12-10）
------------------
口径定为「**计算归 Options Utility，取数归 DataHub**」。本模块把原先住在
``data_hub.core.option_metrics`` 的 25Δ 求解链搬进来，此后改口径只改这一处：

- ``OptionContract``：标准化合约（字段与 datahub 侧一致，便于两边互传）
- ``implied_vol``：BS 反推 IV —— 转发库内 ``calc.option_monitor.bs_iv``
- ``bs_delta`` / ``delta_to_strike`` / ``_inverse_norm_cdf``：25Δ 行权价反解
- ``calc_25d_risk_reversal``：选月 + put25−call25 + ATM 归一化

算法自 datahub ``core/option_metrics.py`` **逐行移植、未改公式**（对齐 commit
124ac81）。移植只换了 IV 反推的入口（原实现转调本库 ``bs_iv``，现在直接调）。

口径铁律（见 README）：境内只用 25Δ RR，**不用** CBOE SKEW 式。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional

import pandas as pd
from scipy.optimize import brentq
from scipy.stats import norm

__all__ = [
    "OptionContract",
    "bs_d1",
    "bs_call",
    "bs_put",
    "bs_iv",
    "implied_vol",
    "bs_delta",
    "delta_to_strike",
    "calc_25d_risk_reversal",
    "OPTION_MATH_VERSION",
]

OPTION_MATH_VERSION = "2026-12-10"


def _norm_cdf(x: float) -> float:
    """标准正态分布 CDF（bs_delta 用）。"""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _inverse_norm_cdf(p: float) -> float:
    """标准正态分位函数（Acklam 算法近似，逐行移植自 datahub）。"""
    if p <= 0:
        return -8.0
    if p >= 1:
        return 8.0
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00]
    plow, phigh = 0.02425, 1 - 0.02425
    if p < plow:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
               (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)
    q = math.sqrt(-2 * math.log(1 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
           ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)


@dataclass
class OptionContract:
    """标准化期权合约（字段与 datahub 侧 OptionContract 一致）。"""
    code: str = ""
    underlying: str = ""
    strike: float = 0.0
    expiry: str = ""
    opt_type: str = ""          # 'C' / 'P'
    close: float = 0.0
    volume: float = 0.0
    open_interest: float = 0.0
    amount: float = 0.0
    iv: float = 0.0
    delta: float = 0.0
    dte: int = 0
    bid: float = 0.0
    ask: float = 0.0


def bs_d1(S: float, K: float, T: float, r: float, sigma: float, q: float = 0.0):
    """BS d1（含连续股息率 q）。"""
    try:
        return (math.log(S / K) + (r - q + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    except Exception:                                        # noqa: BLE001
        return None


def bs_call(S: float, K: float, T: float, r: float, sigma: float, q: float = 0.0):
    """欧式看涨 BS 定价（逐行移植自 calc.option_monitor，数值口径一致）。"""
    d1 = bs_d1(S, K, T, r, sigma, q)
    if d1 is None:
        return max(S - K, 0)
    d2 = d1 - sigma * math.sqrt(T)
    try:
        return S * math.exp(-q * T) * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2)
    except Exception:                                        # noqa: BLE001
        return max(S - K, 0)


def bs_put(S: float, K: float, T: float, r: float, sigma: float, q: float = 0.0):
    """欧式看跌 BS 定价。"""
    d1 = bs_d1(S, K, T, r, sigma, q)
    if d1 is None:
        return max(K - S, 0)
    d2 = d1 - sigma * math.sqrt(T)
    try:
        return K * math.exp(-r * T) * norm.cdf(-d2) - S * math.exp(-q * T) * norm.cdf(-d1)
    except Exception:                                        # noqa: BLE001
        return max(K - S, 0)


def bs_iv(S: float, K: float, T: float, r: float, mkt_price: float,
          opt_type: str = 'call', q: float = 0.0):
    """BS 反推 IV（Brent 法，逐行移植自 calc.option_monitor）。

    失败返回 None（**不是** 0.0）—— 与 ``option_monitor.bs_iv`` 语义一致，
    调用方按 None 判断“该合约不可用”。
    """
    if T <= 0 or mkt_price <= 0:
        return None
    intrinsic = max(S - K, 0) if opt_type == 'call' else max(K - S, 0)
    if mkt_price < intrinsic:
        return None

    def obj(sigma):
        p = bs_call(S, K, T, r, sigma, q) if opt_type == 'call' \
            else bs_put(S, K, T, r, sigma, q)
        return p - mkt_price if p is not None else 1e10

    try:
        iv = brentq(obj, 0.001, 5.0, xtol=1e-6)
        return iv if 0.01 < iv < 3.0 else None
    except Exception:                                        # noqa: BLE001
        return None


def implied_vol(option_price: float, S: float, K: float, T: float,
                r: float = 0.025, is_call: bool = True,
                max_iter: int = 100, tol: float = 1e-6) -> float:
    """BS 反推 IV（**本地实现**，失败返回 0.0 以兼容旧调用方）。

    2026-12-10：原实现转调 ``calc.option_monitor.bs_iv``，会把 option_monitor
    整条 data_hub 依赖（pro 代理 / realtime_spot / get_etf_close）带进来；
    现改为本地 ``bs_iv``，本模块自此零外部依赖。
    ``max_iter`` / ``tol`` 保留仅为兼容旧签名，已不使用。
    """
    iv = bs_iv(S, K, T, r, option_price, "call" if is_call else "put")
    return float(iv) if iv else 0.0


def bs_delta(S: float, K: float, T: float, r: float, sigma: float,
             is_call: bool = True) -> float:
    """BS delta（看涨 N(d1)，看跌 N(d1)-1）。"""
    if sigma <= 0 or T <= 0 or S <= 0 or K <= 0:
        return 0.0
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    return _norm_cdf(d1) if is_call else (_norm_cdf(d1) - 1.0)


def delta_to_strike(S: float, T: float, r: float, sigma: float,
                    target_delta: float, is_put: bool = True) -> float:
    """给定目标 delta（绝对值，如 0.25），反解对应行权价。

    Call: N(d1)=target_delta ; Put: N(d1)-1=-target_delta。
    """
    if sigma <= 0 or T <= 0:
        return S * (1 - target_delta) if is_put else S * (1 + target_delta)
    if is_put:
        d1_target = _inverse_norm_cdf(1.0 - target_delta)
    else:
        d1_target = _inverse_norm_cdf(target_delta)
    return S * math.exp(-d1_target * sigma * math.sqrt(T)
                        + (r + 0.5 * sigma * sigma) * T)


def calc_25d_risk_reversal(
    contracts: List[OptionContract],
    spot_price: float,
    trade_date: Optional[str] = None,
    r: float = 0.03,
    min_dte: int = 3,
    delta_level: float = 0.25,
    normalize: bool = True,
    preferred_min_dte: int = 10,
) -> Optional[Dict]:
    """专业版 25-delta Risk Reversal 偏度（全系统唯一推荐 Skew 口径）。

    步骤：
      1. 过滤临到期合约（避免近到期深虚值 IV 反推系统性失真）；
      2. 优先在 dte>=preferred_min_dte 的到期月中取最近月（主力次月），
         全部到期月都短于该阈值时才退到最近月，并逐级放宽 dte；
      3. BS 反推 ATM 购/沽真 IV；
      4. 用 BS delta 反解 25Δ Put / 25Δ Call 行权价，取最近合约再反推真 IV；
      5. RR = IV(Put25Δ) - IV(Call25Δ)；
         skew = RR / ATM_IV（normalize=True，跨品种可比；False 返回原始差值）。

    Returns:
        dict: `{skew, rr, atm_iv, put25_iv, call25_iv, dte, expiry, contract_count}`
        数据不足返回 None。
    """
    if not contracts or spot_price <= 0:
        return None

    td = pd.Timestamp(trade_date) if trade_date else pd.Timestamp.now()

    def _pick_expiry(pool, floor):
        """在 dte>=floor 的合约里选最近到期月（要求该月购/沽各>=3）。"""
        cand = [c for c in pool if c.dte >= floor and c.expiry]
        for exp in sorted(set(c.expiry for c in cand)):
            m = [c for c in cand if c.expiry == exp]
            if sum(1 for c in m if c.opt_type == 'C') >= 3 and \
               sum(1 for c in m if c.opt_type == 'P') >= 3:
                return exp
        return None

    nearest_exp = _pick_expiry(contracts, preferred_min_dte)
    if nearest_exp is None:
        nearest_exp = _pick_expiry(contracts, min_dte)
    if nearest_exp is None:
        nearest_exp = _pick_expiry(contracts, max(min_dte - 1, 2))
    if nearest_exp is None:
        nearest_exp = _pick_expiry(contracts, 1)
    if nearest_exp is None:
        return None

    chain = [c for c in contracts if c.expiry == nearest_exp and c.dte >= 1]
    calls = sorted([c for c in chain if c.opt_type == 'C'], key=lambda x: x.strike)
    puts = sorted([c for c in chain if c.opt_type == 'P'], key=lambda x: x.strike)
    if len(calls) < 3 or len(puts) < 3:
        return None

    dte = max((pd.Timestamp(nearest_exp) - td).days, 1)
    T = dte / 365.0

    atm_strike = min(chain, key=lambda c: abs(c.strike - spot_price)).strike
    atm_call = min(calls, key=lambda c: abs(c.strike - atm_strike))
    atm_put = min(puts, key=lambda c: abs(c.strike - atm_strike))

    atm_call_iv = implied_vol(atm_call.close, spot_price, atm_call.strike, T, r, True)
    atm_put_iv = implied_vol(atm_put.close, spot_price, atm_put.strike, T, r, False)
    parts = [v for v in (atm_call_iv, atm_put_iv) if v and v > 0.01]
    atm_iv = sum(parts) / len(parts) if parts else 0.0
    if atm_iv < 0.01:
        return None

    put_k = delta_to_strike(spot_price, T, r, atm_iv, delta_level, is_put=True)
    call_k = delta_to_strike(spot_price, T, r, atm_iv, delta_level, is_put=False)
    near_put = min(puts, key=lambda c: abs(c.strike - put_k))
    near_call = min(calls, key=lambda c: abs(c.strike - call_k))
    put25_iv = implied_vol(near_put.close, spot_price, near_put.strike, T, r, False)
    call25_iv = implied_vol(near_call.close, spot_price, near_call.strike, T, r, True)
    if not put25_iv or not call25_iv:
        return None

    rr = put25_iv - call25_iv
    skew = rr / atm_iv if normalize else rr

    return {
        "skew": round(skew, 6),
        "rr": round(rr, 6),
        "atm_iv": round(atm_iv, 6),
        "put25_iv": round(put25_iv, 6),
        "call25_iv": round(call25_iv, 6),
        "dte": dte,
        "expiry": nearest_exp,
        "contract_count": len(chain),
    }