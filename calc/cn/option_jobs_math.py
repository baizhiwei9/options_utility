"""期权任务脚本用的 BS / IV / 风险中性矩实现（唯一真源）。

2026-12-10：从 DataHub `jobs/` 下四份各自内联的实现逐行收敛到这里
（`opt_kurtosis_dual.py`、`opt_kurtosis_kc50.py`、`opt_rr_kc50.py`、
`opt_skew_by_month.py`），DataHub 侧只留调用入口 —— 计算归 Options Utility、
取数归 DataHub。此前的四份副本各写一遍，口径已经开始漂移（二分区间 3.5 / 3.0 / 4.0，
迭代 70 / 80 次，内在价值容差 `1e-6` 与 `intr*0.98`，样本下限 8 / 6）。

**迁移纪律：不"顺手统一"。** 上列差异全部保留为显式参数，调用方按原值传入，
保证同一输入下输出与迁移前逐位相等；统一口径（例如全部改走 `option_math.bs_iv`
的 brentq 实现）会改动历史序列，须单独评估后再做。

与 `calc/cn/option_math.py` 的分工：那边是 brentq 反解 + 25Δ 口径（新标准，
供 risk_layer / skew_unified 用）；这边是二分法 + 固定 R/Q 的既有口径，
供四个 jobs 与 DataHub 的期权日更使用。两者并存是刻意的，不是重复。
"""

from __future__ import annotations

import math

import numpy as np

__all__ = [
    "R_DEFAULT",
    "Q_DEFAULT",
    "norm_cdf",
    "bs_price",
    "bs_delta",
    "implied_vol",
    "rn_moments",
]

# 四个 jobs 的模块级常量原值（原先各自写死 R = 0.015 / Q = 0.0）
R_DEFAULT = 0.015
Q_DEFAULT = 0.0


def norm_cdf(x):
    """标准正态分布 CDF（原文件里的 `_nd`）。"""
    return 0.5 * math.erfc(-x / math.sqrt(2))


_nd = norm_cdf


def bs_price(S, K, T, vol, call=True, r=R_DEFAULT, q=Q_DEFAULT):
    """Black-Scholes 期权价格。

    与原实现等价：`T<=0` 或 `vol<=0` 时退化到内在价值。
    """
    if T <= 0 or vol <= 0:
        return max(0.0, (S - K) if call else (K - S))
    d1 = (math.log(S / K) + (r - q + 0.5 * vol * vol) * T) / (vol * math.sqrt(T))
    d2 = d1 - vol * math.sqrt(T)
    dfq = math.exp(-q * T)
    dfr = math.exp(-r * T)
    if call:
        return S * dfq * _nd(d1) - K * dfr * _nd(d2)
    return K * dfr * _nd(-d2) - S * dfq * _nd(-d1)


def bs_delta(S, K, T, vol, call=True, r=R_DEFAULT, q=Q_DEFAULT):
    """BS 的 delta（不含方向符号，调用方按需取绝对值）。"""
    if T <= 0 or vol <= 0:
        return 1.0 if (call and S > K) else 0.0
    d1 = (math.log(S / K) + (r - q + 0.5 * vol * vol) * T) / (vol * math.sqrt(T))
    return math.exp(-q * T) * (_nd(d1) if call else _nd(d1) - 1.0)


def implied_vol(price, S, K, T, call=True, r=R_DEFAULT, q=Q_DEFAULT,
                hi=3.5, iters=70, intr_tol=1e-6, intr_ratio=None):
    """二分法反解隐含波动率，失败返回 `nan`。

    参数差异来自原文件，调用方按原值传：
    - `opt_kurtosis_dual` / `opt_rr_kc50`：`hi=3.5, iters=70, intr_tol=1e-6`
    - `opt_kurtosis_kc50`：`hi=3.0, iters=80, intr_tol=1e-6`
    - `opt_skew_by_month`：`hi=4.0, iters=70, intr_ratio=0.98`

    `intr_ratio` 非 None 时用 `price < intr*intr_ratio` 判无效（`opt_skew_by_month`
    的原口径，比绝对容差宽松），否则用 `price < intr - intr_tol`。
    """
    if price is None or S is None or K is None or T is None:
        return np.nan
    try:
        if not np.isfinite(price):
            return np.nan
    except TypeError:
        return np.nan
    if price <= 0 or S <= 0 or K <= 0 or T <= 0:
        return np.nan

    intr = max(0.0, (S - K) if call else (K - S))
    floor = intr * intr_ratio if intr_ratio is not None else intr - intr_tol
    if price < floor:
        return np.nan

    lo = 1e-4
    if bs_price(S, K, T, hi, call, r, q) < price:
        return np.nan
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        if bs_price(S, K, T, mid, call, r, q) < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def rn_moments(ks, prices, call_flags, S, T, r=R_DEFAULT,
               min_obs=8, floor_v=False):
    """Bakshi-Kapadia-Madan 风险中性波动率 / 偏度 / 超额峰度（截断积分）。

    返回 `(sig, skew, kurt)`，样本不足或方差非正时对应项为 `nan`。

    参数差异来自原文件：
    - `opt_kurtosis_dual`：`min_obs=8`，`V<=0` 直接返回 `(nan, nan, nan)`
    - `opt_kurtosis_kc50`：`min_obs=6`，`V` 走 `max(V/T, 1e-8)` 下限而非判空

    收口时新增一处保护：`mu` 修正后的分母 `e*V - mu**2` 非正时返回
    `(sig, nan, nan)`（`opt_kurtosis_dual` 原本就有这个判断，`opt_kurtosis_kc50`
    缺失，负数开 1.5 次方会抛错或返回复数）。正常区间数值不受影响。
    """
    k = np.array(ks, float)
    p = np.array(prices, float)
    c = np.array(call_flags, bool)
    o = np.argsort(k)
    k, p, c = k[o], p[o], c[o]
    mask = np.isfinite(p) & (p > 0) & (k > 0)
    k, p = k[mask], p[mask]
    if len(k) < min_obs:
        return np.nan, np.nan, np.nan

    dfr = math.exp(-r * T)
    L = np.log(k / S)
    trap = np.trapezoid if hasattr(np, "trapezoid") else np.trapz

    V = dfr * trap(2 * (1 - L) / k ** 2 * p, k)
    W = dfr * trap((6 * L - 3 * L ** 2) / k ** 2 * p, k)
    X = dfr * trap((12 * L ** 2 - 4 * L ** 3) / k ** 2 * p, k)

    if floor_v:
        sig = math.sqrt(max(V / T, 1e-8))
    else:
        if V <= 0:
            return np.nan, np.nan, np.nan
        sig = math.sqrt(V / T)

    e = math.exp(r * T)
    mu = e - 1 - e * V / 2 - e * W / 6 - e * X / 24
    denom = e * V - mu ** 2
    if denom <= 0:
        return sig, np.nan, np.nan

    skew = (e * W - 3 * mu * e * V - mu ** 3) / denom ** 1.5
    kurt = (e * X - 4 * mu * e * W + 6 * mu ** 2 * e * V - 3 * mu ** 4) / denom ** 2 - 3.0
    return sig, skew, kurt