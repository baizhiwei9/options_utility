#!/usr/bin/env python3
"""
期货基差盘中极值监控
- 每30分钟运行一次
- 检查基差是否处于历史20%以下或80%以上分位
- 触发极值时发邮件告警（同合约当日只告警一次）
- 纯Python，零token
"""
import os as _cred_os, sys as _cred_sys
_cd = _cred_os.path.dirname(_cred_os.path.realpath(__file__))
while _cd != _cred_os.path.dirname(_cd) and not _cred_os.path.isfile(_cred_os.path.join(_cd, 'config', 'credentials.py')):
    _cd = _cred_os.path.dirname(_cd)
_cred_cfg = _cred_os.path.join(_cd, 'config')
# 仓库根目录入 sys.path，且清掉被外部同名 config 目录（如 DataHub 的命名空间包）遮蔽的缓存
if _cd not in _cred_sys.path:
    _cred_sys.path.insert(0, _cd)
_cfg_mod = _cred_sys.modules.get('config')
if _cfg_mod is not None:
    _cfg_file = getattr(_cfg_mod, '__file__', None)
    _want_cfg = _cred_os.path.realpath(_cred_os.path.join(_cred_cfg, '__init__.py'))
    if not _cfg_file or _cred_os.path.realpath(_cfg_file) != _want_cfg:
        _cred_sys.modules.pop('config', None)
        _cred_sys.modules.pop('config.credentials', None)
from config.credentials import (TS_TOKEN, FEISHU_CHAT_ID, FEISHU_PRIVATE_USER_ID, EMAIL_FROM_ADDR, EMAIL_FROM_PASS, EMAIL_TO_ADDR, AGENT_EMAIL)


import os
import sys
import json
import signal
import threading
import time
import config.opt_store as _store
import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)

from calc.basis import (
    BASIS_TARGETS, get_basis_daily, check_basis_extreme,
    LOW_PERCENTILE, HIGH_PERCENTILE
)
from calc.trading_day import check_trading_day as is_trading_day

# 统一邮件出口（标题自动带「｜扣子·来源」后缀）
from alert.notifier.email_sender import send_email  # noqa: E402
from alert.trigger import trigger  # noqa: E402

# 判定内核统一走 alert 引擎：阈值、级别、口径文案全部来自 alert/rules.py
from alert.engine import judge_all  # noqa: E402
from alert.rules import BASIS_INTRADAY_RULES  # noqa: E402

OUTPUT_DIR = os.path.join(PROJECT_DIR, 'outputs')
ALERTED_FILE = os.path.join(OUTPUT_DIR, 'basis_alerted.json')
os.makedirs(OUTPUT_DIR, exist_ok=True)

# 监控品种
MONITOR_SYMBOLS = ['IF', 'IC', 'IM']

# ========== 硬预算 ==========
# health_run 外层 300s 会整组 SIGKILL（rc=124），内部必须先收尾。
# 2026-12-11 10:55 实测：data_hub 选源时 Tushare 探活 SSL 握手可卡数十秒，
# 再叠加 akshare 指数日线 60s×重试，单轮轻松超过 300s。
# 这里按 VIX 采样同款做法：单品种取数放 daemon 线程限时，超时只跳过本品种，
# 下一档（盘中每 30 分钟）自动重试；整轮 SIGALRM 兜底优雅退出。
_PROC_T0 = time.time()
MAX_RUNTIME_SEC = int(os.environ.get('BASIS_MAX_RUNTIME', '240'))
_BUDGET_RESERVE_SEC = 40.0   # 留给收尾（写告警状态 / 推送）
_SYMBOL_MAX_SEC = 90.0       # 单品种上限：探活 + 指数日线一次 60s stall 仍能兜住
_SYMBOL_MIN_SEC = 8.0        # 后面每个品种至少留这么多，别被第一个吃光


class _BudgetExit(BaseException):
    """SIGALRM 硬预算到点，走优雅收尾。

    继承 BaseException：信号可能在 `_call_with_budget` 等待或品种循环的
    `except Exception` 里触发，不能被普通异常分支吞掉当「取数失败」。
    """


def _on_alarm(signum, frame):   # noqa: ARG001
    raise _BudgetExit()


def _call_with_budget(fn, timeout, default=None, label=''):
    """限时执行 fn；超时返回 default，后台 daemon 线程随进程一起收掉。

    例外照常抛出（由调用方按原逻辑处理），只有「超时」被吞成 default。
    """
    if timeout <= 0:
        return default
    box = {}
    done = threading.Event()

    def _run():
        try:
            box['value'] = fn()
        except BaseException as exc:   # noqa: BLE001
            box['error'] = exc
        finally:
            done.set()

    threading.Thread(target=_run, daemon=True).start()
    if not done.wait(timeout):
        print(f'  [预算] {label} 超过 {timeout:.0f}s 未返回，本轮跳过（下一档自动重试）')
        return default
    if 'error' in box:
        raise box['error']
    return box.get('value')


def _per_symbol_timeout(remaining, symbols_left):
    """下一个品种的取数预算（秒）；<=0 表示本轮已无预算。

    按「剩余预算 / 剩余品种」动态分配，避免前两个品种各吃满
    _SYMBOL_MAX_SEC 后把最后一个饿到只剩几秒（正常取数 60~70s 会被截断）。
    单品种保底 _SYMBOL_MIN_SEC、封顶 _SYMBOL_MAX_SEC；剩余不足保底时
    直接给剩下的全部预算。
    """
    if remaining <= 0 or symbols_left <= 0:
        return 0.0
    share = remaining / float(symbols_left)
    return min(_SYMBOL_MAX_SEC, max(min(_SYMBOL_MIN_SEC, remaining), share))

# 邮件配置（163 SMTP）
EMAIL_CONFIG = {
    'smtp_host': 'smtp.163.com',
    'smtp_port': 465,
    'from_addr': EMAIL_FROM_ADDR,
    'from_pass': EMAIL_FROM_PASS,
    'from_name': '期权风险监控',
    'to_addr': EMAIL_TO_ADDR,
}


def load_alerted(today_str):
    """加载今日已告警记录。2026-11-10 起存 data/options.db 的 state_store。"""
    try:
        data = _store.load_state('basis_intraday', 'alerted', {})
        return data.get(today_str, {})
    except Exception:
        return {}


def save_alerted(today_str, alerted):
    """保存告警记录。"""
    try:
        data = _store.load_state('basis_intraday', 'alerted', {})
        data[today_str] = alerted
        _store.save_state('basis_intraday', 'alerted', data)
    except Exception as e:
        print(f'  [WARN] 保存告警记录失败: {e}')


def send_email_alert(alerts, today_str, run_time_str):
    """发送邮件告警"""
    if not alerts:
        return
    
    html = """
    <html><body style="font-family: -apple-system, 'PingFang SC', sans-serif; margin: 20px;">
    <div style="background: #fff3f3; border-left: 4px solid #e53935; padding: 15px; margin-bottom: 20px;">
        <h2 style="margin: 0 0 5px 0; color: #c62828;">🚨 期货基差极值告警</h2>
        <p style="margin: 0; color: #666; font-size: 13px;">{date} {time} · 基差处于历史极值区间</p>
    </div>
    
    <table style="width: 100%; border-collapse: collapse; font-size: 14px;">
    <thead>
    <tr style="background: #f5f5f5;">
        <th style="padding: 10px; text-align: left; border-bottom: 2px solid #ddd;">品种</th>
        <th style="padding: 10px; text-align: right; border-bottom: 2px solid #ddd;">基差点</th>
        <th style="padding: 10px; text-align: right; border-bottom: 2px solid #ddd;">历史分位</th>
        <th style="padding: 10px; text-align: center; border-bottom: 2px solid #ddd;">方向</th>
        <th style="padding: 10px; text-align: right; border-bottom: 2px solid #ddd;">20%分位</th>
        <th style="padding: 10px; text-align: right; border-bottom: 2px solid #ddd;">80%分位</th>
        <th style="padding: 10px; text-align: right; border-bottom: 2px solid #ddd;">历史天数</th>
    </tr>
    </thead>
    <tbody>
    """.format(date=today_str, time=run_time_str)
    
    for a in alerts:
        bg = '#ffebee' if a['extreme_dir'] == 'low' else '#e8f5e9'
        dir_label = '📉 偏低' if a['extreme_dir'] == 'low' else '📈 偏高'
        dir_color = '#c62828' if a['extreme_dir'] == 'low' else '#2e7d32'
        html += f"""
        <tr style="background: {bg};">
            <td style="padding: 10px; border-bottom: 1px solid #eee;"><b>{a['symbol']}</b> {a['name']}</td>
            <td style="padding: 10px; text-align: right; border-bottom: 1px solid #eee;">{a['basis_abs']:.2f}</td>
            <td style="padding: 10px; text-align: right; border-bottom: 1px solid #eee;"><b>{a['percentile']:.0f}%</b></td>
            <td style="padding: 10px; text-align: center; border-bottom: 1px solid #eee; color: {dir_color}; font-weight: bold;">{dir_label}</td>
            <td style="padding: 10px; text-align: right; border-bottom: 1px solid #eee;">{a['low_th']:.2f}</td>
            <td style="padding: 10px; text-align: right; border-bottom: 1px solid #eee;">{a['high_th']:.2f}</td>
            <td style="padding: 10px; text-align: right; border-bottom: 1px solid #eee;">{a['days']}天</td>
        </tr>
        """
    
    html += """
    </tbody>
    </table>
    
    <p style="margin-top: 20px; background: #fff9c4; padding: 10px; border-radius: 4px; font-size: 13px;">
    <b>💡 说明：</b><br>
    • 基差 = 现货价 - 期货价（正基差=现货升水/期货贴水）<br>
    • 基差<b>偏高（80%分位以上）</b>：期货深度贴水，市场情绪偏谨慎<br>
    • 基差<b>偏低（20%分位以下）</b>：期货升水，市场情绪乐观<br>
    • 历史区间基于最近250个交易日绝对基差计算
    </p>
    
    <hr style="margin: 20px 0; border: none; border-top: 1px solid #eee;">
    <p style="color: #888; font-size: 12px;">
    告警阈值：绝对基差 ≤ 20%分位 或 ≥ 80%分位<br>
    监控频率：每30分钟检查一次（交易时段）<br>
    期权期货持仓量基差监控 · 纯Python零token
    </p>
    </div></body></html>
    """
    
    return trigger(
        f'🚨 期权期货持仓量基差监控 - 基差极值告警 {today_str} {run_time_str} - {len(alerts)}个品种触发',
        html=html,
        source='基差极值告警',
        from_name=EMAIL_CONFIG['from_name'],
        to_addr=EMAIL_CONFIG['to_addr'],
        timeout=10,
    )['ok']


def evaluate(pctile, today):
    """用统一引擎判定基差分位极值。

    两条规则共用同一个分位序列（BASIS_INTRADAY_RULES）：

        基差分位 >= 80 → 🟡偏高（期货深度贴水，情绪偏谨慎）
        基差分位 <= 20 → 🟡偏低（期货升水，情绪偏乐观）

    与 calc/basis.py `check_basis_extreme` 的等价性：
        后者判「当前基差 ≤ 历史 20% 分位数值」，等价于
        「(arr < cur) / N ≤ 20%」，即分位 ≤ 20，与本引擎口径一致
        （仅边界等号与 np.percentile 插值方式有微小差别，不影响实盘触发）。
        改由引擎判定，是为了让阈值只存在于 alert/rules.py 一处，
        避免 basis.py 的 LOW/HIGH_PERCENTILE 与 rules.py 各说一套。

    返回 Summary 或 None（分位缺失时）。
    """
    if pctile is None:
        return None
    asof = today.strftime('%Y%m%d')
    return judge_all(BASIS_INTRADAY_RULES, {'basis_pct': [(asof, pctile)]}, today=today)


def _run_impl():
    """跑一轮盘中基差检查，返回进程退出码。

    0 = 正常（含「非交易日/非交易时段」这类合法跳过，以及部分品种成功）；
    2 = 本轮没有取到任何品种的数据（取数异常 / 全部被预算截断），
        health_run 要据此保留失败连败，不能记成成功。
    """
    now = datetime.datetime.now()
    today_str = now.strftime('%Y%m%d')
    run_time_str = now.strftime('%H:%M')

    # 交易日检查
    if not is_trading_day():
        print(f'[INFO] {today_str} 非交易日，跳过')
        return 0

    # 交易时段检查（09:30-15:00）
    hour_min = now.hour * 60 + now.minute
    if hour_min < 9*60 + 30 or hour_min > 15*60 + 15:
        print(f'[INFO] 当前 {run_time_str} 非交易时段，跳过')
        return 0

    print(f'=== 期货基差盘中监控 {today_str} {run_time_str} ===')
    print(f'告警阈值：基差 ≤ {LOW_PERCENTILE}%分位 或 ≥ {HIGH_PERCENTILE}%分位')
    
    alerted = load_alerted(today_str)
    new_alerts = []
    success_count = 0
    fail_reasons = []          # 本轮没取到数的品种及原因（收尾时打印）
    budget_truncated = False   # 是否被预算截断过（整轮硬预算 / 单品种跳过）

    # 取数截止线：给收尾（写状态 / 推送）留出预留时间
    _deadline = _PROC_T0 + max(MAX_RUNTIME_SEC - _BUDGET_RESERVE_SEC, 60)

    for _idx, sym in enumerate(MONITOR_SYMBOLS):
        cfg = BASIS_TARGETS[sym]
        name = cfg['name']
        print(f'\n检查 {sym} ({name})...')

        # 单品种限时取数：探活 / index_daily 卡住时只跳过本品种
        _to = _per_symbol_timeout(_deadline - time.time(),
                                  len(MONITOR_SYMBOLS) - _idx)
        if _to <= 0:
            print('  [预算] 本轮取数时间已用尽，跳过（下一档自动重试）')
            budget_truncated = True
            fail_reasons.append(f'{sym}: 预算耗尽')
            continue
        try:
            _res = _call_with_budget(lambda _s=sym: get_basis_daily(_s), _to,
                                     default=None, label=f'{sym} 基差取数')
        except _BudgetExit:
            # 整轮 SIGALRM 到点：不再发起新请求，但已取到的品种照常收尾
            # （写告警状态 / 推送），不能让中途中断把已有结果一起丢掉。
            print('  [预算] 整轮硬预算到点，停止后续品种（下一档自动重试）')
            budget_truncated = True
            fail_reasons.append(f'{sym}: 整轮硬预算耗尽')
            break
        except Exception as e:
            print(f'  [ERR] 数据获取异常: {e}')
            fail_reasons.append(f'{sym}: {e}')
            continue
        if _res is None:
            fail_reasons.append(f'{sym}: 取数超时/无返回')
            continue
        fut, spot, basis, source, error = _res

        if not basis:
            print(f'  [ERR] 无基差数据: {error}')
            fail_reasons.append(f'{sym}: 无基差数据({error})')
            continue
        
        success_count += 1
        
        # 取最新一天的基差
        latest_date = sorted(basis.keys())[-1]
        latest = basis[latest_date]
        current_basis_abs = latest['basis_abs']
        
        # 检查极值（用绝对基差计算分位）
        # 分位/阈值数值仍由 calc/basis.py 算，但「是否极值」改由统一引擎判定
        _extreme_old, _dir_old, pctile, low_th, high_th, days = check_basis_extreme(
            sym, current_basis_abs
        )
        summary = evaluate(pctile, now.date())
        fired = summary.fired if summary else []
        direction = None
        if fired:
            direction = 'high' if fired[0].rule.key.endswith('high') else 'low'

        print(f'  [{source}] 基差={current_basis_abs:.3f} | 分位={pctile}% | '
              f'阈值=[{low_th:.3f}, {high_th:.3f}] | {days}天')

        if not fired:
            print(f'  ✅ 正常区间')
            continue
        
        # 幂等：今日已告警过则跳过
        alert_key = f"{sym}_{direction}"
        if alert_key in alerted:
            print(f'  ⏭️  今日已告警({alerted[alert_key]["time"]})，跳过')
            continue
        
        alert = {
            'symbol': sym,
            'name': name,
            'basis_abs': current_basis_abs,
            'basis_pct': latest.get('basis_pct'),
            'percentile': pctile,
            'extreme_dir': direction,  # 'low' or 'high'
            'low_th': low_th,
            'high_th': high_th,
            'days': days,
            'latest_date': latest_date,
            'source': source,
        }
        new_alerts.append(alert)
        alerted[alert_key] = {
            'time': run_time_str,
            'direction': direction,
            'percentile': pctile,
        }
        
        dir_label = '📉偏低' if direction == 'low' else '📈偏高'
        print(f'  🚨 触发极值: {dir_label} | {fired[0].detail}')
    
    print(f'\n{"="*50}')
    print(f'数据获取: {success_count}/{len(MONITOR_SYMBOLS)} 品种成功')
    if fail_reasons:
        print(f'[WARN] 未完成品种: {"；".join(fail_reasons)}')
    print(f'新增告警: {len(new_alerts)} 个')

    # 一个品种都没取到：不是「静默跳过」，而是本轮失败。返回非 0 让
    # health_run 保留失败连败（rc=0 会被记成成功并把失败计数清零）。
    if success_count == 0:
        if budget_truncated:
            print('[ERR] 预算耗尽前未取到任何品种的数据')
        else:
            print('[ERR] 全部品种数据获取失败')
        return 2

    # 保存告警记录
    save_alerted(today_str, alerted)
    
    if new_alerts:
        # 发送邮件
        print(f'\n📧 发送邮件告警 ({len(new_alerts)}个品种)...')
        if send_email_alert(new_alerts, today_str, run_time_str):
            print(f'  ✅ 邮件已发送至 {EMAIL_CONFIG["to_addr"]}')
        else:
            print(f'  ❌ 邮件发送失败')
    else:
        print('  无触发，静默')
    return 0


def run():
    """入口：整轮硬预算兜底，超时优雅收尾并返回退出码。

    循环内的 SIGALRM 已在 _run_impl 里转成「停止后续品种」；这里兜的是
    收尾阶段（写状态 / 发邮件）被硬预算打断的情况——那同样属于「本轮
    没跑完」，返回 2，不能给 health_run 一个假的成功。
    """
    armed = False
    try:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.alarm(MAX_RUNTIME_SEC)
        armed = True
    except Exception:                                      # noqa: BLE001
        pass  # 非主线程 / 平台不支持时退化为纯 per-symbol 预算
    try:
        return _run_impl()
    except _BudgetExit:
        print(f'\n[预算] 已到 {MAX_RUNTIME_SEC}s 硬预算，提前收尾；'
              f'未完成品种下一档自动重试')
        return 2
    finally:
        if armed:
            try:
                signal.alarm(0)
            except Exception:                              # noqa: BLE001
                pass


if __name__ == '__main__':
    sys.exit(run())
