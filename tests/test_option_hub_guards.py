#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期权统一网关回归测试（离线，mock DataHub / hub_option_api）。

覆盖 2026-12-25 评审的 3 项：
  1. ETF 日线必须按 n+30 自然日回看，长假窗口下 HV20 不能静默为 None；
  2. akshare_board 不能当正式日线；历史 close 模式禁止回落实时链；
  3. IO（沪深300股指期权）历史日线经 hub_option_api 可取，且校验日期。
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

import pandas as pd

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from calc import option_hub  # noqa: E402


def _board_df(source="akshare_board"):
    return pd.DataFrame([{
        "ts_code": "90000001",
        "call_put": "C",
        "exercise_price": 4.0,
        "maturity_date": "20261223",
        "close": 0.1,
        "vol": 100,
        "oi": 0,
        "amount": 0.0,
        "source": source,
    }])


class _FakeOptions:
    def __init__(self, df):
        self._df = df

    def get_option_chain(self, target, trade_date):
        return self._df


class TestEtfLookback(unittest.TestCase):
    def setUp(self):
        option_hub.clear_cache()

    def test_get_etf_daily_df_forwards_lookback(self):
        captured = {}

        class _DH:
            def get_etf_daily(self, **kw):
                captured.update(kw)
                return pd.DataFrame({
                    "trade_date": ["20261224", "20261225"],
                    "close": [4.0, 4.1],
                })

        with mock.patch.object(option_hub, "_datahub",
                               return_value=(_DH(), None)):
            df = option_hub.get_etf_daily_df("sh510300", lookback=300)
        self.assertIsNotNone(df)
        self.assertEqual(captured.get("lookback"), 300)
        self.assertEqual(captured.get("ts_code"), "510300.SH")

    def test_fetch_spot_kline_etf_long_holiday_window_has_hv20(self):
        """DataHub 默认窗口只给 20 个交易日（长假模拟），传 lookback 后给 30 日。"""
        from calc import risk_layer

        captured = {}

        class _DH:
            def get_etf_daily(self, **kw):
                captured.update(kw)
                lb = kw.get("lookback")
                nrows = 30 if (lb and lb >= 100) else 20
                return pd.DataFrame({
                    "trade_date": ["2026%04d" % (i + 1) for i in range(nrows)],
                    "close": [100.0 + i for i in range(nrows)],
                })

        with mock.patch.object(option_hub, "_datahub",
                               return_value=(_DH(), None)):
            rows, src = risk_layer.fetch_spot_kline("sh510300", n=270)
        self.assertEqual(src, "DataHub")
        self.assertEqual(len(rows), 30)
        self.assertIsNotNone(risk_layer.hv20([c for _, c in rows]))
        self.assertEqual(captured.get("lookback"), 300)
        # 对照：默认 30 自然日窗口（20 个交易日）不足 21 条，HV20 会静默为 None
        self.assertIsNone(risk_layer.hv20([100.0 + i for i in range(20)]))


class TestDailySourceGuard(unittest.TestCase):
    def setUp(self):
        option_hub.clear_cache()

    def test_board_rejected_even_on_today(self):
        with mock.patch.object(option_hub, "_today_str", return_value="20261225"), \
                mock.patch.object(option_hub, "_datahub",
                                  return_value=(object(), _FakeOptions(_board_df()))):
            contracts, err, meta = option_hub.fetch_daily_contracts(
                "510300", "20261225")
        self.assertEqual(contracts, [])
        self.assertIn("实时看板", err)
        self.assertIn("不作为正式日线", err)
        self.assertEqual(meta.get("source"), "akshare_board")

    def test_board_rejected_for_history(self):
        with mock.patch.object(option_hub, "_today_str", return_value="20261225"), \
                mock.patch.object(option_hub, "_datahub",
                                  return_value=(object(), _FakeOptions(_board_df()))):
            contracts, err, _meta = option_hub.fetch_daily_contracts(
                "510300", "20261224")
        self.assertEqual(contracts, [])
        self.assertIn("拒绝冒充历史", err)

    def test_close_historical_does_not_fall_back_to_realtime(self):
        with mock.patch.object(option_hub, "_today_str", return_value="20261225"), \
                mock.patch.object(option_hub, "fetch_daily_contracts",
                                  return_value=([], "日线不可用", {})), \
                mock.patch.object(option_hub, "fetch_realtime_contracts") as rt:
            contracts, err, _meta = option_hub.get_contracts(
                "IO", "20261224", mode="close")
        self.assertEqual(contracts, [])
        self.assertIn("禁止回落实时链", err)
        self.assertEqual(rt.call_count, 0)

    def test_close_today_board_falls_back_to_realtime(self):
        fake = [{"ts_code": "X", "call_put": "C", "exercise_price": 4.0,
                 "maturity_date": "20261223", "close": 0.1, "_hist": False}]
        with mock.patch.object(option_hub, "_today_str", return_value="20261225"), \
                mock.patch.object(option_hub, "fetch_daily_contracts",
                                  return_value=([], "日线仅返回实时看板", {})), \
                mock.patch.object(option_hub, "fetch_realtime_contracts",
                                  return_value=(fake, "", {"source": "datahub:realtime"})):
            contracts, err, meta = option_hub.get_contracts(
                "510300", "20261225", mode="close")
        self.assertEqual(contracts, fake)
        self.assertEqual(err, "")
        self.assertIn("fallback_from", meta)


class _FakeHub:
    def __init__(self, trade_date="20261224"):
        self.trade_date = trade_date
        self.calls = []

    def fetch_exchange_contracts(self, exchange):
        self.calls.append(("basic", exchange))
        return pd.DataFrame([{"ts_code": "IO2612-C-4000"}])

    def fetch_exchange_daily(self, exchange, trade_date, basic=None):
        self.calls.append(("daily", exchange, trade_date))
        td = self.trade_date
        rows = []
        for cp, suff in (("C", "C"), ("P", "P")):
            rows.append({
                "ts_code": "IO2612-%s-4000" % suff,
                "trade_date": td,
                "exchange": "CFFEX",
                "close": 50.0,
                "vol": 100,
                "amount": 5000.0,
                "oi": 500,
                "name": "IO2612%s4000" % suff,
                "exercise_price": 4000.0,
                "maturity_date": "20261218",
                "opt_type": cp,
                "call_put": cp,
                "opt_code": "IO",
            })
        # 同日 MO 合约不应混入 IO 链
        rows.append({
            "ts_code": "MO2612-C-7000",
            "trade_date": td,
            "exchange": "CFFEX",
            "close": 30.0,
            "vol": 100,
            "amount": 3000.0,
            "oi": 300,
            "name": "MO2612C7000",
            "exercise_price": 7000.0,
            "maturity_date": "20261218",
            "opt_type": "C",
            "call_put": "C",
            "opt_code": "MO",
        })
        return pd.DataFrame(rows)


class TestCffexIoDaily(unittest.TestCase):
    def setUp(self):
        option_hub.clear_cache()

    def test_io_history_uses_cffex_daily_and_filters_prefix(self):
        fake_hub = _FakeHub()
        with mock.patch.object(option_hub, "_hub_api", fake_hub), \
                mock.patch.object(option_hub, "_today_str", return_value="20261225"):
            contracts, err, meta = option_hub.fetch_daily_contracts(
                "IO", "20261224")
        self.assertEqual(err, "")
        self.assertEqual(len(contracts), 2)
        self.assertTrue(all(c["ts_code"].startswith("IO") for c in contracts))
        self.assertTrue(all(c["_hist"] is True for c in contracts))
        self.assertIn("cffex_opt_daily", meta["source"])
        self.assertIn(("basic", "CFFEX"), fake_hub.calls)

    def test_io_wrong_date_rows_rejected(self):
        fake_hub = _FakeHub(trade_date="20261225")
        with mock.patch.object(option_hub, "_hub_api", fake_hub):
            contracts, err, _meta = option_hub.fetch_daily_contracts(
                "IO", "20261224")
        self.assertEqual(contracts, [])
        self.assertIn("日线无数据", err)

    def test_fetch_get_option_chain_io_history_end_to_end(self):
        from calc import fetch

        fake_hub = _FakeHub()
        with mock.patch.object(option_hub, "_hub_api", fake_hub), \
                mock.patch.object(option_hub, "_today_str", return_value="20261225"):
            contracts, source, err = fetch.get_option_chain(
                "沪深300", "20261224")
        self.assertEqual(err, "")
        self.assertEqual(len(contracts), 2)
        self.assertEqual({c["option_type"] for c in contracts}, {"C", "P"})
        self.assertIn("cffex_opt_daily", source)


class TestOiHistorySpot(unittest.TestCase):
    def test_oi_spot_passes_trade_date(self):
        from calc import oi
        with mock.patch.object(oi, "get_sina_spot", return_value=4000.0) as fn:
            p = oi._get_spot_price({"code": "IO"}, "20261224")
        self.assertEqual(p, 4000.0)
        fn.assert_called_once_with("IO", trade_date="20261224")


if __name__ == "__main__":
    unittest.main()
