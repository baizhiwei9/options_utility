# -*- coding: utf-8 -*-
"""calc/cn/pcr_skew.py —— PCR 与偏度的唯一口径层（2026-12-10）

背景：偏度与 PCR 此前在库里各有一堆副本 ——
  偏度 10 处：option_math.calc_25d_risk_reversal（真源）、skew_unified.skew_25d、
    skew_dual.dual_skew、risk_layer.skew10 / bkm_skew_index、rnd.compute_skew、
    option_monitor.calc_skew 里的 cboe 刻度、option_math 内的 BS 反解……
  PCR 12 处：pcr.pcr_from_df、risk_layer.calc_pcr / near_month_oi_pcr、
    iv_term._get_pcr、chain_bridge.finalize_pcr、option_monitor 里的三条求和相除……
同一标的能算出好几套数，且很难说清哪套是哪套。

本文件把这些公式收敛成**一份实现**，其余模块只做转调（签名与返回结构不变）。
公式逐行移植，未改任何数值口径。

⚠️ 口径分区（三档不互串，**禁止跨档比较**）

  A1 `rr_25d`                    境内主导口径：25Δ Risk Reversal = put25 − call25
                                 （BS 反解真 IV，dte≥10 优先主力次月）。
                                 用途：当日方向、序列、跨品种（skew = rr / atm_iv）。
  A2 `skew_dual_delta`           10Δ/25Δ 双口径，在**已反解 IV 的链**上按 |delta|
                                 排序取档 + 相邻档插值。用途：尾部对照、序列回补。
  A3 `skew_10d_months`           近月 10Δ（DTE 严格 >20）+ 货币性护栏。
                                 用途：skew10 预警轨（与 A1 不同标的/不同期限）。
  A4 `cboe_skew_frozen`          **落库冻结口径**：OTM20% 看跌 IV / ATM IV × 100。
                                 恒 >100、大量被钳在 150，**已冻结禁改**（历史分位
                                 与序列连续性依赖），**禁止用于方向判断**。
  A5 `cboe_skew_directional`     **决策口径**：100 + 30 × (put25 − atm) / atm。
                                 以 100 为中轴，与 120/105/95/80 阈值配套，
                                 全系统方向判断只用这一档。
  A6 `bkm_skew_index`            BKM(2003) 风险中性偏度 → 近似 SKEW 指数
                                 （100 − 10 × rn_skew）。用途：risk_history 落库。
  A7 `rnd_skew`                  在拟合好的波动率曲面 sigma(K) 上取 25Δ 两侧 IV 差。
                                 用途：RND 分布图的偏度标注（百分点）。

  ⛔ 标准 CBOE SKEW 式（含高价矩）只许美股 SPX，境内链稀疏不得启用。

  B0 `pcr_ratio`                 PCR 原语：put/call，指定小数位与零分母策略。
  B1 `pcr_from_df`               DataFrame 口径（唯一「正式」PCR 入口，含选月）。
  B2 `pcr_from_chain`            全链三分（量/仓/额），call=0 → 0.0（期权监控卡片）。
  B3 `pcr_from_months`           主力+次月合并的量/仓 PCR（risk_layer 日报口径）。
  B4 `near_month_oi_pcr`         近月（DTE 严格 >20）持仓 PCR。
  B5 `pcr_from_expiry`           单到期月：成交量优先、退化持仓量（期限结构口径）。
  B6 `pcr_payload`               日期 → {pcr, near_pcr, ...} 落库结构（chain_bridge）。
"""

from __future__ import annotations

import datetime
import math
from typing import Dict, Iterable, List, Optional

import numpy as np

from .option_math import (
    OptionContract,
    bs_call,
    bs_delta as _bs_delta_delta_space,
    bs_iv,
    bs_put,
    calc_25d_risk_reversal,
    delta_to_strike,
    implied_vol,
)

__all__ = [
    # 偏度
    'to_option_contracts', 'rr_25d', 'skew_dual_delta', 'skew_10d_months',
    'cboe_skew_frozen', 'cboe_skew_directional', 'bkm_skew_index', 'rnd_skew',
    # PCR
    'pcr_ratio', 'pcr_from_df', 'pcr_from_chain', 'pcr_from_months',
    'near_month_oi_pcr', 'pcr_from_expiry', 'pcr_payload',
    'PCR_SKEW_VERSION',
]

PCR_SKEW_VERSION = '2026-12-10'


# ==========================================================================
# 公共常量
# ==========================================================================
RISK_FREE = 0.02            # 与 risk_layer / 期权链反解同一无风险利率
SKEW_MIN_DTE = 20           # A3：只用剩余天数严格 >20 天的期权
SKEW_DELTA = 0.10           # A3：目标 |delta|
SKEW_DELTA_TOL = 0.05       # A3：无夹档时最近档 |delta| 偏差上限
SKEW_DELTA_GAP = 0.12       # A3：夹档最大跨度，超过视为缺口不插值
SKEW_MNY_LO = 0.70          # A3：翼部腿货币性下限（剔除结算价≈0 的深虚值）
SKEW_MNY_HI = 1.30          # A3：翼部腿货币性上限

CBOE_SKEW_DIRECTIONAL_BASE = 100.0
CBOE_SKEW_DIRECTIONAL_COEF = 30.0

BKM_TARGET_DTE = 30
BKM_MIN_LEGS = 8
BKM_BANDS = (0.15, 0.20, 0.25, 0.30)
BKM_MIN_LEGS_BY_BAND = (8, 7, 6, 5)
BKM_STRICT_BAND = 0.15
BKM_STRICT_MIN_LEGS = 8

DELTA_TARGETS = (0.10, 0.25)
PICK_TOL = 0.05


# ==========================================================================
# A1 —— 境内主导口径：25Δ Risk Reversal
# ==========================================================================
def _norm_opt_type(raw):
    """把各种写法的合约方向统一成 'C' / 'P'。"""
    s = str(raw or '').strip().upper()
    if s in ('C', 'CALL', '购', '认购'):
        return 'C'
    if s in ('P', 'PUT', '沽', '认沽'):
        return 'P'
    return ''


def to_option_contracts(contracts, trade_date=None):
    """把 options 库的 dict 合约转成本库 OptionContract 列表。

    - 已是 OptionContract 的原样保留；
    - `maturity_date` / `expiry` 都认，统一成 YYYYMMDD；
    - `dte` 优先按 trade_date 现算，算不出才用合约里自带的 dte 字段
      （数据源自带的 dte 常按自然日粗算，跨周末会偏）。
    """
    td = None
    if trade_date:
        td = datetime.datetime.strptime(str(trade_date), '%Y%m%d')

    out = []
    for c in contracts or []:
        if isinstance(c, OptionContract):
            out.append(c)
            continue

        exp = str(c.get('maturity_date') or c.get('expiry') or '').strip()
        exp = exp.replace('-', '').replace('/', '')[:8]

        dte = 0
        if td is not None and exp:
            try:
                dte = (datetime.datetime.strptime(exp, '%Y%m%d') - td).days
            except ValueError:
                dte = 0
        if not dte:
            try:
                dte = int(c.get('dte') or 0)
            except (TypeError, ValueError):
                dte = 0

        def _f(*keys):
            for k in keys:
                v = c.get(k)
                if v not in (None, ''):
                    try:
                        return float(v)
                    except (TypeError, ValueError):
                        continue
            return 0.0

        out.append(OptionContract(
            code=str(c.get('code') or c.get('symbol') or ''),
            underlying=str(c.get('underlying') or c.get('target') or ''),
            strike=_f('exercise_price', 'strike'),
            expiry=exp,
            opt_type=_norm_opt_type(c.get('call_put') or c.get('opt_type')),
            close=_f('close', 'price'),
            volume=_f('volume', 'vol'),
            open_interest=_f('oi', 'open_interest'),
            amount=_f('amount'),
            iv=_f('iv'),
            dte=dte,
        ))
    return out


def rr_25d(contracts, spot_price, trade_date=None, r=0.03,
           min_dte=3, delta_level=0.25, normalize=True, preferred_min_dte=10):
    """25Δ Risk Reversal 偏度（A1，境内主导口径，全库唯一入口）。

    Args:
        contracts: 合约列表（dict 或 OptionContract 均可）
        spot_price: 标的现价
        trade_date: 交易日 YYYYMMDD
        r: 无风险利率
        min_dte: 兜底最短剩余天数，仅当所有到期月都短于 preferred_min_dte 时生效
        delta_level: 目标 delta 绝对值，默认 0.25
        normalize: True -> `skew = rr / atm_iv`（跨品种可比）；False -> 原始 rr
        preferred_min_dte: 优先选月的剩余天数下限，默认 10

    Returns:
        dict: `{skew, rr, atm_iv, put25_iv, call25_iv, dte, expiry, contract_count}`
        全部为小数单位；合约不足或反解失败返回 None。
    """
    if not contracts or not spot_price or spot_price <= 0:
        return None

    ocs = to_option_contracts(contracts, trade_date)
    if not ocs:
        return None

    return calc_25d_risk_reversal(
        ocs, spot_price, trade_date,
        r=r,
        min_dte=min_dte,
        delta_level=delta_level,
        normalize=normalize,
        preferred_min_dte=preferred_min_dte,
    )


# ==========================================================================
# A2 —— 10Δ / 25Δ 双口径（delta 空间，已反解 IV 的链）
# ==========================================================================
def _ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2))


def bs_delta_q(S: float, K: float, T: float, vol: float, is_call: bool = True,
               q: float = 0.0) -> float:
    """BS delta（带分红的远期口径，A2 专用）。返回带符号 delta。

    与 A1 的 `option_math.bs_delta`（r 口径、无 q、用于反解 25Δ 行权价）不是同一条路径，
    此处保留 delta-space 取档所需的分红版本。
    """
    if T <= 0 or vol <= 0 or S <= 0 or K <= 0:
        return 1.0 if (is_call and S > K) else 0.0
    d1 = (math.log(S / K) + (0.0 - q + 0.5 * vol * vol) * T) / (vol * math.sqrt(T))
    return math.exp(-q * T) * (_ncdf(d1) if is_call else _ncdf(d1) - 1.0)


def pick_delta(rows: list, target: float, cp: str, tol: float = PICK_TOL) -> tuple:
    """按 |delta| 找最接近 target 的档；偏差 > tol 用相邻档线性插值 IV。

    Args:
        rows:   [{'K':.., 'iv':.., 'cp':'C'|'P', 'delta': 绝对值}, ...]
        target: 目标 |delta|（0.10 / 0.25）
        cp:     'C' / 'P'

    Returns:
        (iv, delta)；无可用档返回 (nan, nan)
    """
    sub = [r for r in rows
           if r.get("cp") == cp
           and 0.005 < float(r.get("delta") or 0) < 0.995
           and float(r.get("iv") or 0) > 0]
    if len(sub) < 2:
        return float("nan"), float("nan")
    sub.sort(key=lambda r: float(r["delta"]))
    exact = min(sub, key=lambda r: abs(float(r["delta"]) - target))
    if abs(float(exact["delta"]) - target) <= tol:
        return float(exact["iv"]), float(exact["delta"])

    lo = [r for r in sub if float(r["delta"]) <= target]
    hi = [r for r in sub if float(r["delta"]) >= target]
    if not lo or not hi:
        return float(exact["iv"]), float(exact["delta"])
    a, b = lo[-1], hi[0]
    da, db = float(a["delta"]), float(b["delta"])
    if db - da < 1e-9:
        return float(a["iv"]), da
    w = (target - da) / (db - da)
    return float(a["iv"]) + w * (float(b["iv"]) - float(a["iv"])), target


def skew_dual_delta(contracts: Iterable[dict], spot: float, T: float,
                    r: float = 0.015, q: float = 0.0,
                    targets=DELTA_TARGETS) -> dict:
    """从带 IV 的链算 10Δ/25Δ 双口径偏度（A2，delta 空间）。

    合约字段：exercise_price / call_put('C'|'P') / iv / （可选 vol, oi）

    Returns:
        dict(ATM_IV, IV_10C, IV_10P, Skew_10, IV_25C, IV_25P, Skew_25,
             n_legs, ok, reason)   —— IV 均为百分数（如 18.5 表示 18.5%）
    """
    rows = []
    for c in contracts:
        try:
            K = float(c.get("exercise_price") or c.get("k") or 0)
            iv = float(c.get("iv") or 0)
        except (TypeError, ValueError):
            continue
        if K <= 0 or iv <= 0 or not math.isfinite(iv):
            continue
        cp = str(c.get("call_put") or c.get("cp") or "").upper()[:1]
        if cp not in ("C", "P"):
            continue
        d = abs(bs_delta_q(spot, K, T, iv, cp == "C", q))
        if not (0.005 < d < 0.995):
            continue
        rows.append({"K": K, "iv": iv, "cp": cp, "delta": d,
                     "vol": float(c.get("vol") or 0)})

    if len(rows) < 8:
        return {"ok": False, "reason": "有效合约不足 8 条（%d）" % len(rows),
                "n_legs": len(rows)}

    # ATM IV：取 3 档最接近现价的均值（与本地脚本一致）
    nearest = sorted(rows, key=lambda r: abs(r["K"] - spot))[:3]
    atm_iv = sum(r["iv"] for r in nearest) / len(nearest)

    out = {"ATM_IV": round(atm_iv * 100, 2), "n_legs": len(rows), "ok": True,
           "reason": ""}
    for t in targets:
        tag = "%d" % int(round(t * 100))
        c_iv, c_d = pick_delta(rows, t, "C")
        p_iv, p_d = pick_delta(rows, t, "P")
        out["IV_%sC" % tag] = round(c_iv * 100, 2) if c_iv == c_iv else None
        out["IV_%sP" % tag] = round(p_iv * 100, 2) if p_iv == p_iv else None
        if c_iv == c_iv and p_iv == p_iv:
            out["Skew_%s" % tag] = round((p_iv - c_iv) * 100, 2)
        else:
            out["Skew_%s" % tag] = None
    return out


# ==========================================================================
# A3 —— 近月 10Δ 偏度（skew10 预警轨）
# ==========================================================================
def near_month_gt_dte(months, min_dte=SKEW_MIN_DTE):
    """选剩余天数严格 >min_dte 的最近到期月（近月）。"""
    cand = [m for m in months if m['dte'] > min_dte and m['calls'] and m['puts']]
    if not cand:
        return None
    return min(cand, key=lambda m: m['dte'])


def _iv_at_delta(contracts, target_delta, opt_type, spot=None):
    """在同一到期月内取 |delta|=target_delta 处 IV（百分数）。

    target_delta：call 传 +0.10，put 传 -0.10。
    用相邻两档在 delta 空间线性插值；无夹档时取最近档（偏差 ≤SKEW_DELTA_TOL）。
    护栏：翼部 10Δ 腿的货币性必在 [SKEW_MNY_LO, SKEW_MNY_HI] 内，剔除深虚值
    （结算价≈0 导致 BS 反解 IV 畸高，如 mny<0.7 的 put 可能反解出 100%+ 的假 IV）。
    """
    pts = []
    for c in contracts:
        iv = c.get('iv')
        d = c.get('delta')
        if not iv or d is None:
            continue
        if spot:
            K = c.get('K')
            if K:
                mny = K / spot
                if not (SKEW_MNY_LO <= mny <= SKEW_MNY_HI):
                    continue
        if opt_type == 'call' and not (0 < d < 0.5):
            continue
        if opt_type == 'put' and not (-0.5 < d < 0):
            continue
        pts.append((float(d), float(iv)))
    if not pts:
        return None
    pts.sort(key=lambda x: x[0])
    lo = [p for p in pts if (p[0] - target_delta) <= 1e-12]
    hi = [p for p in pts if (p[0] - target_delta) >= -1e-12]
    if lo and hi:
        a, b = lo[-1], hi[0]
        if a is b:
            ivv = a[1]
        elif abs(b[0] - a[0]) > SKEW_DELTA_GAP:
            # 夹档跨度过大（delta 链有缺口），插值不可信，回退最近档
            near = min((a, b), key=lambda p: abs(p[0] - target_delta))
            if abs(near[0] - target_delta) > SKEW_DELTA_TOL:
                return None
            ivv = near[1]
        else:
            w = (target_delta - a[0]) / (b[0] - a[0])
            ivv = a[1] + w * (b[1] - a[1])
    else:
        near = min(pts, key=lambda p: abs(p[0] - target_delta))
        if abs(near[0] - target_delta) > SKEW_DELTA_TOL:
            return None
        ivv = near[1]
    return round(ivv * 100, 2)


def skew_10d_months(months, spot=None):
    """0.1Δ 偏度(百分点) = IV(Put@-0.1Δ) − IV(Call@+0.1Δ)，近月 DTE>20。

    返回 (skew_pct|None, info_dict)。正 = 左偏 / 看跌保护更贵。
    """
    m = near_month_gt_dte(months)
    if m is None:
        return None, None
    civ = _iv_at_delta(m['calls'], SKEW_DELTA, 'call', spot)
    piv = _iv_at_delta(m['puts'], -SKEW_DELTA, 'put', spot)
    if civ is None or piv is None:
        return None, {'dte': m['dte'], 'expire': m['expire']}
    return round(piv - civ, 2), {'dte': m['dte'], 'expire': m['expire'],
                                 'call_iv': civ, 'put_iv': piv}


# ==========================================================================
# A5 —— 决策口径 CBOE SKEW（以 100 为中轴，方向判断唯一刻度）
# ==========================================================================
def cboe_skew_directional(atm_iv, put25_iv):
    """决策层 CBOE SKEW = 100 + 30 × (put25 − atm) / atm（A5）。

    本函数**不是标准 CBOE SKEW 指数**，是本系统自造口径，配套
    120/105/95/80 方向阈值。禁止与 A4（落库冻结口径）混用。

    Args:
        atm_iv: ATM 隐含波动率（小数，如 0.21）
        put25_iv: 25Δ 看跌隐含波动率（小数）。None 或非正时回退到 atm_iv（结果=100）
    """
    try:
        atm = float(atm_iv) if atm_iv is not None else 0.0
        p25 = float(put25_iv) if put25_iv is not None else atm
    except (TypeError, ValueError):
        return CBOE_SKEW_DIRECTIONAL_BASE
    if atm <= 0.01:
        return CBOE_SKEW_DIRECTIONAL_BASE
    return CBOE_SKEW_DIRECTIONAL_BASE + \
        CBOE_SKEW_DIRECTIONAL_COEF * (p25 - atm) / atm


# ==========================================================================
# A4 —— 落库冻结口径（OTM20% put IV / ATM IV × 100）
# ==========================================================================
def _atm_iv_frozen(contracts, spot_price, expiry=None):
    """ATM IV（小数）：取最近到期月里最接近现价的 call / put IV 均值。

    A4 专用——复刻落库口径所依赖的取月规则（dte > 3 的最近到期月），
    与 A1 的「dte≥10 优先主力次月」不同，不要混用。
    """
    if expiry:
        filtered = [c for c in contracts if c.expiry.startswith(expiry) and c.iv > 0]
    else:
        expiries = sorted(set(c.expiry for c in contracts if c.iv > 0 and c.dte > 3))
        if not expiries:
            return 0.0
        filtered = [c for c in contracts if c.expiry == expiries[0] and c.iv > 0]

    if not filtered:
        return 0.0

    calls = [c for c in filtered if c.opt_type == 'C']
    puts = [c for c in filtered if c.opt_type == 'P']
    if not calls and not puts:
        return 0.0

    atm_call = min(calls, key=lambda c: abs(c.strike - spot_price)) if calls else None
    atm_put = min(puts, key=lambda c: abs(c.strike - spot_price)) if puts else None

    ivs = []
    if atm_call:
        ivs.append(atm_call.iv)
    if atm_put:
        ivs.append(atm_put.iv)
    return sum(ivs) / len(ivs) if ivs else 0.0


def cboe_skew_frozen(contracts, spot_price, expiry=None):
    """落库冻结口径 CBOE SKEW（A4）：OTM20% 看跌 IV / ATM IV × 100。

    ⚠️ 口径恒 >100、对中证1000/沪深300 系统性偏高（被 metrics 层钳在 150 的比例
    65–77%），**只允许落库**（option_daily.cboe_skew / daily_metrics.cboe_skew），
    **禁止**用于方向判断（方向请用 A5 `cboe_skew_directional`），
    **禁止**在新增业务中调用。该口径已冻结，数值不得改动。

    Args:
        contracts: OptionContract 列表，或 dict 合约（内部自动转换）
        spot_price: 标的现价
        expiry: 指定到期月（前缀匹配），None 取 dte>3 的最近月
    """
    ocs = contracts or []
    if ocs and isinstance(ocs[0], dict):
        ocs = to_option_contracts(ocs)

    atm = _atm_iv_frozen(ocs, spot_price, expiry)
    if atm <= 0:
        return 100.0

    if expiry:
        puts = [c for c in ocs if c.opt_type == 'P' and c.expiry.startswith(expiry)
                and c.iv > 0 and c.strike < spot_price]
    else:
        expiries = sorted(set(c.expiry for c in ocs if c.iv > 0 and c.dte > 3))
        if not expiries:
            return 100.0
        puts = [c for c in ocs if c.opt_type == 'P' and c.expiry == expiries[0]
                and c.iv > 0 and c.strike < spot_price]

    if not puts:
        return 100.0

    # 取虚值 20% 看跌 IV
    target = spot_price * 0.8
    otm_put = min(puts, key=lambda c: abs(c.strike - target))

    return (otm_put.iv / atm) * 100.0


# ==========================================================================
# A6 —— BKM 风险中性偏度 → 近似 SKEW 指数
# ==========================================================================
def _interp_iv_from_pts(pts, target_dte):
    """对方差(IV^2)在 1/dte 上做线性插值；目标落在区间外时用最近两月线性外推，
    不再被 np.interp 错误钳到远端合约。"""
    pts = sorted(((d, iv) for d, iv in pts if iv and d > 0), key=lambda p: p[0])
    if not pts:
        return None
    if len(pts) == 1:
        var = pts[0][1] ** 2
        return math.sqrt(max(var, 1e-8))
    # 转到 (x=1/d, y=IV^2)，dte 升序 => x 降序；统一按 x 升序排
    xy = sorted(((1.0 / d, iv * iv) for d, iv in pts), key=lambda p: p[0])
    xs = [p[0] for p in xy]
    ys = [p[1] for p in xy]
    x0 = 1.0 / target_dte

    if x0 <= xs[0]:  # 目标dte >= 最远月：用最远两月外推
        x1, x2, y1, y2 = xs[0], xs[1], ys[0], ys[1]
        var = y1 + (y2 - y1) * (x0 - x1) / (x2 - x1)
    elif x0 >= xs[-1]:  # 目标dte <= 最近月（30天早于近月常见）：用最近两月外推
        x1, x2, y1, y2 = xs[-2], xs[-1], ys[-2], ys[-1]
        var = y1 + (y2 - y1) * (x0 - x1) / (x2 - x1)
    else:
        var = float(np.interp(x0, xs, ys))
    return math.sqrt(max(var, 1e-8))


def _iv_smile_at_dte(months, spot, target_dte):
    all_k = set()
    for m in months:
        all_k.update(c['K'] for c in m['calls'] if c['iv'])
        all_k.update(p['K'] for p in m['puts'] if p['iv'])
    smile = {}
    for K in all_k:
        cpts, ppts = [], []
        for m in months:
            civ = next((c['iv'] for c in m['calls'] if c['K'] == K and c['iv']), None)
            piv = next((p['iv'] for p in m['puts'] if p['K'] == K and p['iv']), None)
            if civ:
                cpts.append((m['dte'], civ))
            if piv:
                ppts.append((m['dte'], piv))
        vals = [v for v in (_interp_iv_from_pts(cpts, target_dte),
                            _interp_iv_from_pts(ppts, target_dte)) if v]
        if vals:
            smile[K] = sum(vals) / len(vals)
    return smile


def bkm_skew_index(months, spot, target_dte=BKM_TARGET_DTE, strict=True,
                   band=None, min_legs=None):
    """BKM(2003) 风险中性偏度 → 近似 SKEW 指数（100 − 10×skew）（A6）。

    Args:
        months:      risk_layer.prepare_chain / DataHub contracts_to_rl_months 的结构
                     或本文件的 `months_from_chain_dict()`
        spot:        标的现价
        target_dte:  目标剩余到期（日历日），smile 会插值到这一天
        strict:      **默认 True = 严格口径**：带宽固定 0.85S~1.15S、最少 8 档 OTM，
                     不满足直接返回 (None, 原因)，**不放宽、不插值补数**。
                     False = 自适应放宽（历史口径，仅为兼容保留）。
        band:        覆盖带宽（相对现价，0.15 = 0.85S~1.15S）
        min_legs:    覆盖最少 OTM 档位数

    Returns:
        (skew_index|None, reason|None)
    """
    T = target_dte / 365.0
    smile = _iv_smile_at_dte(months, spot, target_dte)
    if len(smile) < 5:
        return None, '行权价样本不足'
    strikes = sorted(smile.keys())
    er = math.exp(RISK_FREE * T)

    def otm_price(K):
        iv = smile.get(K)
        if not iv:
            return None
        return bs_put(spot, K, T, RISK_FREE, iv) if K < spot else bs_call(spot, K, T, RISK_FREE, iv)

    def kernels(K):
        lnk = math.log(K / spot)
        v = 2 * (1 - lnk) / K ** 2
        w = (6 * lnk - 3 * lnk ** 2) / K ** 2
        x = (12 * lnk ** 2 - 4 * lnk ** 3) / K ** 2
        return v, w, x

    # 数据质量过滤：按带宽取 OTM 档位（剔除深度虚值脏IV）。
    # strict=True 只试一档（0.85S~1.15S / ≥8 档），不满足即 NA；
    # strict=False 才逐级放宽（band 列表依次尝试）。
    if strict:
        _bands = ((BKM_STRICT_BAND if band is None else float(band),
                   BKM_STRICT_MIN_LEGS if min_legs is None else int(min_legs)),)
    elif band is not None or min_legs is not None:
        _bands = ((BKM_BANDS[0] if band is None else float(band),
                   BKM_MIN_LEGS_BY_BAND[0] if min_legs is None else int(min_legs)),)
    else:
        _bands = tuple(zip(BKM_BANDS, BKM_MIN_LEGS_BY_BAND))
    atm0 = smile.get(min(strikes, key=lambda k: abs(k - spot)))
    otm = []
    used_band = None
    need_legs = 5
    for _band, _need in _bands:
        band, min_legs = _band, _need
        need_legs = min_legs
        K_LO, K_HI = spot * (1 - band), spot * (1 + band)
        raw = [(K, smile[K]) for K in strikes if K_LO <= K <= K_HI and smile[K]]
        cleaned = []
        for i, (K, iv) in enumerate(raw):
            if atm0 and iv - atm0 > 0.30:
                continue
            neigh = [raw[j][1] for j in (i - 1, i + 1) if 0 <= j < len(raw)]
            if neigh and iv - sum(neigh) / len(neigh) > 0.20:
                continue
            cleaned.append(K)
        otm = []
        for K in cleaned:
            p = otm_price(K)
            if p is None or p <= 0:
                continue
            v, w, x = kernels(K)
            otm.append((K, v * p, w * p, x * p))
        if len(otm) >= min_legs:
            used_band = band
            break
    if len(otm) < need_legs:
        return None, ('有效OTM合约不足（严格口径需≥%d档@±%.0f%%，实得%d档）'
                      % (need_legs, (used_band or band) * 100, len(otm))
                      if strict else '有效OTM合约不足')

    V = W = X = 0.0
    for i, (K, vt, wt, xt) in enumerate(otm):
        if i == 0:
            dK = (otm[1][0] - K) if len(otm) > 1 else 0
        elif i == len(otm) - 1:
            dK = K - otm[i - 1][0]
        else:
            dK = (otm[i + 1][0] - otm[i - 1][0]) / 2.0
        V += vt * dK
        W += wt * dK
        X += xt * dK

    mu = er - 1 - er * (V / 2.0 + W / 6.0 + X / 24.0)
    var = er * V - mu ** 2
    if var <= 0:
        return None, '方差非正'
    third = er * W - 3 * mu * er * V + 2 * mu ** 3
    rn_skew = third / var ** 1.5
    return round(100.0 - 10.0 * rn_skew, 1), None


# ==========================================================================
# A7 —— 拟合曲面上的偏度（RND 图标注）
# ==========================================================================
def rnd_skew(sigma_func, S, T_years, r):
    """偏度代理: 25Δ Risk Reversal = σ(25Δ put) − σ(25Δ call)（百分点）。"""
    if sigma_func is None:
        return 0.0
    try:
        K_pc = delta_to_strike(S, T_years, r, sigma_func(np.array([S]))[0],
                               0.25, is_put=False)
        K_pp = delta_to_strike(S, T_years, r, sigma_func(np.array([S]))[0],
                               0.25, is_put=True)
        iv_c = float(sigma_func(np.array([K_pc]))[0])
        iv_p = float(sigma_func(np.array([K_pp]))[0])
        return (iv_p - iv_c) * 100  # 百分点
    except Exception:
        return 0.0


# ==========================================================================
# B0 —— PCR 原语
# ==========================================================================
def pcr_ratio(put_sum, call_sum, digits=None, zero=None):
    """PCR 原语：put / call。

    Args:
        put_sum / call_sum: 分子 / 分母（已求和或可加的数）
        digits: 小数位；None 不取整
        zero:   分母 ≤0 时的返回值（None 表示无效；0.0 表示卡片口径）

    Returns:
        float 或 None
    """
    try:
        c = float(call_sum or 0)
        p = float(put_sum or 0)
    except (TypeError, ValueError):
        return zero
    if c <= 0:
        return zero
    v = p / c
    return round(v, digits) if digits is not None else v


# ==========================================================================
# B1 —— DataFrame 口径（唯一「正式」PCR 入口）
# ==========================================================================
def pcr_from_df(df, nearest_month_only=True, min_dte_days=3,
                trade_date=None, vol_col=None, oi_col=None):
    """从期权链 DataFrame 算 PCR（成交量 / 持仓量），不取数。

    列名认 tushare/DataHub 风格（call_put / exercise_price / maturity_date / vol / oi）
    或通用风格（option_type / strike / expiry / volume / oi），见 calc/dfinput.py。

    Args:
        df: 期权链 DataFrame。
        nearest_month_only: True 时只用最近到期月（滤掉临到期，dte < min_dte_days）。
        min_dte_days: 最近月的最小剩余天数；不足 4 条合约时退到 min_dte_days-1。
        trade_date: YYYYMMDD，用来算 dte；缺省按当天。
        vol_col / oi_col: 显式指定列名（给定时不再走别名匹配）。

    Returns:
        dict: {'vol_pcr', 'oi_pcr', 'expiry', 'n_contracts', 'trade_date'}
              数据不足返回 None。
    """
    try:
        from calc.dfinput import standardize_chain_df
    except ImportError:                      # 以脚本 / 顶层模块方式运行
        from dfinput import standardize_chain_df

    import datetime as _dt

    std = standardize_chain_df(df)
    if std.empty:
        return None

    if vol_col and vol_col in df.columns:
        std["volume"] = df[vol_col].values
    if oi_col and oi_col in df.columns:
        std["oi"] = df[oi_col].values

    ref = _dt.datetime.strptime(trade_date, "%Y%m%d").date() if trade_date else _dt.date.today()
    std["_dte"] = [
        max((_dt.datetime.strptime(e, "%Y%m%d").date() - ref).days, 0) for e in std["expiry"]
    ]

    expiry_used = None
    if nearest_month_only:
        pool = std[std["_dte"] >= min_dte_days]
        if len(pool) < 4:
            pool = std[std["_dte"] >= max(min_dte_days - 1, 0)]
        if len(pool) >= 4:
            expiry_used = pool["_dte"].min()
            pool = pool[pool["_dte"] == expiry_used]
            std = pool

    calls = std[std["opt_type"] == "C"]
    puts = std[std["opt_type"] == "P"]

    out = {"expiry": None if expiry_used is None
           else std.loc[std["_dte"] == expiry_used, "expiry"].iloc[0],
           "n_contracts": int(len(std)),
           "trade_date": ref.strftime("%Y%m%d")}

    call_vol, put_vol = float(calls["volume"].sum(skipna=True)), float(puts["volume"].sum(skipna=True))
    if call_vol > 0:
        out["vol_pcr"] = round(put_vol / call_vol, 4)
    call_oi, put_oi = float(calls["oi"].sum(skipna=True)), float(puts["oi"].sum(skipna=True))
    if call_oi > 0:
        out["oi_pcr"] = round(put_oi / call_oi, 4)

    return out if ("vol_pcr" in out or "oi_pcr" in out) else None


# ==========================================================================
# B2 —— 全链三分（期权监控卡片口径）
# ==========================================================================
def pcr_from_chain(contracts):
    """全链 PCR（不受选月影响），call 为 0 时按 0.0 返回（卡片口径）。

    合约字段：call_put('C'|'P')、volume、oi、amount。

    Returns:
        dict: {'vol_pcr','oi_pcr','amt_pcr'}，均为未取整的原始比值
    """
    calls = [c for c in contracts if c.get('call_put') == 'C']
    puts = [c for c in contracts if c.get('call_put') == 'P']

    total_call_vol = sum(c['volume'] for c in calls)
    total_put_vol = sum(p['volume'] for p in puts)
    total_call_oi = sum(c['oi'] for c in calls)
    total_put_oi = sum(p['oi'] for p in puts)
    total_call_amt = sum(c['amount'] for c in calls)
    total_put_amt = sum(p['amount'] for p in puts)

    return {
        'vol_pcr': pcr_ratio(total_put_vol, total_call_vol, zero=0.0),
        'oi_pcr': pcr_ratio(total_put_oi, total_call_oi, zero=0.0),
        'amt_pcr': pcr_ratio(total_put_amt, total_call_amt, zero=0.0),
    }


# ==========================================================================
# B3 —— 主力+次月合并（risk_layer 日报口径）
# ==========================================================================
def pcr_from_months(months, n=2, digits=3):
    """主力+次月合并的成交/持仓 PCR；成交量全 0 时量 PCR=None（MO 常见）。

    months 结构：`[{'dte':.., 'calls':[{'vol','oi',...}], 'puts':[...]}]`（已按 dte 升序）

    Returns:
        (vol_pcr, oi_pcr)
    """
    use = months[:n]
    cv = sum(c['vol'] for m in use for c in m['calls'])
    pv = sum(p['vol'] for m in use for p in m['puts'])
    co = sum(c['oi'] for m in use for c in m['calls'])
    po = sum(p['oi'] for m in use for p in m['puts'])
    return (pcr_ratio(pv, cv, digits),
            pcr_ratio(po, co, digits))


# ==========================================================================
# B4 —— 近月持仓 PCR
# ==========================================================================
def near_month_oi_pcr(months, min_dte=SKEW_MIN_DTE):
    """近月（DTE 严格 >min_dte）持仓量 PCR = sum(Put OI) / sum(Call OI)。

    直接对原始 OI 求和后 round(3)，与历史序列保持同值；call OI 为 0 时返回 None。
    """
    m = near_month_gt_dte(months, min_dte)
    if m is None:
        return None, None
    call_oi = float(sum(c['oi'] for c in m['calls']))
    put_oi = float(sum(p['oi'] for p in m['puts']))
    return pcr_ratio(put_oi, call_oi, 3), m['dte']


# ==========================================================================
# B5 —— 单到期月（期限结构口径：量优先、退化持仓）
# ==========================================================================
def pcr_from_expiry(exp_data):
    """单到期月 PCR：成交量口径优先，成交全 0 时退化持仓量；两者都不可用返回 None。

    exp_data 结构：`{'calls': [...], 'puts': [...]}`，量字段认 `vol` / `volume`。
    """
    calls = exp_data['calls']
    puts = exp_data['puts']
    if not calls and not puts:
        return None

    def _vol(items):
        return sum(float(c.get('vol', c.get('volume', 0)) or 0) for c in items)

    def _oi(items):
        return sum(float(c.get('oi', 0) or 0) for c in items)

    call_vol, put_vol = _vol(calls), _vol(puts)
    if call_vol > 0:
        return put_vol / call_vol
    call_oi, put_oi = _oi(calls), _oi(puts)
    return put_oi / call_oi if call_oi > 0 else None


# ==========================================================================
# B6 —— 落库 payload（chain_bridge）
# ==========================================================================
def pcr_payload(raw_pcr):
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


# ==========================================================================
# 自检
# ==========================================================================
if __name__ == '__main__':
    # 偏度：构造两月链（近月 dte=6 故意给离谱 IV，次月 dte=20 正常微笑）
    S = 4.0
    td = '20261112'
    _PX = {
        ('20261118', 3.40, 'C'): 0.612065, ('20261118', 3.40, 'P'): 0.025847,
        ('20261118', 3.60, 'C'): 0.438111, ('20261118', 3.60, 'P'): 0.054436,
        ('20261118', 3.80, 'C'): 0.293586, ('20261118', 3.80, 'P'): 0.104335,
        ('20261118', 4.00, 'C'): 0.184978, ('20261118', 4.00, 'P'): 0.183005,
        ('20261118', 4.20, 'C'): 0.110687, ('20261118', 4.20, 'P'): 0.295225,
        ('20261118', 4.40, 'C'): 0.063706, ('20261118', 4.40, 'P'): 0.440508,
        ('20261118', 4.60, 'C'): 0.035727, ('20261118', 4.60, 'P'): 0.612479,
        ('20261202', 3.40, 'C'): 0.605584, ('20261202', 3.40, 'P'): 0.002774,
        ('20261202', 3.60, 'C'): 0.406079, ('20261202', 3.60, 'P'): 0.008538,
        ('20261202', 3.80, 'C'): 0.217068, ('20261202', 3.80, 'P'): 0.026405,
        ('20261202', 4.00, 'C'): 0.085429, ('20261202', 4.00, 'P'): 0.078859,
        ('20261202', 4.20, 'C'): 0.027145, ('20261202', 4.20, 'P'): 0.203500,
        ('20261202', 4.40, 'C'): 0.008085, ('20261202', 4.40, 'P'): 0.392810,
        ('20261202', 4.60, 'C'): 0.002511, ('20261202', 4.60, 'P'): 0.592445,
    }
    rows = []
    for exp in ('20261118', '20261202'):
        for k in [round(S * x, 2) for x in (0.85, 0.90, 0.95, 1.00, 1.05, 1.10, 1.15)]:
            for cp in ('C', 'P'):
                px = _PX[(exp, k, cp)]
                rows.append({'call_put': cp, 'maturity_date': exp,
                             'exercise_price': k, 'close': px,
                             'volume': 1000, 'oi': 5000, 'amount': px * 1000 * 10000})

    res = rr_25d(rows, S, td)
    print('A1 rr_25d:', res)
    assert res and res['expiry'] == '20261202' and res['dte'] == 20
    assert res['rr'] > 0 and abs(res['rr'] - res['put25_iv'] + res['call25_iv']) < 1e-4

    print('A5 directional:', round(cboe_skew_directional(0.20, 0.22), 4))
    assert round(cboe_skew_directional(0.20, 0.22), 4) == 103.0

    print('B2 chain pcr:', pcr_from_chain(rows))
    print('B6 payload:', pcr_payload({'20261210': {'call_oi': 100, 'put_oi': 120,
                                                   'near_c': {'20261220': 50},
                                                   'near_p': {'20261220': 40}}}))
    print('[OK] pcr_skew 自检通过')