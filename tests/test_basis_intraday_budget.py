#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期货基差盘中监控：取数硬预算与「下一档重试」语义。

背景
====
2026-12-11 10:55 盘中监控·期货基差 health_run 退出码 124（超时 300s
被整组 SIGKILL）。根因不是基差计算，而是取数链没有整体预算：

  · data_hub 选源会做 Tushare 探活，SSL 握手实测可卡 45~60s；
  · akshare 指数日线超时 60s 且带重试；
  · IF/IC/IM 三个品种串行，单轮轻松越过 300s。

修复要点（与 VIX 采样 #53 同款）：

  · 单品种取数放 daemon 线程限时，超时只跳过本品种；
  · 按「剩余预算/剩余品种」动态分配，给单品种保底和封顶；
  · 整轮 SIGALRM 兜底，到点优雅收尾；
  · 0/3 品种取到数（含预算截断）返回退出码 2，health_run 不能记成功；
  · 超预算的品种下一档（每 30 分钟）自动重试，不重复告警。

运行：
    python -m unittest tests.test_basis_intraday_budget -v
"""

from __future__ import annotations

import datetime as _dt
import os
import sys
import time
import types
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from alert.tasks import basis_intraday as bi  # noqa: E402


class TestCallWithBudget(unittest.TestCase):
    """daemon 线程预算：正常返回 / 超时放弃 / 异常透传 / 零预算不发起。"""

    def test_returns_within_budget(self):
        self.assertEqual(bi._call_with_budget(lambda: 42, 1.0), 42)

    def test_timeout_returns_default_quickly(self):
        t0 = time.time()
        got = bi._call_with_budget(
            lambda: time.sleep(2.0) or 'late', 0.2, default='skip')
        elapsed = time.time() - t0
        self.assertEqual(got, 'skip')
        self.assertLess(elapsed, 1.0, '超预算必须立刻返回，不能等后台线程')

    def test_exception_propagates_to_caller(self):
        def boom():
            raise RuntimeError('source down')
        # 原逻辑在调用处 `except Exception` 打日志并 continue，此处保持透传
        with self.assertRaises(RuntimeError):
            bi._call_with_budget(boom, 1.0)

    def test_zero_budget_does_not_call(self):
        called = []

        def fn():
            called.append(1)
            return 'x'

        self.assertEqual(bi._call_with_budget(fn, 0, default='skip'), 'skip')
        self.assertEqual(called, [])

    def test_negative_budget_does_not_call(self):
        called = []
        self.assertIsNone(
            bi._call_with_budget(lambda: called.append(1), -1.0))
        self.assertEqual(called, [])


class TestPerSymbolTimeout(unittest.TestCase):
    """剩余时间等分 + 保底 + 封顶；明细见 _per_symbol_timeout 文档。"""

    def test_no_budget_returns_zero(self):
        self.assertEqual(bi._per_symbol_timeout(0, 3), 0.0)
        self.assertEqual(bi._per_symbol_timeout(-5, 3), 0.0)
        self.assertEqual(bi._per_symbol_timeout(100, 0), 0.0)

    def test_capped_per_symbol(self):
        # 剩余很多时也不给单品种无限预算
        self.assertEqual(bi._per_symbol_timeout(500, 3), bi._SYMBOL_MAX_SEC)

    def test_reserves_floor_for_later_symbols(self):
        # 剩余 30s、还有 3 个品种：后面的每个先留 _SYMBOL_MIN_SEC
        to = bi._per_symbol_timeout(30.0, 3)
        self.assertGreaterEqual(to, bi._SYMBOL_MIN_SEC)
        self.assertLessEqual(to, 30.0 - bi._SYMBOL_MIN_SEC * 2)

    def test_never_negative(self):
        self.assertGreaterEqual(bi._per_symbol_timeout(1.0, 3), 0.0)

    def test_dynamic_split_does_not_starve_last_symbol(self):
        # 200s / 3 品种：旧「每个先吃满 90s」会让第三个只剩 20s。
        remaining, left, budgets = 200.0, 3, []
        for _ in range(3):
            to = bi._per_symbol_timeout(remaining, left)
            budgets.append(to)
            remaining -= to
            left -= 1
        self.assertAlmostEqual(budgets[0], 200.0 / 3, places=1)
        self.assertGreaterEqual(budgets[-1], 60.0,
                                '最后一个品种不能被饿到正常取数 60~70s 以下')


class _FakeDateTime:
    @classmethod
    def now(cls):
        return _dt.datetime(2026, 12, 11, 11, 0)


class TestRunImplLoopBudget(unittest.TestCase):
    """慢品种超预算跳过，后续品种不受拖累，其余按原逻辑执行。"""

    def setUp(self):
        self._saved = {}
        for name in ('get_basis_daily', 'is_trading_day', 'load_alerted',
                     'save_alerted', 'datetime', '_SYMBOL_MAX_SEC',
                     '_SYMBOL_MIN_SEC', 'evaluate', 'check_basis_extreme'):
            self._saved[name] = getattr(bi, name)

        bi.is_trading_day = lambda: True
        bi.load_alerted = lambda today: {}
        bi.save_alerted = lambda today, alerted: None
        bi.datetime = types.SimpleNamespace(datetime=_FakeDateTime)
        bi._SYMBOL_MAX_SEC = 0.2
        bi._SYMBOL_MIN_SEC = 0.1
        bi.evaluate = lambda pctile, day: types.SimpleNamespace(fired=[])
        bi.check_basis_extreme = lambda sym, v: (False, None, 50.0, 0.0, 0.0, 20)

    def tearDown(self):
        for name, val in self._saved.items():
            setattr(bi, name, val)

    def test_slow_symbol_skipped_others_still_checked(self):
        seen = []

        def fake_get(sym):
            seen.append(sym)
            if sym == 'IF':
                time.sleep(2.0)       # 模拟探活/akshare 卡住
            return (None, None, None, 'fake', 'no data')

        bi.get_basis_daily = fake_get

        t0 = time.time()
        rc = bi._run_impl()
        elapsed = time.time() - t0

        self.assertEqual(seen, bi.MONITOR_SYMBOLS,
                         '慢品种超时后，后续品种仍应发起取数')
        self.assertLess(elapsed, 1.5,
                        '慢品种应被预算截断，不能拖住整轮')
        self.assertEqual(rc, 2, '0/3 品种取到数必须返回非 0（health_run 记失败）')

    def test_all_failed_returns_nonzero(self):
        bi.get_basis_daily = lambda sym: (None, None, None, 'fake', 'down')
        self.assertEqual(bi._run_impl(), 2)

    def test_partial_success_returns_zero(self):
        saved = []

        def fake_get(sym):
            if sym == 'IF':
                return ({}, {}, {'20261211': {'basis_abs': 1.0}}, 'fake', '')
            return (None, None, None, 'fake', 'down')

        bi.get_basis_daily = fake_get
        bi.save_alerted = lambda today, alerted: saved.append(alerted)
        self.assertEqual(bi._run_impl(), 0)
        self.assertTrue(saved, '部分成功仍应写告警状态')

    def test_budget_exit_inside_loop_returns_nonzero(self):
        def boom(sym):
            raise bi._BudgetExit()

        bi.get_basis_daily = boom
        self.assertEqual(bi._run_impl(), 2)


class TestRunWrapper(unittest.TestCase):
    """run()：SIGALRM 到点抛 _BudgetExit 时吞掉并优雅收尾。"""

    def test_budget_exit_is_swallowed(self):
        saved_impl = bi._run_impl

        def boom():
            raise bi._BudgetExit()

        bi._run_impl = boom
        try:
            bi.run()          # 不应向外抛
        finally:
            bi._run_impl = saved_impl

    def test_alarm_interrupts_long_run(self):
        saved_impl = bi._run_impl
        saved_runtime = bi.MAX_RUNTIME_SEC

        def slow():
            time.sleep(2.0)

        bi._run_impl = slow
        bi.MAX_RUNTIME_SEC = 1
        try:
            t0 = time.time()
            bi.run()
            elapsed = time.time() - t0
        finally:
            bi._run_impl = saved_impl
            bi.MAX_RUNTIME_SEC = saved_runtime

        self.assertLess(elapsed, 1.8, 'SIGALRM 到点应中断长轮，而不是被拖死')


if __name__ == '__main__':
    unittest.main()
