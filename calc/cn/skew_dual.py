#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""10Δ / 25Δ 双口径偏度 —— 从本地 `bin/opt_skew_10_25.py` 提取

为什么要双口径
--------------
库里的 `calc/option_monitor.py::calc_skew()` 只做 **25Δ**（CBOE 标准），
但 A 股 ETF 期权实践中 10Δ 更能反映「深度尾部」：
  · 25Δ ≈ 常规定向对冲的价位
  · 10Δ ≈ 极端崩盘保护 / 黑天鹅彩票的价位
两者同时看才知道「是普通偏空，还是尾部在尖叫」。本地 `opt_skew_10_25.py`
一直在算 10Δ，库此前只有 25Δ。

口径（与本地脚本逐行一致）
--------------------------
不反解行权价（`delta_to_strike` 那条路），而是在**已反解 IV 的链**上
按 |delta| 排序后取最接近目标 delta 的档；偏差 > tol 时用相邻 delta 线性插值。
这条路绕开了「符号写反」「跨月串档」两类历史 bug，更稳。

  Skew(10Δ) = IV(10Δ Put) − IV(10Δ Call)
  Skew(25Δ) = IV(25Δ Put) − IV(25Δ Call)
正值 = 左偏（跌保护贵），负值 = 右偏。
"""
from __future__ import annotations

import math
from typing import Iterable, Optional

__all__ = ["bs_delta", "pick_delta", "dual_skew", "DELTA_TARGETS"]

DELTA_TARGETS = (0.10, 0.25)     # 10Δ / 25Δ 双口径（与本地脚本一致）
PICK_TOL = 0.05                  # delta 偏差超过这个就插值


def bs_delta(S: float, K: float, T: float, vol: float, is_call: bool = True,
             q: float = 0.0) -> float:
    """BS delta（带分红的远期口径）。返回带符号 delta。

    2026-12-10：实现已收进 `calc/cn/pcr_skew.py::bs_delta_q`（A2），本函数只转调。
    """
    from .pcr_skew import bs_delta_q
    return bs_delta_q(S, K, T, vol, is_call, q)


def pick_delta(rows: list, target: float, cp: str, tol: float = PICK_TOL) -> tuple:
    """按 |delta| 找最接近 target 的档；偏差 > tol 用相邻档线性插值 IV。

    2026-12-10：实现已收进 `calc/cn/pcr_skew.py::pick_delta`，本函数只转调。
    """
    from .pcr_skew import pick_delta as _impl
    return _impl(rows, target, cp, tol)


def dual_skew(contracts: Iterable[dict], spot: float, T: float,
              r: float = 0.015, q: float = 0.0,
              targets=DELTA_TARGETS) -> dict:
    """从带 IV 的链算 10Δ/25Δ 双口径偏度（A2，delta 空间）。

    2026-12-10：实现已收进 `calc/cn/pcr_skew.py::skew_dual_delta`，本函数只转调，
    返回结构 `dict(ATM_IV, IV_10C, IV_10P, Skew_10, IV_25C, IV_25P, n_legs, ok,
    reason)`（IV 为百分数）不变。
    """
    from .pcr_skew import skew_dual_delta
    return skew_dual_delta(contracts, spot, T, r=r, q=q, targets=targets)
def _self_check() -> bool:
    """自检：造一条单调递减的 put IV / 递增的 call IV，双口径偏度必须为正。"""
    S, T = 4.0, 0.08
    contracts = []
    for i in range(1, 21):
        K = S * (0.85 + 0.015 * i)          # 3.82 ~ 4.10
        # put 越虚值越贵、call 越虚值越贵（左偏 + 双端微笑）
        contracts.append({"exercise_price": K, "call_put": "P",
                          "iv": 0.20 + max(0.0, (S - K)) * 1.6})
        contracts.append({"exercise_price": K, "call_put": "C",
                          "iv": 0.20 + max(0.0, (K - S)) * 0.8})
    r = dual_skew(contracts, S, T)
    ok = (r.get("ok") and (r.get("Skew_10") or 0) > 0 and (r.get("Skew_25") or 0) > 0
          and r.get("ATM_IV") is not None)
    print("  dual_skew: ATM=%.2f%% Skew10=%+.2f Skew25=%+.2f → %s"
          % (r.get("ATM_IV") or 0, r.get("Skew_10") or 0, r.get("Skew_25") or 0,
             "✅" if ok else "❌"))
    return ok


if __name__ == "__main__":
    import sys
    sys.exit(0 if _self_check() else 1)
