# -*- coding: utf-8 -*-
"""马维斯反代入口：单进程 ThreadingHTTPServer，只监听 127.0.0.1。

路由：
  GET  /health
  GET  /v1/models  （也认 /models：有些客户端的模型发现按源站根路径取）
  POST /v1/chat/completions            （OpenAI 兼容，支持 stream）
  POST /v1/images/generations          （M3）
  GET  /v1/images/tasks/<id>           （M3）
  GET  /files/<name>                   （产物下载）
  POST /admin/login/start
  POST /admin/login/exchange
  GET  /admin/accounts
  POST /admin/accounts/<id>/<action>      （use/refresh/disable/enable/delete/note/qimei/probe）
  POST /admin/accounts/probe-all          （一键探测：池里每个号并发探活）
  POST /admin/models/probe                （槽位探测：每个上游槽位打一发，读回真实模型名）
  GET  /admin/routing                    （路由视角：候选号 / 负载 / 落点）
  GET  /admin/usage
  POST /admin/cleanup
"""
import hashlib
import json
import os
import re
import signal
import socket
import sys
import threading
import time
import uuid
import traceback
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import api.admin as admin_api
import api.anthropic as anthropic_api
import api.keys as keys_api
import api.openai as openai_api
import api.responses as responses_api
import api.wire as wire_api
from cap import wallet as wallet_cap
from core.backup import make_backup, start_backup_thread
from core.pool import Pool
from core import live
from core.version import SERVER_ID, VERSION
from core.store import Store

ROOT = os.path.dirname(os.path.abspath(__file__))
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif", ".json": "application/json"}

# 控制台（人看的页面）挂在 console/static 下；/ 与 /console/* 都从这里取。
# 与手机端保持一致：绝不做 SPA 兜底（未知路径回 404 JSON，别回 HTML）。
CONSOLE_DIR = os.path.realpath(os.path.join(ROOT, "console", "static"))
CONSOLE_MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".map": "application/json; charset=utf-8",
}


# ---------------------------------------------------------------- 日志落盘
# 不管前台还是后台，所有 stdout/stderr（含 BaseHTTPRequestHandler 的访问日志）都同时写进
# logs/serve.log。前台时屏幕上照样能看到；后台时屏幕上的窗口可以随便关掉不影响。
# 超过 log_max_bytes 就滚动成 serve.log.1（只留一份旧的），避免日志无限长。
LOG_DIR = os.path.join(ROOT, "logs")
LOG_PATH = os.path.join(LOG_DIR, "serve.log")
LOG_MAX = 5 * 1024 * 1024


class _Tee(object):
    """把写操作同时送往屏幕与文件；文件写失败（被杀毒锁住等）只丢文件那一份，不影响服务。"""

    def __init__(self, console, fh):
        self.console = console
        self.fh = fh

    def write(self, s):
        try:
            if self.console is not None:
                self.console.write(s)
                self.console.flush()
        except Exception:
            pass
        if self.fh is not None:
            try:
                self.fh.write(s)
                self.fh.flush()
            except Exception:
                pass
        return len(s) if s else 0

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        for x in (self.console, self.fh):
            try:
                if x is not None:
                    x.flush()
            except Exception:
                pass

    def isatty(self):
        try:
            return bool(self.console is not None and self.console.isatty())
        except Exception:
            return False

    def fileno(self):
        if self.console is not None:
            return self.console.fileno()
        raise OSError("no fileno")

    @property
    def encoding(self):
        return "utf-8"


def setup_logging():
    """在 main() 最开始调用；返回日志文件路径（失败返回 ""）。

    两件事：(1) 把进程的 stdout/stderr 强制成 UTF-8（否则中文 Windows 下按 cp936 写，
    日志文件会变成 GBK/UTF-8 混排，grep 和 tail 都会花）；(2) 之后所有输出分两路，
    一路屏幕一路 logs/serve.log。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    # run.sh 在 stdout/stderr 后面接了 tools/logfilter.py（滤原生垫片噪音 + 运行期滚动），
    # 这时文件由过滤器独占，这里再开一份就会每行写两遍。
    if (os.environ.get("MARVIS_LOG_EXTERNAL") or "").strip() == "1":
        return LOG_PATH
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        try:
            if os.path.getsize(LOG_PATH) > LOG_MAX:
                prev = LOG_PATH + ".1"
                if os.path.exists(prev):
                    os.unlink(prev)
                os.replace(LOG_PATH, prev)
        except OSError:
            pass
        fh = open(LOG_PATH, "a", encoding="utf-8", errors="replace", buffering=1)
    except Exception:
        return ""
    # 启动器（run.sh / systemd / docker）常常已经把 stdout 重定向到同一个日志文件了。
    # 那种情况下再套一层 _Tee 就会「自己写一份 + 控制台那份也进同一个文件」= 每行两份。
    # 判断依据是文件身份（dev+ino），不是路径字符串：软链、相对路径、`>>` 都靠得住。
    try:
        a, b = os.fstat(fh.fileno()), os.fstat(sys.stdout.fileno())
        same = (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)
    except (OSError, ValueError, AttributeError):
        same = False
    if same:
        fh.close()
        return LOG_PATH
    sys.stdout = _Tee(sys.stdout, fh)
    sys.stderr = _Tee(sys.stderr, fh)
    return LOG_PATH


# ------------------------------------------------------------ 服务端自我描述
# OpenAI 协议里没有「provider 名字」这个概念，客户端只能自己写死一个标签。
# 这里把名字做成服务端的一份自描述清单：新接进来的 agent 工具打一次 GET /v1/provider
# （或看任意响应里的 X-Marvis-Provider 头、/v1/models 顶层的 provider 块）就知道
# 这是谁、怎么说、有哪些模型，不用去读我们的 config.json，也不用在客户端重复配置。
PROVIDER_DEFAULT_NAME = "Marvis Proxy"
PROVIDER_DEFAULT_ID = "marvis-proxy"
#: 版本号只有一个来源（core/version.py）。以前三处各写各的（0.2.0 / 0.1.0 /
#: marvis-proxy/0.1），/provider 和 /admin/health 报的号对不上。
PROVIDER_VERSION = VERSION


def provider_name(ctx):
    cfg = (ctx or {}).get("config") or {}
    return cfg.get("provider_name") or PROVIDER_DEFAULT_NAME


def _endpoints(base):
    """``/v1/provider`` 的 endpoints 清单。

    以前这里是手写的 9 个口，而 ``api/wire.py`` 里另有一份 ``describe()`` 列着
    wire 的 8 个口 —— 那份**全树零调用**，等于白写：客户端看 /v1/provider 永远
    不知道有 /v1/wire/*。现在两边合并，wire 的口由它自己声明，加口不用改两处。
    """
    out = {
        "health": base + "/health",
        "provider": base + "/v1/provider",
        "models": base + "/v1/models",
        "chat": base + "/v1/chat/completions",
        "messages": base + "/v1/messages",
        "count_tokens": base + "/v1/messages/count_tokens",
        "images": base + "/v1/images/generations",
        "image_task": base + "/v1/images/tasks/{id}",
        "files": base + "/files/{name}",
    }
    try:
        for name, path in wire_api.describe().items():
            out[name] = base + path
    except Exception:                                  # 描述失败不该拖垮 /v1/provider
        pass
    return out


def _models_etag(ctx):
    """模型清单的指纹：只哈希输入文件，不哈希响应体（哈希体等于每次先序列化，白省）。

    输入只有 models.json、slot_probe.json 和代码版本，三者变了响应体才会变。
    mtime 用 ns，避免「同一秒内改两次」拿到旧指纹。
    """
    h = hashlib.sha1()
    h.update(("v=" + PROVIDER_VERSION).encode())
    probe_path = os.path.join(ctx.get("data_dir") or os.path.join(ROOT, "data"),
                              admin_api.SLOT_PROBE_FILE)
    for p in (os.path.join(ROOT, "models.json"), probe_path):
        try:
            st = os.stat(p)
            h.update(("%s|%d|%d" % (p, st.st_mtime_ns, st.st_size)).encode())
        except OSError:
            h.update(("%s|missing" % p).encode())
    return '"m-%s"' % h.hexdigest()[:16]


def _etag_match(header, etag):
    """If-None-Match 比较：逗号分隔、可带 W/ 前缀、可用 *。"""
    if not header or not etag:
        return False
    for part in str(header).split(","):
        cand = part.strip()
        if cand.startswith("W/"):
            cand = cand[2:]
        if cand == etag or cand == "*":
            return True
    return False


def public_host(host):
    """绑定地址不是客户端能连的地址。

    ``0.0.0.0`` / ``::`` 表示「监听全部网卡」，把它原样写进客户端配置（或写进
    /v1/wire/agents 的 gateway 字段）客户端连不上：Windows/macOS 会去连一个
    不存在的本机地址，局域网设备则连到自己。所以对外一律报 127.0.0.1；要换
    成别的（例如局域网 IP、反代域名），配 ``wire_base_url``。
    """
    h = str(host or "").strip()
    if h in ("", "0.0.0.0", "::", "[::]", "*", "::0"):
        return "127.0.0.1"
    return h


def provider_block(ctx, full=False):
    """服务的自我描述。full=True 时多带模型明细、账号池概况、进程信息。"""
    cfg = (ctx or {}).get("config") or {}
    models = (ctx or {}).get("models") or {}
    aliases = models.get("aliases") or []
    ids = [a.get("name") for a in aliases if a.get("name")]
    override = str(cfg.get("wire_base_url") or "").strip().rstrip("/")
    if override:
        if override.endswith("/v1"):
            override = override[:-3]
        base = override
    else:
        base = "http://%s:%s" % (public_host(cfg.get("host")), cfg.get("port"))
    blk = {
        "object": "provider",
        "id": cfg.get("provider_id") or PROVIDER_DEFAULT_ID,
        "name": provider_name(ctx),
        "display_name": provider_name(ctx),
        "version": PROVIDER_VERSION,
        "api": "openai-completions",
        "base_url": base + "/v1",
        "auth": {"type": "bearer", "header": "Authorization",
                 "env": "MARVIS_PROXY_API_KEY", "note": "表里没有 enabled key 时不校验"},
        "features": {"chat": True, "stream": True, "tools": True, "vision": True,
                     "images": True, "anthropic": True, "count_tokens": True,
                     "reasoning": True, "aliases": True},
        "endpoints": _endpoints(base),
        "model_ids": ids,
    }
    if full:
        pack = openai_api.models_payload(models)
        blk["models"] = pack.get("data") or []
        try:
            blk["accounts"] = ctx["pool"].counts()
        except Exception:
            pass
        blk["server"] = {"pid": os.getpid(), "now": int(time.time()),
                         "data_dir": cfg.get("data_dir"), "started": ctx.get("started")}
    return blk



def load_config():
    from core.cfgpath import config_file
    path = config_file(ROOT)
    cfg = {}
    if os.path.isfile(path):
        # utf-8-sig：Windows 记事本 / PowerShell 存 UTF-8 会带 BOM，
        # 用普通 utf-8 读会在最前面留个 \ufeff，json.load 直接报
        # "Expecting value: line 1 column 1"。带 sig 能自动剥掉，无 BOM 时行为不变。
        with open(path, encoding="utf-8-sig") as f:
            cfg = json.load(f)
    for k, env in (("host", "MARVIS_HOST"), ("port", "MARVIS_PORT"), ("data_dir", "MARVIS_DATA_DIR"),
                   ("admin_token", "MARVIS_ADMIN_TOKEN"), ("image_workers", "MARVIS_IMAGE_WORKERS")):
        v = os.environ.get(env)
        if v:
            cfg[k] = int(v) if k in ("port", "image_workers") else v
    cfg.setdefault("host", "127.0.0.1")
    cfg.setdefault("port", 8088)
    cfg.setdefault("data_dir", "data")
    data_dir = cfg["data_dir"]
    if not os.path.isabs(data_dir):
        data_dir = os.path.join(ROOT, data_dir)
    cfg["data_dir"] = data_dir
    # 记住「这次实际读的是哪个文件」：回写配置的各处都按它来，不再各自推路径
    cfg["config_path"] = path
    return cfg


_MCACHE = {"path": "", "mtime": -1.0, "obj": None}


def _models_names(obj):
    """模板指纹只算别名 name 集合：模板加了新模型指纹才变，改描述不会触发合并。"""
    names = [str(a.get("name") or "") for a in (obj.get("aliases") or []) if isinstance(a, dict)]
    return sorted(n for n in names if n)


def _models_template_hash(obj):
    import hashlib
    return hashlib.sha1("\n".join(_models_names(obj)).encode("utf-8")).hexdigest()[:16]


def _template_renames(cur, tpl, known):
    """找出模板里「改了名」的条目，返回 ``[(旧名, 新名)]``。

    只处理我们发出去的条目，判定条件全部满足才动：

    ① 旧名在上次模板里出现过（``_known``）——说明它是模板带来的，不是用户自建；
    ② 旧名不在新模板里；
    ③ 新模板里有一条同槽位的条目，且能把两边对上：新条目把我们旧名写进了
       ``alts``，或旧名写在它的 ``alts`` 里，或二者的 ``alts`` 有交集。

    只靠「同槽位」不够——用户完全可能给一个槽位配多个别名，那种情况不能删。
    """
    tpl_aliases = [a for a in (tpl.get("aliases") or []) if isinstance(a, dict)]
    tpl_names = {str(a.get("name") or "") for a in tpl_aliases}
    cur_aliases = [a for a in (cur.get("aliases") or []) if isinstance(a, dict)]
    cur_names = {str(a.get("name") or "") for a in cur_aliases}
    known = {str(n) for n in (known or [])}
    out = []
    for a in cur_aliases:
        old = str(a.get("name") or "")
        if not old or old in tpl_names or old not in known:
            continue
        alts_old = {str(x) for x in (a.get("alts") or [])}
        for t in tpl_aliases:
            new = str(t.get("name") or "")
            if not new or new in cur_names or t.get("slot") != a.get("slot"):
                continue
            alts_new = {str(x) for x in (t.get("alts") or [])}
            if old in alts_new or new in alts_old or (alts_old & alts_new):
                out.append((old, new))
                break
    return out


def _merge_template(cur, tpl, skip=None, known=None):
    """把模板里「当前表没有、用户也没有主动删过」的条目补进去。
    同名的用户版本一律不动；模板改过名的旧条目会被删掉（见 ``_template_renames``）。
    返回 ``(补入的别名, 改名清单)``，方便启动时打日志。"""
    skip = skip or set()
    added = []
    renamed = []
    have = {str(a.get("name") or "") for a in (cur.get("aliases") or []) if isinstance(a, dict)}
    for old, new in _template_renames(cur, tpl, known):
        cur["aliases"] = [a for a in (cur.get("aliases") or [])
                          if str(a.get("name") or "") != old]
        have.discard(old)
        renamed.append((old, new))
    for a in tpl.get("aliases") or []:
        n = str(a.get("name") or "") if isinstance(a, dict) else ""
        if n and n not in have and n not in skip:
            cur.setdefault("aliases", []).append(a)
            have.add(n)
            added.append(n)
    have_c = {str(a.get("name") or "") for a in (cur.get("claude_aliases") or []) if isinstance(a, dict)}
    for a in tpl.get("claude_aliases") or []:
        n = str(a.get("name") or "") if isinstance(a, dict) else ""
        if n and n not in have_c and n not in skip:
            cur.setdefault("claude_aliases", []).append(a)
            have_c.add(n)
    budgets = cur.get("slot_budgets")
    if isinstance(budgets, dict) and isinstance(tpl.get("slot_budgets"), dict):
        for k, v in tpl["slot_budgets"].items():
            if k not in skip:
                budgets.setdefault(k, v)
    return added, renamed


def _ensure_models(config=None):
    """首次运行从模板生成 models.json；之后每次启动做两件事：
    ①记下用户主动删掉的条目（`_removed`），以后升级不会把它们塞回来；
    ②模板指纹变了就把新增条目增量补进去（`_known` 记录上次模板有哪些）。
    用户的同名条目、自定义条目、删除操作永远优先。"""
    import shutil, time
    default = os.path.join(ROOT, "models.json")
    tpl_path = os.path.join(ROOT, "models.example.json")
    tpl = None
    if os.path.isfile(tpl_path):
        try:
            tpl = json.load(open(tpl_path, encoding="utf-8-sig"))
        except Exception as e:
            print("读 models.example.json 失败，跳过模板逻辑：%s" % e)
    if not os.path.isfile(default):
        if tpl is None:
            print("models.json 与 models.example.json 都不存在，模型表将为空 —— 请创建 models.json 或恢复模板")
            return default
        cur = dict(tpl)
        cur["_template"] = _models_template_hash(tpl)
        cur["_known"] = _models_names(tpl)
        cur["_removed"] = []
        with open(default, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print("models.json 不存在，已从 models.example.json 生成")
        return default
    if tpl is None or not isinstance(tpl, dict):
        return default
    try:
        cur = json.load(open(default, encoding="utf-8-sig"))
    except Exception as e:
        print("读 models.json 失败，跳过模板合并：%s" % e)
        return default
    if not isinstance(cur, dict):
        return default

    cur_names = {str(a.get("name") or "") for a in (cur.get("aliases") or []) if isinstance(a, dict)}
    removed = [str(n) for n in (cur.get("_removed") or []) if isinstance(n, str)]
    changed = False
    known_prev = [str(n) for n in (cur.get("_known") or []) if isinstance(n, str)]
    for n in known_prev:
        if n and n not in cur_names and n not in removed:
            removed.append(n)
            changed = True

    tpl_names = _models_names(tpl)
    added, renamed = [], []
    if cur.get("_template") != _models_template_hash(tpl):
        added, renamed = _merge_template(cur, tpl, skip=set(removed), known=known_prev)
        cur["_template"] = _models_template_hash(tpl)
        changed = True
        for old, new in renamed:
            # 旧名记进 `_removed`：模板以后万一又把它写回来，也不会在用户的表里复活。
            if old not in removed:
                removed.append(old)
            print("models.json：模板把「%s」改名为「%s」，已删除旧条目" % (old, new))
    if list(cur.get("_known") or []) != tpl_names:
        cur["_known"] = tpl_names
        changed = True
    if (cur.get("_removed") or []) != removed:
        cur["_removed"] = removed
        changed = True
    if not changed:
        return default

    stamp = time.strftime("%Y%m%d-%H%M%S")
    bak = default + ".bak." + stamp
    n = 1
    while os.path.exists(bak):          # 同一秒内多次写（升级+手改）不要互相覆盖
        bak = "%s.bak.%s-%d" % (default, stamp, n)
        n += 1
    try:
        shutil.copyfile(default, bak)
        with open(default, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception as e:
        print("模板合并写回失败，models.json 保持原样：%s" % e)
        return default
    if added:
        print("models.json 已补入模板新增的 %d 个模型：%s（备份 %s）"
              % (len(added), ", ".join(added), os.path.basename(bak)))
    elif removed:
        print("models.json 已记录 %d 个你删掉的模型，升级不会再加回来（备份 %s）"
              % (len(removed), os.path.basename(bak)))
    else:
        print("models.json 模板指纹已更新（备份 %s）" % os.path.basename(bak))
    return default


def load_models(config=None):
    """按 mtime 缓存：models.json 改了下次请求自动生效，不用重启。
    永远只读 ROOT/models.json；发行包里只有模板，用户的修改不会丢。"""
    path = os.path.join(ROOT, "models.json")
    try:
        mt = os.stat(path).st_mtime
    except OSError:
        mt = -1.0
    if _MCACHE["obj"] is not None and path == _MCACHE["path"] and mt == _MCACHE["mtime"]:
        return _MCACHE["obj"]
    with open(path, encoding="utf-8-sig") as f:
        obj = json.load(f)
    _MCACHE["path"], _MCACHE["mtime"], _MCACHE["obj"] = path, mt, obj
    return obj


def refresh_models(ctx):
    m = load_models(ctx.get("config"))
    if m is not ctx.get("models"):
        ctx["models"] = m
        try:
            ctx["tasks"].models = m
        except Exception:
            pass
    return m


def build_ctx():
    config = load_config()
    data_dir = config["data_dir"]
    files_dir = os.path.join(data_dir, "files")
    if not os.path.isdir(files_dir):
        os.makedirs(files_dir)
    store = Store(os.path.join(data_dir, "marvis.db"))
    pool = Pool(store, config)
    models = load_models(config)
    from core.tasks import TaskManager
    tasks = TaskManager(store, pool, config, data_dir, models)
    return {"config": config, "store": store, "pool": pool, "models": models,
            "tasks": tasks, "data_dir": data_dir, "files_dir": files_dir, "root": ROOT,
            "started": time.time()}


def require_admin(ctx, handler):
    """管理接口的唯一鉴权入口。

    当前策略：config.admin_token 为空 = 本机无鉴权（只监听 127.0.0.1）。
    将来接 Web 控制台时，只在这里加一条「有效 session cookie 也放行」，
    七条 /admin/* 路由一行都不用动。
    """
    want = (ctx["config"].get("admin_token") or "").strip()
    if not want:
        return True
    got = (handler.headers.get("X-Admin-Token") or "").strip()
    if not got:
        auth = (handler.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
    return got == want


def refresh_ahead(ctx):
    """提前主动续期：token 年龄过半就刷一次，不等 401。

    依据见 05 报告 10.3.1：refresh 在 token 仍有效时会把同一个 token 送回，
    真失效了再刷很可能刷不活，所以必须提前打点。失败会被 ensure_token 标成 expired。
    """
    pool = ctx["pool"]
    ratio = float(ctx["config"].get("refresh_ahead_ratio") or 0.5)
    due = pool.refresh_due(ratio)
    done = []
    for acc in due:
        row = openai_api.ensure_token(ctx, acc)
        if row is not None:
            sys.stderr.write("[refresh-ahead] 账号 %s 已提前续期（年龄比>=%.2f）\n" % (acc["id"], ratio))
            done.append(acc["id"])
        else:
            sys.stderr.write("[refresh-ahead] 账号 %s 提前续期失败（已由 ensure_token 记日志）\n" % acc["id"])
        sys.stderr.flush()
    return {"ok": True, "checked": len(due), "refreshed": done}


def start_cleaner(ctx):
    """后台清理线程：启动先跑一次，之后每 cleanup_interval_seconds 跑一次。

    Android 上没有 cron/systemd timer，所以只能挂在进程内；daemon 线程随主进程退出。
    清理本身复用 api.admin.cleanup()，与手动 POST /admin/cleanup 完全是同一段代码。
    """
    interval = float(ctx["config"].get("cleanup_interval_seconds") or 3600)
    sweep = float(ctx["config"].get("refresh_sweep_seconds") or 3600)
    # 模型自动探测：启动后等 startup delay 再看一次，之后每 probe_check 秒检查一遍
    probe_check = float(ctx["config"].get("slot_probe_check_seconds") or 300)
    probe_startup = max(0.0, float(ctx["config"].get("slot_probe_startup_delay_seconds") or 120))
    # 睡多久由最急的那个周期决定，否则 probe_check 比 tick 短也白设
    # 也不要睡太久：探测的 startup delay 可能只有几十秒，睡 300 秒就白等了
    tick = min(float(ctx["config"].get("maintenance_tick_seconds") or 300), interval, probe_check, 60)
    last = {"cleanup": 0.0, "refresh": 0.0,
            "probe": time.time() - probe_check + probe_startup}

    def _loop():
        while True:
            t = time.time()
            if t - last["cleanup"] >= interval:
                try:
                    r = admin_api.cleanup(ctx)
                    last["cleanup"] = t
                    sys.stderr.write("[cleanup] files=%s tasks=%s keep=%sd\n"
                                     % (r.get("removed_files"), r.get("removed_tasks"), r.get("keep_days")))
                except Exception as e:  # 清理失败绝不能让线程死掉
                    sys.stderr.write("[cleanup] failed: %r\n" % (e,))
            if t - last["probe"] >= probe_check:
                last["probe"] = t
                try:
                    r = admin_api.auto_probe_slots(ctx)
                    if r.get("ran"):
                        if r.get("ok"):
                            sys.stderr.write("[slot-probe] auto %s/%s ok in %.1fs\n"
                                             % (r.get("passed"), r.get("total"),
                                                (r.get("ms") or 0) / 1000.0))
                        else:
                            sys.stderr.write("[slot-probe] auto failed: %s\n" % (r.get("why"),))
                except Exception as e:  # 探测崩了不能带走清理线程
                    sys.stderr.write("[slot-probe] auto crashed: %r\n" % (e,))
            if t - last["refresh"] >= sweep:
                try:
                    refresh_ahead(ctx)
                    last["refresh"] = t
                except Exception as e:
                    sys.stderr.write("[refresh-ahead] failed: %r\n" % (e,))
            time.sleep(tick)

    t = threading.Thread(target=_loop, name="cleaner", daemon=True)
    t.start()
    return t


# ---------- 错误体形状 ----------
# 两种客户端对失败响应的要求不同：
#   OpenAI 系：{"error": {"message","type","code","param"}}
#   Anthropic 系：{"type": "error", "error": {"type","message"}}
# 主路径本来就走 ApiError（形状正确），但兜底分支以前直接吐 {"error": "字符串"}，
# SDK 拿不到 message，用户只能看到「未知错误」。
# 这里按状态码给一个合理的 type，再按协议出形状。
_ANTHROPIC_ERROR_TYPES = {
    "invalid_request_error": "invalid_request_error",
    "authentication_error": "authentication_error",
    "permission_error": "permission_error",
    "not_found_error": "not_found_error",
    "rate_limit_error": "rate_limit_error",
    "service_unavailable": "api_error",
    "server_error": "api_error",
}


def _error_type_for(status):
    if status == 400 or status == 413 or status == 422:
        return "invalid_request_error"
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


def api_error_body(status, message, code=None, type_=None, param=None, anthropic=False):
    type_ = type_ or _error_type_for(status)
    if anthropic:
        return {"type": "error",
                "error": {"type": _ANTHROPIC_ERROR_TYPES.get(type_, "api_error"),
                          "message": message}}
    # 顶层再放一份 message：老脚本 resp.message 能直接读到，不依赖嵌套结构
    return {"error": {"message": message, "type": type_,
                      "code": code or type_, "param": param},
            "message": message}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = SERVER_ID + "/" + VERSION

    # ---------- 基础工具 ----------
    _SECRET_RX = re.compile(r"(?i)\b(key|api_key|api-key|token|access_token)=([^&\s\"']+)")

    def log_message(self, fmt, *args):
        line = fmt % args
        # 访问日志会把 URL 原样打出来，`?key=mvk_...` 这种必须打码，否则 key 进日志文件
        line = self._SECRET_RX.sub(lambda m: "%s=%s…" % (m.group(1), m.group(2)[:8]), line)
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), line))

    def log_request(self, code="-", size="-"):
        """一行访问日志带上耗时与 request id：慢请求不用再去 usage 表反查。"""
        try:
            ms = (time.time() - getattr(self, "_t0", time.time())) * 1000.0
            line = "%s %s -> %s %dms req=%s" % (
                self.command, self.path, code, int(ms), getattr(self, "req_id", "-"))
            line = self._SECRET_RX.sub(lambda m: "%s=%s…" % (m.group(1), m.group(2)[:8]), line)
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), line))
        except Exception:
            BaseHTTPRequestHandler.log_request(self, code, size)

    def _json(self, status, obj, extra_headers=None, cache="no-store"):
        # 回响应之前先把没被读走的请求体吃掉。
        # 有些分支（备份、清理、key 动作）根本不关心 body，
        # 不吃的话 body 会留在 socket 缓冲里，keep-alive 连接的下一个请求
        # 就从 body 中间开始解析 —— 表现为莫名其妙的
        # "Unsupported method ('{}GET')" 501。
        self._drain_body()
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Marvis-Provider", provider_name(self.ctx))
        if getattr(self, "req_id", ""):
            self.send_header("X-Request-Id", self.req_id)
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except Exception:
            pass

    def _json_not_modified(self, etag):
        """304 只回头：不发 body，但 ETag/Cache-Control 必须带上，否则下次还得全量。"""
        self._drain_body()
        self.send_response(304)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Marvis-Provider", provider_name(self.ctx))
        if getattr(self, "req_id", ""):
            self.send_header("X-Request-Id", self.req_id)
        self.end_headers()

    def _drain_body(self):
        """把还没读过的请求体读掉但不解。

        只在「这个分支压根没调 _body()」时才有东西可吃；
        读过了就直接返回，不会把下一个请求的字节吞掉。
        """
        if getattr(self, "_body_read", False):
            return
        self._body_read = True
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return
        if n <= 0:
            return
        limit = int(self.ctx["config"].get("max_body_bytes") or 0)
        if limit > 0 and n > limit:
            # 超大 body 直接不读，连接会在这里被关掉
            self.close_connection = True
            return
        try:
            self.rfile.read(n)
        except Exception:
            self.close_connection = True

    def _body(self):
        self._body_read = True
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        limit = int(self.ctx["config"].get("max_body_bytes") or 0)
        if limit > 0 and n > limit:
            # 不读、不解析，直接拒：否则一个 Content-Length 巨大的请求会把内存拖爆
            raise openai_api.ApiError(413, "请求体太大（%d 字节，上限 %d 字节）" % (n, limit),
                                      "payload_too_large")
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            raise openai_api.ApiError(400, "请求体不是合法 JSON", "bad_json")

    def _client_key(self):
        ok, ident = keys_api.gate(self.ctx, self.headers)
        self.client_ok = ok
        return ident

    def _raw_key(self):
        """这次请求头里带的明文 key（没带就是空串）。

        只给「接线」用：apply 要把一把真能用的 key 写进 agent 的配置文件，
        而库里只存 sha256，拿不回明文，所以只能从请求头里取。
        """
        token = (self.headers.get("X-API-Key") or "").strip()
        if token:
            return token
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return auth.strip()

    def _is_anthropic_client(self):
        """这条请求是不是 Anthropic 协议（/v1/messages*）。错误体形状要跟着客户端走。"""
        path = (getattr(self, "path", "") or "").split("?", 1)[0]
        return path.startswith("/v1/messages")

    def _err(self, status, message, code=None, type_=None, param=None, extra_headers=None):
        """统一的错误响应：OpenAI 客户端拿 {error:{...}}，Anthropic 客户端拿
        {type:"error", error:{type,message}}。以前兜底分支只吐字符串，
        SDK 解析不到 message，用户那边只能看到「未知错误」。"""
        type_ = type_ or _error_type_for(status)
        obj = api_error_body(status, message, code, type_, param,
                             anthropic=self._is_anthropic_client())
        return self._json(status, obj, extra_headers)

    def _not_found(self, path):
        if path.startswith("/v1"):
            # 未实现的端点（embeddings/audio/...）走这里：明确告诉客户端支持什么，
            # 而不是丢一个 /v1 下的通用 404 字符串
            return self._err(404, "接口不存在：%s（支持的端点见 /v1/info）" % path, "not_found")
        return self._json(404, {"error": "not found: " + path})

    def _error_from_exc(self, e):
        if isinstance(e, openai_api.ApiError):
            if self._is_anthropic_client():
                return self._err(e.status, e.message, e.code, e.type, e.param,
                                 getattr(e, "headers", None))
            return self._json(e.status, e.payload(), getattr(e, "headers", None))
        if isinstance(e, admin_api.AdminError):
            # 管理接口的错误体是给控制台看的，保持字符串形状（前端按字面展示）
            return self._json(e.status, {"error": e.message})
        traceback.print_exc()
        rid = getattr(self, "req_id", "") or "-"
        msg = "服务内部错误（request_id=%s），详情见服务端日志" % rid
        if (getattr(self, "path", "") or "").startswith("/admin"):
            return self._json(500, {"error": msg})
        return self._err(500, msg, "internal_error")

    def _deny_key(self):
        return self._err(401,
                         "缺少或无效的 API Key：请求头加 X-API-Key: <key>（或 Authorization: Bearer <key>）",
                         "invalid_api_key")

    def _key_from_query(self, query):
        """给 <img src>、status_url 这类带不了请求头的场景用：?key=<key>。

        返回 True/False/None（None = 没带 query key，交回头部判定）。
        """
        qs = parse_qs(query)
        for name in ("key", "api_key", "api-key", "token"):
            v = (qs.get(name) or [""])[0].strip()
            if v:
                ok, _ = keys_api.gate(self.ctx, {"X-API-Key": v})
                return ok
        return None

    def _admin_ok(self):
        return require_admin(self.ctx, self)

    @property
    def ctx(self):
        return self.server.ctx

    def handle_one_request(self):
        """客户端「连上就断」（浏览器预连接、探测脚本超时、ssh 隧道抖动）不该刷 Traceback。

        socketserver 认为这是 bug，会 print_exc；对反代来说只是噪音——按连接关闭处理即可。
        """
        try:
            BaseHTTPRequestHandler.handle_one_request(self)
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    # ---------- 路由 ----------
    def do_GET(self):
        self._body_read = False
        self._t0 = time.time()
        self.req_id = uuid.uuid4().hex[:12]
        refresh_models(self.ctx)
        u = urlparse(self.path)
        path = unquote(u.path)
        try:
            if path == "/health":
                return self._json(200, admin_api.health(self.ctx))
            if path == "/metrics":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                qs = parse_qs(u.query)
                try:
                    win = float((qs.get("window") or ["60"])[0])
                except ValueError:
                    win = 60.0
                body = admin_api.metrics_text(self.ctx, win).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/admin/risk":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.risk_status(self.ctx))
            if path == "/admin/trace":
                # 给「另一个 agent / 另一个人」看链路用的观测口：最近 N 轮请求摘要。
                # 只要 admin_token（配了的话）。不含票据、不含正文、不含凭证明文。
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                qs = parse_qs(u.query)
                try:
                    lim = int((qs.get("limit") or ["20"])[0])
                except ValueError:
                    lim = 20
                try:
                    mins = float((qs.get("minutes") or ["60"])[0])
                except ValueError:
                    mins = 60.0
                kind = (qs.get("kind") or [""])[0].strip().lower() or None
                if kind not in (None, "chat", "image"):
                    kind = None
                return self._json(200, admin_api.trace(self.ctx, limit=lim, minutes=mins, kind=kind))
            # DSH 的 deepseek 路由按 OpenAI 约定取 baseURL 源站的 /models（不带 /v1），
            # 只给 /v1/models 会让它 404，模型发现就只能退回内置清单。
            if path in ("/v1/models", "/models"):
                probe = admin_api.load_slot_probe(self.ctx)
                payload = openai_api.models_payload(self.ctx["models"], probe)
                payload["provider"] = provider_block(self.ctx)
                etag = _models_etag(self.ctx)
                if _etag_match(self.headers.get("If-None-Match"), etag):
                    return self._json_not_modified(etag)
                return self._json(200, payload, extra_headers={"ETag": etag},
                                  cache="no-cache")
            # 单个模型详情：OpenAI 规范里的 GET /v1/models/{model}。
            # 只认对外模型 id / alt_ids，不放行槽位名（槽位是内部路由概念）。
            if path.startswith("/v1/models/") or path.startswith("/models/"):
                prefix = "/v1/models/" if path.startswith("/v1/models/") else "/models/"
                name = unquote(path[len(prefix):]).strip().strip("/")
                item, resolved = openai_api.model_detail(
                    self.ctx["models"], admin_api.load_slot_probe(self.ctx), name)
                hdrs = {"X-Marvis-Resolved-From": resolved} if resolved else None
                return self._json(200, item, extra_headers=hdrs)
            if path in ("/", "/index.html"):
                # 根路径给人：控制台首页（浏览器打开就是面板）
                return self._console_file("index.html")
            if path.startswith("/console"):
                # /console 下的一切都当静态资源（含 /console/ 与 /console/x.js）
                return self._console_file(path[len("/console"):])
            if path == "/favicon.ico":
                return self._console_file("favicon.ico")
            if path in ("/v1/provider", "/v1/info", "/provider"):
                # 给「新接进来的 agent 工具」一个自描述入口：不用读我们的配置文件，
                # 打一下就知道这是谁、支持什么、有哪些模型、key 怎么给。
                return self._json(200, provider_block(self.ctx, full=True))
            if path.startswith("/v1/wire/"):
                # 只读：装了哪些 agent、各自现在指向谁、我们改过哪些、模型清单、用量。
                # 和 /v1/provider 一样不要 key —— 它只能看到路径、模型名和用量计数，
                # 看不到任何一个可用 key（/v1/wire/keys 只回前缀）。
                action = path[len("/v1/wire/"):]
                if action in wire_api.WRITE_ACTIONS:
                    return self._json(405, {"ok": False, "code": "method_not_allowed",
                                            "error": "写操作请用 POST /v1/wire/" + action})
                if action in wire_api.ADMIN_ACTIONS and not self._admin_ok():
                    return self._json(401, {"ok": False, "code": "admin_required",
                                            "error": "这块要 admin_token（%s）" % action})
                qs = parse_qs(u.query)
                body = {k: (v or [None])[0] for k, v in qs.items()}
                status, payload = wire_api.handle(self.ctx, action, body)
                return self._json(status, payload)
            if path.startswith("/v1/responses/"):
                # Responses 的检索；只认本进程记过的 id
                rid = path[len("/v1/responses/"):]
                self._client_key()
                if not getattr(self, "client_ok", True):
                    return self._deny_key()
                return self._json(200, responses_api.retrieve(self.ctx, rid))
            if path.startswith("/v1/images/tasks/"):
                # 建过 key 之后这里也要校验（可用 ?key= 传，方便直接贴 status_url）
                q_ok = self._key_from_query(u.query)
                if q_ok is None:
                    self._client_key()
                    q_ok = self.client_ok
                if not q_ok:
                    return self._deny_key()
                return self._json(200, openai_api.image_task(self.ctx, path[len("/v1/images/tasks/"):]))
            if path.startswith("/files/"):
                # 产物下载：<img src> 带不了头，所以额外支持 ?key=；
                # 控制台是管理员在看，带 X-Admin-Token（或本机免鉴权）也放行。
                q_ok = self._key_from_query(u.query)
                if q_ok is None:
                    self._client_key()
                    q_ok = self.client_ok
                if not q_ok and not self._admin_ok():
                    return self._deny_key()
                return self._file(path[len("/files/"):])
            if path == "/admin/sanitize":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.sanitize_info(self.ctx))
            if path == "/admin/log":
                # 允许看的日志：logs/ 下的 .log（serve.log / watchdog.log）。只读末尾，不跟路径。
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                qs = parse_qs(u.query)
                name = (qs.get("file") or ["serve.log"])[0]
                if not re.fullmatch(r"[A-Za-z0-9_-]+\.log", name):
                    return self._json(400, {"error": "只允许 logs/ 下的 .log 文件"})
                try:
                    tail = int((qs.get("tail") or ["200"])[0])
                except ValueError:
                    tail = 200
                tail = max(10, min(2000, tail))
                logs_dir = os.path.realpath(os.path.join(ROOT, "logs"))
                full = os.path.realpath(os.path.join(logs_dir, name))
                if not full.startswith(logs_dir + os.sep) or not os.path.isfile(full):
                    return self._json(404, {"error": "没有这个日志文件", "file": name})
                st = os.stat(full)
                with open(full, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    back = min(size, 256 * 1024)   # 只回最后 256KB，日志再大也不卡
                    fh.seek(size - back)
                    raw = fh.read().decode("utf-8", "replace")
                return self._json(200, {"ok": True, "file": name, "size": st.st_size,
                                        "mtime": int(st.st_mtime),
                                        "lines": raw.splitlines()[-tail:]})
            if path == "/admin/live":
                # 实时输出速度：内存里的在途请求 + 最近 5 秒的 token 增长，不碰数据库
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, live.snapshot())
            if path == "/admin/images/active":
                # 在途任务：控制台提交后靠它做「生成中」的占位卡
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.images_active(self.ctx))
            if path == "/admin/images":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                qs = parse_qs(u.query)
                got = admin_api.images_list(
                    self.ctx,
                    q=(qs.get("q") or [""])[0],
                    limit=(qs.get("limit") or ["60"])[0],
                    offset=(qs.get("offset") or ["0"])[0])
                return self._json(200, got)
            if path == "/admin/backups":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                import glob
                out_dir = os.path.abspath(os.path.join(self.ctx["data_dir"], "..", "backups"))
                files = sorted(glob.glob(os.path.join(out_dir, "marvis-*.tar.gz")))
                return self._json(200, {"ok": True, "dir": out_dir, "last": self.ctx.get("last_backup"),
                                        "files": [{"name": os.path.basename(f), "size": os.path.getsize(f)}
                                                  for f in files]})
            if path == "/admin/wallet":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                qs = parse_qs(u.query)
                if qs.get("all"):
                    return self._json(200, wallet_cap.snapshot_all(
                        self.ctx, force=bool(qs.get("force"))))
                acc_id = (qs.get("account_id") or [""])[0]
                return self._json(200, wallet_cap.snapshot(
                    self.ctx, force=bool(qs.get("force")),
                    account_id=int(acc_id) if acc_id.isdigit() else None))
            if path == "/admin/keys":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, keys_api.list_keys(self.ctx))
            if path == "/admin/accounts":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                qs = parse_qs(u.query)
                detail = (qs.get("detail") or ["0"])[0] not in ("0", "false", "")
                return self._json(200, admin_api.accounts(self.ctx, detail=detail))
            if path == "/admin/routing":
                # 路由视角：候选号 / 负载 / 最后一轮落点。控制台画拓扑图用。
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.routing(self.ctx))
            if path == "/admin/cost":
                # 概览页专用：今日按模型 × 高峰/空闲拆好的 token 汇总 + 解码速度
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                qs = parse_qs(u.query)
                return self._json(200, admin_api.day_summary(
                    self.ctx, today=(qs.get("today") or ["1"])[0] not in ("0", "false", "")))
            if path == "/admin/usage":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                qs = parse_qs(u.query)
                if qs.get("days") or qs.get("by") or qs.get("today"):
                    return self._json(200, admin_api.usage_report(
                        self.ctx, float((qs.get("days") or ["7"])[0]), (qs.get("by") or ["day"])[0],
                        today=bool(qs.get("today"))))
                limit = int((qs.get("limit") or ["50"])[0])
                return self._json(200, admin_api.usage(self.ctx, limit))
            return self._not_found(path)
        except (openai_api.ApiError, admin_api.AdminError) as e:
            return self._error_from_exc(e)
        except Exception as e:
            return self._error_from_exc(e)

    def do_POST(self):
        self._body_read = False
        self._t0 = time.time()
        self.req_id = uuid.uuid4().hex[:12]
        refresh_models(self.ctx)
        u = urlparse(self.path)
        path = unquote(u.path)
        try:
            # 明确不支持的能力：返回结构化 501，客户端能看懂「这个代理没有 embeddings」，
            # 而不是掉进通用 404 拿一句 "not found"。
            if path in ("/v1/embeddings", "/v1/moderations", "/v1/completions") \
                    or path.startswith("/v1/audio/"):
                return self._err(501,
                                 "本服务不提供 %s；支持的端点见 /v1/info（chat / messages / responses / images）" % path,
                                 "not_implemented")
            if path in ("/v1/wire/apply", "/v1/wire/preview", "/v1/wire/rollback"):
                # 会重写 ~/.claude、~/.codex、~/.dsh、~/.zcode 下的配置。
                #
                # 准入判据是「是不是这台机器的主人」，不是「库里有没有 API key」。
                # 这两件事要分开：
                #   · admin_token 是主人的凭证，管「能不能改这台机器上的东西」——
                #     /admin/* 和这里都该用它（留空 = 本机免鉴权，与 require_admin 一致）。
                #   · API key 是对话客户端的凭证，管「能不能用这个代理说话」。
                # 早期这里错误地要求「库里至少一把 key」，等于要求主人先给自己发一张
                # 客人用的通行证：刚装完 agent 想一键接入的人，被 400 挡在门外，
                # 而他要做的事（让 agent 能用）本来就跟 API key 无关。
                #
                # key 仍然可以带（带了就会写进配置）；不带也能接，只是配置里留个
                # 占位符，见 api/wire.py 的 gateway_key_of。
                if self.ctx["config"].get("admin_token"):
                    if not self._admin_ok():
                        return self._json(401, {
                            "ok": False, "code": "admin_required",
                            "error": "接线会改本机的 agent 配置，要 admin_token"
                                     "（配置里配了 admin_token 就必须带 X-Admin-Token）",
                        })
                body = self._body()
                # 不再要求 API key：接线是「改这台机器」，不是「跟代理说话」，
                # 门锁是上面的 admin_token（留空 = 本机免鉴权，与 /admin/* 同一条）。
                # 控制台的一键配置因此不用先有 key —— 没有就把服务端自己发的那把
                # 接入钥匙（mkx_）写进配置，见 api/wire.py 的 gateway_key_of。
                # 请求里带了 key 仍然记进 ctx，供写配置时用（带了就用它）。
                self.ctx["wire_key"] = self._raw_key()
                try:
                    status, payload = wire_api.handle(self.ctx, path.rsplit("/", 1)[-1], body)
                finally:
                    self.ctx.pop("wire_key", None)
                return self._json(status, payload)
            if path.startswith("/v1/wire/"):
                # 只读动作走 POST 也认（前端统一用 POST 带 body，省得拼 query）。
                action = path[len("/v1/wire/"):]
                if action in wire_api.READ_ACTIONS:
                    if action in wire_api.ADMIN_ACTIONS and not self._admin_ok():
                        return self._json(401, {"ok": False, "code": "admin_required",
                                                "error": "这块要 admin_token（%s）" % action})
                    return self._json(200, wire_api.handle(self.ctx, action, self._body())[1])
                return self._json(404, {"ok": False, "error": "not found: " + path})
            if path == "/v1/chat/completions":
                return self._chat()
            if path == "/v1/responses":
                return self._responses()
            if path == "/v1/messages":
                return self._messages()
            if path == "/v1/messages/count_tokens":
                body = self._body()
                self._client_key()
                if not getattr(self, "client_ok", True):
                    return self._deny_key()
                return self._json(200, anthropic_api.count_tokens(body))
            if path == "/v1/images/generations":
                body = self._body()
                ck = self._client_key()
                if not getattr(self, "client_ok", True):
                    return self._deny_key()
                task = openai_api.images_generation(self.ctx, body, ck)
                return self._json(200 if body.get("wait") else 202, task)
            if path == "/admin/keys":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, keys_api.create_key(self.ctx, self._body()))
            if path.startswith("/admin/keys/"):
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                parts = path[len("/admin/keys/"):].split("/")
                kid = parts[0]
                action = parts[1] if len(parts) > 1 else ""
                try:
                    return self._json(200, keys_api.key_action(self.ctx, kid, action))
                except LookupError as e:
                    return self._json(404, {"error": str(e)})
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
            if path == "/admin/login/start":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.login_start(self.ctx, self._body()))
            if path == "/admin/login/exchange":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.login_exchange(self.ctx, self._body()))
            if path == "/admin/risk/resume":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.risk_resume(self.ctx))
            if path == "/admin/models/probe":
                # 槽位探测：逐个上游槽位打一发，看它到底落到哪个模型（结果落 data/slot_probe.json）
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.probe_slots(self.ctx, self._body()))
            if path == "/admin/accounts/probe-all":
                # 一键探测：池里所有号并发探活（单号探测已从行内按钮撤掉）
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.probe_all(self.ctx, self._body()))
            if path == "/admin/images/generate":
                # 控制台里生图：admin 门锁之内直接提交，不需要客户端 key
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.images_generate(self.ctx, self._body()))
            if path == "/admin/images/delete":
                # 批量删除：body {"ids": [...]}。先于下面的 /admin/images/<id>/delete 匹配
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.images_delete_many(self.ctx, self._body()))
            if path.startswith("/admin/images/"):
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                rest = path[len("/admin/images/"):]
                for suffix, fn in (("/delete", admin_api.image_delete),
                                   ("/cancel", admin_api.image_cancel),
                                   ("/retry", admin_api.image_retry)):
                    if rest.endswith(suffix):
                        return self._json(200, fn(self.ctx, rest[:-len(suffix)]))
                return self._json(404, {"error": "not found: " + path})
            if path.startswith("/admin/accounts/"):
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                parts = path[len("/admin/accounts/"):].split("/")
                acc_id = int(parts[0])
                action = parts[1] if len(parts) > 1 else ""
                return self._json(200, admin_api.account_action(self.ctx, acc_id, action, self._body()))
            if path == "/admin/backup":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, make_backup(self.ctx))
            if path == "/admin/refresh-ahead":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, refresh_ahead(self.ctx))
            if path == "/admin/sanitize/reset":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.sanitize_reset(self.ctx))
            if path == "/admin/cleanup":
                if not self._admin_ok():
                    return self._json(401, {"error": "admin_token 不对"})
                return self._json(200, admin_api.cleanup(self.ctx))
            return self._not_found(path)
        except (openai_api.ApiError, admin_api.AdminError) as e:
            return self._error_from_exc(e)
        except Exception as e:
            return self._error_from_exc(e)

    # ---------- 聊天 ----------
    def _chat(self):
        body = self._body()
        client_key = self._client_key()
        if not getattr(self, "client_ok", True):
            return self._deny_key()
        t_req = time.time()
        if self.ctx["config"].get("debug_requests"):
            # 排障用：把最近一次请求体落盘（覆盖写，避免堆文件）
            try:
                d = self.ctx["data_dir"]
                with open(os.path.join(d, "req-last.json"), "w", encoding="utf-8") as f:
                    json.dump({"at": time.time(), "path": "/v1/chat/completions", "body": body},
                              f, ensure_ascii=False)
            except Exception as e:
                sys.stderr.write("[debug] dump 失败: %s\n" % e)
        result = openai_api.chat(self.ctx, body, client_key)

        if result[0] == "json":
            _, name, slot, acc, raw, hdrs, ms, raised, retried, why = result
            obj = openai_api.build_json_response(self.ctx, name, slot, acc, raw, hdrs, ms,
                                                 raised, retried, why)
            return self._json(200, obj)

        _, name, slot, acc, resp, _meta = result
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Marvis-Provider", provider_name(self.ctx))
        if getattr(self, "req_id", ""):
            self.send_header("X-Request-Id", self.req_id)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        gen = openai_api.stream_chunks(self.ctx, name, slot, acc, resp, client_key, t_req)
        try:
            for chunk in gen:
                self.wfile.write(chunk.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass                      # 客户端走了：finally 里 close 生成器 → 关上游
        except Exception:
            traceback.print_exc()
        finally:
            try:
                gen.close()           # 显式收尾：取消上游读取 + 归还并发名额
            except Exception:
                pass

    # ---------- OpenAI Responses ----------
    def _responses(self):
        body = self._body()
        client_key = self._client_key()
        if not getattr(self, "client_ok", True):
            return self._deny_key()
        if self.ctx["config"].get("debug_requests"):
            try:
                d = self.ctx["data_dir"]
                with open(os.path.join(d, "req-last.json"), "w", encoding="utf-8") as f:
                    json.dump({"at": time.time(), "path": "/v1/responses", "body": body},
                              f, ensure_ascii=False)
            except Exception as e:
                sys.stderr.write("[debug] dump 失败: %s\n" % e)
        kind, payload = responses_api.create(self.ctx, body, client_key)
        if kind == "json":
            return self._json(200, payload)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Marvis-Provider", provider_name(self.ctx))
        if getattr(self, "req_id", ""):
            self.send_header("X-Request-Id", self.req_id)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            for chunk in payload:
                self.wfile.write(chunk.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
        finally:
            try:
                payload.close()
            except Exception:
                pass

    # ---------- Anthropic Messages ----------
    def _messages(self):
        body = self._body()
        client_ident = self._client_key()
        if not getattr(self, "client_ok", True):
            return self._deny_key()
        t_req = time.time()
        result = anthropic_api.messages(self.ctx, body, client_ident, t_req)
        if result[0] == "json":
            return self._json(200, result[1])
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Marvis-Provider", provider_name(self.ctx))
        if getattr(self, "req_id", ""):
            self.send_header("X-Request-Id", self.req_id)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        gen = result[1]
        try:
            for chunk in gen:
                self.wfile.write(chunk.encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass                       # 客户端走了：close 生成器即取消上游
        except Exception:
            traceback.print_exc()
        finally:
            try:
                gen.close()
            except Exception:
                pass

    # ---------- 静态产物 ----------
    def _console_file(self, rel):
        """从 console/static 下取文件。只服务这个目录，绝不做 SPA 兜底。

        目录穿越用 realpath 前缀校验挡住；找不到就回 404 JSON（不要回 index.html，
        否则打错的 API 路径会变成一页 HTML，排错时极其误导）。
        """
        rel = unquote(rel or "").lstrip("/")
        if not rel or rel.endswith("/"):
            rel = rel + "index.html"
        full = os.path.realpath(os.path.join(CONSOLE_DIR, rel))
        if not (full == CONSOLE_DIR or full.startswith(CONSOLE_DIR + os.sep)):
            return self._json(404, {"error": "console: path outside root"})
        if not os.path.isfile(full):
            return self._json(404, {"error": "console: not found: " + rel})
        try:
            st = os.stat(full)
        except OSError:
            return self._json(404, {"error": "console: not found: " + rel})

        ext = os.path.splitext(full)[1].lower()
        etag = '"%x-%x"' % (st.st_size, int(st.st_mtime))
        last_mod = self.date_time_string(int(st.st_mtime))
        # 控制台前端在开发期改得频繁，而且没有构建步骤自动改文件名做 cache busting。
        # 如果给 css/js 上 max-age，浏览器会继续用旧样式去配新 HTML —— 表现就是
        # 「页面完全没有样式」，非常难认。所以一律 no-cache：每次都用 ETag 协商，
        # 没改就 304（几乎零流量），改了立刻生效。
        cache = "no-cache"

        if self._not_modified(etag, int(st.st_mtime)):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", last_mod)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return

        try:
            with open(full, "rb") as f:
                raw = f.read()
        except OSError as e:
            return self._json(500, {"error": "console: read failed: %s" % e})

        self.send_response(200)
        self.send_header("Content-Type", CONSOLE_MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", last_mod)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except Exception:
            pass

    def _file(self, name):
        name = os.path.basename(name)
        path = os.path.join(self.ctx["files_dir"], name)
        if not os.path.isfile(path):
            return self._json(404, {"error": "file not found"})
        try:
            st = os.stat(path)
        except OSError:
            return self._json(404, {"error": "file not found"})
        size = st.st_size
        mtime = int(st.st_mtime)
        ext = os.path.splitext(name)[1].lower()
        start, end, partial = self._range(size)
        # 元数据指纹，零开销：文件被改写（os.replace）mtime 必变
        etag = '"%x-%x"' % (size, mtime)
        last_mod = self.date_time_string(mtime)

        # 有 Range 就先不管缓存协商：客户端要的是某一段，回 304 会让它拿不到数据
        if not partial and self._not_modified(etag, mtime):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", last_mod)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            return

        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(end - start))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end - 1, size))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", last_mod)
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start
            while left > 0:
                buf = f.read(min(65536, left))
                if not buf:
                    break
                left -= len(buf)
                try:
                    self.wfile.write(buf)
                except Exception:
                    return

    def _not_modified(self, etag, mtime):
        """条件请求判定：If-None-Match 优先，其次 If-Modified-Since。"""
        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm:
            if inm == "*":
                return True
            for cand in inm.split(","):
                cand = cand.strip()
                if cand.startswith("W/"):
                    cand = cand[2:]
                if cand == etag:
                    return True
            return False                      # 有 INM 但不匹配 → 必须回 200 全量
        ims = (self.headers.get("If-Modified-Since") or "").strip()
        if ims:
            try:
                dt = parsedate_to_datetime(ims)
                if dt is not None:
                    return mtime <= int(dt.timestamp())
            except (TypeError, ValueError, OverflowError):
                return False
        return False

    def _range(self, size):
        """解析 Range: bytes=a-b。返回 (start, end_exclusive, is_partial)。

        只支持单段；不合法/不可满足一律退化成整文件 200（对客户端最安全）。
        """
        raw = (self.headers.get("Range") or "").strip()
        if not raw.lower().startswith("bytes=") or "," in raw:
            return 0, size, False
        spec = raw[6:].strip()
        a, _, b = spec.partition("-")
        try:
            if a == "":                      # bytes=-500 → 末尾 500 字节
                n = int(b)
                if n <= 0:
                    return 0, size, False
                return max(0, size - n), size, True
            start = int(a)
            end = int(b) + 1 if b != "" else size    # bytes=0-499 → 0..499
        except ValueError:
            return 0, size, False
        if start < 0 or start >= size:
            return 0, size, False
        end = min(end, size)
        if end <= start:
            return 0, size, False
        return start, end, True


class Server(ThreadingHTTPServer):
    """listen backlog 默认只有 5，30 个客户端同时连会直接被内核 reset（实测 32 并发丢 10 个）。
    这里抬到 512，让并发上限由 account_max_concurrency 决定，而不是内核队列。"""
    # SSE 每块都是几十字节的小包；Nagle 会攒着等 ACK，能感到一块一块地卡。
    disable_nagle_algorithm = True
    request_queue_size = 512
    daemon_threads = True
    # Windows 的 SO_REUSEADDR 语义是「允许别人抢占同一端口」，开着会让第二个实例静默绑上同一端口、
    # 和已经在跑的那个抢连接（表现为「一半请求正常、一半像没启动」）。Windows 关掉它，
    # 第二个实例就会 bind 失败并明确报「端口被占用」；Linux 仍保留（TIME_WAIT 快速重启需要）。
    allow_reuse_address = (os.name != "nt")


def _port_in_use(host, port):
    """先探一下端口：已经在跑就别再起一个（Windows 上抢端口很难查）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        return s.connect_ex((host, int(port))) == 0
    finally:
        s.close()


def main():
    log_path = setup_logging()
    _ensure_models()
    ctx = build_ctx()
    cfg = ctx["config"]
    print("models -> %s" % os.path.join(ROOT, "models.json"))
    # 首次启动自动补齐设备指纹（qimei36）与 QIMEI 应用标识（appKey）：
    # 都从本机 Marvis 客户端提取，成功后写入 data/ 缓存并回写到 cfg。
    # 探测失败不中断启动，只是对应字段留空并在 stderr 给出指引。
    try:
        from cap import autoconfig
        _ac = autoconfig.ensure(cfg, ctx)
        if _ac["wrote"]:
            _cfg_path = cfg.get("config_path") or os.path.join(ROOT, "config.json")
            print("已自动写入 %s -> %s" % (", ".join(_ac["wrote"]), _cfg_path))
        if _ac.get("removed"):
            print("已把旧缓存 %s 里的指纹迁进 config.json 并删除该文件（今后只存 config.json 一处）"
                  % _ac["removed"])
        # appKey 要说清来路：内置值和探测值对用户的意义完全不同 —— 内置值是所有人
        # 共用的常量，上游一换就全体失效，用户得知道该去哪儿改。
        _src = _ac.get("appkey_source")
        if _src == "builtin":
            print("QIMEI 应用标识 appKey = %s（内置默认值，非本机探测）" % _ac["appkey"])
            print("  这是所有用户共用的常量。若上游已更换，用环境变量 MARVIS_QIMEI_APPKEY 覆盖。")
        elif _src == "detected":
            print("QIMEI 应用标识 appKey = %s（从本机客户端探测）" % _ac["appkey"])
        elif _src == "cached":
            print("QIMEI 应用标识 appKey = %s（读自 data/%s）" % (_ac["appkey"], autoconfig.APPKEY_FILE))
        elif _src == "env":
            print("QIMEI 应用标识 appKey = %s（来自环境变量）" % _ac["appkey"])
        _q = _ac.get("qimei36")
        if _q:
            print("设备指纹 qimei36 = %s" % _q)
        else:
            print("设备指纹 qimei36 未取得（见上方提示）")
    except Exception as e:
        print("autoconfig 跳过：%r" % (e,))
    host, port = cfg["host"], int(cfg["port"])
    if _port_in_use(host, port):
        print("marvis-proxy 已经在 %s:%s 上跑了，不重复启动。" % (host, port))
        print("  查看状态： run.bat status      停止： run.bat stop")
        return 1
    try:
        httpd = Server((host, port), Handler)
    except OSError as e:
        print("端口 %s 绑定失败：%s" % (port, e))
        print("  换个端口：改 config.json 的 port，或设置环境变量 MARVIS_PORT")
        return 1
    httpd.ctx = ctx
    # pidfile：给 run.bat stop / run.sh stop 用（Windows 没有 /proc，只能靠它找进程）
    pid_path = os.path.join(ctx["data_dir"], "serve.pid")
    try:
        with open(pid_path, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        pid_path = None
    start_cleaner(ctx)
    start_backup_thread(ctx)
    print("marvis-proxy listening http://%s:%s  data=%s" % (cfg["host"], cfg["port"], cfg["data_dir"]))
    print("log -> %s（超过 %d MB 滚动成 serve.log.1）" % (log_path or "(落盘失败，只打到屏幕)", LOG_MAX // (1024 * 1024)))
    # 设备指纹的用法提醒（终端里红色；写进日志时不着色）
    _tip = ("提示：qimei36 可以换设备用，但同一时间只能一台在用；"
            "多台同时用会被风控（403 / 4100404）。")
    if sys.stdout.isatty():
        print("\033[31m%s\033[0m" % _tip)
    else:
        print(_tip)
    def _on_signal(signum, _frame):
        print("收到信号 %d，开始优雅退出（在跑的生图任务会标 interrupted）" % signum)
        try:
            ctx["tasks"].stop()          # 让轮询中的任务立刻收尾，别死等 image_timeout
        except Exception:
            pass
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_signal)
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if pid_path:
            try:
                os.unlink(pid_path)
            except OSError:
                pass
        print("marvis-proxy 已退出")
        httpd.server_close()


if __name__ == "__main__":
    sys.exit(main() or 0)
