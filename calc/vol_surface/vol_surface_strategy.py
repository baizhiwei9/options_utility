#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
波动率曲面策略模块 — 4 类信号检测

Signal A: 偏度反转 (Skew Reversal)
  OTM Put IV − OTM Call IV 偏离 60 日均值 ±1.5σ
  IO/MO → Risk Reversal; ETF → Bull/Bear Spread

Signal B: 期限结构异动 (Term Structure)
  近月 ATM IV − 次月 ATM IV 处于 60 日 10th/90th 百分位
  → Calendar Spread

Signal C: 曲面局部隆起/凹陷 (Surface Bumps)
  相邻行权价 IV 差异 > 2.5 vol points
  → Iron Butterfly / Reverse Butterfly

Signal D: 跨品种隐波差 (Cross-product IV Spread)
  MO ATM IV − IO ATM IV 偏离 120 日均值 ±1.5σ
  → Paired Trade

执行频率: 每交易日 14:40
风控: 单信号 ≤ 15% 权益, 合计 ≤ 40%, 止损曲面恢复均值±0.5vol 或跳空>2%
"""

import os
import json
import math
from datetime import datetime, date, timedelta
from statistics import mean, stdev

from .vol_surface_data import (
    UNDERLYINGS, fetch_all_vol_data, load_history, save_history,
    get_hist_values, compute_hv, DATA_DIR
)

HISTORY_FILE = os.path.join(DATA_DIR, 'vol_surface_history.json')
SIGNAL_LOG_FILE = os.path.join(DATA_DIR, 'vol_surface_signals.json')

# 信号参数
SKEW_ZSCORE = 1.5        # 偏度 z-score 阈值
TERM_PERCENTILE_LO = 0.10  # 期限结构低百分位
TERM_PERCENTILE_HI = 0.90  # 期限结构高百分位
BUMP_VOL_POINTS = 2.5     # 曲面隆起阈值 (vol points)
CROSS_ZSCORE = 1.5        # 跨品种 z-score 阈值
HISTORY_WINDOW = 60       # 历史窗口 (天)
CROSS_HISTORY_WINDOW = 120  # 跨品种历史窗口 (天)

# 风控
MAX_SINGLE_PCT = 0.15     # 单信号最大权益占比
MAX_TOTAL_PCT = 0.40      # 合计最大权益占比


def _pct(v):
    return f"{v * 100:.1f}%" if v is not None else 'N/A'


def _vp(v):
    return f"{v:.1f}" if v is not None else 'N/A'


# ================================================================
# 信号检测
# ================================================================
class VolSurfaceStrategy:
    def __init__(self):
        self.history = load_history()
        self.signals = []
        self.last_run_date = None
        self.signal_log = self._load_signal_log()

    def _load_signal_log(self):
        if os.path.exists(SIGNAL_LOG_FILE):
            try:
                with open(SIGNAL_LOG_FILE, 'r') as f:
                    data = json.load(f)
                # 自动清理超过14天的过期条目
                cutoff = (datetime.now() - timedelta(days=14)).strftime('%Y-%m-%d')
                pruned = {k: v for k, v in data.items() if k >= cutoff}
                if len(pruned) < len(data):
                    with open(SIGNAL_LOG_FILE, 'w') as f:
                        json.dump(pruned, f, ensure_ascii=False, indent=2)
                return pruned
            except Exception:
                pass
        return {}

    def _save_signal_log(self):
        with open(SIGNAL_LOG_FILE, 'w') as f:
            json.dump(self.signal_log, f, ensure_ascii=False, indent=2)

    def _already_signaled(self, underlying, signal_type, today_str):
        """每天最多通知 1 次（不论几个标的）"""
        return today_str in self.signal_log

    def _record_signal(self, underlying, signal_type, today_str):
        self.signal_log[today_str] = {
            'type': signal_type,
            'underlying': underlying,
            'time': datetime.now().strftime('%H:%M:%S'),
        }
        self._save_signal_log()

    # ---- Signal A: 偏度反转 ----
    def _detect_skew_reversal(self, underlying, metrics, surface):
        cfg = UNDERLYINGS[underlying]
        skew_data = metrics.get('skew', {})
        if not skew_data:
            return None

        # 取近月 skew
        near_exp = min(skew_data.keys(), key=lambda e: surface['expiries'].get(e, {}).get('T', 1))
        current_skew = skew_data.get(near_exp)
        if current_skew is None:
            return None

        # 历史 skew
        hist_key = f"skew_{near_exp}"
        hist = get_hist_values(self.history, underlying, hist_key, HISTORY_WINDOW)
        if len(hist) < 10:
            return None

        h_mean = mean(hist)
        h_std = stdev(hist) if len(hist) > 1 else 0.01
        if h_std < 0.001:
            h_std = 0.001

        zscore = (current_skew - h_mean) / h_std

        if abs(zscore) < SKEW_ZSCORE:
            return None

        # 方向判断
        if current_skew > h_mean + SKEW_ZSCORE * h_std:
            direction = 'bearish'  # put skew 异常高 → 恐慌
            action = '买入看跌价差 (Bull Put Spread)' if cfg['type'] == 'etf_option' \
                else '卖出 Risk Reversal (买Put卖Call)'
        else:
            direction = 'bullish'  # put skew 异常低 → 乐观
            action = '买入看涨价差 (Bull Call Spread)' if cfg['type'] == 'etf_option' \
                else '买入 Risk Reversal (买Call卖Put)'

        return {
            'underlying': underlying,
            'name': cfg['name'],
            'signal_type': 'A',
            'signal_name': '偏度反转',
            'direction': direction,
            'action': action,
            'current': round(current_skew, 4),
            'hist_mean': round(h_mean, 4),
            'hist_std': round(h_std, 4),
            'zscore': round(zscore, 2),
            'holding': '5-10 个交易日',
            'stop_loss': '曲面恢复均值±0.5vol 或标的跳空>2%',
        }

    # ---- Signal B: 期限结构异动 ----
    def _detect_term_structure(self, underlying, metrics, surface):
        cfg = UNDERLYINGS[underlying]
        ts = metrics.get('term_structure', {})
        if not ts or 'near_next' not in ts:
            return None

        current_ts = ts['near_next']

        hist = get_hist_values(self.history, underlying, 'term_structure', HISTORY_WINDOW)
        if len(hist) < 10:
            return None

        sorted_hist = sorted(hist)
        n = len(sorted_hist)
        lo_val = sorted_hist[int(n * TERM_PERCENTILE_LO)]
        hi_val = sorted_hist[int(n * TERM_PERCENTILE_HI)]

        if current_ts <= lo_val:
            direction = 'inverted'
            action = '卖出日历价差 (Calendar Spread): 卖近月买远月'
            reason = '近月IV异常偏低，期限结构倒挂'
        elif current_ts >= hi_val:
            direction = 'steep'
            action = '买入日历价差 (Calendar Spread): 买近月卖远月'
            reason = '近月IV异常偏高，期限结构陡峭'
        else:
            return None

        return {
            'underlying': underlying,
            'name': cfg['name'],
            'signal_type': 'B',
            'signal_name': '期限结构异动',
            'direction': direction,
            'action': action,
            'reason': reason,
            'current': round(current_ts, 4),
            'percentile_range': f"[{_pct(lo_val)}, {_pct(hi_val)}]",
            'near_exp': ts.get('near_exp', ''),
            'next_exp': ts.get('next_exp', ''),
            'holding': '持有至近月到期前3天',
            'stop_loss': '期限结构恢复至50分位或标的跳空>2%',
        }

    # ---- Signal C: 曲面局部隆起/凹陷 ----
    def _detect_surface_bumps(self, underlying, metrics, surface):
        cfg = UNDERLYINGS[underlying]
        bumps = metrics.get('bumps', {})
        if not bumps:
            return None

        # 收集所有 bumps，找最显著的
        spot = surface.get('spot')
        all_bumps = []
        for exp, blist in bumps.items():
            for b in blist:
                all_bumps.append({**b, 'exp': exp, 'spot': spot})

        if not all_bumps:
            return None

        # 按 diff 降序排列，取最大的几个（最多展示5个）
        all_bumps.sort(key=lambda x: x['diff'], reverse=True)
        top_bumps = all_bumps[:5]

        # 检查是否有足够显著的 bump
        max_bump = top_bumps[0]
        if max_bump['diff'] < BUMP_VOL_POINTS:
            return None

        # 判断主要方向：隆起为主 or 凹陷为主
        up_count = sum(1 for b in top_bumps if b['direction'] == 'up')
        down_count = sum(1 for b in top_bumps if b['direction'] == 'down')
        dominant = 'up' if up_count >= down_count else 'down'

        # 生成操作建议（通俗版）
        if dominant == 'up':
            action = f"做空波动率：卖出 {max_bump['strike']} 附近期权（IV 偏高，等它回落）"
            signal_name = 'IV局部偏高（做空IV）'
        else:
            action = f"做多波动率：买入 {max_bump['strike']} 附近期权（IV 偏低，买便宜保险）"
            signal_name = 'IV局部偏低（做多IV）'

        return {
            'underlying': underlying,
            'name': cfg['name'],
            'signal_type': 'C',
            'signal_name': signal_name,
            'direction': 'neutral',
            'action': action,
            'dominant': dominant,
            'top_bumps': top_bumps,
            'total_bumps': len(all_bumps),
            'holding': '持有至IV回归正常水平或到期',
            'stop_loss': 'IV差继续扩大2vol points或标的跳空>2%',
        }

    # ---- Signal D: 跨品种隐波差 ----
    def _detect_cross_product(self, vol_data):
        """IO vs MO ATM IV 价差"""
        surfaces = vol_data.get('surfaces', {})
        metrics_all = vol_data.get('metrics', {})

        if 'IO' not in metrics_all or 'MO' not in metrics_all:
            return None
        io_m = metrics_all['IO']
        mo_m = metrics_all['MO']

        # 取近月 ATM IV
        io_surf = surfaces.get('IO', {})
        mo_surf = surfaces.get('MO', {})
        io_exps = io_surf.get('expiries', {})
        mo_exps = mo_surf.get('expiries', {})

        io_atm = io_m.get('atm_iv', {})
        mo_atm = mo_m.get('atm_iv', {})

        if not io_atm or not mo_atm:
            return None

        # 找最近到期月
        io_near = min(io_atm.keys(), key=lambda e: io_exps.get(e, {}).get('T', 1)) if io_atm and io_exps else None
        mo_near = min(mo_atm.keys(), key=lambda e: mo_exps.get(e, {}).get('T', 1)) if mo_atm and mo_exps else None

        if not io_near or not mo_near:
            return None

        io_iv = io_atm.get(io_near)
        mo_iv = mo_atm.get(mo_near)
        if io_iv is None or mo_iv is None:
            return None

        spread = mo_iv - io_iv

        # 历史 spread
        hist_io = get_hist_values(self.history, 'IO', f"atm_iv_{io_near}", CROSS_HISTORY_WINDOW)
        hist_mo = get_hist_values(self.history, 'MO', f"atm_iv_{mo_near}", CROSS_HISTORY_WINDOW)

        # 对齐
        min_len = min(len(hist_io), len(hist_mo))
        if min_len < 20:
            return None
        hist_spreads = [hist_mo[-(i + 1)] - hist_io[-(i + 1)] for i in range(min_len)]

        h_mean = mean(hist_spreads)
        h_std = stdev(hist_spreads) if len(hist_spreads) > 1 else 0.01
        if h_std < 0.001:
            h_std = 0.001

        zscore = (spread - h_mean) / h_std

        if abs(zscore) < CROSS_ZSCORE:
            return None

        if spread > h_mean + CROSS_ZSCORE * h_std:
            direction = 'long_vol_spread'
            action = '卖出隐波差: 卖MO ATM + 买IO ATM (做空价差)'
        else:
            direction = 'short_vol_spread'
            action = '买入隐波差: 买MO ATM + 卖IO ATM (做多价差)'

        return {
            'underlying': 'IO-MO',
            'name': '沪深300-中证1000',
            'signal_type': 'D',
            'signal_name': '跨品种隐波差',
            'direction': direction,
            'action': action,
            'io_atm': _pct(io_iv),
            'mo_atm': _pct(mo_iv),
            'spread': _pct(spread),
            'hist_mean': _pct(h_mean),
            'zscore': round(zscore, 2),
            'holding': '10-20 个交易日',
            'stop_loss': '价差恢复均值±0.5vol 或单腿跳空>2%',
        }

    # ================================================================
    # 主分析
    # ================================================================
    def analyze(self, vol_data):
        """分析所有标的，返回信号列表

        始终检测当前市场状态，不因为今天已发过通知就跳过。
        is_new 标记用于区分「首次发现」和「今日已有」——
        runner 用它决定是否发飞书通知，报告则始终反映实时行情。
        """
        today_str = date.today().isoformat()
        surfaces = vol_data.get('surfaces', {})
        metrics_all = vol_data.get('metrics', {})
        self.signals = []

        for underlying in UNDERLYINGS:
            if underlying not in surfaces or underlying not in metrics_all:
                continue
            surface = surfaces[underlying]
            metrics = metrics_all[underlying]

            # Signal A — 始终检测
            sig = self._detect_skew_reversal(underlying, metrics, surface)
            if sig:
                sig['is_new'] = not self._already_signaled(underlying, 'A', today_str)
                self.signals.append(sig)
                if sig['is_new']:
                    self._record_signal(underlying, 'A', today_str)

            # Signal B — 始终检测
            sig = self._detect_term_structure(underlying, metrics, surface)
            if sig:
                sig['is_new'] = not self._already_signaled(underlying, 'B', today_str)
                self.signals.append(sig)
                if sig['is_new']:
                    self._record_signal(underlying, 'B', today_str)

            # Signal C — 始终检测
            sig = self._detect_surface_bumps(underlying, metrics, surface)
            if sig:
                sig['is_new'] = not self._already_signaled(underlying, 'C', today_str)
                self.signals.append(sig)
                if sig['is_new']:
                    self._record_signal(underlying, 'C', today_str)

        # Signal D: 跨品种 — 始终检测
        sig = self._detect_cross_product(vol_data)
        if sig:
            sig['is_new'] = not self._already_signaled('IO-MO', 'D', today_str)
            self.signals.append(sig)
            if sig['is_new']:
                self._record_signal('IO-MO', 'D', today_str)

        return self.signals

    def weekly_summary(self):
        """周五周报"""
        today = date.today()
        week_ago = today - timedelta(days=7)
        week_signals = []
        for key, info in self.signal_log.items():
            # key 格式: 纯日期 "2026-07-28"
            try:
                d = date.fromisoformat(key)
                if d >= week_ago:
                    week_signals.append({**info, 'date': key})
            except Exception:
                pass

        if not week_signals:
            return None

        lines = [
            f"📋 波动率曲面策略周报 ({week_ago.isoformat()} ~ {today.isoformat()})",
            f"本周信号总数: {len(week_signals)}",
            "",
        ]
        by_type = {}
        for s in week_signals:
            t = s.get('type', '?')
            by_type.setdefault(t, []).append(s)

        type_names = {'A': '偏度反转', 'B': '期限结构', 'C': '曲面隆起', 'D': '跨品种'}
        for t in ['A', 'B', 'C', 'D']:
            sigs = by_type.get(t, [])
            lines.append(f"  Signal {t} ({type_names.get(t, '?')}): {len(sigs)} 次")
            for s in sigs:
                lines.append(f"    {s['date']} {s.get('underlying', '')}")

        return '\n'.join(lines)


# ================================================================
# 报告格式化
# ================================================================
def format_signal_report(signals, vol_data):
    """格式化信号报告 (飞书/邮件推送)"""
    if not signals:
        return None

    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    lines = [
        f"📡 波动率曲面信号报告",
        f"⏰ {now}",
        f"{'─' * 40}",
    ]

    for sig in signals:
        lines.append(f"")
        is_new = sig.get('is_new', True)
        tag = "🆕" if is_new else "🔁"
        lines.append(f"{tag} Signal {sig['signal_type']}: {sig['signal_name']}")
        lines.append(f"品种: {sig['name']} ({sig['underlying']})")
        if not is_new:
            lines.append(f"⚠️ 今日已通知（信号仍有效）")
        lines.append(f"💡 操作: {sig['action']}")
        lines.append(f"方向: {sig['direction']}")

        if sig['signal_type'] == 'A':
            lines.append(f"当前偏度: {_pct(sig['current'])} (历史均值 {_pct(sig['hist_mean'])} ± {_vp(sig['hist_std'])})")
            lines.append(f"Z-Score: {sig['zscore']}")
        elif sig['signal_type'] == 'B':
            lines.append(f"期限结构: {_pct(sig['current'])} (百分位区间 {sig['percentile_range']})")
            lines.append(f"近月: {sig['near_exp']} → 次月: {sig['next_exp']}")
        elif sig['signal_type'] == 'C':
            dominant = sig.get('dominant', 'up')
            if dominant == 'up':
                lines.append(f"📈 含义: 这几个行权价的期权 IV 比周围高出不少，说明市场对这些价位过度恐慌/兴奋，IV 有回落倾向 → 可以卖出这些期权，做空 IV 赚回落的钱")
            else:
                lines.append(f"📉 含义: 这几个行权价的期权 IV 比周围低不少，说明这些期权被低估了 → 可以买入这些期权，等 IV 回升赚钱")
            lines.append(f"")
            lines.append(f"具体异常点位（共 {sig['total_bumps']} 处）:")
            for b in sig.get('top_bumps', []):
                iv_pct = f"{b['iv'] * 100:.1f}%"
                adj_pct = f"{b['adj_mean'] * 100:.1f}%"
                diff_val = b['diff']
                side_label = {'Call': 'Call端', 'Put': 'Put端', 'Both': 'Call+Put端'}.get(b.get('side', 'Both'), '')
                strike = b['strike']
                spot = b.get('spot')

                # 构建邻居详情
                neighbors = b.get('neighbors', [])
                if neighbors:
                    neighbor_str = ', '.join(f"{s:.1f}={iv*100:.1f}%" for s, iv in neighbors)
                else:
                    neighbor_str = f"均值 {adj_pct}"

                # 构建实值/虚值信息
                moneyness_str = ""
                if spot:
                    distance = strike - spot
                    pct = abs(distance) / spot * 100
                    if abs(distance) < 0.001:
                        moneyness_str = "平值"
                    elif distance > 0:
                        # Call行权价 > 现价 = 虚值(Call OTM), Put行权价 > 现价 = 实值(Put ITM)
                        moneyness_str = f"虚值{distance:.2f}({pct:.1f}%)" if side_label != 'Put端' else f"实值{distance:.2f}({pct:.1f}%)"
                    else:
                        # Call行权价 < 现价 = 实值(Call ITM), Put行权价 < 现价 = 虚值(Put OTM)
                        moneyness_str = f"实值{abs(distance):.2f}({pct:.1f}%)" if side_label != 'Put端' else f"虚值{abs(distance):.2f}({pct:.1f}%)"
                    moneyness_str = f"  现价{spot:.2f}, {moneyness_str}"

                if b['direction'] == 'up':
                    lines.append(f"  🔺 行权价 {strike} {side_label} IV 偏高至 {iv_pct}（邻居: {neighbor_str}，高出 {diff_val:.1f} 个百分点）{moneyness_str}")
                else:
                    lines.append(f"  🔻 行权价 {strike} {side_label} IV 偏低至 {iv_pct}（邻居: {neighbor_str}，低了 {diff_val:.1f} 个百分点）{moneyness_str}")
            lines.append(f"")
            lines.append(f"到期月: {sig.get('top_bumps', [{}])[0].get('exp', 'N/A')}")
        elif sig['signal_type'] == 'D':
            lines.append(f"IO ATM IV: {sig['io_atm']} | MO ATM IV: {sig['mo_atm']}")
            lines.append(f"价差: {sig['spread']} (历史均值 {sig['hist_mean']}, Z={sig['zscore']})")

        lines.append(f"🎯 持有期: {sig['holding']}")
        lines.append(f"🛑 止损: {sig['stop_loss']}")
        lines.append(f"{'─' * 40}")

    # 附加市场概览
    vix_meta = vol_data.get('vix_meta', {})
    _vix_asof = next((v.get('trade_date') for v in vix_meta.values()
                      if v.get('trade_date')), '')
    lines.append("")
    lines.append("📊 市场 IV 概览:" + (f"（VIX 数据日 {_vix_asof}）" if _vix_asof else ""))
    surfaces = vol_data.get('surfaces', {})
    vix = vol_data.get('vix', {})
    hv = vol_data.get('hv', {})
    for u, cfg in UNDERLYINGS.items():
        if u in surfaces:
            s = surfaces[u]
            # 取近月 ATM IV
            exps = s.get('expiries', {})
            if exps:
                near = min(exps.keys(), key=lambda e: exps[e].get('T', 1))
                spot = s['spot']
                atm_strike = min(exps[near].get('strikes', [spot]), key=lambda k: abs(k - spot))
                sd = exps[near]['strikes'].get(atm_strike, {})
                civ = sd.get('call_iv')
                piv = sd.get('put_iv')
                atm_iv = None
                if civ and piv:
                    atm_iv = (civ + piv) / 2
                elif civ:
                    atm_iv = civ
                elif piv:
                    atm_iv = piv

                q_str = f"VIX={_vp(vix.get(u))}" if vix.get(u) else ""
                h_str = f"HV={_pct(hv.get(u))}" if hv.get(u) else ""
                extra = ' '.join(filter(None, [q_str, h_str]))
                lines.append(f"  {cfg['name']}: ATM IV={_pct(atm_iv)} spot={spot:.2f} {extra}")

    return '\n'.join(lines)


def format_daily_report(vol_data):
    """每日无信号时的简报"""
    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    surfaces = vol_data.get('surfaces', {})
    vix = vol_data.get('vix', {})
    hv = vol_data.get('hv', {})

    lines = [
        f"📊 波动率曲面日报",
        f"⏰ {now}",
        f"{'─' * 40}",
        f"今日无交易信号",
        f"",
        f"📈 IV 概览:",
    ]
    _vix_meta = vol_data.get('vix_meta', {})
    _vix_asof = next((v.get('trade_date') for v in _vix_meta.values()
                      if v.get('trade_date')), '')
    if _vix_asof:
        lines.append(f"VIX 数据日: {_vix_asof}")

    for u, cfg in UNDERLYINGS.items():
        if u in surfaces:
            s = surfaces[u]
            exps = s.get('expiries', {})
            if exps:
                near = min(exps.keys(), key=lambda e: exps[e].get('T', 1))
                spot = s['spot']
                atm_strike = min(exps[near].get('strikes', [spot]), key=lambda k: abs(k - spot))
                sd = exps[near]['strikes'].get(atm_strike, {})
                civ = sd.get('call_iv')
                piv = sd.get('put_iv')
                atm_iv = None
                if civ and piv:
                    atm_iv = (civ + piv) / 2
                elif civ:
                    atm_iv = civ
                elif piv:
                    atm_iv = piv

                q_str = f"VIX={_vp(vix.get(u))}" if vix.get(u) else ""
                h_str = f"HV={_pct(hv.get(u))}" if hv.get(u) else ""
                extra = ' '.join(filter(None, [q_str, h_str]))
                lines.append(f"  {cfg['name']}: ATM IV={_pct(atm_iv)} spot={spot:.2f} {extra}")

    return '\n'.join(lines)


# ================================================================
# 流水线接口
# ================================================================
_strategy_instance = None
_latest_signals = []
_latest_vol_data = None


def init_vol_surface():
    """初始化"""
    global _strategy_instance
    _strategy_instance = VolSurfaceStrategy()
    print("  波动率曲面策略初始化完成")
    return (_strategy_instance,)


def process_cycle(data_cache, strategy_state):
    """执行一个周期 (每日 14:40)"""
    global _latest_signals, _latest_vol_data
    _latest_signals = []

    now = datetime.now()
    # 只在 14:35-14:50 执行 (给一点余量)
    if not (now.hour == 14 and 35 <= now.minute <= 50):
        return []

    # 每天只执行一次
    today_str = now.date().isoformat()
    if strategy_state[0].last_run_date == today_str:
        return []

    print("\n[波动率曲面] 开始分析...")
    strategy_state[0].last_run_date = today_str

    # 获取所有数据
    vol_data = fetch_all_vol_data(data_cache)
    _latest_vol_data = vol_data

    if not vol_data.get('surfaces'):
        print("[波动率曲面] 无有效曲面数据")
        return []

    # 检测信号
    signals = strategy_state[0].analyze(vol_data)
    _latest_signals = signals

    if signals:
        report = format_signal_report(signals, vol_data)
    else:
        report = format_daily_report(vol_data)

    if report:
        print(report)

    # 周五输出周报
    if now.weekday() == 4:  # Friday
        summary = strategy_state[0].weekly_summary()
        if summary:
            print(summary)

    return []  # 信号由 consensus 层收集


def get_views(data_cache, strategy_state):
    """返回当前观点 (供 consensus 使用)"""
    views = {}
    if _latest_vol_data and _latest_signals:
        for sig in _latest_signals:
            u = sig['underlying']
            direction = 0
            if sig['direction'] in ('bearish', 'inverted', 'long_vol_spread'):
                direction = -1
            elif sig['direction'] in ('bullish', 'steep', 'short_vol_spread'):
                direction = 1
            views[u] = {
                'name': sig['name'],
                'direction': direction,
                'reason': f"Signal {sig['signal_type']}: {sig['signal_name']} — {sig['action']}",
                'timeframe': '期权曲面',
            }
    return views


def get_cycle_signals():
    """返回本轮信号"""
    return _latest_signals


def get_vol_data():
    """返回最新 vol_data (供报告使用)"""
    return _latest_vol_data


if __name__ == '__main__':
    print("=" * 60)
    print("波动率曲面策略 — 测试")
    print("=" * 60)
    state = init_vol_surface()
    # 强制运行 (忽略时间检查)
    print("\n[测试模式] 获取数据...")
    vol_data = fetch_all_vol_data()
    if vol_data.get('surfaces'):
        print(f"\n获取到 {len(vol_data['surfaces'])} 个标的曲面")
        signals = state[0].analyze(vol_data)
        if signals:
            report = format_signal_report(signals, vol_data)
            print(report)
        else:
            report = format_daily_report(vol_data)
            print(report)
    else:
        print("无有效曲面数据")
