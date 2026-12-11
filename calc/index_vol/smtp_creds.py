"""SMTP 凭据读取：优先环境变量，其次 ~/.config/stock-dashboard/secrets.json。

代码里不保存任何明文密码。部署前请把密码写入凭据文件：

    {
      "smtp": {"user": "xxx@163.com", "pass": "********"}
    }

或设置环境变量 VOL_SMTP_PASS / VOL_SMTP_USER。
"""

import json
import os

_SECRETS = os.path.expanduser("~/.config/stock-dashboard/secrets.json")


def _from_secrets(key):
    try:
        with open(_SECRETS, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        return None
    for section in ("smtp", "email", "vol_smtp"):
        node = cfg.get(section)
        if isinstance(node, dict) and node.get(key):
            return node[key]
    return cfg.get("smtp_" + key)


def _get(key, env):
    v = os.environ.get(env)
    if v:
        return v
    v = _from_secrets(key)
    if v:
        return v
    raise RuntimeError(
        "缺少 %s：请设置环境变量 %s，或写入 %s 的 smtp.%s" % (key, env, _SECRETS, key)
    )


def smtp_pass():
    return _get("pass", "VOL_SMTP_PASS")


def smtp_user(default=None):
    v = os.environ.get("VOL_SMTP_USER") or _from_secrets("user") or default
    return v
