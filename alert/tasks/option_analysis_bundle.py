#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期权分析任务包（option_analysis_bundle）—— 2026-12-01 新建

背景（大佬 2026-12-01）：
  「你这个起波动率、微笑，这个还有刚才这几个图都放在期权分析的任务里边」

把原先散落在多个入口的期权图，收进一个「期权分析任务」统一产出：

  1. 波动率微笑（5 宽基）        alert/tasks/smile_chart.py
  2. 期权风险判断汇总卡片        calc/option_risk_card.py
  3. RND 风险中性密度多子图      cli.py rnd（逐指数，含 IV 微笑拟合）
  4. 仓位分布（持仓/成交×行权价）cli.py oi-position（5 标的）

产出统一落在 outputs/ 下，文件名带日期前缀，供日报/推送直接取用：
    <date>_smile.png
    <date>_risk_card.png
    <date>_rnd_<指数名>.png
    <date>_pos_<代码>.png
    <date>_manifest.json    ← 本次产出清单（成功/失败/耗时），供下游判断

原则：
  · 算法一律走库（不在这里复制任何 IV/GEX/RND 计算）
  · 任一步失败不影响其它步骤，最后按清单汇报
  · 0 token：纯 Python + matplotlib

用法：
  python3 alert/tasks/option_analysis_bundle.py                # 今天，只出图
  python3 alert/tasks/option_analysis_bundle.py --date 20261130
  python3 alert/tasks/option_analysis_bundle.py --push          # 出图 + 微笑图推飞书
  python3 alert/tasks/option_analysis_bundle.py --skip rnd,pos  # 跳过指定步骤
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import time

# ==================== 项目路径引导 ====================
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
for _sub in (_ROOT, os.path.join(_ROOT, 'calc'), os.path.join(_ROOT, 'calc', 'cn'),
             os.path.join(_ROOT, 'config'), os.path.join(_ROOT, 'alert'),
             os.path.join(_ROOT, 'alert', 'notifier')):
    if _sub not in sys.path:
        sys.path.insert(0, _sub)

try:
    from calc.db.store import outputs_dir as _outputs_dir
    OUT_DIR = _outputs_dir()
except Exception:                                     # noqa: BLE001
    OUT_DIR = os.path.join(_ROOT, 'outputs')

# RND / 仓位统一 5 宽基（不含上证50）
RND_TARGETS = [('沪深300', '510300'), ('中证500', '510500'), ('中证1000', 'MO'),
               ('创业板指', '159915'), ('科创50', '588000')]
POS_CODES = '510300,510500,MO,159915,588000'


def _run(name, cmd, timeout=1800):
    """跑一个子步骤，返回 (ok, 耗时秒, 末尾日志)。"""
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=_ROOT, capture_output=True, text=True, timeout=timeout)
        ok = p.returncode == 0
        tail = '\n'.join([l for l in (p.stdout + p.stderr).splitlines()
                          if 'findfont' not in l][-6:])
    except subprocess.TimeoutExpired:
        ok, tail = False, 'timeout %ss' % timeout
    except Exception as exc:                            # noqa: BLE001
        ok, tail = False, 'error: %s' % exc
    dt = round(time.time() - t0, 1)
    print('[%s] %s (%.1fs)' % ('OK' if ok else 'FAIL', name, dt))
    if tail:
        print('   ' + tail.replace('\n', '\n   '))
    return ok, dt, tail


def main(argv=None):
    ap = argparse.ArgumentParser(description='期权分析任务包：微笑 + 风险卡 + RND + 仓位')
    ap.add_argument('--date', default='', help='YYYYMMDD，默认今天')
    ap.add_argument('--push', action='store_true', help='微笑图推飞书群')
    ap.add_argument('--skip', default='', help='跳过的步骤，逗号分隔：smile,card,rnd,pos')
    ap.add_argument('--out-dir', default=None)
    args = ap.parse_args(argv)

    date8 = (args.date or datetime.date.today().strftime('%Y%m%d')).replace('-', '')
    out_dir = args.out_dir or OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    skip = {s.strip() for s in args.skip.split(',') if s.strip()}

    py = sys.executable
    manifest = {'date': date8, 'out_dir': out_dir,
                'started': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'steps': {}}

    # 1) 波动率微笑（5 宽基）
    if 'smile' not in skip:
        cmd = [py, os.path.join('alert', 'tasks', 'smile_chart.py'), '--date', date8]
        if args.push:
            cmd.append('--push')
        manifest['steps']['smile'] = _run('smile', cmd)
        manifest['smile_png'] = os.path.join(out_dir, '%s_smile.png' % date8)

    # 2) 期权风险判断汇总卡片
    if 'card' not in skip:
        card = os.path.join(out_dir, '%s_risk_card.png' % date8)
        manifest['steps']['card'] = _run(
            'risk-card', [py, os.path.join('calc', 'option_risk_card.py'),
                          '--out', card, '--end', '%s-%s-%s' % (date8[:4], date8[4:6], date8[6:])],
            timeout=2400)
        manifest['risk_card_png'] = card

    # 3) RND（逐指数，含 IV 微笑拟合 + 概率密度）
    if 'rnd' not in skip:
        # ⚠️ cli.py rnd 一次就出「5 宽基同图」（内部本来就是整组循环），
        #   不要按指数重复调用 —— 那样 5 张图内容完全一样，白跑 5 遍。
        sub = os.path.join(out_dir, 'rnd_%s' % date8)
        ok, dt, tail = _run('rnd',
                            [py, 'cli.py', 'rnd', '--date', date8,
                             '--output-dir', sub, '--position', ''],
                            timeout=1200)
        src = os.path.join(sub, '%s_option_pdf.png' % date8)
        dst = os.path.join(out_dir, '%s_rnd.png' % date8)
        if ok and os.path.exists(src):
            try:
                os.replace(src, dst)
            except Exception:                           # noqa: BLE001
                pass
        elif ok:
            dst = src
        manifest['steps']['rnd'] = (ok, dt, tail)
        manifest['rnd_png'] = dst

    # 4) 仓位分布（持仓/成交 × 行权价）
    if 'pos' not in skip:
        ok, dt, tail = _run('oi-position',
                            [py, 'cli.py', 'oi-position', '--codes', POS_CODES,
                             '--out-dir', out_dir, '--no-pdf'],
                            timeout=900)
        manifest['steps']['pos'] = (ok, dt, tail)

    manifest['finished'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    ok_n = sum(1 for v in manifest['steps'].values() if v[0])
    manifest['summary'] = '%d/%d ok' % (ok_n, len(manifest['steps']))
    mf = os.path.join(out_dir, '%s_manifest.json' % date8)
    with open(mf, 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, default=str)
    print('\n== 期权分析任务包 %s：%s ==' % (date8, manifest['summary']))
    print('产出目录: %s' % out_dir)
    print('清单: %s' % mf)
    return 0 if ok_n == len(manifest['steps']) else 1


if __name__ == '__main__':
    sys.exit(main())
