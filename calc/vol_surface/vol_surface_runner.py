#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
波动率曲面策略 — 独立执行脚本

由 crontab 在每交易日 19:00 触发：
  0 19 * * 1-5 /usr/bin/python3 /root/.coze/agents/7649998182050545974/workspace/vol_surface_runner.py >> /tmp/vol_surface.log 2>&1

职责：
  1. 初始化波动率曲面策略
  2. 获取全量期权数据（不依赖 main.py 的 DataCache）
  3. 检测 4 类信号（A/B/C/D）
  4. 生成报告文字 + 图表（有 bump 时）
  5. 通过飞书 webhook 发送
"""

import os
import sys
import time
import json
import requests
import subprocess
from datetime import datetime
from ..trading_day_check import is_trading_day

# 确保工作目录正确
if not os.environ.get("CASE_OUT_DIR"):  # 任务仓调用时不动 cwd，产物由 CASE_OUT_DIR 指定
    os.chdir(os.path.dirname(os.path.abspath(__file__)))

from .vol_surface_strategy import (
    init_vol_surface, format_signal_report, format_daily_report
)
from .vol_surface_data import fetch_all_vol_data

# ── 波动率曲面独立通知（与交易策略完全隔离） ──
# 凭据统一从 ~/.config/stock-dashboard/secrets.json 读取，缺失时跳过发送
_LIB = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "_lib"))
if not os.path.isdir(_LIB):  # 公开仓下没有任务仓的 _lib，跳过即可
    _LIB = ""
if _LIB not in sys.path:
    if _LIB:
    sys.path.insert(0, _LIB)
try:  # 由调用方注入（precious 的 case/_lib）；公开仓下退化为环境变量
    import app_secrets  # noqa: E402
except ImportError:  # pragma: no cover
    class _EnvSecrets:
        """feishu.webhook → FEISHU_WEBHOOK，tushare.token → TUSHARE_TOKEN。"""

        def get(self, key, default=None):
            import os
            return os.environ.get(str(key).replace(".", "_").upper(), default)

        def is_placeholder(self, v):
            return not bool(v)

    app_secrets = _EnvSecrets()

VOL_SURFACE_WEBHOOK = app_secrets.get("feishu.webhook", default="") or ""

# --no-send：只算不发送（本地验证用）
NO_SEND = False


def _vs_send(title, content, template='green'):
    """发送飞书卡片（仅用于波动率曲面，不走 notifier.py）
    template: 'green'(正常) / 'red'(风险) / 'orange'(警告)
    """
    if NO_SEND:
        print("    [no-send] 跳过飞书发送")
        return False
    if not VOL_SURFACE_WEBHOOK:
        print("    飞书 webhook 未配置，跳过发送")
        return False
    header = "【波动率曲面】"
    full_title = f"{header} {title}"
    source_tag = "\n---\n*消息来自于 coze.Claude*"
    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": full_title},
                "template": template,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "*报告来自于 coze.claude*"}},
                {"tag": "hr"},
                {"tag": "markdown", "content": content + source_tag}
            ],
        },
    }
    try:
        resp = requests.post(
            VOL_SURFACE_WEBHOOK,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        if resp.status_code == 200 and resp.json().get("code", resp.json().get("StatusCode")) == 0:
            print("    飞书通知发送成功")
            return True
        else:
            print(f"    飞书通知失败: {resp.text}")
    except Exception as e:
        print(f"    飞书通知异常: {e}")
    return False


def _vs_send_image(title, content, image_path, template='green'):
    """发送含图片的飞书卡片（先上传再发送）
    template: 'green'(正常) / 'red'(风险) / 'orange'(警告)
    """
    if NO_SEND:
        print("    [no-send] 跳过飞书图文发送")
        return False
    if not VOL_SURFACE_WEBHOOK:
        print("    飞书 webhook 未配置，跳过图文发送")
        return False
    image_key = _vs_upload_image(image_path)
    if not image_key:
        print("    图片上传失败，降级为纯文本")
        return _vs_send(title, content, template=template)

    header = "【波动率曲面】"
    full_title = f"{header} {title}"
    source_tag = "\n---\n*消息来自于 coze.Claude*"
    payload = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": full_title},
                "template": template,
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "*报告来自于 coze.claude*"}},
                {"tag": "hr"},
                {"tag": "markdown", "content": content + source_tag},
                {"tag": "hr"},
                {
                    "tag": "img",
                    "img_key": image_key,
                    "alt": {"tag": "plain_text", "content": "IV 曲面图"},
                },
            ],
        },
    }
    try:
        resp = requests.post(
            VOL_SURFACE_WEBHOOK,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=10,
        )
        if resp.status_code == 200 and resp.json().get("code", resp.json().get("StatusCode")) == 0:
            print("    飞书图文通知发送成功")
            return True
        else:
            print(f"    飞书图文通知失败: {resp.text}")
    except Exception as e:
        print(f"    飞书图文通知异常: {e}")
    return False


def _vs_upload_image(image_path):
    """通过 lark-cli 上传图片，返回 image_key
    注意: lark-cli (Node.js) 无法访问 /root/.coze/... 路径，
    需要先拷贝到 /tmp/ 再上传。
    """
    if not os.path.exists(image_path):
        print(f"    图片文件不存在: {image_path}")
        return None
    try:
        # lark-cli 无法访问 /root/.coze/... 路径，拷贝到 /tmp 上传
        upload_path = image_path
        if '/.coze/' in image_path:
            import shutil
            tmp_path = os.path.join('/tmp', os.path.basename(image_path))
            shutil.copy2(image_path, tmp_path)
            upload_path = tmp_path

        cmd = [
            "lark-cli", "im", "images", "create",
            "--as", "bot",
            "--data", json.dumps({"image_type": "message"}),
            "--file", f"image={upload_path}",
        ]
        # crontab 环境缺少 lark-cli 所需的配置目录环境变量，手动补全。
        # 优先用环境变量；否则在本机已知目录中挑一个存在的，不写死单一路径。
        env = os.environ.copy()
        config_dir = (os.environ.get("LARKSUITE_CLI_CONFIG_DIR")
                      or os.environ.get("LARKSUITE_CLI_DATA_DIR"))
        if not config_dir:
            for cand in ("/app/data/所有对话/主对话/.feishu_cli",
                         os.path.expanduser("~/.lark-cli")):
                if os.path.isdir(cand):
                    config_dir = cand
                    break
        if config_dir:
            env.setdefault("LARKSUITE_CLI_CONFIG_DIR", config_dir)
            env.setdefault("LARKSUITE_CLI_DATA_DIR", config_dir)
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
        if result.returncode == 0:
            data = json.loads(result.stdout)
            return data.get("data", {}).get("image_key")
        else:
            print(f"    lark-cli 返回错误({result.returncode}): {result.stderr.strip()}")
    except Exception as e:
        print(f"    图片上传异常: {e}")
        import traceback
        traceback.print_exc()
    return None


def _write_vol_state(vol_data, risk_state):
    """落结构化曲面风险状态，供数据层 producer 转录。

    这里只记录任务自己 ``analyze_surface_risk`` 已给出的判断，不重新算阈值。
    """
    obs = str(vol_data.get('date') or datetime.now().strftime('%Y-%m-%d'))[:10]
    out_dir = os.environ.get("CASE_OUT_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'outputs')
    os.makedirs(out_dir, exist_ok=True)
    payload = {
        'date': obs,
        'run_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'has_risk': any(bool(v.get('has_risk')) for v in risk_state.values()),
        'risk_count': sum(1 for v in risk_state.values() if v.get('has_risk')),
        'items': risk_state,
    }
    path = os.path.join(out_dir, '%s_vol_surface.json' % obs.replace('-', ''))
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"  [状态] 已写入: {path}")


def main(send=True):
    global NO_SEND
    NO_SEND = not send
    if not is_trading_day():
        print(f"📅 {datetime.now().strftime('%Y-%m-%d')} 非A股交易日，跳过")
        return 0

    print("=" * 60)
    print("波动率曲面策略 — 独立执行")
    print(f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    start = time.time()

    # 1. 初始化
    print("\n[初始化] 波动率曲面策略...")
    try:
        state = init_vol_surface()
        print("  ✓ 初始化完成")
    except Exception as e:
        print(f"  ✗ 初始化失败: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

    # 2. 获取数据（独立获取，不依赖 main.py 的 DataCache）
    print("\n[数据层] 获取期权波动率数据...")
    try:
        vol_data = fetch_all_vol_data()
        elapsed = time.time() - start
        print(f"  数据获取完成，耗时 {elapsed:.1f}秒")
    except Exception as e:
        print(f"  ✗ 数据获取失败: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

    if not vol_data.get('surfaces'):
        print("[波动率曲面] 无有效曲面数据，退出")
        _vs_send(
            "📡 波动率曲面",
            f"⚠️ {datetime.now().strftime('%Y-%m-%d %H:%M')} 无有效曲面数据（数据源异常或无期权数据）"
        )
        return

    n_surfaces = len(vol_data['surfaces'])
    print(f"  获取到 {n_surfaces} 个标的曲面")

    # 3. 检测信号
    print("\n[信号检测] 分析 4 类信号...")
    try:
        signals = state[0].analyze(vol_data)
    except Exception as e:
        print(f"  ✗ 信号检测失败: {e}")
        import traceback
        traceback.print_exc()
        signals = []

    new_signals = [s for s in signals if s.get('is_new')]
    print(f"  检测到 {len(signals)} 个信号（其中 {len(new_signals)} 个为新信号）")

    # 4. 生成报告（始终反映当前市场状态，不论是否已通知过）
    if signals:
        report = format_signal_report(signals, vol_data)
    else:
        report = format_daily_report(vol_data)

    if report:
        print("\n" + report)

    # 5. 生成图表（有 Signal C bumps 或有风险标的时）
    chart_path = None
    has_bumps = any(
        sig.get('signal_type') == 'C' and sig.get('top_bumps')
        for sig in signals
    )
    # 风险分析（不论是否有 bump 都做）
    has_risk = False
    risk_summary = ''
    risk_state = {}
    try:
        from vol_surface_chart import (
            generate_combined_chart, get_risk_summary, analyze_surface_risk,
        )
        from vol_surface_data import UNDERLYINGS
        has_risk, risk_summary = get_risk_summary(vol_data)
        # 逐标的复用任务自己的 analyze_surface_risk 判断，只做结构化转录
        metrics = vol_data.get('metrics') or {}
        for u, surface in (vol_data.get('surfaces') or {}).items():
            try:
                r = analyze_surface_risk(u, surface, metrics.get(u))
            except Exception:
                continue
            risk_state[u] = {
                'name': UNDERLYINGS.get(u, {}).get('name', u),
                'has_risk': bool(r.get('has_risk')),
                'risk_level': r.get('risk_level'),
                'risk_reasons': list(r.get('risk_reasons') or []),
                'atm_iv': r.get('atm_iv'),
                'term_direction': r.get('term_direction'),
            }
    except Exception as e:
        print(f"  [风险分析] 失败: {e}")

    if risk_state:
        try:
            _write_vol_state(vol_data, risk_state)
        except Exception as e:
            print(f"  [状态] 写入失败: {e}")

    if has_bumps or has_risk:
        try:
            chart_path = generate_combined_chart(vol_data, signals)
            if chart_path:
                print(f"\n[图表] 已生成: {chart_path}")
        except Exception as e:
            print(f"  [图表] 生成失败: {e}")
    else:
        print("  [图表] 无交易机会（bump）且无风险标的，跳过图表生成")

    # 6. 发送飞书通知（有「新」信号 或 有风险 时才发，避免重复推送）
    if new_signals or has_risk:
        reason_str = f"{len(new_signals)} 个新信号" if new_signals else ""
        if has_risk:
            reason_str = reason_str + " + " if reason_str else ""
            reason_str += "风险标的"
        print(f"\n[通知层] {reason_str}，发送飞书报告...")
        try:
            # 标题：有风险时用红色警告模板
            if has_risk:
                _vs_send("⚠️ 波动率曲面 — 存在风险", report, template='red')
            else:
                _vs_send("📡 波动率曲面日报", report)

            # 如果有图表，发送图表
            if chart_path and os.path.exists(chart_path):
                chart_content = "波动率曲面 IV 热力图\n"
                chart_content += "🟢 绿色区域 = IV安全范围（历史正常区间）\n"
                chart_content += "红色星号(★) = IV偏高，可考虑做空IV套利\n"
                chart_content += "蓝色三角(▼) = IV偏低，可考虑做多IV\n"
                chart_content += "蓝色虚线 = ATM(现价)位置\n"
                # 附加风险摘要
                if risk_summary:
                    chart_content += "\n" + risk_summary
                _vs_send_image(
                    "📡 波动率曲面图表" + (" ⚠️有风险" if has_risk else ""),
                    chart_content,
                    chart_path,
                    template='red' if has_risk else 'green'
                )
                print("  ✓ 报告+图表已发送")
            else:
                print("  ✓ 报告已发送（无图表）")
        except Exception as e:
            print(f"  ✗ 发送失败: {e}")
            import traceback
            traceback.print_exc()
    elif signals:
        print(f"\n[通知层] 有 {len(signals)} 个信号但今日均已推送过，跳过通知（报告已打印到日志）")
    else:
        print("\n[通知层] 无信号，跳过发送")

    # 7. 周五输出周报
    now = datetime.now()
    if now.weekday() == 4:  # Friday
        try:
            summary = state[0].weekly_summary()
            if summary:
                print("\n" + summary)
                _vs_send("📡 波动率曲面周报", summary)
        except Exception as e:
            print(f"  周报生成失败: {e}")

    total_elapsed = time.time() - start
    print(f"\n[完成] 总耗时 {total_elapsed:.1f}秒")


if __name__ == '__main__':
    import argparse
    _p = argparse.ArgumentParser()
    _p.add_argument("--no-send", action="store_true",
                    help="只计算并落状态，不发飞书（验证用）")
    _a = _p.parse_args()
    sys.exit(main(send=not _a.no_send) or 0)
