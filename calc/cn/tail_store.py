#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期权隐含上下行概率的历史库（SQLite）

为什么进库
----------
概率序列是「每天一条、按标的和窗口累积」的面板数据，且后续要做分位、告警、
跨标的比较。落在 SQLite 比散落 CSV/JSON 好：单文件可备份、可按标的日期索引、
可增量 upsert、可被报表直接 SQL 查。原始期权链体积大（每标的每日约 800 行），
不进库，留在 outputs 下的 parquet/缓存，库里只存算好的指标。

表结构
------
tail_metrics(target, trade_date, horizon, spot, sigma_ann, std_h, skew, kurt,
             p3sig, p5, p10, u3sig, u5, u10, extrap, cover3sig, n_legs, updated_at)
主键 (target, trade_date, horizon)：同一天重复跑只更新、不重复插入。

用法
----
    from calc.cn.tail_store import connect, upsert_metrics, load_series, latest
    upsert_metrics(rows)                  # list[dict] 或 DataFrame
    df = load_series("300ETF")            # 宽表，列名 5d_p5 / 20d_u5 …
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import os
import sqlite3
from typing import Iterable, List, Optional

import pandas as pd

from config.paths import CN_DATA_DIR

__all__ = ["default_db_path", "connect", "init_schema", "upsert_metrics",
           "load_series", "latest", "available_targets",
           "put_config", "get_config", "HORIZONS"]

HORIZONS = (5, 20)
FIELDS = ("spot", "sigma_ann", "std_h", "skew", "kurt",
          "p3sig", "p5", "p10", "u3sig", "u5", "u10",
          "extrap", "cover3sig", "n_legs")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tail_metrics (
    target      TEXT NOT NULL,
    trade_date  TEXT NOT NULL,
    horizon     INTEGER NOT NULL,
    spot        REAL,
    sigma_ann   REAL,
    std_h       REAL,
    skew        REAL,
    kurt        REAL,
    p3sig       REAL,
    p5          REAL,
    p10         REAL,
    u3sig       REAL,
    u5          REAL,
    u10         REAL,
    extrap      INTEGER,
    cover3sig   INTEGER,
    n_legs      INTEGER,
    updated_at  TEXT,
    PRIMARY KEY (target, trade_date, horizon)
);
CREATE INDEX IF NOT EXISTS idx_tail_target_date
    ON tail_metrics(target, trade_date);
CREATE TABLE IF NOT EXISTS tail_config (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT
);
"""


def default_db_path() -> str:
    """默认落 OPTIONS_CN_DATA_DIR/tail_prob.db（可用环境变量整体换盘）。"""
    return os.path.join(str(CN_DATA_DIR), "tail_prob.db")


@contextlib.contextmanager
def connect(path: Optional[str] = None):
    p = path or default_db_path()
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    conn = sqlite3.connect(p, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        init_schema(conn)
        yield conn
    finally:
        conn.close()


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


def _normalize(rows: Iterable) -> pd.DataFrame:
    df = rows if isinstance(rows, pd.DataFrame) else pd.DataFrame(list(rows))
    if df.empty:
        return df
    need = {"target", "trade_date", "horizon"}
    missing = need - set(df.columns)
    if missing:
        raise ValueError("缺少必填列：%s" % ",".join(sorted(missing)))
    df = df.copy()
    df["trade_date"] = df["trade_date"].astype(str).str.replace("-", "", regex=False)
    for c in FIELDS:
        if c not in df.columns:
            df[c] = None
    df["updated_at"] = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return df


def upsert_metrics(rows, path: Optional[str] = None) -> int:
    """写入/更新；返回写入行数。"""
    df = _normalize(rows)
    if df.empty:
        return 0
    cols = ["target", "trade_date", "horizon"] + list(FIELDS) + ["updated_at"]
    payload = [tuple(None if pd.isna(v) else v for v in r) for r in df[cols].itertuples(index=False)]
    with connect(path) as conn:
        conn.executemany(
            "INSERT INTO tail_metrics (%s) VALUES (%s) "
            "ON CONFLICT(target, trade_date, horizon) DO UPDATE SET %s"
            % (",".join(cols), ",".join("?" * len(cols)),
               ",".join("%s=excluded.%s" % (c, c) for c in list(FIELDS) + ["updated_at"])),
            payload,
        )
        conn.commit()
    return len(payload)


def load_series(target: str, start: Optional[str] = None, end: Optional[str] = None,
                path: Optional[str] = None) -> pd.DataFrame:
    """取某标的宽表：date / 5d_p5 / 20d_p5 …（按日期升序）。"""
    q = "SELECT * FROM tail_metrics WHERE target=?"
    args: List = [target]
    if start:
        q += " AND trade_date>=?"
        args.append(str(start).replace("-", ""))
    if end:
        q += " AND trade_date<=?"
        args.append(str(end).replace("-", ""))
    with connect(path) as conn:
        df = pd.read_sql_query(q, conn, params=args)
    if df.empty:
        return df
    long = df.set_index(["target", "trade_date", "horizon"])[list(FIELDS)].unstack("horizon")
    long.columns = ["%dd_%s" % (h, f) for f, h in long.columns]
    out = long.reset_index().rename(columns={"trade_date": "date"})
    out["date"] = pd.to_datetime(out["date"])
    out = out.drop(columns=["target"]).sort_values("date").reset_index(drop=True)
    return out


def latest(target: str, path: Optional[str] = None) -> pd.DataFrame:
    q = ("SELECT * FROM tail_metrics WHERE target=? AND trade_date="
         "(SELECT MAX(trade_date) FROM tail_metrics WHERE target=?)")
    with connect(path) as conn:
        return pd.read_sql_query(q, conn, params=[target, target])


def available_targets(path: Optional[str] = None) -> pd.DataFrame:
    q = ("SELECT target, COUNT(DISTINCT trade_date) AS n_days, "
         "MIN(trade_date) AS start, MAX(trade_date) AS end "
         "FROM tail_metrics GROUP BY target")
    with connect(path) as conn:
        return pd.read_sql_query(q, conn)


def put_config(cfg: dict, path: Optional[str] = None) -> int:
    """把口径参数快照写进库（key/value），便于回算时确认当时用的哪套参数。"""
    import json as _json
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = [(str(k), _json.dumps(v, ensure_ascii=False), now) for k, v in cfg.items()]
    with connect(path) as conn:
        conn.executemany(
            "INSERT INTO tail_config (key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            rows)
        conn.commit()
    return len(rows)


def get_config(path: Optional[str] = None) -> dict:
    import json as _json
    with connect(path) as conn:
        df = pd.read_sql_query("SELECT key, value, updated_at FROM tail_config", conn)
    out = {}
    for _, r in df.iterrows():
        try:
            out[r.key] = _json.loads(r.value)
        except Exception:
            out[r.key] = r.value
    return out