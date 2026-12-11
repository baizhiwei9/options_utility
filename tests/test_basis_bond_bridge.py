#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""国债收益率的 private_edb → 旧 collector 回退必须在「调用期」可达。

背景（#57 P2）：``data_hub.core.private_edb`` 是惰性代理，缺私有 ak_data
时 import 照样成功、调用才抛 ``PrivateDomainMissing``。原实现只在 import
处 try/except，回退分支在当前 datahub 上永远走不到。
"""
from __future__ import annotations

import os
import sys
import types
import unittest
from unittest import mock

import pandas as pd

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from calc import basis  # noqa: E402


class PrivateDomainMissing(ImportError):
    pass


def _modules(bridge=None, legacy=None):
    """构造 data_hub 假模块树；legacy=None 表示不提供旧 collector。"""
    dh = types.ModuleType('data_hub')
    core = types.ModuleType('data_hub.core')
    pedb = types.ModuleType('data_hub.core.private_edb')
    collectors = types.ModuleType('data_hub.collectors')
    bond = types.ModuleType('data_hub.collectors.bond')
    mods = {'data_hub': dh, 'data_hub.core': core,
            'data_hub.core.private_edb': pedb,
            'data_hub.collectors': collectors,
            'data_hub.collectors.bond': bond}
    dh.core = core
    core.private_edb = pedb
    dh.collectors = collectors
    collectors.bond = bond
    if bridge is not None:
        pedb.bond_yield = bridge
    if legacy is not None:
        interest = types.ModuleType('data_hub.collectors.bond.interest_rate')
        interest.get_bond_yield = legacy
        bond.interest_rate = interest
        mods['data_hub.collectors.bond.interest_rate'] = interest
    return mods


def _df():
    return pd.DataFrame({'曲线名称': ['中债国债'], '日期': ['2026-12-11'],
                         '10年': [1.8]})


class TestBondBridgeFallback(unittest.TestCase):

    def test_call_time_import_error_falls_back_to_legacy(self):
        def bridge(**_kw):
            raise PrivateDomainMissing('缺 ak_data')

        with mock.patch.dict(sys.modules, _modules(bridge=bridge,
                                                   legacy=lambda **_kw: _df())):
            df, err = basis._bond_yield_with_fallback()
        self.assertIsNone(err)
        self.assertEqual(len(df), 1)

    def test_legacy_also_missing_reports_both(self):
        def bridge(**_kw):
            raise PrivateDomainMissing('缺 ak_data')

        with mock.patch.dict(sys.modules, _modules(bridge=bridge)):
            df, err = basis._bond_yield_with_fallback()
        self.assertIsNone(df)
        self.assertIn('国债桥不可用', err)
        self.assertIn('缺 ak_data', err)

    def test_non_import_error_does_not_fall_back(self):
        called = []

        def bridge(**_kw):
            raise RuntimeError('源站 500')

        def legacy(**_kw):
            called.append(1)
            return _df()

        with mock.patch.dict(sys.modules, _modules(bridge=bridge,
                                                   legacy=legacy)):
            df, err = basis._bond_yield_with_fallback()
        self.assertIsNone(df)
        self.assertIn('国债异常', err)
        self.assertEqual(called, [], '非 ImportError 不应切换数据源')


if __name__ == '__main__':
    unittest.main()
