#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多标的 / 多窗口尾部概率序列编排（纯编排，不绑定取数实现）。

用途：把「交易日历 + 每日期权链 + 标的价格」喂进来，逐日调用
`calc.cn.tail_prob.compute_tail_metrics`，输出规整的宽表，供五轨/多标的批量跑。

约定：
- calendar: 升序交易日列表（YYYYMMDD），窗口按「交易日」推进，自动映射到真实目标日；
- chain_fn(date) -> DataFrame，列 delist_date / exercise_price / call_put / price；
- spot_fn(date) -> float。
"""
from __future__ import annotations

from typing import Callable, Dict, Iterable, List, Optional

import pandas as pd

from calc.cn.tail_prob import compute_tail_metrics

__all__ = ["build_series"]

FIELDS = ("sigma_ann", "std_h", "skew", "kurt",
          "p3sig", "p5", "p10", "u3sig", "u5", "u10")


def build_series(calendar: List[str],
                 chain_fn: Callable[[str], pd.DataFrame],
                 spot_fn: Callable[[str], float],
                 horizons: Iterable[int] = (5, 20),
                 r: float = 0.015,
                 min_legs: int = 40,
                 progress: Optional[Callable[[int, str], None]] = None) -> pd.DataFrame:
    """逐日计算，返回宽表：date / spot / legs / {h}d_{field}。"""
    hs = sorted(horizons)
    maxh = max(hs)
    rows = []
    n = len(calendar)
    for i, d in enumerate(calendar):
        if i + maxh >= n:
            break
        chain = chain_fn(d)
        if chain is None or len(chain) < min_legs:
            continue
        spot = float(spot_fn(d))
        targets = {f"{h}d": calendar[i + h] for h in hs}
        try:
            res = compute_tail_metrics(chain, spot, d, targets, r=r)
        except Exception:
            continue
        if not res:
            continue
        row: Dict[str, object] = {"date": d, "spot": spot, "legs": len(chain)}
        for h in hs:
            v = res.get(f"{h}d")
            if not v:
                continue
            for k in FIELDS:
                row[f"{h}d_{k}"] = v[k]
            row[f"{h}d_extrap"] = int(v["extrap"])
            row[f"{h}d_cover"] = int(v["cover3sig"])
        rows.append(row)
        if progress and i % 100 == 0:
            progress(i, d)
    df = pd.DataFrame(rows)
    if len(df):
        df["date"] = pd.to_datetime(df["date"])
    return df