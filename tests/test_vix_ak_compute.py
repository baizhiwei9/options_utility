#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盘中期权 L1：指标计算改走 ak_data 后字段映射/闸门不回退。

背景
====
datahub#444 起 DataHub 的 ``compute_metrics_from_chain`` 是「必抛桩」，指标
计算真源迁到 ``ak_data.option_compute``。vix.py 曾继续把它当实现调用——
异常被重试循环吞掉，白重试 2~3 次后静默降级 L2/L3。本测试锁住：

  · 盘中链字段（exercise_price/call_put/maturity_date/vol/oi）能映射到
    ak_data 的合约契约；
  · ak 输出 pcr_vol / skew_25d / pcr_oi 能映射回旧字段名；
  · 开盘全零成交快照仍走 quote_not_ready，不重试、不降级。
"""
from __future__ import annotations

import os
import sys
import types
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from alert.tasks import vix as vix_task  # noqa: E402


class _FakeCompute:
    calls = []

    @classmethod
    def compute_metrics(cls, contracts, spot, trade_date, mult=10000):
        cls.calls.append((contracts, spot, trade_date))
        return {"pcr_vol": 0.82, "skew_25d": 0.031, "atm_iv": 0.21,
                "pcr_oi": 1.11, "vix": 18.5, "warnings": []}


def _chain(vol=120):
    # 6 条（3C/3P）越过「成交合约数 >= 5」的开盘快照闸门。
    return [
        {"exercise_price": 4.0, "call_put": "C", "maturity_date": "20261219",
         "close": 0.12, "vol": vol, "oi": 800, "amount": 320.0, "dte": 8},
        {"exercise_price": 4.2, "call_put": "P", "maturity_date": "20261219",
         "close": 0.09, "vol": vol, "oi": 900, "amount": 480.0, "dte": 8},
        {"exercise_price": 4.4, "call_put": "C", "maturity_date": "20261219",
         "close": 0.08, "vol": vol, "oi": 700, "amount": 300.0, "dte": 8},
        {"exercise_price": 4.6, "call_put": "P", "maturity_date": "20261219",
         "close": 0.07, "vol": vol, "oi": 600, "amount": 280.0, "dte": 8},
        {"exercise_price": 4.8, "call_put": "C", "maturity_date": "20261219",
         "close": 0.06, "vol": vol, "oi": 500, "amount": 260.0, "dte": 8},
        {"exercise_price": 5.0, "call_put": "P", "maturity_date": "20261219",
         "close": 0.05, "vol": vol, "oi": 400, "amount": 240.0, "dte": 8},
    ]


class VixAkComputeTest(unittest.TestCase):
    def setUp(self):
        self._old_ak = sys.modules.get("ak_data")
        fake = types.ModuleType("ak_data")
        fake.option_compute = _FakeCompute
        sys.modules["ak_data"] = fake
        _FakeCompute.calls.clear()

    def tearDown(self):
        if self._old_ak is None:
            sys.modules.pop("ak_data", None)
        else:
            sys.modules["ak_data"] = self._old_ak

    def test_maps_chain_and_output_fields(self):
        got = vix_task._compute_l1_metrics(_chain(), 4.1, "20261211")
        self.assertEqual(got["vol_pcr"], 0.82)
        self.assertEqual(got["iv_skew"], 0.031)
        self.assertEqual(got["atm_iv"], 0.21)
        self.assertEqual(got["oi_pcr"], 1.11)
        self.assertAlmostEqual(got["amt_pcr"], (480.0 + 280.0 + 240.0) /
                               (320.0 + 300.0 + 260.0))
        contracts = _FakeCompute.calls[0][0]
        self.assertEqual(contracts[0]["strike"], 4.0)
        self.assertEqual(contracts[0]["expiry"], "20261219")
        self.assertEqual(contracts[0]["opt_type"], "C")
        self.assertEqual(contracts[0]["volume"], 120)
        self.assertEqual(contracts[0]["open_interest"], 800)

    def test_quote_not_ready_on_zero_volume_snapshot(self):
        fake_oi = types.SimpleNamespace(
            fetch_intraday_chain=lambda key: {"chain": _chain(vol=0), "spot": 4.1})
        old = vix_task._OI
        vix_task._OI = fake_oi
        try:
            got = vix_task._opt_l1_one("MO", "20261211", 0)
        finally:
            vix_task._OI = old
        self.assertEqual(got.get("error"), "quote_not_ready")
        self.assertEqual(_FakeCompute.calls, [])

    def test_l1_uses_ak_compute_not_datahub_tombstone(self):
        fake_oi = types.SimpleNamespace(
            fetch_intraday_chain=lambda key: {"chain": _chain(), "spot": 4.1,
                                              "source": "unit"})
        old = vix_task._OI
        vix_task._OI = fake_oi
        try:
            got = vix_task._opt_l1_one("MO", "20261211", 0)
        finally:
            vix_task._OI = old
        self.assertEqual(got.get("source_detail"), "unit")
        self.assertEqual(got.get("vol_pcr"), 0.82)
        self.assertEqual(len(_FakeCompute.calls), 1)


if __name__ == "__main__":
    unittest.main()
