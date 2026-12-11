# -*- coding: utf-8 -*-
"""红线#7 EDB 取数 / 国债桥导入的离线回归。"""
import pathlib

import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture()
def tb():
    import topbottom_v2
    topbottom_v2._EDB_MEMO.clear()
    topbottom_v2._EDB_ERRORS.clear()
    yield topbottom_v2
    topbottom_v2._EDB_MEMO.clear()
    topbottom_v2._EDB_ERRORS.clear()


def test_failure_is_retried_not_memoized(tb, monkeypatch):
    import data_hub.core.private_edb as pedb

    calls = {"n": 0}

    def boom(code):
        calls["n"] += 1
        raise RuntimeError("PrivateDomainMissing: 请并行安装 ak-data")

    monkeypatch.setattr(pedb, "get_series", boom)
    assert tb._edb_series("CN.CPI.YOY") is None
    assert tb._edb_series("CN.CPI.YOY") is None
    assert calls["n"] == 2                       # 失败不缓存，下次重试
    assert "CN.CPI.YOY" not in tb._EDB_MEMO
    assert "PrivateDomainMissing" in tb._EDB_ERRORS["CN.CPI.YOY"]


def test_empty_result_is_memoized(tb, monkeypatch):
    """空序列是「数据缺失」不是临时失败，缓存后不再反复打 EDB。"""
    import data_hub.core.private_edb as pedb

    calls = {"n": 0}

    def empty(code):
        calls["n"] += 1
        return pd.DataFrame(columns=["date", "value"])

    monkeypatch.setattr(pedb, "get_series", empty)
    assert tb._edb_series("MISSING.SERIES") is None
    assert tb._edb_series("MISSING.SERIES") is None
    assert calls["n"] == 1
    assert "MISSING.SERIES" in tb._EDB_MEMO
    assert tb._EDB_MEMO["MISSING.SERIES"] is None


def test_success_is_cached_and_clears_error(tb, monkeypatch):
    import data_hub.core.private_edb as pedb

    df = pd.DataFrame({"date": ["2026-10-01", "2026-11-01"], "value": [0.1, 0.2]})
    monkeypatch.setattr(pedb, "get_series", lambda code: df)
    tb._EDB_ERRORS["CN.CPI.YOY"] = "stale error"

    s = tb._edb_series("CN.CPI.YOY")
    assert s is not None and len(s) == 2
    assert "CN.CPI.YOY" in tb._EDB_MEMO
    assert "CN.CPI.YOY" not in tb._EDB_ERRORS
    assert tb._edb_series("CN.CPI.YOY") is s


def test_redline_detail_distinguishes_unavailable(tb, monkeypatch):
    tb._EDB_ERRORS["CN.CPI.YOY"] = "PrivateDomainMissing: 请安装 ak-data"
    monkeypatch.setattr(tb, "_edb_series", lambda code: None)
    res = tb.redline_7_macro_policy("20261210")
    assert res["has_data"] is False
    assert "请安装 ak-data" in res["detail"]
    assert "请安装 ak-data" in res["unavailable_reason"]


def test_bond_bridge_import_is_branch_local():
    """bond 桥只在国债分支按需加载；顶层 try 只留 futures/index。

    #57 之后 import 挪进 _bond_yield_with_fallback（调用期回退），
    本用例锁住「函数顶部不能出现 bond import」和「国债分支确实调用它」。
    """
    src = (ROOT / "calc" / "basis.py").read_text(encoding="utf-8")
    fn_src = src[src.index("def _fetch_level0_datahub(symbol, cfg"):]
    bond_idx = fn_src.index("elif cfg['category'] == '国债'")
    call_idx = fn_src.index("_bond_yield_with_fallback(")
    assert call_idx > bond_idx, "国债桥又跑回函数顶部的公共 try 里了"

    head = src[:src.index("def _bond_yield_with_fallback(")]
    assert "from data_hub.core.private_edb import bond_yield" not in head, \
        "private_edb 的 bond_yield 不应在模块顶层 import"
    helper = src[src.index("def _bond_yield_with_fallback("):]
    assert "from data_hub.core.private_edb import bond_yield" in helper
