#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backfill_chain.py — chain_daily 回填器（data_hub.data_readiness 的 backfiller 入口）

为什么需要这层转接
------------------
`data_readiness._defer_cmd()` 拼出的后台命令形如：

    cd <options> && python <脚本路径> <args> && <resume_cmd>

只支持「脚本路径」形式；而 `data_hub.collectors.misc.option_chain_db` 是包内
模块（内部大量相对 import），直接按脚本路径执行会 `ImportError:
attempted relative import with no known parent package`，必须 `python -m` 才能跑。

这层转接只做一件事：把「脚本路径 + 参数」翻译成「-m 模块 + 参数」，
cwd 切回仓库根。这样 data_readiness 不必为单个回填器开特例。

用法（由 data_readiness 调用，不建议手写）：
    python3 options/alert/backfill_chain.py --daily
    python3 options/alert/backfill_chain.py --daily --workers 5
"""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))   # dataHub_三级体系

MODULE = 'data_hub.collectors.misc.option_chain_db'


def main() -> int:
    args = sys.argv[1:] or ['--daily']
    if '--workers' not in args:
        args += ['--workers', os.environ.get('OPTION_CHAIN_WORKERS', '5')]
    cmd = [sys.executable, '-u', '-m', MODULE] + args
    print('[backfill_chain] cwd=%s' % ROOT)
    print('[backfill_chain] %s' % ' '.join(cmd))
    sys.stdout.flush()
    return subprocess.call(cmd, cwd=ROOT)


if __name__ == '__main__':
    sys.exit(main())
