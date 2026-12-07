#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期权隐含上下行概率：增量计算 + 入库 + 日更入口

做什么
------
1. 取交易日历（含未来已排期日），把「5/20 个交易日」映射到真实目标日；
   ⚠️ 目标日在未来也不需要未来行情——概率是今天用今天的期权链算的，
   所以最新交易日就能给出 20 日概率，不必等 20 天后。
2. 逐日取该标的的期权链（DataHub 出口）→ `calc.cn.tail_prob` 算指标；
3. upsert 进 `calc.cn.tail_store` 的 SQLite 库，重复跑只更新不重复。

用法
----
    python cli.py tail-prob --targets 300ETF --days 3
    python cli.py tail-prob --targets 300ETF 500ETF --start 20240101 --end 20241231
    python cli.py tail-prob --targets 300ETF --latest
"""
from __future__ import annotations

import argparse
import datetime as _dt
import os
import sys
import time
from typing import Dict, List, Optional

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import hub_option_api as hub  # noqa: E402
from calc.cn.tail_prob import compute_tail_metrics  # noqa: E402
from calc.cn.tail_store import (HORIZONS, latest, put_config,  # noqa: E402
                                upsert_metrics)
from calc.cn.tail_history import merged_series, save_history  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CONFIG_PATH = os.path.join(ROOT, "config", "tail_prob.json")

# 标的 → (交易所, 期权链 opt_code, 标的代码, 标的类型)；配置文件存在时以配置为准
TARGETS: Dict[str, dict] = {
    "300ETF":   dict(exchange="SSE",  opt_code="OP510300.SH", underlying="510300.SH", kind="fund"),
    "500ETF":   dict(exchange="SSE",  opt_code="OP510500.SH", underlying="510500.SH", kind="fund"),
    "创业板ETF": dict(exchange="SZSE", opt_code="OP159915.SZ", underlying="159915.SZ", kind="fund"),
    "科创50ETF": dict(exchange="SSE",  opt_code="OP588000.SH", underlying="588000.SH", kind="fund"),
    "沪深300":   dict(exchange="CFFEX", opt_code="OP1000.CFX",  underlying="000300.SH", kind="index"),
}

_BASIC_CACHE: Dict[str, pd.DataFrame] = {}


def load_config(path: Optional[str] = None) -> dict:
    """读口径配置（config/tail_prob.json）；不存在返回空 dict，走代码内默认。"""
    import json
    p = path or CONFIG_PATH
    if not os.path.exists(p):
        return {}
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def apply_config(cfg: dict) -> None:
    """配置里的 targets 覆盖代码默认值；口径参数（horizons/metrics）只做校验。"""
    if cfg.get("targets"):
        TARGETS.clear()
        TARGETS.update(cfg["targets"])
    hs = cfg.get("horizons")
    if hs and tuple(hs) != HORIZONS:
        print("⚠️ 配置 horizons=%s，当前实现固定 %s，以代码为准" % (hs, HORIZONS))


def _resolve_db(cfg: dict, db: Optional[str]) -> Optional[str]:
    if db:
        return db
    p = cfg.get("db")
    if not p:
        return None
    return p if os.path.isabs(p) else os.path.join(ROOT, p)

FIELDS = ("sigma_ann", "std_h", "skew", "kurt", "p3sig", "p5", "p10",
          "u3sig", "u5", "u10")


def open_dates(start: str, end: str, exchange: str = "SSE") -> List[str]:
    """交易日历（含未来已排期日）。"""
    cal = hub.fetch_trade_cal(exchange=exchange, start_date=start, end_date=end, is_open="1")
    if cal is None or cal.empty:
        return []
    return sorted(cal.cal_date.astype(str).tolist())


def _basic(exchange: str) -> pd.DataFrame:
    if exchange not in _BASIC_CACHE:
        df = hub.fetch_exchange_contracts(exchange)
        _BASIC_CACHE[exchange] = df if df is not None else pd.DataFrame()
    return _BASIC_CACHE[exchange]


def _chain(target: str, date: str) -> Optional[pd.DataFrame]:
    cfg = TARGETS[target]
    basic = _basic(cfg["exchange"])
    if basic.empty:
        return None
    daily = hub.fetch_exchange_daily(cfg["exchange"], date, basic=basic)
    if daily is None or daily.empty:
        return None
    d = daily[daily.opt_code == cfg["opt_code"]].copy()
    if d.empty:
        return None
    d["delist_date"] = d["maturity_date"].astype(str).str.replace("-", "", regex=False)
    d["price"] = d["settle"] if "settle" in d.columns else d["close"]
    d["price"] = d["price"].fillna(d.get("close"))
    d = d[d.price > 0]
    return d[["delist_date", "exercise_price", "call_put", "price"]]


def _spot(target: str, date: str) -> Optional[float]:
    cfg = TARGETS[target]
    if cfg["kind"] == "fund":
        px = hub.fetch_fund_daily(cfg["underlying"], trade_date=date)
    else:
        px = hub.fetch_index_daily(ts_code=cfg["underlying"], trade_date=date)
    if px is None or px.empty:
        return None
    return float(px.close.iloc[0])


def _rows(target: str, date: str, spot: float, res: dict, exchange: str) -> List[dict]:
    out = []
    for h in HORIZONS:
        v = res.get("%dd" % h)
        if not v:
            continue
        row = {"target": target, "trade_date": date, "horizon": h, "spot": spot}
        for f in FIELDS:
            row[f] = v.get(f)
        row["extrap"] = int(bool(v.get("extrap")))
        row["cover3sig"] = int(bool(v.get("cover3sig")))
        row["n_legs"] = int(v.get("n_legs") or 0)
        out.append(row)
    return out


def _shift(date: str, days: int) -> str:
    d = _dt.datetime.strptime(str(date), "%Y%m%d") + _dt.timedelta(days=days)
    return d.strftime("%Y%m%d")


def run(targets: List[str], start: str, end: str, db: Optional[str] = None,
        sleep: float = 0.0, cfg: Optional[dict] = None) -> pd.DataFrame:
    """计算 [start, end] 内每个交易日的指标并入库，返回写入明细。"""
    cfg = cfg or {}
    db = _resolve_db(cfg, db)
    min_legs = int(cfg.get("min_legs") or 40)
    # 日历要比 end 多拉一段：20 日目标日在未来，但概率只用当日链，不需要未来行情
    cal = open_dates(start, _shift(end, 150))
    if not cal:
        print("❌ 交易日历为空：%s ~ %s" % (start, end))
        return pd.DataFrame()
    pos = {d: i for i, d in enumerate(cal)}
    rows: List[dict] = []
    t0 = time.time()
    for t in targets:
        if t not in TARGETS:
            print("⚠️ 未知标的：%s（可选 %s）" % (t, "/".join(TARGETS)))
            continue
        for i, d in enumerate(cal):
            if d < start or d > end:
                continue
            if i + max(HORIZONS) >= len(cal):
                continue
            tg = {"%dd" % h: cal[i + h] for h in HORIZONS}
            ch = _chain(t, d)
            sp = _spot(t, d)
            if ch is None or sp is None or len(ch) < min_legs:
                continue
            try:
                res = compute_tail_metrics(ch, sp, d, tg)
            except Exception as e:  # noqa: BLE001
                print("⚠️ %s %s 计算失败：%s" % (t, d, e))
                continue
            rows.extend(_rows(t, d, sp, res, TARGETS[t]["exchange"]))
            if sleep:
                time.sleep(sleep)
        print("  %s 完成，用时 %.1fs，累计 %d 行" % (t, time.time() - t0, len(rows)))
    if rows:
        n = upsert_metrics(rows, db)
        if cfg:
            put_config(cfg, db)   # 口径参数快照，回算时能对上当时用的哪套
        print("✅ 入库 %d 行 → %s" % (n, db or "默认库"))
        return pd.DataFrame(rows)
    print("没有可写入的数据")
    return pd.DataFrame()


def _parse(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="期权隐含上下行概率：增量入库")
    p.add_argument("--targets", nargs="+", default=["300ETF"])
    p.add_argument("--start", default=None, help="YYYYMMDD，默认按 --days 回推")
    p.add_argument("--end", default=None, help="YYYYMMDD，默认最新交易日")
    p.add_argument("--days", type=int, default=3, help="增量回看交易日数")
    p.add_argument("--db", default=None, help="自定义 SQLite 路径")
    p.add_argument("--config", default=None, help="口径配置文件，默认 config/tail_prob.json")
    p.add_argument("--export-pkl", default=None, help="把序列导出为 pickle 历史基线")
    p.add_argument("--latest", action="store_true", help="只打印库内最新读数")
    ps = p.parse_args(argv)
    today = _dt.date.today().strftime("%Y%m%d")
    ps.end = ps.end or today
    if not ps.start:
        cal = open_dates("20191201", ps.end)
        ps.start = cal[-ps.days] if len(cal) > ps.days else cal[0]
    return ps


def main(argv: Optional[List[str]] = None) -> int:
    ps = _parse(argv)
    cfg = load_config(ps.config)
    apply_config(cfg)
    db = _resolve_db(cfg, ps.db)
    if ps.export_pkl:
        if len(ps.targets) != 1:
            print("❌ --export-pkl 一次只导一个标的")
            return 2
        t = ps.targets[0]
        df = merged_series(t, db=db)
        if df.empty:
            print("❌ 无数据可导出（库与基线都为空）")
            return 1
        save_history(df, t, path=ps.export_pkl,
                     note="history baseline；口径见 config/tail_prob.json")
        print("✅ 导出 %d 行 → %s" % (len(df), ps.export_pkl))
        return 0
    if ps.latest:
        for t in ps.targets:
            df = latest(t, db)
            if df.empty:
                print("%s：库内无数据" % t)
                continue
            print("\n%s 最近 %s" % (t, df.trade_date.max()))
            for _, r in df.iterrows():
                print("  %2d日：跌>5%% %.1f%%｜跌>3σ %.1f%%｜涨>5%% %.1f%%"
                      % (r.horizon, r.p5 * 100, r.p3sig * 100, r.u5 * 100))
        return 0
    run(ps.targets, ps.start, ps.end, db=ps.db, cfg=cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())