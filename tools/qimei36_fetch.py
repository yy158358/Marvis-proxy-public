# -*- coding: utf-8 -*-
"""取本机真实 QIMEI36 并写入 config.json 的 marvis_qimei36（唯一存放位置）。

2026-12-01 起不再写 data/qimei36.txt：那个文件已废弃，启动时会被迁进 config 并删除。

QIMEI36 是设备级常量（同一台机器换 guid、换账号都不变），所以只需要取一次缓存起来。
本机没有官方客户端时取不到 —— 那就保持空，MarvisExt 里就不发这个字段。

================ 两条路，优先无依赖 ================

  （没有官方客户端的环境：用 tools/qimei36_gen.py 直接申请一枚新值，
    它走 /ola/v2 注册，不需要客户端；拿到后同样写进 config.json 的
    marvis_qimei36。下面两条路是「从已安装的客户端里扫真值」。）

  ① 扫客户端本地文件（**不需要 node**）
     客户端把设备指纹写在自己的 IndexedDB / 日志里，形如
         .qimei36"$<36 位十六进制>"
     直接正则抓出来即可。只要客户端跑过就有。

  ② 调 tools/qimei36.js（需要 node）
     由 node 加载客户端自带的 qimei_napi.node 现算。
     上面那条扫不到时才走这里。

用法：
  py -3 tools\\qimei36_fetch.py           # 取一次并写缓存
  py -3 tools\\qimei36_fetch.py --show    # 只显示当前缓存值
  py -3 tools\\qimei36_fetch.py --log     # 只走本地文件扫描（不需要 node）
  py -3 tools\\qimei36_fetch.py --node    # 只走 node 通道
"""
import argparse
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

JS = os.path.join(ROOT, "tools", "qimei36.js")


def _config_file():
    from core.cfgpath import config_file
    return config_file(ROOT)


def read_config():
    try:
        with open(_config_file(), encoding="utf-8-sig") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def write_config_qimei(value):
    """把指纹写回 config.json（临时文件 + os.replace）。"""
    cfg = read_config()
    cfg["marvis_qimei36"] = value
    cfg_path = _config_file()
    tmp = cfg_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, cfg_path)

NODE_HINTS = [
    r"%LOCALAPPDATA%\Programs\nodejs\node.exe",
    r"%ProgramFiles%\nodejs\node.exe",
]


def find_node():
    """找 node；返回路径或 None。

    候选清单在 core/nodebin.py，和服务端 cap/autoconfig.py 共用一份（以前两处
    各写一遍，Windows 上用 nvm 的机器会一边找到、一边找不到）。
    """
    from core.nodebin import find_node as _find
    return _find(NODE_HINTS) or None


def fetch_from_logs():
    """① 扫客户端本地文件。不需要 node。返回 36 位字符串或 ""。"""
    try:
        from cap import autoconfig
    except Exception as e:
        print("无法加载 cap.autoconfig: %r" % (e,), file=sys.stderr)
        return ""
    return autoconfig.detect_qimei36_from_logs()


def fetch_from_node(app_version, guid):
    """② 调 node 现算。返回 36 位字符串或 ""。"""
    node = find_node()
    if not node:
        print("找不到 node（用环境变量 QIMEI_NODE 指定 node.exe）", file=sys.stderr)
        return ""
    if not os.path.exists(JS):
        print("找不到 %s" % JS, file=sys.stderr)
        return ""
    cmd = [node, JS, "--app-version", app_version]
    if guid:
        cmd += ["--guid", guid]
    print("运行：" + " ".join(cmd))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=90)
    except Exception as e:
        print("调用 node 失败：%r" % (e,), file=sys.stderr)
        return ""
    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out:
        print("取 QIMEI36 失败 rc=%s" % r.returncode, file=sys.stderr)
        print((r.stderr or "").strip()[:600], file=sys.stderr)
        return ""
    try:
        info = json.loads(out.splitlines()[-1])
    except Exception:
        print("输出无法解析：" + out[:400], file=sys.stderr)
        return ""
    q36 = (info.get("qimei36") or "").strip()
    if len(q36) != 36:
        print("QIMEI36 长度异常：%r" % q36, file=sys.stderr)
        return ""
    return q36


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true", help="只显示当前缓存值")
    ap.add_argument("--log", action="store_true", help="只走本地文件扫描")
    ap.add_argument("--node", action="store_true", help="只走 node 通道")
    ap.add_argument("--app-version", default="", help="客户端版本号（node 通道用）")
    ap.add_argument("--guid", default="", help="指定 guid（实测与 Q36 无关）")
    a = ap.parse_args()

    if a.show:
        v = (read_config().get("marvis_qimei36") or "").strip()
        print("config.json 的 marvis_qimei36：%s" % (v or "(空)"))
        return 0 if v else 1

    q36 = ""

    # ① 无依赖路径
    if not a.node:
        q36 = fetch_from_logs()
        if q36:
            print("从客户端本地文件取到：%s" % q36)

    # ② node 兜底
    if not q36 and not a.log:
        ver = a.app_version
        if not ver:
            try:
                from cap import autoconfig
                dirs = autoconfig._marvis_app_dirs()
                if dirs:
                    ver = os.path.basename(os.path.dirname(dirs[0]))
            except Exception:
                pass
        q36 = fetch_from_node(ver or "1.60.3400.35", a.guid)

    if not q36:
        print()
        print("没能取到 QIMEI36。可选做法：", file=sys.stderr)
        print("  1) 确认本机装过 Marvis 客户端并至少运行过一次", file=sys.stderr)
        print("  2) 手动在客户端数据里搜 qimei36，把 36 位值填进 config.json 的"
              " marvis_qimei36", file=sys.stderr)
        print("  3) 装个 Node.js 后重跑本脚本", file=sys.stderr)
        return 3

    write_config_qimei(q36)
    print("QIMEI36 = %s" % q36)
    print("已写入 %s 的 marvis_qimei36（唯一存放位置）" % _config_file())
    return 0


if __name__ == "__main__":
    sys.exit(main())
