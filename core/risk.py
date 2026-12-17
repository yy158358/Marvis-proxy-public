# -*- coding: utf-8 -*-
"""风控熔断（进程级）。

为什么需要：上游对话接口在风控期对**任何**请求都立刻回 `403 / 4100404`，
而本代理原本的处理是「补发一次 Ual-Access-MarvisExt 再试」——风控期这样等于
每隔几秒再去敲一次门，只会把解封时间往后推。实测（2026-11-27 06:08 起）六个
不同 openid、六个不同 guid、连自编 QIMEI36 都一起 403，说明这已经不是单账号问题。

自愈顺序（2026-12-17 定稿，见 api/openai.py 的 chat()）：
  1. 换设备码（`risk_rotate_qimei`），等 `risk_rotate_wait_sec` 秒再试；
  2. 仍 4100404 → 按 id 顺序切到池里下一个正常号（`risk_switch_account`）；
  3. 仍 4100404 → 认为不是单账号问题（出口 IP/环境级），池内整体暂停
     `risk_pause_sec`（默认 900 秒）。
「补发设备头」那一步已删除：`send_marvis_ext` 默认 true，补头重试与首次请求逐字节相同。

暂停期间请求直接返回 503，不碰上游。到期自动恢复；也可以在控制台按「恢复」立即解除
（POST /admin/risk/resume）。

只在本进程内记录，不落库：重启后从零开始，风控没解的话下一次 4100404 会重新触发。
"""
import threading
import time

from core.store import iso

_LOCK = threading.Lock()
_STATE = {
    "until": 0.0,      # 解封时间戳（0=未暂停）
    "since": 0.0,      # 进入暂停的时间
    "reason": "",      # 触发原因，例如 "403/4100404"
    "hits": 0,         # 累计触发次数（进程内）
}


def pause(seconds=900, reason="403/4100404"):
    """进入熔断，返回解封时间戳。重复触发会刷新到期时间。"""
    sec = max(30, int(seconds or 900))
    with _LOCK:
        now = time.time()
        _STATE["until"] = now + sec
        _STATE["since"] = now
        _STATE["reason"] = str(reason or "")
        _STATE["hits"] += 1
        return _STATE["until"]


def reset():
    """立刻解除（控制台按钮/CLI 用）。"""
    with _LOCK:
        _STATE["until"] = 0.0
        _STATE["since"] = 0.0
        _STATE["reason"] = ""


def active():
    """当前是否在熔断期；返回 (bool, 剩余秒数)。到期会自动清掉。"""
    with _LOCK:
        left = _STATE["until"] - time.time()
        if left <= 0:
            if _STATE["until"]:
                _STATE["until"] = 0.0
                _STATE["reason"] = ""
            return False, 0
        return True, int(left + 0.999)


def status():
    on, left = active()
    with _LOCK:
        return {
            "paused": on,
            "remaining": left,
            "until": iso(_STATE["until"]) if on else "",
            "since": iso(_STATE["since"]) if _STATE["since"] else "",
            "reason": _STATE["reason"],
            "hits": _STATE["hits"],
        }
