#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tail_prob / tail_series / tail_store 的离线自检（不联网）。"""
import math
import sys
from statistics import NormalDist

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, ".")

from calc.cn.tail_prob import black76_price, compute_tail_metrics
from calc.cn.tail_series import build_series
from calc.cn.tail_store import load_series, upsert_metrics


def _synthetic_chain(spot=4.0, vol=0.2, r=0.015, asof="20260105",
                     expiries=(25, 55, 85), kmin=2.8, kmax=5.6):
    rows = []
    for days in expiries:
        T = days / 365
        expiry = (pd.Timestamp(asof) + pd.Timedelta(days=days)).strftime("%Y%m%d")
        for K in np.arange(kmin, kmax, 0.05):
            for cp, is_call in (("C", True), ("P", False)):
                px = black76_price(spot, K, T, vol, is_call) * math.exp(-r * T)
                rows.append(dict(delist_date=expiry, exercise_price=round(float(K), 2),
                                 call_put=cp, price=px))
    return pd.DataFrame(rows)


def test_constant_vol_matches_lognormal():
    """常数波动率时，概率应回到对数正态解析解。"""
    chain = _synthetic_chain()
    res = compute_tail_metrics(chain, 4.0, "20260105",
                               {"5d": "20260112", "20d": "20260202"})
    for h, days in (("5d", 7), ("20d", 28)):
        T = days / 365
        z = (math.log(0.95) + 0.5 * 0.2 ** 2 * T) / (0.2 * math.sqrt(T))
        expect = NormalDist().cdf(z)
        assert abs(res[h]["p5"] - expect) < 0.004, (h, res[h]["p5"], expect)
        assert abs(res[h]["skew"]) < 0.15
        assert abs(res[h]["kurt"]) < 0.3


def test_down_up_symmetry_reasonable():
    chain = _synthetic_chain()
    res = compute_tail_metrics(chain, 4.0, "20260105", {"20d": "20260202"})["20d"]
    assert 0 < res["p5"] < 0.25 and 0 < res["u5"] < 0.25
    assert abs(res["p5"] - res["u5"]) < 0.02


def test_store_roundtrip(tmp_path):
    db = str(tmp_path / "t.db")
    rows = [
        dict(target="X", trade_date="20260105", horizon=5, spot=4.0, p5=0.03, u5=0.04),
        dict(target="X", trade_date="20260105", horizon=20, spot=4.0, p5=0.15, u5=0.16),
    ]
    assert upsert_metrics(rows, db) == 2
    # 重复写入只更新
    rows[0]["p5"] = 0.035
    assert upsert_metrics(rows[:1], db) == 1
    wide = load_series("X", path=db)
    assert len(wide) == 1
    assert wide.loc[0, "5d_p5"] == pytest.approx(0.035)
    assert wide.loc[0, "20d_u5"] == pytest.approx(0.16)


def test_series_uses_future_calendar_dates():
    """目标日可以是未来交易日：只要日历够长，最后一天也有 20 日指标。"""
    cal = ["20260105", "20260106", "20260107", "20260108", "20260109",
           "20260112", "20260113", "20260114", "20260115", "20260116",
           "20260119", "20260120", "20260121", "20260122", "20260123",
           "20260126", "20260127", "20260128", "20260129", "20260130", "20260202"]
    chain = _synthetic_chain()
    df = build_series(cal, lambda d: chain if d == "20260105" else None,
                      lambda d: 4.0, horizons=(5, 20))
    assert len(df) == 1
    assert not pd.isna(df.loc[0, "20d_p5"])