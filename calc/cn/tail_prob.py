#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""固定期限风险中性分布 → 上下行概率（跌/涨 3σ、5%、10%）

为什么单独一个模块
------------------
`calc/cn/moments.py` 只给 **单个到期日** 的 σ / skew / kurt，回答不了两个问题：
  1) 5 天、20 天这类「非标准到期日」的形状（交易所只有月合约，5 天常落在两个到期之间）；
  2) 具体涨跌幅的概率（偏度峰度是形状参数，本身没有概率量纲）。

做法（两步，全部同源）
--------------------
1. 各到期的 IV 微笑按 **总方差 w=σ²T 在 T 上线性插值**（不足则常数 IV 外推）到目标期限，
   同时在 T 上线性插值远期 F，重建一条固定期限微笑；
2. 用 Black-76 重建看涨价格 C(K)，**由一阶导数取风险中性 CDF**：
       c(K)=E[(F_T−K)^+]  ⇒  P(F_T≤K)=1+dc/dK
   概率直接在 CDF 上取，不做二阶差分、不归一化密度，避免负密度与尾部截断失真；
   3σ 门槛的 σ 由同一组 OTM 价格走 BKM 矩（`moments.rn_moments`）得到，保证分子分母同源。

口径说明
--------
- 远期 F 由平值附近 put-call parity 反推（F = K + e^{rT}(C−P) 取中位数），自动吸收分红/基差。
- 期权价用结算价（缺失回退收盘价）；只取 OTM 腿（K>F 用 call、K<F 用 put）。
- 收益定义 R = F_T/F − 1（远期收益，均值≈0）；概率为风险中性测度。
- 行权价覆盖不足时，微笑两端按常数 IV 外推，并把 `extrap` 标记为 True。
"""
from __future__ import annotations

import math
from typing import Dict, Optional

import numpy as np
import pandas as pd

try:
    from scipy.optimize import brentq
except Exception:  # pragma: no cover
    brentq = None

from calc.cn.moments import rn_moments

__all__ = ["compute_tail_metrics", "black76_price"]

R_DEFAULT = 0.015
MIN_LEGS = 8
IV_LO, IV_HI = 0.02, 2.0


def _ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2))


def black76_price(F: float, K: float, T: float, vol: float, is_call: bool) -> float:
    """远期口径的 Black-76（未贴现）：call = F N(d1) − K N(d2)。"""
    if T <= 0 or vol <= 0:
        return max(F - K, 0.0) if is_call else max(K - F, 0.0)
    s = vol * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * s * s) / s
    d2 = d1 - s
    if is_call:
        return F * _ncdf(d1) - K * _ncdf(d2)
    return K * _ncdf(-d2) - F * _ncdf(-d1)


def _iv(price_undisc: float, F: float, K: float, T: float, is_call: bool) -> Optional[float]:
    if price_undisc <= 0 or T <= 0 or brentq is None:
        return None
    intrinsic = max(F - K, 0.0) if is_call else max(K - F, 0.0)
    if price_undisc < intrinsic - 1e-9:
        return None
    f = lambda v: black76_price(F, K, T, v, is_call) - price_undisc
    try:
        v = brentq(f, 1e-4, 4.0, xtol=1e-7, maxiter=200)
        return v if IV_LO <= v <= IV_HI else None
    except Exception:
        return None


def _slice_expiry(df: pd.DataFrame, asof: str, expiry: str, r: float, spot: float):
    """单个到期日：反推 F、逐档 IV，返回 (T, F, k, w)。"""
    T = (pd.Timestamp(expiry) - pd.Timestamp(asof)).days / 365.0
    if T <= 0:
        return None
    d = df[df.delist_date == expiry]
    px = d.pivot_table(index="exercise_price", columns="call_put", values="price", aggfunc="first")
    if "C" not in px or "P" not in px:
        return None
    px = px.dropna(subset=["C", "P"])
    if px.empty:
        return None

    near = px[(px.index > spot * 0.95) & (px.index < spot * 1.05)]
    if len(near) == 0:
        mid = len(px) // 2
        near = px.iloc[max(0, mid - 3): mid + 4]
    ff = near.index.values + np.exp(r * T) * (near["C"].values - near["P"].values)
    ff = ff[np.isfinite(ff) & (ff > 0)]
    if len(ff) == 0:
        return None
    F = float(np.median(ff))

    ks, ws = [], []
    for K, row in px.iterrows():
        is_call = K > F
        pxu = (row["C"] if is_call else row["P"]) * math.exp(r * T)
        v = _iv(pxu, F, K, T, is_call)
        if v is None:
            continue
        ks.append(math.log(K / F))
        ws.append(v * v * T)
    if len(ks) < MIN_LEGS:
        return None
    order = np.argsort(ks)
    return T, F, np.array(ks)[order], np.array(ws)[order]


def _cdf_from_smile(F: float, kgrid: np.ndarray, w_star: np.ndarray, T_star: float,
                    n_grid: int = 1201):
    """重建看涨价格并由一阶导数取 CDF；返回 (K, cdf, sigma_ann, skew, kurt)。"""
    # 网格必须覆盖 ±3σ，否则深尾概率会被截断成常数（历史数据常见：行权价只到 ±10%）
    sig_atm = math.sqrt(max(float(np.interp(0.0, kgrid, w_star)) / T_star, 1e-8))
    half = max(3.8 * sig_atm, 0.05)
    kmin = min(float(kgrid[0]) - 0.02, -half)
    kmax = max(float(kgrid[-1]) + 0.02, half)
    K = np.linspace(F * math.exp(kmin), F * math.exp(kmax), n_grid)
    kk = np.log(K / F)
    sig = np.sqrt(np.maximum(np.interp(kk, kgrid, w_star, left=w_star[0], right=w_star[-1]), 1e-12) / T_star)
    C = np.array([black76_price(F, k, T_star, s, True) for k, s in zip(K, sig)])

    dC = np.gradient(C, K)
    cdf = np.clip(1.0 + dC, 0.0, 1.0)
    cdf = np.maximum.accumulate(cdf)

    otm = np.array([black76_price(F, k, T_star, s, k > F) for k, s in zip(K, sig)])
    sigma_ann, skew, kurt = rn_moments(K, otm, K > F, F, T_star, r=0.0)
    return K, cdf, sigma_ann, skew, kurt


def _p_below(K: np.ndarray, cdf: np.ndarray, K_thr: float) -> float:
    return float(np.interp(K_thr, K, cdf))


def compute_tail_metrics(chain: pd.DataFrame, spot: float, asof: str,
                         targets: Dict[str, str], r: float = R_DEFAULT,
                         n_grid: int = 1201) -> Dict[str, dict]:
    """算一个交易日的多窗口上下行概率。

    Returns:
        {'5d': {...}, '20d': {...}}，含 p3sig/p5/p10（跌）与 u3sig/u5/u10（涨）、
        sigma_ann/std_h/skew/kurt、n_legs、extrap、cover。
    """
    slices = []
    for expiry in sorted(chain.delist_date.unique()):
        s = _slice_expiry(chain, asof, expiry, r, spot)
        if s:
            slices.append(s)
    if not slices:
        return {}
    slices.sort(key=lambda x: x[0])
    T_grid = np.array([s[0] for s in slices])
    F_grid = np.array([s[1] for s in slices])

    kmin = min(float(s[2][0]) for s in slices)
    kmax = max(float(s[2][-1]) for s in slices)
    kgrid = np.linspace(kmin, kmax, 241)
    w_grid = np.array([np.interp(kgrid, s[2], s[3], left=s[3][0], right=s[3][-1])
                       for s in slices])

    out = {}
    for name, d in targets.items():
        T_star = (pd.Timestamp(d) - pd.Timestamp(asof)).days / 365.0
        if T_star <= 0:
            continue
        T1, T2 = T_grid[0], T_grid[-1]
        extrap = not (T1 <= T_star <= T2)
        if extrap:
            # 常数 IV 外推：w 与 T 同比例伸缩，等价维持同一条微笑
            if T_star < T1:
                w_star, F_star = w_grid[0] * (T_star / T1), F_grid[0]
            else:
                w_star, F_star = w_grid[-1] * (T_star / T2), F_grid[-1]
        else:
            j = int(np.searchsorted(T_grid, T_star))
            j = min(max(j, 1), len(T_grid) - 1)
            t1, t2 = T_grid[j - 1], T_grid[j]
            lam = 0.0 if t2 == t1 else (T_star - t1) / (t2 - t1)
            w_star = w_grid[j - 1] * (1 - lam) + w_grid[j] * lam
            F_star = F_grid[j - 1] * (1 - lam) + F_grid[j] * lam

        K, cdf, sigma_ann, skew, kurt = _cdf_from_smile(F_star, kgrid, w_star, T_star, n_grid)
        sigma_h = float(sigma_ann) * math.sqrt(T_star)

        out[name] = {
            "F": F_star,
            "sigma_ann": float(sigma_ann),
            "std_h": sigma_h,
            "skew": float(skew),
            "kurt": float(kurt),
            "p3sig": _p_below(K, cdf, F_star * (1 - 3 * sigma_h)),
            "p5": _p_below(K, cdf, F_star * 0.95),
            "p10": _p_below(K, cdf, F_star * 0.90),
            "u3sig": 1.0 - _p_below(K, cdf, F_star * (1 + 3 * sigma_h)),
            "u5": 1.0 - _p_below(K, cdf, F_star * 1.05),
            "u10": 1.0 - _p_below(K, cdf, F_star * 1.10),
            "n_legs": int(sum(len(s[2]) for s in slices)),
            "n_expiry": len(slices),
            "kmin": kmin, "kmax": kmax,
            "extrap": bool(extrap),
            "cover3sig": bool(3 * sigma_h <= -kmin),
        }
    return out