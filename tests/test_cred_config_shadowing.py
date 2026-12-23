# -*- coding: utf-8 -*-
"""凭证引导回归：DATAHUB_ROOT 下同名 config 命名空间包不得遮蔽仓库 config 包。"""
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_SCRIPT = r'''
import importlib.util
import os
import sys

shadow, target, attr = sys.argv[1:4]
sys.path.insert(0, shadow)
import config
assert getattr(config, '__file__', None) is None, '预期先导入外部命名空间 config'

spec = importlib.util.spec_from_file_location('_shadow_test_mod', target)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
assert hasattr(mod, attr), f'missing {attr}'
cfg_file = os.path.realpath(sys.modules['config'].__file__)
expect = os.path.realpath(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(target))), 'config', '__init__.py'))
assert cfg_file == expect, (cfg_file, expect)
print('OK', cfg_file)
'''


def _run(tmp_path, relpath, attr):
    shadow = tmp_path / 'shadow'
    (shadow / 'config').mkdir(parents=True)
    target = os.path.join(REPO, relpath)
    env = os.environ.copy()
    env.pop('PYTHONPATH', None)
    p = subprocess.run(
        [sys.executable, '-c', _SCRIPT, str(shadow), target, attr],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=60,
    )
    assert p.returncode == 0, p.stdout + p.stderr


def test_feishu_push_survives_config_namespace_shadow(tmp_path):
    _run(tmp_path, 'alert/notifier/feishu_push.py', 'push_card_to_feishu')


def test_email_sender_survives_config_namespace_shadow(tmp_path):
    _run(tmp_path, 'alert/notifier/email_sender.py', 'send_email')
