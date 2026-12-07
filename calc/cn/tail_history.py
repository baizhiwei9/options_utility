#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""历史概率序列的二进制基线（pickle）+ 与增量库合并

为什么用 pickle 而不是 CSV
--------------------------
历史序列是「参数」而不是给人读的报表：它要跟着代码版本走、体积要小、字段类型要保真。
CSV 既可读又占地方，还容易在 Excel 里被改坏；pickle 能原样保存 dtype，加载即用，
放在仓库里当**冻结基线**，日常新增的数据只进 SQLite，两者在读的时候合并。

约定
----
- 基线：`params/tail_prob_history_<target>.pkl`，入库到 GitHub，只在需要重切历史时重建；
- 增量：`tail_metrics` 表（见 `tail_store`），每天追加/更新；
- 读取：`merged_series()` 先读基线、再读库，同日期以库为准（库更新更晚）。
"""
from __future__ import annotations

import datetime as _dt
import os
import pickle
from typing import Optional

import pandas as pd

from calc.cn.tail_store import load_series

__all__ = ["save_history", "load_history", "merged_series", "default_path", "PKL_VERSION"]

PKL_VERSION = 1


def default_path(target: str) -> str:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(root, "params", "tail_prob_history_%s.pkl" % target)


def save_history(df: pd.DataFrame, target: str, path: Optional[str] = None,
                 note: str = "") -> str:
    p = path or default_path(target)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    payload = {
        "version": PKL_VERSION,
        "target": target,
        "created_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "note": note,
        "rows": int(len(df)),
        "columns": list(df.columns),
        "df": df.reset_index(drop=True),
    }
    with open(p, "wb") as f:
        pickle.dump(payload, f, protocol=5)
    return p


def load_history(path: str) -> pd.DataFrame:
    if not path or not os.path.exists(path):
        return pd.DataFrame()
    with open(path, "rb") as f:
        payload = pickle.load(f)
    df = payload.get("df") if isinstance(payload, dict) else payload
    if df is not None and "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
    return df if df is not None else pd.DataFrame()


def merged_series(target: str, pkl_path: Optional[str] = None,
                  db: Optional[str] = None) -> pd.DataFrame:
    """基线 + 增量合并：同日期以库为准。"""
    base = load_history(pkl_path or default_path(target))
    inc = load_series(target, path=db)
    parts = [d for d in (base, inc) if d is not None and len(d)]
    if not parts:
        return pd.DataFrame()
    out = pd.concat(parts, ignore_index=True)
    out = out.drop_duplicates(subset=["date"], keep="last").sort_values("date")
    return out.reset_index(drop=True)