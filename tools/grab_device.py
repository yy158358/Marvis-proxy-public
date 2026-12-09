# -*- coding: utf-8 -*-
"""只要数值：扫本机，把设备三件套抓出来。纯标准库、零依赖、不需要服务在跑、不需要登录。

要的就是三个数：
  qimei36  36 位 hex   设备级常量（同机换号不变），出票签名 uk(appkey,qimei36,guid,...) 要用
  qimei16  16 位 hex   短形态，日志里更常见，只作核对
  guid     32 位 hex   客户端实例 ID（本机登录时生成；这里只是读出现有值，不生成）

外加顺带打出来的账号信息（有就读，没有就空）：openid / appid / login_type / access_token 长度。

用法：
  python3 tools/grab_device.py                 # 只扫客户端目录（快，秒级出结果）
  python3 tools/grab_device.py --deep          # 连整个用户目录/Program Files 一起扫（慢，默认限 90 秒）
  python3 tools/grab_device.py --json          # 机器读
  python3 tools/grab_device.py --mask          # 脱敏（前 8 位）
  python3 tools/grab_device.py --write         # qimei36 写进 ./config.json，qimei16 写进 ./data/
  python3 tools/grab_device.py --root D:\\x    # 追加扫描目录（可多次）
  python3 tools/grab_device.py --db data/marvis.db   # 指定库（默认自动找）

抓法：客户端把自己的设备指纹写进 IndexedDB / 日志 / 配置，形如 `.qimei36"$<36位hex>`，
      也有 `"qimei36":"<hex>"`、`qimei_36=<hex>` 几种写法，这里都用正则兜住。
"""
import argparse
import glob
import json
import os
import re
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

RE_Q36 = re.compile(r'(?i)(?:\.qimei_?36["\']?\s*["\']?\$?\s*["\']?|\bq(?:imei)?[_-]?36\b["\']?\s*[:=]\s*["\']?)([0-9a-f]{36})')
RE_Q16 = re.compile(r'(?i)(?:\bq(?:imei)?[_-]?16\b["\']?\s*[:=]\s*["\']?|\.qimei_?16["\']?\s*["\']?\$?\s*["\']?)([0-9a-f]{16})')
RE_GUID = re.compile(r'(?i)(?:device[_-]?guid|client[_-]?guid|["\']?guid["\']?)\s*[:=]\s*["\']?([0-9a-f]{32})')
RE_OPENID = re.compile(r'(?i)(?:originopenid|["\']?openid["\']?)\s*[:=]\s*["\']?([0-9a-f]{32})')
RE_APPID = re.compile(r'(?i)(?:["\']?appid["\']?|login_appid)\s*[:=]\s*["\']?(\d{6,12})')

TEXT_EXT = (".json", ".log", ".txt", ".js", ".ini", ".yaml", ".yml", ".xml", ".ldb", ".sqlite", ".db", ".cfg", ".conf", "")
SKIP_DIRS = ("node_modules", ".git", "__pycache__", "Cache", "cache", "GPUCache", "Code Cache", "logs_bak")


def default_roots():
    r = []
    env = os.environ
    for key in ("LOCALAPPDATA", "APPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "USERPROFILE", "HOME"):
        v = env.get(key)
        if v:
            r.append(v)
    r += [
        os.path.expanduser("~/.local/share"),
        os.path.expanduser("~/AppData/Local"),
        "/sdcard/Android/data/com.tencent.android.marvis",
        "/sdcard/Android/data/com.tencent.marvis",
        "/data/data/com.tencent.android.marvis",
    ]
    # wine / 交叉环境
    r += glob.glob(os.path.expanduser("~/.wine/drive_c/users/*/AppData"))
    return [p for p in r if p and os.path.isdir(p)]


def client_roots():
    """客户端自己的目录（快）：先扫这些，十次有九次命中也在这里。

    Windows 的默认安装/数据位置：
      %LOCALAPPDATA%\\Marvis、%APPDATA%\\Marvis、%LOCALAPPDATA%\\Programs\\Marvis、
      %USERPROFILE%\\.marvis，以及腾讯系 {@Tencent} 目录
    手机/PC 交叉环境再看 /sdcard/Android/data/... 与工程目录。
    """
    env = os.environ
    cand = []
    for base in (env.get("LOCALAPPDATA"), env.get("APPDATA"), env.get("USERPROFILE"), env.get("HOME")):
        if not base:
            continue
        for name in ("Marvis", "marvis", "Programs\\Marvis", "Tencent\\Marvis", ".marvis"):
            cand.append(os.path.join(base, name))
    cand += [
        os.path.expanduser("~/.local/share/Marvis"),
        os.path.expanduser("~/.marvis"),
        "/sdcard/Android/data/com.tencent.android.marvis",
        "/sdcard/Android/data/com.tencent.marvis",
        "/data/data/com.tencent.android.marvis",
    ]
    cand += glob.glob("/sdcard/*/marvis-proxy/data")
    cand += glob.glob(os.path.expanduser("~/.wine/drive_c/users/*/AppData/Local/Marvis"))
    out, seen = [], set()
    for p in cand:
        rp = os.path.abspath(p)
        if rp not in seen and os.path.isdir(rp):
            seen.add(rp)
            out.append(rp)
    return out or default_roots()


def iter_files(roots, max_bytes=6 * 1024 * 1024, max_files=20000,
               on_progress=None, deadline=None):
    """遍历候选文件。on_progress(n, path) 每 1500 个回调一次，deadline 到点就停。

    为什么要这两个：Windows 上 USERPROFILE/AppData 动辄几万文件，扫两分钟一声不响，
    看起来就像「没输出」。现在先打头、再隔一阵打一行进度，超过时限主动收工并说明。
    """
    n = 0
    for root in roots:
        if on_progress:
            on_progress(n, "扫描 %s" % root)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            for fn in filenames:
                if n >= max_files:
                    if on_progress:
                        on_progress(n, "达到文件上限 %d，收工" % max_files)
                    return
                if deadline and time.time() > deadline:
                    if on_progress:
                        on_progress(n, "到达时间上限，收工")
                    return
                ext = os.path.splitext(fn)[1].lower()
                if ext and ext not in TEXT_EXT:
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    if os.path.getsize(p) > max_bytes:
                        continue
                except OSError:
                    continue
                n += 1
                if on_progress and n % 1500 == 0:
                    on_progress(n, p)
                yield p


def harvest(roots, on_progress=None, deadline=None):
    hits = {"qimei36": {}, "qimei16": {}, "guid": {}, "openid": {}, "appid": {}}
    where = {}
    for p in iter_files(roots, on_progress=on_progress, deadline=deadline):
        try:
            with open(p, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        txt = raw.decode("utf-8", "ignore")
        for key, rx in (("qimei36", RE_Q36), ("qimei16", RE_Q16),
                        ("guid", RE_GUID), ("openid", RE_OPENID), ("appid", RE_APPID)):
            for m in rx.finditer(txt):
                v = m.group(1)
                hits[key][v] = hits[key].get(v, 0) + 1
                where.setdefault((key, v), p)
    return hits, where


def pick(hits):
    out = {}
    for k, d in hits.items():
        if not d:
            out[k] = ""
            continue
        out[k] = sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    return out


def from_project(here=""):
    """工程里的已知来源：config.json 的 marvis_qimei36（唯一存放位置）。

    这里比扫描客户端文件可靠得多（是当初填进去的真值），所以优先用它。
    """
    out = {}
    base = here or ROOT
    from core.cfgpath import config_file
    cf = config_file(base)
    if os.path.exists(cf):
        try:
            with open(cf, encoding="utf-8-sig") as f:
                v = (json.load(f).get("marvis_qimei36") or "").strip().lower()
            if re.fullmatch(r"[0-9a-f]{36}", v or ""):
                out["qimei36"] = v
                out["qimei36_from"] = cf
        except Exception as e:
            out["config_error"] = "%s: %s" % (type(e).__name__, str(e)[:60])
    return out


def from_db(path, account_id=None):
    """从库里取一个号的身份。

    挑哪个号和运行期一致（core/accpick.py：--account > active_account_id > 最小 id 的 active
    号）。原来固定取「第一个 active」，和 device_env 报的号不一样，对着日志排查会对不上。
    """
    out = {}
    if not path or not os.path.exists(path):
        return out
    cfg = {}
    try:
        from core.cfgpath import config_file
        with open(config_file(ROOT), encoding="utf-8-sig") as f:
            cfg = json.load(f) or {}
    except Exception:
        cfg = {}
    try:
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        from core.accpick import pick as pick_account
        picked, rule = pick_account(conn, cfg, account_id)
        out["account_rule"] = rule
        if picked is not None:
            d = picked
            out["db_account"] = {"id": d.get("id"), "openid": d.get("openid") or "",
                                 "guid": d.get("guid") or "", "appid": str(d.get("appid") or ""),
                                 "login_type": str(d.get("login_type") or ""),
                                 "token_len": len(d.get("access_token") or "")}
        conn.close()
    except Exception as e:
        out["db_error"] = "%s: %s" % (type(e).__name__, str(e)[:80])
    return out


def main():
    ap = argparse.ArgumentParser(description="只抓数值：qimei36 / qimei16 / guid")
    ap.add_argument("--root", action="append", default=[], help="追加扫描目录（可多次）")
    ap.add_argument("--db", default="", help="marvis.db 路径（默认自动找 ./data/marvis.db）")
    ap.add_argument("--account", type=int, default=None,
                    help="指定账号 id（默认 active_account_id，与运行期一致）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--deep", action="store_true",
                    help="扫整个用户目录/Program Files（慢，可能几分钟）；默认只扫客户端相关目录")
    ap.add_argument("--max-sec", type=int, default=90, help="扫描时间上限，默认 90 秒")
    ap.add_argument("--mask", action="store_true")
    ap.add_argument("--write", action="store_true", help="写进 ./config.json 的 marvis_qimei36（qimei16 仍写 ./data/）")
    ap.add_argument("--show-where", action="store_true", help="显示每个命中来自哪个文件")
    a = ap.parse_args()

    # Windows 上控制台默认 cp936，中文+长路径容易直接抛 UnicodeEncodeError；
    # 统一改成 utf-8 + replace，宁可显示成 ? 也不要中途崩掉。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    if a.root:
        roots = a.root
    else:
        roots = client_roots() if not a.deep else (client_roots() + default_roots())

    def progress(n, note):
        # 进度走 stderr，不污染 --json 的 stdout；带 flush，管道里也能实时看到
        sys.stderr.write("[%5.1fs] %s（已看 %d 个文件）\n" % (time.time() - t0, note, n))
        sys.stderr.flush()

    t0 = time.time()
    sys.stderr.write("扫描目录 %d 个%s\n" % (len(roots), "" if a.deep else "（客户端相关目录；加 --deep 连整个用户目录一起扫）"))
    for r in roots:
        sys.stderr.write("  · %s\n" % r)
    sys.stderr.write("开始，最多 %d 秒 …\n" % a.max_sec)
    sys.stderr.flush()

    hits, where = harvest(roots, on_progress=progress, deadline=t0 + a.max_sec)
    sys.stderr.write("[%5.1fs] 扫完，qimei36 命中 %d 个值\n" % (time.time() - t0, len(hits["qimei36"])))
    sys.stderr.flush()
    vals = pick(hits)

    db = a.db or (os.path.join("data", "marvis.db") if os.path.exists(os.path.join("data", "marvis.db")) else "")
    proj = from_project()
    dbi = from_db(db, a.account)
    # 库里那一行才是「当前真实状态」：文件里的 guid 常是历史值或文档里的示例，
    # 所以 db 优先，文件命中单独列到 file_* 里备查（本机就踩过：扫到一处文档示例的 32 位 hex）
    file_vals = {"guid": vals.get("guid", ""), "openid": vals.get("openid", ""),
                 "appid": vals.get("appid", ""), "qimei36": vals.get("qimei36", "")}
    if proj.get("qimei36"):
        vals["qimei36"] = proj["qimei36"]          # config/data 里的真值优先于文件扫描
    if dbi.get("db_account"):
        b = dbi["db_account"]
        if b.get("guid"):
            vals["guid"] = b["guid"]
        if b.get("openid"):
            vals["openid"] = b["openid"]
        if b.get("appid"):
            vals["appid"] = b["appid"]

    res = {
        "roots": roots,
        "file_qimei36": file_vals["qimei36"],
        "file_guid": file_vals["guid"],
        "file_openid": file_vals["openid"],
        "qimei36": vals.get("qimei36", ""),
        "qimei16": vals.get("qimei16", ""),
        "guid": vals.get("guid", ""),
        "openid": vals.get("openid", ""),
        "appid": vals.get("appid", ""),
        "hits": {k: len(v) for k, v in hits.items()},
        "db": dbi,
    }
    if a.show_where:
        res["where"] = {"%s:%s" % (k, v[:12] + "…"): p for (k, v), p in where.items()}

    if a.write:
        os.makedirs("data", exist_ok=True)
        # qimei36 只进 config.json（唯一存放位置）；qimei16 仍单独存文件
        written = []
        if res.get("qimei36"):
            from core.cfgpath import config_file
            cfg_path = config_file(os.getcwd())
            try:
                cfg = {}
                if os.path.exists(cfg_path):
                    with open(cfg_path, encoding="utf-8-sig") as f:
                        cfg = json.load(f) or {}
                cfg["marvis_qimei36"] = res["qimei36"]
                tmp = cfg_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp, cfg_path)
                written.append("config.json")
            except Exception as e:
                print("写 config.json 失败：%r" % (e,))
        if res.get("qimei16"):
            with open(os.path.join("data", "qimei16.txt"), "w") as f:
                f.write(res["qimei16"] + "\n")
            written.append("data/qimei16.txt")
        res["written"] = written

    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    m = (lambda v: (v[:8] + "…") if (a.mask and v) else v)
    print("扫描目录 %d 个：%s" % (len(roots), ", ".join(roots[:4]) + (" …" if len(roots) > 4 else "")))
    print()
    _q36_note = ("来自 %s" % proj["qimei36_from"].replace(os.getcwd() + os.sep, "")) if proj.get("qimei36") \
        else ("命中 %d 个" % res["hits"]["qimei36"])
    print("qimei36   %-40s %s" % (m(res["qimei36"] or "（没找到）"), _q36_note))
    print("qimei16   %-40s %s" % (m(res["qimei16"] or "（没找到）"), "命中 %d 个" % res["hits"]["qimei16"]))
    print("guid      %-40s %s" % (m(res["guid"] or "（没找到）"), "命中 %d 个" % res["hits"]["guid"]))
    if res.get("file_guid") and res["file_guid"] != res["guid"]:
        print("          ↳ 文件里另有 guid %s（历史值或文档示例，已按库里的为准）" % m(res["file_guid"]))
    if res["openid"]:
        print("openid    %s" % m(res["openid"]))
    if res["appid"]:
        print("appid     %s" % res["appid"])
    if dbi.get("db_account"):
        b = dbi["db_account"]
        print()
        print("库里的号  #%s  openid=%s  token=%d 字符  login_type=%s"
              % (b["id"], m(b["openid"]), b["token_len"], b["login_type"]))
    if dbi.get("db_error"):
        print("· 读库失败：%s" % dbi["db_error"])
    if a.write and res.get("written"):
        print()
        print("已写入：%s" % ", ".join("data/" + x for x in res["written"]))
    if not res["qimei36"]:
        print()
        print("· 没扫到 qimei36：先在这台机器上把 Marvis 客户端跑一次（登录页也行），再重跑本脚本；")
        print("  也可以手动指定 --root 到客户端安装/数据目录。libqimei.so 没有取值接口，别指望从 .so 现算。")
    # Windows 上双击 py 会「跑完立刻关窗」，看起来就是一闪而过、没有输出
    if sys.platform == "win32" and len(sys.argv) == 1:
        try:
            if sys.stdin and sys.stdin.isatty():
                input("\n按回车退出…")
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
