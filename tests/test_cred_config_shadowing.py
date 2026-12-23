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


def test_notifier_via_symlink_prefers_repo_config(tmp_path):
    """DATAHUB_ROOT/options -> options_utility 软链：向上查找不得停在外层空 config/。"""
    import importlib.util
    target = os.path.join(REPO, 'alert/notifier/feishu_push.py')
    outer = tmp_path / 'hub'
    (outer / 'config').mkdir(parents=True)
    (outer / 'options').symlink_to(REPO, target_is_directory=True)
    link_target = str(outer / 'options/alert/notifier/feishu_push.py')
    script = r'''
import importlib.util, os, sys
target = sys.argv[1]
spec = importlib.util.spec_from_file_location('_symlink_test_mod', target)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
assert hasattr(mod, 'push_card_to_feishu')
cfg = os.path.realpath(sys.modules['config'].__file__)
expect = os.path.realpath(sys.argv[2])
assert cfg == expect, (cfg, expect)
print('OK', cfg)
'''
    env = os.environ.copy(); env.pop('PYTHONPATH', None)
    p = subprocess.run([sys.executable, '-c', script, link_target,
                        os.path.join(REPO, 'config', '__init__.py')],
                       cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr


def test_notify_init_prefers_repo_config_under_shadow(tmp_path):
    shadow = tmp_path / 'shadow'
    (shadow / 'config').mkdir(parents=True)
    target = os.path.join(REPO, 'alert/notifier/notify_init.py')
    script = r'''
import importlib.util, os, sys
shadow, target = sys.argv[1:3]
sys.path.insert(0, shadow)
import config
assert getattr(config, '__file__', None) is None, '预期先导入外部命名空间 config'
spec = importlib.util.spec_from_file_location('_notify_init_test_mod', target)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod._profile_inputs()
cfg = os.path.realpath(sys.modules['config'].__file__)
expect = os.path.realpath(sys.argv[3])
assert cfg == expect, (cfg, expect)
print('OK', cfg)
'''
    env = os.environ.copy(); env.pop('PYTHONPATH', None)
    p = subprocess.run([sys.executable, '-c', script, str(shadow), target,
                        os.path.join(REPO, 'config', '__init__.py')],
                       cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr


CANONICAL_FILES = [
    'topbottom_v2.py',
    'topbottom_src.py',
    'alert/tasks/topbottom.py',
    'alert/tasks/bottom_redline.py',
    'alert/tasks/derivative_sentiment.py',
    'deriv_v2.py',
    'deriv_src.py',
    'alert/notifier/notify_init.py',
]


def test_all_legacy_entries_use_canonical_config_credentials():
    import re
    bare = re.compile(r'^\s*from\s+credentials\s+import\b', re.M)
    for rel in CANONICAL_FILES:
        src = open(os.path.join(REPO, rel), encoding='utf-8').read()
        assert 'from config.credentials import' in src, rel
        assert not bare.search(src), f'{rel} 仍在使用裸 from credentials import'
        assert 'realpath(__file__)' in src, f'{rel} 未做 realpath 引导'
        assert "'credentials.py'" in src or '"credentials.py"' in src, rel
