# -*- coding: utf-8 -*-
"""设备指纹头 Ual-Access-MarvisExt。

上游对话接口会依据这个下标判断请求是否来自受支持的客户端；形状对不上时
返回 403。

字段形状按官方客户端实际发出的请求对齐：

| 字段 | 取值 |
|---|---|
| `clientVersion` | agent 版本号 |
| `osVersion` | 本机操作系统版本 |
| `uskey` | base64 票据，每个请求新签 |
| `qimei36` | 36 位十六进制设备标识（设备级常量） |
| 可选字段 | `clientPlatform` / `clientPlatformVersion` / `subScene` |

`profile="client"` 时按上面这套形状构造（默认），`profile="legacy"` 保留旧形状。
生图链路固定走 legacy。

uskey 不是随机字节（见 `cap/uskey.py`）：它必须由 Beacon SDK 按
`(guid, busid, bus_info)` 现算。`uskey_mint=True` 且本机具备对应资产时走真票，
否则退回随机字节（上游会拒绝）。
"""
import base64
import json
import os
import sys
import uuid

from cap import uskey as uskey_cap

# 随机票告警只喊一次（否则每次请求都刷屏，日志会被淹掉）
_WARNED = {"random_uskey": False}

CLIENT_VERSION = "1.60.3300.765"
OS_VERSION = "Windows-10-10.0.26200"

# 官方客户端（MarvisAgent 1.60.3400.795）实测值
CLIENT_AGENT_VERSION = "1.60.3400.795"
CLIENT_OS_VERSION = "Windows-10-10.0.19045"
CLIENT_USKEY_BYTES = 393
LEGACY_USKEY_BYTES = 376

def _qimei36(config, ctx):
    """取真 QIMEI36。唯一存放位置是 config.json 的 marvis_qimei36（2026-12-01 收敛）。

    以前还会读 <data_dir>/qimei36.txt；那个文件已经废弃，启动时由
    cap/autoconfig.py 迁移进 config.json 并删掉，避免两个来源互相打脸。
    """
    return ((config or {}).get("marvis_qimei36") or "").strip()
    return v if len(v) == 36 else ""


class MarvisExtError(RuntimeError):
    """出票失败。以前会静默退回随机 uskey（请求必然 403 4100404，看着却像"风控认了本机"），
    现在直接抛出去，由 api 层转成 503 让用户看到「出票失败」。"""


def marvis_ext(guid, req_scene=1, task_type="user", profile=None,
               config=None, ctx=None, sub_scene=None,
               bus_info=None, openid="", login_type="6", nonce=None, qimei=None):
    """构造 Ual-Access-MarvisExt。紧凑 JSON，不能有空格（上游按原文字符串校验）。

    bus_info 给定时（对话链路），uskey 用 Beacon SDK 现算的真票；
    否则按旧形状随机（生图链路，上游不校验它）。
    """
    cfg = config or {}
    prof = (profile or cfg.get("marvis_ext_profile") or "client").lower()

    if prof == "legacy":
        return json.dumps({
            "osVersion": OS_VERSION,
            "guid": guid or "",
            "uskey": base64.b64encode(os.urandom(LEGACY_USKEY_BYTES)).decode(),
            "nonce": str(uuid.uuid4()),
            "reqScene": req_scene,
            "taskType": task_type,
            "clientVersion": CLIENT_VERSION,
            "isIoa": False,
        }, separators=(",", ":"))

    nbytes = int(cfg.get("marvis_uskey_bytes") or CLIENT_USKEY_BYTES)
    ext = {}
    # 账号级指纹优先；空则回退全局 config.json 的 marvis_qimei36
    q36 = (qimei or "").strip() or _qimei36(cfg, ctx)
    if q36:
        ext["qimei36"] = q36
    nonce = str(nonce or uuid.uuid4())
    ticket = ""
    if bus_info and cfg.get("uskey_mint", True):
        ticket = uskey_cap.mint(bus_info, guid=guid or "", openid=openid,
                                login_type=login_type, qimei=q36 or None)
        if not ticket:
            # 不再退回随机票：随机 uskey 必然被上游 403 4100404，用户只会看到「被风控」，
            # 实际是出票通道坏了。宁可明确失败。
            sys.stderr.write("[marvis_ext] 出票失败（backend=%s），不再用随机 uskey 兜底；"
                             "先看 cap/uskey.py 的 status() 排查通道\n"
                             % ((cfg.get("uskey_backend") or "auto"),))
            sys.stderr.flush()
            raise MarvisExtError("出票失败：uskey 通道没有返回票据（backend=%s）"
                                 % (cfg.get("uskey_backend") or "auto"))
    ext.update({
        "osVersion": cfg.get("marvis_os_version") or CLIENT_OS_VERSION,
        "guid": guid or "",
        "uskey": ticket or base64.b64encode(os.urandom(nbytes)).decode(),
        "nonce": nonce,
        "reqScene": req_scene,
        "taskType": task_type,
        "clientVersion": cfg.get("marvis_client_version") or CLIENT_AGENT_VERSION,
    })
    platform = cfg.get("marvis_client_platform")
    if platform:
        ext["clientPlatform"] = platform
        ext["clientPlatformVersion"] = cfg.get("marvis_client_platform_version") or CLIENT_VERSION
    if sub_scene:
        ext["subScene"] = sub_scene
    ext["isIoa"] = False
    return json.dumps(ext, separators=(",", ":"))


def wanted(config, override=None):
    """override 优先；否则看 config.send_marvis_ext（默认 True）。"""
    if override is not None:
        return bool(override)
    v = config.get("send_marvis_ext")
    return True if v is None else bool(v)
