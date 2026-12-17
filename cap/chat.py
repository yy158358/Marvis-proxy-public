# -*- coding: utf-8 -*-
"""对话上游：POST /v1/chat/completions（OpenAI 形状，槽位名当 model）。

实测要点：
  · 鉴权只要 4 个 Ual-Access-* 头（Openid / Access-Token / Login-Type / Guid），UA 任意
  · 请求 stream:false 时上游也可能回 SSE 文本（Content-Type: text/plain），必须按响应判断形态
  · 响应头 Marvis-Actual-Model / Marvis-Routed-Model / Marvis-Experiment-Id / X-Trace-Id 值得回显
"""
import http.client
import json
import select
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid

from cap import device as device_cap
from cap import guard as guard_cap
from cap import uskey as uskey_cap

BASE = "https://yybadaccess.3g.qq.com"
CHAT = BASE + "/v1/chat/completions"

# 只透传这些字段；其余静默丢弃（D8）
PASS_KEYS = ("max_tokens", "max_completion_tokens", "temperature", "top_p", "stop",
             "presence_penalty", "frequency_penalty", "response_format", "tools",
             "tool_choice", "parallel_tool_calls", "seed", "logprobs", "top_logprobs",
             "n", "user", "reasoning_effort")



def _clean_tools(tools):
    """上游网关会拒掉空 parameters 的工具（403 code 4100406 非法请求）。

    这里补齐成合法的空对象 schema；同时把 None 的 description 去掉，
    避免上游把 null 当非法字段。
    """
    if not isinstance(tools, list):
        return tools
    out = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function")
        if isinstance(fn, dict):
            fn = dict(fn)
            params = fn.get("parameters")
            if not isinstance(params, dict) or not params:
                fn["parameters"] = {"type": "object", "properties": {}}
            elif not params.get("type"):
                params = dict(params)
                params["type"] = "object"
                fn["parameters"] = params
            if fn.get("description") is None:
                fn.pop("description", None)
            t = dict(t)
            t["function"] = fn
        out.append(t)
    return out


def request_meta(slot, scene="agent_chat", tag="main"):
    """一次上游调用的上下文（uskey 票据要按它算，见 cap/uskey.py）。"""
    return {"model": slot or "main-auto", "scene": scene, "tag": tag,
            "nonce": str(uuid.uuid4()),
            "conv": "conv_" + uuid.uuid4().hex,
            "resp": "resp_" + uuid.uuid4().hex}


def _acc_qimei(account):
    """从账号行取账号级 QIMEI36。

    账号行可能是 sqlite3.Row（真实链路）也可能是 dict（测试），Row 没有 .get()，
    所以只能 try/except，不能写 account.get(...)。
    """
    try:
        v = account["qimei36"]
    except (KeyError, IndexError, TypeError):
        return ""
    return (v or "").strip()


def headers(account, config, ext=None, meta=None):
    """ext=None 走配置（默认发）；True/False 强制。缺 MarvisExt 会被上游 403 4100404 风控。

    meta 给定时按客户端真实头集发，并用 Beacon SDK 现算的 uskey 出票。
    """
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": config.get("user_agent") or "python-urllib/3",
        "Ual-Access-Openid": account["openid"],
        "Ual-Access-Access-Token": account["access_token"],
        "Ual-Access-Login-Type": str(1 if (account["login_type"] or "QC") == "QC" else 2),
        "Ual-Access-Guid": account["guid"] or "",
    }
    guid = account["guid"] or ""
    # 对话链路的 Login-Type 客户端用的是 6（PC 客户端），与加号时的 QC/WX 不是一个维度
    if meta is not None:
        h["Ual-Access-Login-Type"] = str(config.get("marvis_login_type") or 6)
    bus_info = ""
    if meta is not None:
        bus_info = uskey_cap.bus_info(meta.get("tag") or "main", meta.get("conv") or "",
                                      meta.get("resp") or "", meta.get("scene") or "agent_chat",
                                      meta.get("model") or "main-auto", meta.get("nonce") or "",
                                      account["openid"])
    if device_cap.wanted(config, ext):
        h["Ual-Access-MarvisExt"] = device_cap.marvis_ext(
            guid, config=config, bus_info=bus_info, openid=account["openid"],
            login_type=h["Ual-Access-Login-Type"],
            nonce=(meta or {}).get("nonce"),
            qimei=_acc_qimei(account))
    if meta is not None:
        h["Marvis-AgentTag"] = meta.get("tag") or "main"
        h["Marvis-Conversation-ID"] = meta.get("conv") or ""
        h["Marvis-Response-ID"] = meta.get("resp") or ""
        h["Marvis-Scene"] = meta.get("scene") or "agent_chat"
        h["X-Device-GUID"] = guid
        h["Marvis-Protocol-Version"] = str(config.get("marvis_protocol_version") or 1000)
        h["Ual-Access-Requestid"] = str(uuid.uuid4())
    return h


def body(slot, messages, stream=False, level=0, ctx=None, **kw):
    """level 是护栏等级（0 只跑规则、1 注 U+2060、2 加前缀、3 system 降级）。"""
    messages, _rep = guard_cap.apply(messages, level, ctx)
    out = {"model": slot, "messages": messages, "stream": bool(stream)}
    for k in PASS_KEYS:
        if k in kw and kw[k] is not None:
            out[k] = kw[k]
    if "tools" in out:
        out["tools"] = _clean_tools(out["tools"])
    return out


class _ErrResp(object):
    """把 HTTPError 包装成「像 response 一样」的对象，方便上游 4xx/5xx 走正常分支。"""

    def __init__(self, err):
        self._err = err
        self.status = err.code
        self.headers = dict(err.headers.items())
        self.reason = getattr(err, "reason", "")

    def read(self, n=None):
        try:
            return self._err.read() if n is None else self._err.read(n)
        except Exception:
            return b""

    def readline(self):
        try:
            return self._err.readline()
        except Exception:
            return b""

    def close(self):
        try:
            self._err.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# ---------------- 上游连接池 ----------------
# 上游是 HTTPS，新连接要花 80–150ms 握手（实测三次 81/85/149ms）。同一账号的请求
# 复用一条 keep-alive 连接，短请求能少掉这段固定开销。
# 注意：连接一次只能给一个请求用，所以「取出即独占、用完归还」；复用前先探活，
# 探到半关或残留数据就丢掉重连。POST 不做「发一半再重试」——那等于让模型再答一遍。
_SSL_CTX = ssl.create_default_context()
_POOL = {}
_POOL_LOCK = threading.Lock()
_POOL_MAX_IDLE = 3
_POOL_IDLE_SEC = 45.0


def pool_stats():
    """给 /health 看的：池里有几个账号、几条空闲连接。"""
    with _POOL_LOCK:
        return {"accounts": len(_POOL), "idle": sum(len(v) for v in _POOL.values())}


def _acc_id(account):
    try:
        return account["id"]
    except Exception:
        return None


def _conn_alive(conn):
    sock = getattr(conn, "sock", None)
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        if not readable:
            return True
        # 可读却还没人问：要么对端关了（b""），要么残留了上一轮的尾巴。两种都不能用。
        return sock.recv(1, socket.MSG_PEEK) != b""
    except Exception:
        return False


def _take_conn(aid):
    now = time.time()
    dead = []
    with _POOL_LOCK:
        lst = _POOL.get(aid) or []
        while lst:
            conn, at = lst.pop()
            if now - at <= _POOL_IDLE_SEC and _conn_alive(conn):
                for c in dead:
                    try:
                        c.close()
                    except Exception:
                        pass
                return conn
            dead.append(conn)
    for c in dead:
        try:
            c.close()
        except Exception:
            pass
    return None


def _put_conn(aid, conn):
    with _POOL_LOCK:
        lst = _POOL.setdefault(aid, [])
        if len(lst) < _POOL_MAX_IDLE:
            lst.append((conn, time.time()))
            return
    try:
        conn.close()
    except Exception:
        pass


class _Resp(object):
    """像 urlopen 的返回一样被用的响应：status/headers/read/readline/close。

    close 的语义：
      · 流式响应（`stream()` 返回的）**一律不复用连接**——直接断开。
        原因：复用得先把没读完的数据吞干净（`read(65536)` + `read(1)`），
        而上游挂起、客户端中途停止时这个吞数据动作会一直阻塞到 socket 超时
        （sse_idle_timeout / http_timeout，默认 180s），期间并发名额不归还，
        风控恢复后集中重试就会被自己的僵尸连接顶成 429/503。
      · 非流式（`call()` 用的）才考虑复用：读完了（will_close 为假）才还池子，
        没读完就丢掉——半读的连接再复用，下一个请求会从上一段的尾巴开始解析。
    """

    def __init__(self, conn, resp, aid, stream=False):
        self._conn = conn
        self._resp = resp
        self._aid = aid
        self._stream = bool(stream)
        self._closed = False
        self.status = resp.status
        self.headers = resp.headers
        self.reason = getattr(resp, "reason", "")

    @property
    def sock(self):
        return self._conn.sock

    def read(self, n=None):
        return self._resp.read() if n is None else self._resp.read(n)

    def readline(self):
        return self._resp.readline()

    def close(self):
        if self._closed:
            return
        self._closed = True
        # 流式响应直接断，不做任何 drain（见类注释）
        # 读完（isclosed）恰恰说明可以复用；will_close 才是「对端要关」
        reusable = (not self._stream) and not self._resp.will_close
        if reusable:
            try:
                # 最多再吞 64KB 未读数据；超过说明调用方主动放弃了流，不值得为它阻塞。
                self._resp.read(65536)
                if self._resp.read(1):
                    reusable = False
            except Exception:
                reusable = False
        try:
            self._resp.close()
        except Exception:
            pass
        if reusable and self._aid is not None:
            try:
                self._conn.sock.settimeout(None)
            except Exception:
                pass
            _put_conn(self._aid, self._conn)
        else:
            try:
                self._conn.close()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def open_request(account, config, payload, timeout=None, ext=None, meta=None, stream=False):
    """打开一次 POST。返回的响应必须 close（异常路径也一样），连接才会归池。"""
    t = timeout or config.get("http_timeout") or 180
    hdrs = headers(account, config, ext, meta=meta)
    data = json.dumps(payload).encode()
    aid = _acc_id(account)
    conn = _take_conn(aid)
    reused = conn is not None
    t0 = time.time()
    if conn is None:
        conn = http.client.HTTPSConnection(BASE[len("https://"):], 443, timeout=t,
                                           context=_SSL_CTX)
        conn.connect()
        connect_ms = (time.time() - t0) * 1000.0
    else:
        conn.timeout = t
        try:
            conn.sock.settimeout(t)
        except Exception:
            pass
        connect_ms = 0.0
    try:
        conn.request("POST", "/v1/chat/completions", body=data, headers=hdrs)
        resp = conn.getresponse()
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        raise
    if meta is not None:
        tinfo = meta.setdefault("_timing", {})
        tinfo["connect_ms"] = round(connect_ms, 1)
        tinfo["reused"] = reused
    return _Resp(conn, resp, aid, stream=stream)


def call(account, config, payload, timeout=None, ext=None, meta=None):
    """非流式：返回 (status, headers, raw_bytes, ms)。上游 4xx/5xx 也当正常返回。"""
    t0 = time.time()
    try:
        with open_request(account, config, payload, timeout, ext, meta=meta) as r:
            status, hdrs, raw = r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        status, hdrs, raw = e.code, e.headers, e.read()
    return status, hdrs, raw, int((time.time() - t0) * 1000)


def _apply_idle_timeout(resp, seconds):
    """给流式响应底层 socket 设读超时：上游卡住不吐数据时按 idle 判死。

    readline 在 socket 超时上抛 socket.timeout。取不到 socket 就静默退回「无 idle 超时」。
    """
    if not seconds or float(seconds) <= 0:
        return False
    try:
        resp.sock.settimeout(float(seconds))
        return True
    except Exception:
        try:
            resp.fp.raw._sock.settimeout(float(seconds))
            return True
        except Exception:
            return False


def stream(account, config, payload, timeout=None, ext=None, meta=None):
    """流式：返回未关闭的 response，调用方逐行读，读完必须 close。

    sse_idle_timeout（默认 180s）：两块数据之间超过这个时间判上游卡死，
    iter_sse 会吐一个 timeout 事件并结束，避免请求线程被永久占住。
    """
    resp = open_request(account, config, payload, timeout, ext, meta=meta, stream=True)
    _apply_idle_timeout(resp, config.get("sse_idle_timeout") or 0)
    return resp


def is_sse(headers, raw_prefix=b""):
    ctype = (headers.get("Content-Type") or "").lower()
    if "event-stream" in ctype:
        return True
    return raw_prefix.lstrip().startswith(b"data:")


def iter_sse(resp):
    """逐行吐 (kind, payload)。kind: data / done / ping / other / timeout / error。"""
    while True:
        try:
            line = resp.readline()
        except socket.timeout:
            yield "timeout", ""
            break
        except Exception:
            yield "error", ""
            break
        if not line:
            break
        text = line.decode("utf-8", "replace").strip()
        if not text:
            continue
        if text.startswith(":"):
            yield "ping", text[1:].strip()
        elif text.startswith("data:"):
            data = text[5:].strip()
            if data == "[DONE]":
                yield "done", ""
                break
            yield "data", data
        else:
            yield "other", text


def probe_slot(account, config, slot, timeout=45):
    """探测一个上游槽位真正落到哪个模型。

    和 ``probe()`` 的区别：那个固定打 main-auto 只看账号活不活，这个拿槽位当
    ``model`` 打一发 ``max_tokens=1``，从响应头 ``Marvis-Actual-Model`` 读出上游
    实际用了哪个模型（响应体的 ``model`` 一般是回显，不作为依据）。

    返回 ``{ok, status, ms, actual_model, body_model, code, msg}``。
    """
    slot = (slot or "").strip() or "main-auto"
    t0 = time.time()
    payload = {"model": slot, "messages": [{"role": "user", "content": "1"}],
               "max_tokens": 1, "stream": False}
    meta = request_meta(slot)
    try:
        status, hdrs, raw = 0, None, b""
        status, hdrs, raw, ms = call(account, config, payload, timeout, meta=meta)
    except Exception as e:
        return {"ok": False, "status": 0, "slot": slot,
                "ms": int((time.time() - t0) * 1000), "msg": str(e)[:200]}
    code = msg = body_model = ""
    parsed = {}
    try:
        parsed = json.loads((raw or b"").decode("utf-8", "replace")) or {}
    except Exception:
        parsed = {}
    if isinstance(parsed, dict):
        body_model = str(parsed.get("model") or "")
        if status != 200:
            code = parsed.get("code")
            msg = str(parsed.get("msg") or "")[:200]
    if status != 200 and not msg:
        msg = (raw or b"")[:160].decode("utf-8", "replace")
    actual = ""
    if hdrs is not None:
        try:
            actual = hdrs.get("Marvis-Actual-Model") or hdrs.get("marvis-actual-model") or ""
        except Exception:
            actual = ""
    return {"ok": status == 200, "status": status, "slot": slot,
            "ms": int(ms or (time.time() - t0) * 1000),
            "actual_model": actual or "", "body_model": body_model,
            "code": code, "msg": msg}


def probe(account, config, timeout=30):
    """探活：max_tokens=1 打 main-auto。

    必须走 meta（和真实对话同一条 header 路径）：不传 meta 就只有裸 MarvisExt、
    没有 Marvis-AgentTag / uskey bus_info，上游一律 403 4100404——探活就成了
    「永远失败」，看不出账号到底还活着没有（2026-11-30 修）。
    """
    t0 = time.time()
    payload = {"model": "main-auto", "messages": [{"role": "user", "content": "1"}],
               "max_tokens": 1, "stream": False}
    meta = request_meta("main-auto")
    status, hdrs, raw = 0, None, b""
    try:
        status, hdrs, raw = 0, None, b""
        status, hdrs, raw, ms = call(account, config, payload, timeout, meta=meta)
    except Exception as e:
        return {"ok": False, "status": 0, "ms": int((time.time() - t0) * 1000), "msg": str(e)}
    code = msg = ""
    if status != 200:
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
            code, msg = obj.get("code"), obj.get("msg")
        except Exception:
            msg = (raw or b"")[:160].decode("utf-8", "replace")
    return {"ok": status == 200, "status": status, "ms": ms,
            "actual_model": (hdrs.get("Marvis-Actual-Model") if hdrs else ""),
            "code": code, "msg": msg}
