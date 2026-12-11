#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
波动率曲面可视化 — 生成 IV 曲面热力图 + 交易机会标记 + 安全范围 + 风险检测

为每个有数据的标的生成 strike × expiry 的 IV 热力图，
Signal C 检测到的 bump 位置用红色星号标记。
新增：IV 安全范围水平带、曲面形状异常检测（向下倾斜/期限结构倒挂）、风险标题标注。
"""

import os
import tempfile
from datetime import date
import numpy as np

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib import cm
from matplotlib.patches import Rectangle

# 中文字体
for _font in ['WenQuanYi Micro Hei', 'Noto Sans CJK SC', 'SimHei', 'DejaVu Sans']:
    try:
        plt.rcParams['font.sans-serif'] = [_font, 'DejaVu Sans']
        break
    except Exception:
        pass
plt.rcParams['axes.unicode_minus'] = False

# 从 vol_surface_data 导入标的配置
try:
    from vol_surface_data import UNDERLYINGS
except ImportError:
    UNDERLYINGS = {}


# ================================================================
# 曲面风险分析
# ================================================================
# ---------------------------------------------------------------
# 曲面风险判定（2026-11-30 重构）
# ---------------------------------------------------------------
# 旧逻辑的三个硬伤：
#   1) 把「近月 IV 比次月高 1.5vol 点」直接当风险 —— 但倒挂是 A 股期权常态
#      （创业板近 7 个交易日 100% 倒挂、均值 +9.3vp），阈值恒真 → 天天报；
#   2) IV 区间拍脑袋：科创50/创业板上限都写 40%，比科创50 近 11 日最低值
#      (42.3%) 还低 → 永久告警；
#   3) 越界幅度不分级：中证1000 超上限 0.3pp 与创业板超 14pp 同样升级高风险。
# 新逻辑：倒挂本身不作为风险信号，真风险 = 倒挂显著超出自身分布 + IV 高位
# 同时成立。样本不足（<20 日）时用按标的中枢校准的兜底阈值，够样本自动切分位。
TERM_ANOMALY_VP = {
    'IO': 4.0,       # 近 11 日均值 -0.5vp，平时基本不倒挂
    'MO': 4.0,       # 均值 -2.2vp
    'KCB': 5.0,
    '500ETF': 4.0,
    'CYB': 9.0,      # 均值 +9.3vp，长期倒挂，阈值必须放宽
}
TERM_MIN_VP = 2.0          # 倒挂异常的绝对下限，防小样本噪声
TERM_PCT_ANOMALY = 85      # 自身历史分位 >= 85 视为倒挂异常
TERM_MIN_SAMPLES = 20      # 用分位判定所需最少历史样本
IV_EXTREME_RATIO = 0.15    # 突破区间上下沿 15% 以上才算极端
IV_MIN_SAMPLES = 20
IV_PCT_HIGH = 80           # IV 自身分位 >= 80 视为高位（配合倒挂才告警）
IV_PCT_EXTREME = 97        # IV 自身分位 >= 97 单独告警
IV_JUMP_MIN_VP = 5.0       # 单日 IV 跳升至少 5 个 vol 点
IV_JUMP_RATIO = 0.30       # 且相对涨幅 >= 30%
IV_JUMP_HIGH_VP = 12.0     # 单日跳升 >= 12 vol 点直接判高风险

_HIST_CACHE = None


def _history():
    """当前进程内缓存的历史序列（一次运行一份，避免每标的重复读盘）"""
    global _HIST_CACHE
    if _HIST_CACHE is None:
        try:
            from vol_surface_data import load_history
            _HIST_CACHE = load_history() or {}
        except Exception:
            _HIST_CACHE = {}
    return _HIST_CACHE


def _hist_series(underlying, kind='atm_iv', n=250):
    """取标的自身历史序列。kind: atm_iv（近月）/ term_structure"""
    d = (_history() or {}).get(underlying) or {}
    today_key = date.today().isoformat()
    out = []
    for day in sorted(d.keys()):
        if day == today_key:      # 运行时 history 已写入当日，排除避免自比较
            continue
        rec = d[day] or {}
        if kind == 'term_structure':
            v = rec.get('term_structure')
        else:
            exps = sorted([k[7:] for k in rec if k.startswith('atm_iv_')])
            v = rec.get('atm_iv_' + exps[0]) if exps else None
        if v is None:
            continue
        try:
            out.append(float(v))
        except (TypeError, ValueError):
            continue
    return out[-n:]


def _pct_rank(series, value):
    """value 在 series 中的分位（0~100）"""
    if not series:
        return None
    return sum(1 for x in series if x <= value) / len(series) * 100.0


def analyze_surface_risk(underlying, surface, metrics=None):
    """
    分析单个标的的 IV 曲面风险状态。

    返回 dict:
        {
            'has_risk': bool,          # 是否触发告警（detail 里的观察项不算）
            'risk_level': str,         # 'high' / 'medium' / 'safe'
            'risk_reasons': [str],     # 触发告警的理由
            'detail': [str],           # 只记录不上报的观察项（如常态倒挂）
            'term_direction': str,     # 'upward' / 'downward' / 'flat'（描述性）
            'term_structure': float,   # 近月-次月 ATM IV 差值
            'term_anomaly': bool,      # 倒挂是否超出自身常态
            'term_pct': float|None,    # 倒挂幅度自身历史分位
            'iv_in_range': bool,       # ATM IV 是否在安全区间内
            'iv_pct': float|None,      # ATM IV 自身历史分位
            'iv_range': (lo, hi),      # 安全区间
            'atm_iv': float,           # 近月 ATM IV
        }
    """
    cfg = UNDERLYINGS.get(underlying, {})
    iv_range = cfg.get('iv_range', (0.10, 0.50))
    expiries = surface.get('expiries', {})
    if not expiries:
        return {'has_risk': False, 'risk_level': 'safe', 'risk_reasons': [],
                'detail': [], 'term_direction': 'flat', 'term_structure': 0,
                'term_anomaly': False, 'term_pct': None,
                'iv_in_range': True, 'iv_pct': None,
                'iv_range': iv_range, 'atm_iv': None}

    sorted_exps = sorted(expiries.keys(), key=lambda e: expiries[e].get('T', 1))
    spot = surface.get('spot', 0)

    # 各到期月 ATM IV
    atm_ivs = {}
    for exp in sorted_exps:
        strikes_data = expiries[exp].get('strikes', {})
        if not strikes_data or not spot:
            continue
        atm_strike = min(strikes_data.keys(), key=lambda k: abs(k - spot))
        sd = strikes_data.get(atm_strike, {})
        civ = sd.get('call_iv')
        piv = sd.get('put_iv')
        if civ and piv:
            atm_ivs[exp] = (civ + piv) / 2
        elif civ:
            atm_ivs[exp] = civ
        elif piv:
            atm_ivs[exp] = piv

    near_iv = atm_ivs.get(sorted_exps[0])
    risk_reasons = []
    detail = []
    lo, hi = iv_range

    # ---------- 1) IV 绝对水平：按标的自身区间，且分「轻微/极端」 ----------
    iv_in_range = True
    iv_state = 'normal'          # normal / mild / extreme
    if near_iv is not None:
        if near_iv > hi * (1 + IV_EXTREME_RATIO):
            iv_in_range = False
            iv_state = 'extreme'
            risk_reasons.append(
                'ATM IV(%.1f%%) 突破安全上限(%.0f%%) %.1f 个百分点 — 极端高位'
                % (near_iv * 100, hi * 100, (near_iv - hi) * 100))
        elif near_iv > hi:
            iv_in_range = False
            iv_state = 'mild'
            detail.append('ATM IV(%.1f%%) 略高于安全上限(%.0f%%)，未到极端'
                          % (near_iv * 100, hi * 100))
        elif near_iv < lo * (1 - IV_EXTREME_RATIO):
            iv_in_range = False
            iv_state = 'extreme'
            risk_reasons.append(
                'ATM IV(%.1f%%) 跌破安全下限(%.0f%%) — 极端低位，波动率可能定价过满'
                % (near_iv * 100, lo * 100))
        elif near_iv < lo:
            iv_in_range = False
            iv_state = 'mild'
            detail.append('ATM IV(%.1f%%) 略低于安全下限(%.0f%%)'
                          % (near_iv * 100, lo * 100))

    # ---------- 2) IV 自身历史分位（样本够才算） ----------
    iv_hist = _hist_series(underlying, 'atm_iv')
    iv_pct = None
    if near_iv is not None and len(iv_hist) >= IV_MIN_SAMPLES:
        iv_pct = _pct_rank(iv_hist, near_iv)
        if iv_pct >= IV_PCT_EXTREME:
            if iv_state != 'extreme':
                iv_state = 'extreme'
                risk_reasons.append(
                    'ATM IV(%.1f%%) 处自身近 %d 日 %.0f 分位 — 极端高位'
                    % (near_iv * 100, len(iv_hist), iv_pct))
        elif iv_pct >= IV_PCT_HIGH:
            detail.append('ATM IV 处自身近 %d 日 %.0f 分位，偏高'
                          % (len(iv_hist), iv_pct))

    # ---------- 2.5) IV 单日跳升：异动预警，只看变化不看绝对水平 ----------
    # 绝对区间抓「已经在高位」，抓不到「刚从低位暴动」——2026-11-16 沪深300
    # IV 从 14.3% 跳到 27.6%(+93%)、中证1000 从 24.0% 跳到 39.0%(+63%)，
    # 旧逻辑靠固定上限能碰到，新区间下会漏，故单列跳升判据。
    iv_prev = iv_hist[-1] if iv_hist else None
    iv_jump_vp = 0.0
    if near_iv is not None and iv_prev:
        iv_jump_vp = (near_iv - iv_prev) * 100
        jump_ratio = (near_iv / iv_prev - 1) if iv_prev > 0 else 0
        if (iv_jump_vp >= IV_JUMP_MIN_VP and jump_ratio >= IV_JUMP_RATIO
                and iv_state == 'normal'):
            risk_reasons.append(
                '近月 ATM IV 单日跳升 %.1f vol 点（%.1f%% → %.1f%%，+%.0f%%）— 事件冲击'
                % (iv_jump_vp, iv_prev * 100, near_iv * 100, jump_ratio * 100))
        elif iv_jump_vp <= -IV_JUMP_MIN_VP and jump_ratio <= -IV_JUMP_RATIO:
            detail.append('近月 ATM IV 单日回落 %.1f vol 点（%.1f%% → %.1f%%），波动率快速消退'
                          % (iv_jump_vp, iv_prev * 100, near_iv * 100))

    # ---------- 3) 期限结构：方向只做描述，异常看自身分布 ----------
    term_structure = 0
    term_direction = 'flat'
    term_anomaly = False
    term_pct = None
    basis = ''
    if len(sorted_exps) >= 2:
        near_val = atm_ivs.get(sorted_exps[0])
        next_val = atm_ivs.get(sorted_exps[1])
        if near_val and next_val:
            term_structure = near_val - next_val
            diff_vp = term_structure * 100
            if diff_vp > 1.5:
                term_direction = 'downward'
            elif diff_vp < -1.5:
                term_direction = 'upward'

            ts_hist = _hist_series(underlying, 'term_structure')
            if len(ts_hist) >= TERM_MIN_SAMPLES:
                term_pct = _pct_rank(ts_hist, term_structure)
                term_anomaly = (term_pct >= TERM_PCT_ANOMALY and diff_vp >= TERM_MIN_VP)
                basis = '自身近 %d 日 %.0f 分位' % (len(ts_hist), term_pct)
            else:
                base_vp = TERM_ANOMALY_VP.get(underlying, 4.0)
                term_anomaly = diff_vp > base_vp
                basis = '自身中枢校准阈值 %.0f vol 点（样本 %d 日不足，暂用阈值）' % (
                    base_vp, len(ts_hist))

            if term_direction == 'downward' and not term_anomaly:
                detail.append(
                    '期限倒挂 %.1f vol 点（近月 %.1f%% > 次月 %.1f%%），在%s以内，属常态'
                    % (diff_vp, near_val * 100, next_val * 100, basis))

    # ---------- 4) 组合判定：倒挂 + IV 高位才算风险 ----------
    iv_high = (iv_state != 'normal') or (iv_pct is not None and iv_pct >= IV_PCT_HIGH)
    if term_anomaly and iv_high:
        risk_reasons.append(
            '期限倒挂异常 %.1f vol 点（%s）叠加 IV 高位 — 近期风险集中定价'
            % (term_structure * 100, basis))
    elif term_anomaly:
        detail.append('期限倒挂异常 %.1f vol 点（%s），但 IV 未处高位，仅记录'
                      % (term_structure * 100, basis))

    has_risk = len(risk_reasons) > 0
    if iv_state == 'extreme' or (term_anomaly and iv_high) or iv_jump_vp >= IV_JUMP_HIGH_VP:
        risk_level = 'high'
    elif has_risk:
        risk_level = 'medium'
    else:
        risk_level = 'safe'

    return {
        'has_risk': has_risk,
        'risk_level': risk_level,
        'risk_reasons': risk_reasons,
        'detail': detail,
        'term_direction': term_direction,
        'term_structure': term_structure,
        'term_anomaly': term_anomaly,
        'term_pct': term_pct,
        'iv_in_range': iv_in_range,
        'iv_pct': iv_pct,
        'iv_jump_vp': iv_jump_vp,
        'iv_range': iv_range,
        'atm_iv': near_iv,
    }


def generate_surface_charts(vol_data, signals):
    """
    为每个标的生成 IV 曲面热力图。

    参数:
        vol_data: fetch_all_vol_data() 返回的 dict
        signals: 当前周期检测到的信号列表 (来自 get_cycle_signals())

    返回:
        {underlying: chart_path} — 每个标的的图表 PNG 路径，无数据则为空 dict
    """
    surfaces = vol_data.get('surfaces', {})
    metrics = vol_data.get('metrics', {})
    if not surfaces:
        return {}

    # 收集 Signal C 的 bump 信息，按标的分组
    bumps_by_underlying = {}
    for sig in (signals or []):
        if sig.get('signal_type') == 'C':
            u = sig['underlying']
            if u not in bumps_by_underlying:
                bumps_by_underlying[u] = []
            bumps_by_underlying[u].extend(sig.get('top_bumps', []))

    charts = {}
    for underlying, surface in surfaces.items():
        try:
            risk = analyze_surface_risk(underlying, surface, metrics.get(underlying))
            path = _generate_single_chart(underlying, surface, bumps_by_underlying.get(underlying, []), risk=risk)
            if path:
                charts[underlying] = path
        except Exception as e:
            print(f"  [图表] {underlying} 生成失败: {e}")

    return charts


def _generate_single_chart(underlying, surface, bumps, risk=None):
    """
    为单个标的生成 IV 曲面热力图。

    surface 结构:
        surface['spot'] = float
        surface['expiries'] = {
            exp_str: {
                'T': float,
                'strikes': {
                    strike: {'call_iv': float, 'put_iv': float, ...},
                    ...
                }
            }
        }

    bumps 结构 (来自 Signal C):
        [{'strike': float, 'iv': float, 'adj_mean': float, 'diff': float,
          'direction': 'up'/'down', 'side': 'Call'/'Put'/'Both', 'exp': str}]

    risk 结构 (来自 analyze_surface_risk):
        {'has_risk': bool, 'risk_level': str, 'risk_reasons': [str], ...}
    """
    expiries = surface.get('expiries', {})
    if not expiries:
        return None

    # 按到期时间排序
    sorted_exps = sorted(expiries.keys(), key=lambda e: expiries[e].get('T', 1))

    # 收集所有行权价（取并集）
    all_strikes = set()
    for exp in sorted_exps:
        all_strikes.update(expiries[exp].get('strikes', {}).keys())
    if not all_strikes:
        return None
    sorted_strikes = sorted(all_strikes)

    # 构建 IV 矩阵 (行=expiry, 列=strike)
    # 使用 call_iv 和 put_iv 的均值，如果只有一边则用那一边
    n_exps = len(sorted_exps)
    n_strikes = len(sorted_strikes)
    strike_idx = {k: i for i, k in enumerate(sorted_strikes)}

    iv_matrix = np.full((n_exps, n_strikes), np.nan)
    for row, exp in enumerate(sorted_exps):
        strikes_data = expiries[exp].get('strikes', {})
        for strike, sd in strikes_data.items():
            if strike not in strike_idx:
                continue
            col = strike_idx[strike]
            civ = sd.get('call_iv')
            piv = sd.get('put_iv')
            if civ and piv:
                iv_matrix[row, col] = (civ + piv) / 2
            elif civ:
                iv_matrix[row, col] = civ
            elif piv:
                iv_matrix[row, col] = piv

    # 检查是否有有效数据
    if np.all(np.isnan(iv_matrix)):
        return None

    # 获取标的名称和现价
    cfg = UNDERLYINGS.get(underlying, {})
    name = cfg.get('name', underlying)
    spot = surface.get('spot')

    # 风险分析
    if risk is None:
        risk = analyze_surface_risk(underlying, surface)

    # ---- 绘图 ----
    fig, ax = plt.subplots(figsize=(14, max(5, n_exps * 1.0 + 2.5)))

    # 热力图
    # 格式化 expiry 标签
    exp_labels = []
    for exp in sorted_exps:
        # exp 格式可能是 "2025-07" 或 "202507" 等
        label = exp if len(exp) <= 7 else exp[:7]
        exp_labels.append(label)

    # 绘制热力图
    im = ax.imshow(iv_matrix, aspect='auto', cmap='RdYlGn_r', interpolation='nearest')
    # RdYlGn_r: 红(高IV) → 黄 → 绿(低IV)

    # 坐标轴
    ax.set_xticks(range(n_strikes))
    ax.set_xticklabels([f"{k:.0f}" if k == int(k) else f"{k:.1f}" for k in sorted_strikes],
                       rotation=45, ha='right', fontsize=9)
    ax.set_yticks(range(n_exps))
    ax.set_yticklabels(exp_labels, fontsize=10)
    ax.set_xlabel('行权价', fontsize=12)
    ax.set_ylabel('到期月', fontsize=12)

    # ---- 安全范围可视化 ----
    # 在颜色条上标注安全范围（用水平线段标出）
    iv_lo, iv_hi = risk.get('iv_range', (0.10, 0.50))

    # ---- 标题（含风险警告）----
    title = f"{name}({underlying}) IV 曲面"
    if spot:
        title += f"  现价={spot:.2f}"
    if risk.get('has_risk'):
        risk_icon = '[!!]' if risk['risk_level'] == 'high' else '[!]'
        title = f"{risk_icon} 【风险】{title}"
    else:
        title = f"OK {title}"
    title_color = '#CC0000' if risk.get('risk_level') == 'high' else ('#E67E00' if risk.get('has_risk') else '#1A6B00')
    ax.set_title(title, fontsize=14, fontweight='bold', pad=14, color=title_color)

    # ---- 安全范围标注框 ----
    # 在图表右下角添加安全范围说明
    safe_text = f"IV安全范围: {iv_lo*100:.0f}%-{iv_hi*100:.0f}%"
    if risk.get('atm_iv') is not None:
        safe_text += f"\n当前ATM IV: {risk['atm_iv']*100:.1f}%"
        if not risk.get('iv_in_range', True):
            safe_text += " [!]越界"
    ax.text(0.02, 0.98, safe_text, transform=ax.transAxes,
            fontsize=9, verticalalignment='top',
            bbox=dict(boxstyle='round,pad=0.4', facecolor='#F0F8E8' if risk.get('iv_in_range', True) else '#FFF0E0',
                     edgecolor='#7CAA60' if risk.get('iv_in_range', True) else '#E08040',
                     alpha=0.92, linewidth=1.5))

    # ---- 风险原因标注（左侧）----
    if risk.get('risk_reasons'):
        risk_text = '\n'.join([f"! {r}" for r in risk['risk_reasons'][:3]])
        ax.text(0.02, 0.50, risk_text, transform=ax.transAxes,
                fontsize=8, verticalalignment='center', color='#CC0000',
                bbox=dict(boxstyle='round,pad=0.3', facecolor='#FFEEEE',
                         edgecolor='#CC0000', alpha=0.90, linewidth=1.5))

    # 在每个格子上标注 IV 数值（百分比）
    for row in range(n_exps):
        for col in range(n_strikes):
            val = iv_matrix[row, col]
            if np.isnan(val):
                continue
            # 越界值用加粗红框标记
            cell_color = 'white' if val > np.nanmedian(iv_matrix) else 'black'
            text = ax.text(col, row, f"{val*100:.1f}",
                          ha='center', va='center', fontsize=8,
                          color=cell_color,
                          fontweight='bold' if (val < iv_lo or val > iv_hi) else 'normal')

    # 标记 spot 位置（垂直虚线）
    if spot:
        # 找最近的行权价
        nearest_strike = min(sorted_strikes, key=lambda k: abs(k - spot))
        nearest_col = strike_idx[nearest_strike]
        ax.axvline(x=nearest_col, color='blue', linestyle='--', linewidth=1.5, alpha=0.7)
        ax.text(nearest_col, -0.7, f'ATM\n{nearest_strike:.0f}',
                ha='center', va='bottom', fontsize=9, color='blue', fontweight='bold')

    # ---- 标记 Signal C 的 bump 位置（高亮 + 大标记）----
    if bumps:
        # 构建 exp → row 映射
        exp_to_row = {exp: i for i, exp in enumerate(sorted_exps)}

        for b in bumps:
            strike = b.get('strike')
            exp = b.get('exp', '')
            direction = b.get('direction', 'up')

            if strike not in strike_idx or exp not in exp_to_row:
                continue

            col = strike_idx[strike]
            row = exp_to_row[exp]

            if direction == 'up':
                # IV 偏高 → 红色大星号 + 外圈光晕
                ax.plot(col, row, marker='*', markersize=28,
                       color='#FF0000', markeredgecolor='#FFFF00',
                       markeredgewidth=2.0, zorder=10, alpha=0.95)
                # 红色半透明圆圈做光晕效果
                circle = plt.Circle((col, row), radius=0.45,
                                    fill=False, color='#FF0000',
                                    linewidth=2.5, alpha=0.6, zorder=9)
                ax.add_patch(circle)
            else:
                # IV 偏低 → 蓝色大三角 + 外圈光晕
                ax.plot(col, row, marker='v', markersize=22,
                       color='#0044FF', markeredgecolor='#00CCFF',
                       markeredgewidth=2.0, zorder=10, alpha=0.95)
                circle = plt.Circle((col, row), radius=0.45,
                                    fill=False, color='#0044FF',
                                    linewidth=2.5, alpha=0.6, zorder=9)
                ax.add_patch(circle)

            # 添加 diff 数值标注（大号加粗）
            diff_val = b.get('diff', 0)
            arrow_color = '#FF0000' if direction == 'up' else '#0044FF'
            label_text = f"偏离{diff_val:+.1f}"
            ax.annotate(label_text,
                       xy=(col, row), xytext=(col + 0.45, row - 0.4),
                       fontsize=9, color=arrow_color, fontweight='bold',
                       bbox=dict(boxstyle='round,pad=0.3', facecolor='white',
                                edgecolor=arrow_color, alpha=0.95, linewidth=1.5),
                       arrowprops=dict(arrowstyle='->', color=arrow_color,
                                      lw=1.5, connectionstyle='arc3,rad=0.2'))

    # 颜色条
    cbar = plt.colorbar(im, ax=ax, shrink=0.85, pad=0.02)
    cbar.set_label('IV (%)', fontsize=11)
    # 格式化颜色条刻度为百分比
    ticks = cbar.ax.get_yticks()
    cbar.ax.set_yticklabels([f"{t*100:.0f}%" for t in ticks])

    # 在颜色条上标注安全范围（绿色半透明带 + 边界线）
    cbar_lo = iv_lo
    cbar_hi = iv_hi
    cbar.ax.axhspan(cbar_lo, cbar_hi, alpha=0.18, color='#00AA00', zorder=0)
    cbar.ax.axhline(y=cbar_lo, color='#00AA00', linewidth=2.0, linestyle='--', alpha=0.85)
    cbar.ax.axhline(y=cbar_hi, color='#00AA00', linewidth=2.0, linestyle='--', alpha=0.85)
    cbar.ax.text(1.35, iv_lo, f'↓{iv_lo*100:.0f}%', fontsize=8, color='#00AA00',
                fontweight='bold', va='center')
    cbar.ax.text(1.35, iv_hi, f'↑{iv_hi*100:.0f}%', fontsize=8, color='#00AA00',
                fontweight='bold', va='center')

    # 图例
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch
    legend_elements = [
        Patch(facecolor='#00AA00', alpha=0.25, edgecolor='#00AA00',
             linestyle='--', label=f'IV安全范围 ({iv_lo*100:.0f}%-{iv_hi*100:.0f}%)'),
        Line2D([0], [0], color='blue', linestyle='--', linewidth=1.5,
               label='ATM (现价)'),
    ]
    if bumps:
        legend_elements += [
            Line2D([0], [0], marker='*', color='w', markerfacecolor='#FF0000',
                   markeredgecolor='#FFFF00', markersize=16,
                   label='★ IV偏高 → 做空IV套利'),
            Line2D([0], [0], marker='v', color='w', markerfacecolor='#0044FF',
                   markeredgecolor='#00CCFF', markersize=14,
                   label='▼ IV偏低 → 做多IV'),
        ]
    ax.legend(handles=legend_elements, loc='upper right', fontsize=10,
             framealpha=0.95, edgecolor='gray', fancybox=True,
             shadow=True)

    plt.tight_layout()

    # 水印
    fig.text(
        0.99, 0.005,
        "Claude Code · 波动率曲面策略",
        transform=fig.transFigure,
        fontsize=8, color='gray', alpha=0.5,
        ha='right', va='bottom',
    )

    # 保存到临时文件（高清）
    tmp_dir = tempfile.gettempdir()
    path = os.path.join(tmp_dir, f"iv_surface_{underlying}.png")
    fig.savefig(path, dpi=200, bbox_inches='tight', facecolor='white')
    plt.close(fig)

    return path


def generate_combined_chart(vol_data, signals):
    """
    生成所有标的的合并图表（一张大图，多个子图）。
    适合在飞书中发送单张图片。

    新增：每个子图标注安全范围 + 风险检测，标题汇总风险标的。

    返回: 图片路径 或 None
    """
    surfaces = vol_data.get('surfaces', {})
    metrics = vol_data.get('metrics', {})
    if not surfaces:
        return None

    # 收集 bump 信息
    bumps_by_underlying = {}
    for sig in (signals or []):
        if sig.get('signal_type') == 'C':
            u = sig['underlying']
            if u not in bumps_by_underlying:
                bumps_by_underlying[u] = []
            bumps_by_underlying[u].extend(sig.get('top_bumps', []))

    # === 风险分析：所有标的都做风险分析，不论是否有 bump ===
    risk_by_underlying = {}
    for u, surface in surfaces.items():
        risk_by_underlying[u] = analyze_surface_risk(u, surface, metrics.get(u))

    # 有风险 + 有 bump 的标的优先展示；只展示有 bump 或有风险的
    has_bumps = set(u for u in bumps_by_underlying if bumps_by_underlying[u])
    has_risk = set(u for u, r in risk_by_underlying.items() if r.get('has_risk'))

    # 目标标的：有 bump 的 + 有风险的（合并）
    target_underlyings = has_bumps | has_risk
    if not target_underlyings:
        print("  [图表] 无交易机会（bump）且无风险标的，跳过图表生成")
        return None

    # 只绘制数据充足的标的
    MIN_IV_POINTS = 10
    valid_underlyings = []
    for u in target_underlyings:
        surface = surfaces[u]
        exps = surface.get('expiries', {})
        if not exps:
            continue
        iv_count = 0
        for exp_data in exps.values():
            for sk_data in exp_data.get('strikes', {}).values():
                if sk_data.get('call_iv') is not None:
                    iv_count += 1
                if sk_data.get('put_iv') is not None:
                    iv_count += 1
        if iv_count >= MIN_IV_POINTS:
            valid_underlyings.append(u)
        else:
            print(f"  [图表] {u} 有效IV数据点仅{iv_count}个(<{MIN_IV_POINTS})，跳过绘图")

    if not valid_underlyings:
        print("  [图表] 无有效标的，跳过图表生成")
        return None

    n = len(valid_underlyings)
    cols = min(3, n)
    rows = (n + cols - 1) // cols

    fig, axes = plt.subplots(rows, cols, figsize=(7 * cols, 5.5 * rows))
    if n == 1:
        axes = np.array([axes])
    axes = axes.flatten() if hasattr(axes, 'flatten') else [axes]

    # 汇总风险信息
    risk_names = []
    for u in valid_underlyings:
        r = risk_by_underlying.get(u, {})
        if r.get('has_risk'):
            cfg = UNDERLYINGS.get(u, {})
            risk_names.append(cfg.get('name', u))

    for idx, underlying in enumerate(valid_underlyings):
        ax = axes[idx]
        surface = surfaces[underlying]
        bumps = bumps_by_underlying.get(underlying, [])
        risk = risk_by_underlying.get(underlying, {})
        _plot_single_subplot(ax, underlying, surface, bumps, risk=risk)

    # 隐藏多余子图
    for idx in range(n, len(axes)):
        axes[idx].set_visible(False)

    # 总标题（汇总风险标的）
    if risk_names:
        risk_str = '、'.join(risk_names)
        suptitle = f"!!! 波动率曲面 — {risk_str} 存在风险  {vol_data.get('date', '')}"
        suptitle_color = '#CC0000'
    else:
        suptitle = f"OK 波动率曲面交易机会  {vol_data.get('date', '')}  ★=IV偏高做空  ▼=IV偏低做多"
        suptitle_color = '#1A6B00'
    plt.suptitle(suptitle, fontsize=14, fontweight='bold', y=1.02, color=suptitle_color)
    plt.tight_layout()

    # 水印
    fig.text(
        0.99, 0.005,
        "Claude Code · 波动率曲面策略",
        transform=fig.transFigure,
        fontsize=8, color='gray', alpha=0.5,
        ha='right', va='bottom',
    )

    output_dir = os.environ.get("CASE_OUT_DIR") or os.path.dirname(os.path.abspath(__file__))
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, "iv_surface_combined.png")
    fig.savefig(path, dpi=200, bbox_inches='tight', facecolor='white')
    plt.close(fig)

    return path


def _plot_single_subplot(ax, underlying, surface, bumps, risk=None):
    """在单个 subplot 上绘制 IV 热力图（含安全范围 + 风险标注）"""
    expiries = surface.get('expiries', {})
    sorted_exps = sorted(expiries.keys(), key=lambda e: expiries[e].get('T', 1))

    all_strikes = set()
    for exp in sorted_exps:
        all_strikes.update(expiries[exp].get('strikes', {}).keys())
    if not all_strikes:
        return
    sorted_strikes = sorted(all_strikes)
    strike_idx = {k: i for i, k in enumerate(sorted_strikes)}

    n_exps = len(sorted_exps)
    n_strikes = len(sorted_strikes)

    iv_matrix = np.full((n_exps, n_strikes), np.nan)
    for row, exp in enumerate(sorted_exps):
        strikes_data = expiries[exp].get('strikes', {})
        for strike, sd in strikes_data.items():
            if strike not in strike_idx:
                continue
            col = strike_idx[strike]
            civ = sd.get('call_iv')
            piv = sd.get('put_iv')
            if civ and piv:
                iv_matrix[row, col] = (civ + piv) / 2
            elif civ:
                iv_matrix[row, col] = civ
            elif piv:
                iv_matrix[row, col] = piv

    if np.all(np.isnan(iv_matrix)):
        return

    cfg = UNDERLYINGS.get(underlying, {})
    name = cfg.get('name', underlying)
    spot = surface.get('spot')

    # 风险分析
    if risk is None:
        risk = analyze_surface_risk(underlying, surface)

    im = ax.imshow(iv_matrix, aspect='auto', cmap='RdYlGn_r', interpolation='nearest')

    # 动态格式化：小数行权价（ETF 期权）保留足够位数
    if sorted_strikes:
        max_k = max(sorted_strikes)
        min_k = min(sorted_strikes)
        if max_k < 10:
            strike_fmt = lambda k: f"{k:.2f}"
        elif max_k < 100:
            strike_fmt = lambda k: f"{k:.1f}"
        else:
            strike_fmt = lambda k: f"{k:.0f}"
    else:
        strike_fmt = lambda k: f"{k:.0f}"

    # 简化标签
    exp_labels = [exp if len(exp) <= 7 else exp[:7] for exp in sorted_exps]
    ax.set_xticks(range(n_strikes))
    ax.set_xticklabels([strike_fmt(k) for k in sorted_strikes], rotation=45, ha='right', fontsize=6)
    ax.set_yticks(range(n_exps))
    ax.set_yticklabels(exp_labels, fontsize=7)

    # ---- 标题（含风险警告）----
    iv_lo, iv_hi = risk.get('iv_range', (0.10, 0.50))
    title = f"{name}({underlying})"
    if spot:
        spot_s = f"{spot:.2f}" if spot < 100 else f"{spot:.0f}"
        title += f" spot={spot_s}"
    if risk.get('has_risk'):
        risk_icon = '[!!]' if risk['risk_level'] == 'high' else '[!]'
        title = f"{risk_icon} 【风险】{title}"
        title_color = '#CC0000' if risk['risk_level'] == 'high' else '#E67E00'
    else:
        title = f"OK {title}"
        title_color = '#1A6B00'
    ax.set_title(title, fontsize=10, fontweight='bold', color=title_color)

    # ---- 安全范围标注框（右上角）----
    safe_text = f"安全: {iv_lo*100:.0f}-{iv_hi*100:.0f}%"
    atm_iv = risk.get('atm_iv')
    if atm_iv is not None:
        safe_text += f" | ATM={atm_iv*100:.0f}%"
    safe_bg = '#FFEEEE' if risk.get('has_risk') else '#F0F8E8'
    safe_edge = '#CC0000' if risk.get('has_risk') else '#7CAA60'
    ax.text(0.98, 0.02, safe_text, transform=ax.transAxes,
            fontsize=6, verticalalignment='bottom', horizontalalignment='right',
            bbox=dict(boxstyle='round,pad=0.2', facecolor=safe_bg,
                     edgecolor=safe_edge, alpha=0.88, linewidth=1.0))

    # ---- 风险原因标注（左上角）----
    if risk.get('risk_reasons'):
        # 取第一条风险原因（最重要的）
        reason_short = risk['risk_reasons'][0][:50]
        ax.text(0.02, 0.02, f"! {reason_short}", transform=ax.transAxes,
                fontsize=6, verticalalignment='bottom', color='#CC0000',
                bbox=dict(boxstyle='round,pad=0.2', facecolor='#FFEEEE',
                         edgecolor='#CC0000', alpha=0.88, linewidth=1.0))

    # 格子数值（越界值加粗）
    for row in range(n_exps):
        for col in range(n_strikes):
            val = iv_matrix[row, col]
            if np.isnan(val):
                continue
            fw = 'bold' if (val < iv_lo or val > iv_hi) else 'normal'
            ax.text(col, row, f"{val*100:.0f}",
                   ha='center', va='center', fontsize=6,
                   color='white' if val > np.nanmedian(iv_matrix) else 'black',
                   fontweight=fw)

    # ATM 线
    if spot:
        nearest_strike = min(sorted_strikes, key=lambda k: abs(k - spot))
        nearest_col = strike_idx[nearest_strike]
        ax.axvline(x=nearest_col, color='blue', linestyle='--', linewidth=1, alpha=0.6)

    # bump 标记（大标记 + 光晕 + 箭头标注）
    if bumps:
        exp_to_row = {exp: i for i, exp in enumerate(sorted_exps)}
        for b in bumps:
            strike = b.get('strike')
            exp = b.get('exp', '')
            direction = b.get('direction', 'up')
            if strike not in strike_idx or exp not in exp_to_row:
                continue
            col = strike_idx[strike]
            row = exp_to_row[exp]

            if direction == 'up':
                # IV 偏高 → 红色大星号 + 外圈光晕
                ax.plot(col, row, marker='*', markersize=22,
                       color='#FF0000', markeredgecolor='#FFFF00',
                       markeredgewidth=1.8, zorder=10, alpha=0.95)
                circle = plt.Circle((col, row), radius=0.45,
                                    fill=False, color='#FF0000',
                                    linewidth=2.0, alpha=0.6, zorder=9)
                ax.add_patch(circle)
            else:
                # IV 偏低 → 蓝色大三角 + 外圈光晕
                ax.plot(col, row, marker='v', markersize=18,
                       color='#0044FF', markeredgecolor='#00CCFF',
                       markeredgewidth=1.8, zorder=10, alpha=0.95)
                circle = plt.Circle((col, row), radius=0.45,
                                    fill=False, color='#0044FF',
                                    linewidth=2.0, alpha=0.6, zorder=9)
                ax.add_patch(circle)

            # 偏离值标注
            diff_val = b.get('diff', 0)
            arrow_color = '#FF0000' if direction == 'up' else '#0044FF'
            ax.annotate(f"{diff_val:+.1f}",
                       xy=(col, row), xytext=(col + 0.4, row - 0.35),
                       fontsize=7, color=arrow_color, fontweight='bold',
                       bbox=dict(boxstyle='round,pad=0.2', facecolor='white',
                                edgecolor=arrow_color, alpha=0.9, linewidth=1.2),
                       arrowprops=dict(arrowstyle='->', color=arrow_color,
                                      lw=1.2, connectionstyle='arc3,rad=0.2'))


# ================================================================
# 风险摘要（供 runner 调用）
# ================================================================
def get_risk_summary(vol_data):
    """
    分析所有标的的曲面风险状态，返回摘要文本（用于飞书卡片描述）。

    返回: (has_any_risk: bool, summary_text: str)
    """
    surfaces = vol_data.get('surfaces', {})
    metrics = vol_data.get('metrics', {})
    if not surfaces:
        return False, ''

    risk_results = {}
    for u, surface in surfaces.items():
        risk_results[u] = analyze_surface_risk(u, surface, metrics.get(u))

    risky = [(u, r) for u, r in risk_results.items() if r.get('has_risk')]
    if not risky:
        return False, ''

    lines = ['!!! **风险提示**:', '']
    for u, r in risky:
        cfg = UNDERLYINGS.get(u, {})
        name = cfg.get('name', u)
        level = r.get('risk_level', 'medium')
        icon = '[RED]' if level == 'high' else '[YEL]'
        lines.append(f"{icon} **{name}**({u}):")
        for reason in r.get('risk_reasons', []):
            lines.append(f"  · {reason}")
        lines.append('')

    lines.append('---')
    lines.append('**安全范围参考**: 各标的 IV 历史正常区间（见下图绿色区域），超出此区间需关注风险。')

    return True, '\n'.join(lines)
