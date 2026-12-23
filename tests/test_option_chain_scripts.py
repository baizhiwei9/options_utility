#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期权链日更脚本与 PCR 桥接回归测试（离线）。"""
from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestOptionChainDailyScript(unittest.TestCase):
    def test_paths_are_relative_to_repo_root(self):
        """脚本曾按旧嵌套布局 cd ../.. 且引用 options/calc/pcr_history.py，导致 rc=2。"""
        script = os.path.join(_ROOT, 'run', 'option_chain_daily.sh')
        text = open(script, encoding='utf-8').read()
        m = re.search(r'^cd\s+"\$\(dirname\s+"\$0"\)/(\.\./?)"', text, re.M)
        self.assertIsNotNone(m, '缺少 cd 仓库根')
        repo_root = os.path.normpath(os.path.join(_ROOT, 'run', m.group(1)))
        self.assertEqual(repo_root, _ROOT)
        self.assertIn('calc/pcr_history.py', text)
        self.assertNotIn('options/calc/pcr_history.py', text)
        self.assertTrue(os.path.isfile(os.path.join(_ROOT, 'calc', 'pcr_history.py')))
        self.assertIn('calc/chain_bridge.py --series pcr', text)

    def test_pcr_macd_script_refreshes_bridge(self):
        script = os.path.join(_ROOT, 'run', 'pcr_macd.sh')
        text = open(script, encoding='utf-8').read()
        bridge_at = text.find('calc/chain_bridge.py --series pcr')
        task_at = text.find('alert/tasks/pcr_macd_task.py batch')
        self.assertGreaterEqual(bridge_at, 0)
        self.assertGreater(task_at, bridge_at, '应先桥接 PCR 再运行监控')


class TestChainBridgeWritesPcr(unittest.TestCase):
    def test_bridge_upserts_pcr_series(self):
        import config.opt_store as store
        from calc import chain_bridge

        with tempfile.TemporaryDirectory() as td:
            chain_db = os.path.join(td, 'datahub.db')
            conn = sqlite3.connect(chain_db)
            conn.execute(
                "CREATE TABLE chain_daily (underlying TEXT, trade_date TEXT, "
                "maturity TEXT, call_put TEXT, strike REAL, oi REAL, vol REAL)")
            conn.executemany(
                "INSERT INTO chain_daily VALUES (?,?,?,?,?,?,?)",
                [
                    ('510300', '20261222', '20261223', 'C', 4.0, 100, 10),
                    ('510300', '20261222', '20261223', 'P', 4.0, 150, 20),
                ])
            conn.commit()
            conn.close()

            old_db, old_ready = store.DB_PATH, store._ready
            try:
                store.DB_PATH = os.path.join(td, 'options.db')
                store._ready = False
                chain_bridge.bridge(chain_db, targets=['300ETF'], series=('pcr',),
                                    verbose=False)
                hist = store.load_series('pcr_history', '300ETF')
            finally:
                store.DB_PATH, store._ready = old_db, old_ready

            self.assertIn('20261222', hist)
            self.assertAlmostEqual(hist['20261222']['pcr'], 1.5, places=6)
            self.assertEqual(hist['20261222']['call_oi'], 100)
            self.assertEqual(hist['20261222']['put_oi'], 150)


if __name__ == '__main__':
    unittest.main()


class TestPcrFrameNA(unittest.TestCase):
    def test_zero_call_denominator_returns_nan_not_crash(self):
        """pandas 3：除零用 pd.NA 后 astype(float) 会 TypeError，应返回 NaN。"""
        import pandas as pd
        from calc import pcr_history

        df = pd.DataFrame([
            {"trade_date": "20261222", "dte": 20, "ym": "202612", "mat_ym": "202701",
             "call_put": "C", "vol": 0.0, "oi": 0.0},
            {"trade_date": "20261222", "dte": 20, "ym": "202612", "mat_ym": "202701",
             "call_put": "P", "vol": 10.0, "oi": 12.0},
        ])
        fr = pcr_history._pcr_frame(df, "vol", exclude_dte_max=0,
                                    exclude_current_month=False)
        self.assertTrue(pd.isna(fr.loc["20261222", "pcr"]))
