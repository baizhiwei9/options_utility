#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盘中 VIX 采样：指数日线取数的硬预算与「下轮重试」语义。

背景
====
2026-12-11 10:05 盘中采样 health_run 退出码 124：VIX / 期权采样已经落库，
但 MA850/VWAP 的 5 条指数日线串行取数时，000300.SH 在 akshare 卡满 60s
后重试，整轮超过 300s 被 SIGKILL。修复要点：

  · 单次外部调用必须有硬预算，不能把整趟采样拖死；
  · 超预算的那一路本轮置空，下一轮 15 分钟采样自动重试；
  · 预算耗尽后不再发起新的指数请求。

运行：
    python -m unittest tests.test_vix_index_budget -v
    # 或
    python tests/test_vix_index_budget.py
"""

from __future__ import annotations

import os
import sys
import time
import types
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from alert.tasks import vix_alerts as va  # noqa: E402
from alert.tasks import vix as vix_task  # noqa: E402

import pandas as pd  # noqa: E402


def _fake_df(code):
    return pd.DataFrame({
        'trade_date': ['20261210'],
        'close': [100.0],
        'high': [101.0],
        'low': [99.0],
        'vol': [1234.0],
    })


class TestCallWithBudget(unittest.TestCase):
    """daemon 线程预算：正常返回 / 超时放弃 / 异常兜底 / 零预算不发起。"""

    def test_returns_within_budget(self):
        self.assertEqual(va._call_with_budget(lambda: 42, 1.0), 42)

    def test_timeout_returns_default_quickly(self):
        t0 = time.time()
        got = va._call_with_budget(
            lambda: time.sleep(2.0) or 'late', 0.2, default='skip')
        elapsed = time.time() - t0
        self.assertEqual(got, 'skip')
        self.assertLess(elapsed, 1.0, '超预算必须立刻返回，不能等后台线程')

    def test_exception_returns_default(self):
        def boom():
            raise RuntimeError('source down')
        self.assertIsNone(va._call_with_budget(boom, 1.0))

    def test_zero_budget_does_not_call(self):
        called = []
        got = va._call_with_budget(
            lambda: called.append(1) or 'x', 0, default='skip')
        self.assertEqual(got, 'skip')
        self.assertEqual(called, [])


class TestFetchIndexBarsBudget(unittest.TestCase):
    """_fetch_index_bars：单个指数卡住不拖垮整轮，预算耗尽即停。"""

    def setUp(self):
        self._saved_hub = sys.modules.get('data_hub')
        self._saved_spot = va._fetch_index_spot_detail

    def tearDown(self):
        if self._saved_hub is not None:
            sys.modules['data_hub'] = self._saved_hub
        else:
            sys.modules.pop('data_hub', None)
        va._fetch_index_spot_detail = self._saved_spot

    def _install_hub(self, fetch):
        mod = types.ModuleType('data_hub')
        mod.get_index_daily = fetch
        sys.modules['data_hub'] = mod

    def test_slow_index_skipped_others_succeed(self):
        slow = {c for _, _, c in va.INDEXES}.pop()  # 取第一个指数当慢源

        def fetch(ts_code=None, **kw):
            if ts_code == slow:
                time.sleep(2.0)
            return _fake_df(ts_code)

        va._fetch_index_spot_detail = lambda codes, em_df=None: {}
        self._install_hub(fetch)

        t0 = time.time()
        bars = va._fetch_index_bars(deadline=time.time() + 3.0,
                                    per_index_timeout=0.2)
        elapsed = time.time() - t0

        self.assertIsNone(bars[slow], '慢指数本轮应置空，等下一轮重试')
        fast = [c for _, _, c in va.INDEXES if c != slow]
        for c in fast:
            self.assertIsNotNone(bars[c], f'{c} 不应被慢指数拖累')
            self.assertEqual(bars[c]['close'], [100.0])
        self.assertLess(elapsed, 1.5)

    def test_budget_exhausted_stops_new_requests(self):
        calls = []

        def fetch(ts_code=None, **kw):
            calls.append(ts_code)
            time.sleep(0.2)
            return _fake_df(ts_code)

        va._fetch_index_spot_detail = lambda codes, em_df=None: {}
        self._install_hub(fetch)

        t0 = time.time()
        bars = va._fetch_index_bars(deadline=time.time() + 0.3,
                                    per_index_timeout=5.0)
        elapsed = time.time() - t0

        self.assertLess(len(calls), len(va.INDEXES),
                        '预算耗尽后不应再发起新的指数请求')
        self.assertTrue(any(d is None for d in bars.values()),
                        '预算外未取到的指数应置空，等下一轮重试')
        self.assertLess(elapsed, 1.2)

    def test_no_deadline_keeps_old_behavior(self):
        va._fetch_index_spot_detail = lambda codes, em_df=None: {}
        self._install_hub(lambda ts_code=None, **kw: _fake_df(ts_code))

        bars = va._fetch_index_bars()
        self.assertEqual(len(bars), len(va.INDEXES))
        self.assertTrue(all(d and d['close'] == [100.0] for d in bars.values()))


class TestMissingIndexNames(unittest.TestCase):
    """缺失指数名要从 INDEXES 清单映射，绝不能对 None 下标。

    回归：曾写成 `[d['name'] for d in bars.values() if not d]`，None 也满足
    `not d`，于是 None['name'] 抛 TypeError，被外层当成「指数日线获取失败」，
    bars 被清空，MA850/VWAP 告警整轮丢失（2026-12-11 10:15 实跑复现）。
    """

    INDEXES = [('300ETF', '沪深300', '000300.SH'),
               ('500ETF', '中证500', '000905.SH')]

    def test_only_none_values_are_reported(self):
        bars = {'000300.SH': None,
                '000905.SH': {'name': '中证500'}}
        self.assertEqual(
            vix_task._missing_index_names(bars, self.INDEXES), ['沪深300'])

    def test_empty_bars_reports_all(self):
        self.assertEqual(
            vix_task._missing_index_names({}, self.INDEXES),
            ['沪深300', '中证500'])

    def test_none_bars_does_not_raise(self):
        self.assertEqual(
            vix_task._missing_index_names(None, self.INDEXES),
            ['沪深300', '中证500'])


class TestDataGapExitCode(unittest.TestCase):
    """日线全缺不能只写日志：要进 errors 并让进程非 0。

    回归（#57）：预算把 5 个指数全砍掉时，errors 为空、rc=0，health_run
    把 MA850/VWAP 的静默停摆记成成功并清零失败连败。
    """

    IDX = [('300ETF', '沪深300', '000300.SH'),
           ('500ETF', '中证500', '000905.SH')]

    def test_all_missing_is_gap(self):
        self.assertTrue(vix_task._index_bars_all_missing(
            ['沪深300', '中证500'], self.IDX))

    def test_partial_missing_is_not_gap(self):
        self.assertFalse(vix_task._index_bars_all_missing(['沪深300'], self.IDX))

    def test_empty_index_list_is_not_gap(self):
        self.assertFalse(vix_task._index_bars_all_missing([], []))

    def test_exit_code_maps_data_gap_to_nonzero(self):
        self.assertEqual(vix_task._summary_exit_code({'data_gap': True}), 2)
        self.assertEqual(vix_task._summary_exit_code({'data_gap': False}), 0)
        self.assertEqual(vix_task._summary_exit_code(None), 0)


if __name__ == '__main__':
    unittest.main()
