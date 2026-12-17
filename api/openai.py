# -*- coding: utf-8 -*-
"""对外 OpenAI 兼容层：/v1/models、/v1/chat/completions。"""
import json
import threading
import socket
import sys
import time
import urllib.error
import uuid

from cap import chat as chat_cap
from cap import device as device_cap
from cap import guard as guard_cap
from core import live
from core import risk as risk_cap
from core.store import iso, now

PASS_KEYS = chat_cap.PASS_KEYS + ("session_id",)

# 网络瞬断（不是上游业务错误）：本机到 yybadaccess.3g.qq.com 的 TCP 建连被拒/超时。
# 实测 2026-11-21 06:30 与 07:04 两段各持续 3~4 分钟，期间所有请求都是
# WinError 10061（目标计算机积极拒绝），网络恢复后立刻正常。
# 这类错误跟账号无关，不能换号、不能罚号，只能原地退避重试。
NET_ERRNOS = (10061, 10060, 10051, 10065, 10054, 10053)
NET_RETRY_MAX = 4          # 首次 + 3 次重试
NET_RETRY_DELAYS = (1.0, 2.0, 4.0)


def _is_net_error(exc):
    """判断异常是不是「连不上上游」的网络层错误（可重试）。"""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException):
            return _is_net_error(reason)
        return True
    if isinstance(exc, (ConnectionError, socket.timeout, TimeoutError)):
        return True
    return getattr(exc, "errno", None) in NET_ERRNOS


class ApiError(Exception):
    def __init__(self, status, message, code="", type_="invalid_request_error", param=None,
                 headers=None):
        Exception.__init__(self, message)
        self.status = status
        self.message = message
        self.code = code or type_
        self.type = type_
        self.param = param
        # 额外响应头（目前只有 429 的 Retry-After 用），由 serve.py 的 _json 原样带出去
        self.headers = headers or {}

    def payload(self):
        return {"error": {"message": self.message, "type": self.type,
                          "param": self.param, "code": self.code}}

def _raise_risk_paused(left=None):
    """风控熔断期内直接 503：一个字节都不往上游发。见 core/risk.py。"""
    msg = ("上游风控期（403/4100404），池内已暂停 %d 秒；"
           "解除可等自动到期或 POST /admin/risk/resume" % left) if left else (
          "上游风控期（403/4100404），池内已暂停；"
          "解除可等自动到期或 POST /admin/risk/resume")
    raise ApiError(503, msg, "risk_paused", "service_unavailable")


# ---------------- 模型 ----------------
def resolve_slot(models, name):
    """把客户端传来的 model 解析成 (上游槽位, 回显名)。

    认三种写法：alias 主名 / alias 的友好别名 alts / 槽位名直传。
    回显名一律用**客户端传进来的那个字符串**，这样用友好名请求时响应体 model 也是友好名。
    """
    name = (name or "").strip()
    if not name:
        raise ApiError(400, "缺少 model 参数", "missing_model")
    low = name.lower()
    for a in models.get("aliases") or []:
        if a["name"] == name:
            return a["slot"], name
        for alt in a.get("alts") or []:
            if alt.lower() == low:          # 友好别名（大小写不敏感）
                return a["slot"], name
        if a["slot"] == name:              # 槽位名直传放行
            return a["slot"], name
    # slot_budgets 里登记过的槽位也认（有些槽位不一定挂 alias，但预算表里有它）
    if name in (models.get("slot_budgets") or {}):
        return name, name
    known = ", ".join([a["name"] for a in models.get("aliases") or []])
    raise ApiError(404, "模型不存在：%s（可用：%s）" % (name, known), "model_not_found")


def models_payload(models, probe=None):
    """对外模型清单。

    ``probe`` 是 `api/admin.py:probe_slots` 落盘的结果；给了就顺手标上每个模型
    所属槽位「上一次探测时上游报的真实模型」，页面据此画「槽位 → 真实模型 → 路由名」。
    """
    probed = (probe or {}).get("slots") or []
    probed_at = (probe or {}).get("at") or ""
    by_slot = {}
    for it in probed:
        if it.get("slot"):
            by_slot[it["slot"]] = it
    data = []
    for a in models.get("aliases") or []:
        caps = a.get("caps") or {"text": True, "image": False, "tools": True, "reasoning": True}
        item = {"id": a["name"], "object": "model", "created": 0,
                "owned_by": "marvis", "marvis_slot": a["slot"],
                "description": a.get("desc", "")}
        # 能力字段没有 OpenAI 标准，几个客户端各认一套，能给的都给上（多的字段会被忽略）
        item["type"] = "vision" if caps.get("image") else "text"
        # `image`（出图）跟 `vision`（吃图）是两件事：这些对话模型都能读图，但没有一个
        # 能出图——生图走 /v1/images/generations，上游按 capabilityId="vedas.image" 路由，
        # 库里只是打个 marvis-image 标签，跟这些别名无关。以前把 caps.image（吃图）同时
        # 填进 image（出图），页面上就显示成「文本 视觉 出图」，是错的。
        item["capabilities"] = {"text": bool(caps.get("text", True)),
                                "vision": bool(caps.get("image")),
                                "image": False,
                                "tools": bool(caps.get("tools")),
                                "reasoning": bool(caps.get("reasoning"))}
        item["modalities"] = ["text", "image"] if caps.get("image") else ["text"]
        # 上下文容量：各客户端读的字段名不一样，主流三种都给（DSH 的模型发现依次认
        # contextWindow / context_window / context_length / max_input_tokens / limit.context）
        if a.get("display"):
            item["name"] = a["display"]
            item["display_name"] = a["display"]      # 有的客户端认这个
        if a.get("alts"):
            item["alt_ids"] = list(a["alts"])        # 友好别名，可直接当 model 传
        cw = a.get("context_window")
        if isinstance(cw, int) and cw > 0:
            item["context_window"] = cw
            item["context_length"] = cw
            item["max_input_tokens"] = cw
            item["contextWindow"] = cw
            item["limit"] = {"context": cw}
        mt = a.get("max_output_tokens")
        if isinstance(mt, int) and mt > 0:
            item["max_output_tokens"] = mt
            item["maxTokens"] = mt
            item["limit"] = dict(item.get("limit") or {}, output=mt)
        hit = by_slot.get(item.get("marvis_slot") or "")
        if hit is not None:
            # 「真实模型」以响应体里的 model 为准：上游会把它解析到的规范模型名回显在体里
            # （deepseek-v4-1-flash-261017 这种），而 Marvis-Actual-Model 头是内部代号
            # （deepseek-v4.1-flash-external），两边写法不一样。头单独留一栏备查。
            item["actual_model"] = hit.get("body_model") or hit.get("actual_model") or ""
            item["actual_header"] = hit.get("actual_model") or ""
            item["actual_ok"] = bool(hit.get("ok"))
            item["probed_at"] = probed_at
        data.append(item)
    out = {"object": "list", "data": data}
    if probed:
        out["slot_probe"] = {"at": probed_at, "auto": bool((probe or {}).get("auto")),
                             "account": (probe or {}).get("account") or {},
                             "slots": probed}
    return out


def model_detail(models, probe, name):
    """单个模型详情：先按 id 精确匹配，再按 alt_ids 大小写不敏感匹配。

    返回 (对象, 实际命中的写法)。对象与 /v1/models 列表里的完全一致——
    详情接口不该凭空多出字段，否则客户端缓存两份不同形状的同名模型。
    槽位名不在这里放行：槽位是内部路由概念，不是对外模型 id。
    """
    name = (name or "").strip()
    if not name:
        raise ApiError(404, "模型不存在：（空）", "model_not_found", param="model")
    pack = models_payload(models, probe)
    data = pack.get("data") or []
    for item in data:
        if item.get("id") == name:
            return item, ""
    low = name.lower()
    for item in data:
        for alt in item.get("alt_ids") or []:
            if str(alt).lower() == low:
                return item, name
    known = ", ".join([i.get("id") or "" for i in data])
    raise ApiError(404, "模型不存在：%s（可用：%s）" % (name, known),
                   "model_not_found", param="model")


# ---------------- 续期 ----------------
def ensure_token(ctx, acc):
    """401 后单飞续期。成功返回新的 accounts 行，失败返回 None。"""
    from cap import login as login_cap
    pool, store, config = ctx["pool"], ctx["store"], ctx["config"]
    if not acc["refresh_token"]:
        return None
    if not pool.lock_refresh(acc["openid"]):
        return None                      # 别人正在续，让调用方按 401 处理（避免互踢）
    try:
        r = login_cap.refresh_token({"openid": acc["openid"], "access_token": acc["access_token"],
                                     "refresh_token": acc["refresh_token"],
                                     "login_type": acc["login_type"], "guid": acc["guid"]},
                                    timeout=min(30, config.get("http_timeout") or 180))
        if not r.get("ok"):
            sys.stderr.write("[refresh] 账号 %s 续期失败：%s (status=%s code=%s msg=%s) → 标记 expired\n"
                             % (acc["id"], r.get("error"), r.get("status"), r.get("code"), r.get("msg")))
            sys.stderr.flush()
            # 续期救不回来：如实标记，别让 /health 继续报 active 骗人
            try:
                pool.set_status(acc["id"], "expired",
                                note="续期失败（%s），需重新加号：POST /admin/login/start" % (r.get("code") or r.get("error")))
            except Exception:
                pass
            return None
        pool.save_refreshed(acc["id"], r["info"])
        return pool.get(acc["id"])
    finally:
        pool.unlock_refresh(acc["openid"])


def _code_of(raw):
    try:
        obj = json.loads((raw or b"").decode("utf-8", "replace"))
        return str(obj.get("code") or "")
    except Exception:
        return ""


_CJK_RANGES = ((0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0x3000, 0x303F),
               (0x3040, 0x30FF), (0xAC00, 0xD7AF), (0xF900, 0xFAFF), (0xFF00, 0xFF60))


def _is_cjk(ch):
    o = ord(ch)
    for lo, hi in _CJK_RANGES:
        if lo <= o <= hi:
            return True
    return False


def _chars_tokens(text):
    """和 anthropic.estimate_tokens 同一套系数：中文 1.5 字/token，其它 4.4 字符/token。"""
    if not text:
        return 0.0
    cjk = 0
    for ch in text:
        if _is_cjk(ch):
            cjk += 1
    return cjk / 1.5 + (len(text) - cjk) / 4.4


def _estimate_input(payload):
    """粗估这次请求的输入 token。只用来写日志 —— 上游拒绝时不会告诉我们体积。

    返回 ``(est, imgs)``。图片按张粗算 1200：真实值取决于分辨率，这里只求量级。
    """
    total, imgs = 0.0, 0

    def walk(item, is_json=False):
        nonlocal total, imgs
        if isinstance(item, str):
            total += len(item) / 3.5 if is_json else _chars_tokens(item)
        elif isinstance(item, list):
            for one in item:
                walk(one, is_json)
        elif isinstance(item, dict):
            kind = item.get("type")
            if kind == "image_url" or "image_url" in item:
                imgs += 1
                total += 1200
                return
            for key in ("text", "content", "arguments", "input", "output"):
                if key in item:
                    walk(item[key], is_json or key in ("arguments", "input", "output"))
            if kind is None and not any(k in item for k in ("text", "content", "arguments", "input", "output")):
                total += len(json.dumps(item, ensure_ascii=False)) / 3.5

    for m in payload.get("messages") or []:
        walk(m.get("content") if isinstance(m, dict) else m)
        if isinstance(m, dict):
            walk(m.get("tool_calls"), True)
            walk(m.get("tool_call_id"))
    walk(payload.get("tools"), True)
    return int(total), imgs


def _classify(ctx, acc, status, raw, payload=None):
    """把上游错误映射成对外错误，并按规则给账号打分。"""
    code = msg = ""
    try:
        obj = json.loads((raw or b"").decode("utf-8", "replace"))
        code, msg = obj.get("code"), obj.get("msg") or obj.get("message")
    except Exception:
        msg = (raw or b"")[:200].decode("utf-8", "replace")
    if status != 200:
        sys.stderr.write("[upstream] status=%s code=%s msg=%s\n" % (status, code, (msg or "")[:160]))
        # 400 只回一句 invalid parameter，光看这句查不出是哪块参数被拒。
        # 这里只记请求形状（消息数、有没有图、图多大、带了哪些键），不落内容，
        # 既能定位又不会把提示词和图片写进日志。
        if status == 400 and isinstance(payload, dict):
            msgs = payload.get("messages") or []
            n_img, img_bytes = 0, 0
            for m in msgs:
                c = m.get("content")
                if isinstance(c, list):
                    for part in c:
                        if isinstance(part, dict) and part.get("type") == "image_url":
                            n_img += 1
                            url = ((part.get("image_url") or {}).get("url") or "")
                            if url.startswith("data:"):
                                img_bytes += len(url.split(",", 1)[-1]) * 3 // 4
            # 角色与关键参数也记下来：只记形状，不记内容。
            # 之前 role="developer" 那次就是靠这个才没继续瞎猜（形状里没有角色就查不出）。
            roles = ",".join(str(m.get("role")) for m in msgs if isinstance(m, dict)) or "-"
            ctypes_ = ",".join(sorted(set(
                "arr" if isinstance(m.get("content"), list) else "str"
                for m in msgs if isinstance(m, dict) and "content" in m))) or "-"
            sys.stderr.write("[upstream] 400 shape: model=%s msgs=%d imgs=%d img_kb=%.0f keys=%s "
                             "roles=%s content=%s tools=%d max_tokens=%s\n"
                             % (payload.get("model"), len(msgs), n_img, img_bytes / 1024.0,
                                ",".join(sorted(payload.keys())), roles[:200], ctypes_,
                                len(payload.get("tools") or []), payload.get("max_tokens")))
            # 3000100「max input token error」只说明超了，不说超多少；请求体积又没别处可查。
            # 这一行给个量级估算，下次再撞就能判断是「本来就大」还是「突然翻倍」。
            est, est_imgs = _estimate_input(payload)
            sys.stderr.write("[input] est=%d msgs=%d tools=%d imgs=%d max_tokens=%s code=%s\n"
                             % (est, len(msgs), len(payload.get("tools") or []),
                                est_imgs, payload.get("max_tokens"), code or "-"))
        sys.stderr.flush()
    if status == 401:
        api = ApiError(401, msg or "登录态过期", code or "unauthorized", "authentication_error")
    elif status == 429:
        api = ApiError(429, msg or "上游限流", code or "rate_limited", "rate_limit_error")
    elif status >= 500:
        api = ApiError(502, msg or "上游错误 %s" % status, code or "upstream_error", "server_error")
    elif status == 400 and str(code) == "4130001":
        api = ApiError(400, msg or "无效模型 id", "model_not_found")
    else:
        api = ApiError(status if 400 <= status < 500 else 502, msg or "上游错误", code or "upstream_error")
    return api, code, msg


def _marvis_meta(hdrs, slot, acc, ms):
    return {
        "slot": slot,
        "account": (acc["openid"] or "")[:6] + "…",
        "actual_model": (hdrs.get("Marvis-Actual-Model") if hdrs else "") or "",
        "routed_model": (hdrs.get("Marvis-Routed-Model") if hdrs else "") or "",
        "experiment": (hdrs.get("Marvis-Experiment-Id") if hdrs else "") or "",
        "trace": (hdrs.get("X-Trace-Id") if hdrs else "") or "",
        "ms": ms,
    }


# ---------------- 预算决策 ----------------
def _has_image(messages):
    for m in messages or []:
        c = m.get("content")
        if isinstance(c, list):
            for b in c:
                if isinstance(b, dict) and b.get("type") == "image_url":
                    return True
    return False


def _model_budget(models, slot):
    """该槽位的推理预算下限（来自 models.json 的 reasoning_budget）。"""
    best = None
    for a in models.get("aliases") or []:
        if a.get("slot") == slot and a.get("reasoning_budget") is not None:
            best = int(a["reasoning_budget"])
            if best:
                return best
    if best is not None:
        return best
    sb = models.get("slot_budgets") or {}
    if slot in sb:
        return int(sb[slot])
    return int(models.get("reasoning_budget_default") or 0)


def _model_caps(models, slot):
    """该槽位的能力表（models.json 的 caps）。找不到时返回空 dict，调用方按「支持」处理。"""
    for a in models.get("aliases") or []:
        if a.get("slot") == slot and isinstance(a.get("caps"), dict):
            return a["caps"]
    return {}


EFFORT_LEVELS = ("none", "low", "medium", "high", "max")


def _normalize_effort(config, raw):
    """把客户端给的思考档位收成上游认的五个值之一。

    2026-11-24 实测 deepseek-v4-1-flash-261017（其余 flash 同）：
      · 不带 reasoning_effort     → 上游照样推理，但把整段推理写进 delta.content
      · reasoning_effort=none     → 同上（696 字全混进正文）
      · reasoning_effort=off      → 上游直接 502 invalid parameter（它不认 off）
      · low / medium / high / max → delta.reasoning_content 正常分离

    也就是说「关掉思考」这件事上游做不到：关只会让它从后门（content）溜出来，
    客户端只能当正文渲染，用户就看到一大段「让我先一步一步来…」。
    所以 off / none / 空 一律抬到 reasoning_effort_floor（默认 low）：
    对客户端是「尽量少想」，对上游是「至少给个档位，把思考分到 reasoning 通道」。
    """
    floor = str(config.get("reasoning_effort_floor") or "low").strip().lower()
    if floor not in EFFORT_LEVELS or floor == "none":
        floor = "low"
    if raw is None:
        return floor
    v = str(raw).strip().lower()
    if not v or v in ("off", "none", "false", "0", "no", "disabled"):
        return floor
    if v in EFFORT_LEVELS:
        return v
    if v in ("xhigh", "x-high", "highest", "ultra", "maximum"):
        return "max"
    if v in ("minimal", "minimum", "min", "tiny", "least"):
        return "low"
    return floor


def _decide_budget(config, models, slot, messages, body, kw):
    """返回 (目标 max_tokens, 是否调整过, 原因)。三层：分档下限 / 事前抬预算 / 客户端未给"""
    cur = int(kw.get("max_tokens") or kw.get("max_completion_tokens") or 0)
    floor = max(int(config.get("reasoning_floor_tokens") or 0), _model_budget(models, slot))
    preempt = int(config.get("preempt_min_tokens") or 0)
    heavy = _has_image(messages) or bool(body.get("tools"))
    target, why = cur, ""
    if floor > 0 and (not cur or cur < floor):
        target, why = floor, "floor"
    if preempt > 0 and heavy and (not target or target < preempt):
        target, why = preempt, "preempt"
    return target, (target != cur), why


def _should_retry(ctx, raw, hdrs, cur_budget):
    """L3 兜底：正文被 reasoning 吃光时，按实测推理量重算预算。"""
    text = (raw or b"").decode("utf-8", "replace")
    try:
        obj = aggregate_sse(text) if chat_cap.is_sse(hdrs, raw or b"") else json.loads(text)
    except Exception:
        return False, 0
    ch = (obj.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    if ch.get("finish_reason") != "length":
        return False, 0
    if len(msg.get("content") or "") >= 8:
        return False, 0
    reasoning = msg.get("reasoning_content") or ""
    if not reasoning:
        return False, 0
    usage = obj.get("usage") or {}
    rt_hint = int(((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0)
    # 上游的 reasoning_tokens 有时低于实际（实测正文 886 字只报 256），
    # 所以取「上游数字」和「按中文字符/2 估算」的较大者
    rt = max(rt_hint, max(1, len(reasoning) // 2))
    cap = int(ctx["config"].get("reasoning_retry_cap") or 4096)
    # 实测：同一问题 max_tokens=768 正文仍空，1024 才出正文，2048/4096 更稳。
    # 所以重试预算 = max(1024, 2×已用推理 + 256)，向上取整到 256 的倍数。
    need = max(1024, 2 * rt + 256)
    need = ((need + 255) // 256) * 256
    need = min(cap, need)
    if need <= int(cur_budget or 0):
        return False, 0
    return True, need


# ---------------- 聊天 ----------------
# ---------------- 分段计时（P3）----------------
# 一次请求四段：取号 / 建连（含 TLS 握手）/ 首字节 / 总耗时。放在线程本地，因为
# 同一个处理线程里 chat() 先跑、_record() 后落库，中间不跨线程。
_TL = threading.local()


def _timing_reset():
    _TL.t = {}


def _timing_set(**kw):
    cur = getattr(_TL, "t", None)
    if cur is None:
        cur = _TL.t = {}
    cur.update(kw)


def _timing_get():
    return dict(getattr(_TL, "t", None) or {})


def _norm_roles(messages):
    """把上游不认的角色降级掉。

    OpenAI 新版的 `developer`（system 的替代写法）上游没有这个角色，
    原样发过去会直接 400 invalid parameter（code 3000101），实测 ms=0 秒拒。
    这类请求本身完全合法，只是角色名新，改成 system 就能跑。
    """
    out, n = [], 0
    for m in messages:
        if isinstance(m, dict) and m.get("role") == "developer":
            m = dict(m)
            m["role"] = "system"
            n += 1
        out.append(m)
    if n:
        sys.stderr.write("[norm] developer -> system x%d (msgs=%d)\n" % (n, len(out)))
    return out


def chat(ctx, body, client_key):
    pool, config, models = ctx["pool"], ctx["config"], ctx["models"]
    slot, name = resolve_slot(models, body.get("model"))
    # 风控熔断期：一个字节都不往上游发。见 core/risk.py 的说明。
    _paused, _left = risk_cap.active()
    if _paused:
        _raise_risk_paused(_left)
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ApiError(400, "messages 必须是非空数组", "invalid_messages", param="messages")
    messages = _norm_roles(messages)
    want_stream = bool(body.get("stream"))
    session_id = body.get("user") or body.get("session_id") or ""
    kw = dict((k, body.get(k)) for k in PASS_KEYS if k in body and k != "session_id")
    # 思考档位收口：不传、传 none、传 off 都会让上游把整段推理写进正文（详见 _normalize_effort）。
    # 只对支持推理的槽位做 —— hy3 / 视觉档传了会被上游当非法参数。
    if _model_caps(models, slot).get("reasoning", True):
        _raw_effort = body.get("reasoning_effort")
        if _raw_effort is None:
            _raw_effort = body.get("reasoningEffort")   # 有的客户端用驼峰
        kw["reasoning_effort"] = _normalize_effort(config, _raw_effort)
    else:
        kw.pop("reasoning_effort", None)
    # 上游只认 max_tokens。max_completion_tokens 是 OpenAI 的新名字，两个都传时容易被上游
    # 当成重复字段（实测有些模型直接 400 code 3000101）——一律只留 max_tokens，另一个必定丢弃。
    if kw.get("max_completion_tokens") is not None:
        if not kw.get("max_tokens"):
            kw["max_tokens"] = kw["max_completion_tokens"]
        kw.pop("max_completion_tokens", None)
    if want_stream:
        kw.setdefault("stream_options", None)
        kw.pop("stream_options", None)

    _timing_reset()
    _t_pick = time.time()
    acc = pool.pick(client_key, session_id, respect_limit=True, reserve=True)
    _timing_set(pick_ms=int((time.time() - _t_pick) * 1000), slot=slot)
    if acc is None:
        cid = pool.current_id()
        if cid and pool.over_limit(cid):
            # 在岗号只是「忙」，不是坏了：给 429 + Retry-After，客户端才会退避后重试。
            # 以前这里统一报 503，客户端只会当成服务故障，不会等。
            cap = int(config.get("account_max_concurrency") or 0)
            raise ApiError(429, "在岗账号 #%d 并发已满（上限 %d）；客户端退避重试即可，"
                                "不要自动换号" % (cid, cap),
                           "account_busy", "rate_limit_error", headers={"Retry-After": "2"})
        if cid:
            raise ApiError(503, "在岗账号 #%d 当前不可用（已停用或已失效）；"
                                "不会自动换号，请在控制台「账号池」点切到此号"
                           % cid, "current_account_unavailable", "service_unavailable")
        # 区分「没有号」和「号都在忙」：前者要用户去加号，后者让客户端退避重试
        if pool.counts().get("active"):
            raise ApiError(429, "所有账号并发已满（account_max_concurrency），请稍后重试",
                           "account_busy", "rate_limit_error", headers={"Retry-After": "2"})
        raise ApiError(503, "账号池里没有可用账号，请先在 /admin/login/start 加号", "no_account", "service_unavailable")
    # pick(..., reserve=True) 已经原子预留并发名额；后续统一由 _rel()/finally 释放。
    # rel_id 记住「名额是哪个号的」：风控切号后 acc 会指向新号，用 acc["id"] 释放会把
    # 旧号的名额永久漏掉（计数只增不减，最后卡在 account_max_concurrency）。
    rel_id = acc["id"]
    rel_done = False

    def _rel():
        nonlocal rel_done
        if not rel_done:
            rel_done = True
            pool.release(rel_id)

    # 预算决策：推理模型把 max_tokens 当「思考+正文」总预算，太小时正文一个字都轮不到。
    # 三层 = 分档下限(models.json) / 带图带 tools 事前抬 / 客户端没给时兜底。
    target, raised, why = _decide_budget(config, models, slot, messages, body, kw)
    if target:
        kw["max_tokens"] = target
    retried = None

    # 护栏：同一段 system 上次用哪个等级过的，这次直接用（L1 策略记忆）
    grd_fp = guard_cap.fingerprint(messages)
    grd_level = 0 if guard_cap.breaker_open() else guard_cap.recall(ctx, grd_fp)
    if grd_level:
        sys.stderr.write("[guard] 命中策略记忆 fp=%s level=%d\n" % (grd_fp, grd_level))
        sys.stderr.flush()
    payload = chat_cap.body(slot, messages, want_stream, level=grd_level, ctx=ctx, **kw)
    # 风控自愈：4100404 二次命中时先换一枚设备指纹再重试，换过仍失败才整池暂停
    q36_rotated = False
    acc_switched = False

    def _rotate_qimei(stream_flag):
        """换设备码并刷新手里的账号行。返回 True 表示换好了、可以重试。"""
        nonlocal acc, q36_rotated
        if q36_rotated or not config.get("risk_rotate_qimei", True):
            return False
        q36_rotated = True
        newq = pool.rotate_qimei36(acc["id"])
        if not newq:
            return False
        fresh = pool.get(acc["id"])
        if fresh is not None:
            acc = fresh
        wait = float(config.get("risk_rotate_wait_sec", 3) or 0)
        sys.stderr.write("[risk] 4100404 → 账号 #%d 换设备码 %s，等 %.0fs 再试%s\n"
                         % (acc["id"], newq, wait, "（流式）" if stream_flag else ""))
        sys.stderr.flush()
        if wait > 0:
            time.sleep(wait)
        return True
    def _switch_account(stream_flag):
        """换到池里另一个正常号。返回 True 表示换好了、可以重试。单请求只换一次。"""
        nonlocal acc, acc_switched
        if acc_switched or not config.get("risk_switch_account", True):
            return False
        acc_switched = True
        new = pool.switch_active(acc["id"])
        if new is None:
            sys.stderr.write("[risk] 4100404 → 池里没有别的正常号可切\n")
            sys.stderr.flush()
            return False
        nonlocal rel_id, rel_done
        old_id, acc = acc["id"], new
        # 名额跟着换号走：归还旧号的，占住新号的（不换的话旧号计数会永久泄漏）
        try:
            pool.release(rel_id)
            pool.acquire(acc["id"])
            rel_id = acc["id"]
            rel_done = False
        except Exception:
            pass
        sys.stderr.write("[risk] 4100404 → 账号 #%d 仍在风控，切到 #%d 重试%s\n"
                         % (old_id, acc["id"], "（流式）" if stream_flag else ""))
        sys.stderr.flush()
        return True

    # 循环里处理四类重试：401 续期、403 护栏升级、403 风控换码、预算不足重算
    for attempt in range(1, 7):
        try:
            meta = chat_cap.request_meta(slot)
            if want_stream:
                resp = chat_cap.stream(acc, config, payload, meta=meta)
                st = getattr(resp, "status", 200)
                _ti = meta.get("_timing") or {}
                _timing_set(connect_ms=_ti.get("connect_ms"), reused=_ti.get("reused"))
                if st != 200:
                    # 上游在建立流之前就拒了（403/401/429/5xx）：读原文按状态码分类
                    try:
                        raw_err = resp.read()
                    except Exception:
                        raw_err = b""
                    resp.close()
                    if st == 401:
                        if attempt == 1:
                            new_acc = ensure_token(ctx, acc)
                            if new_acc is not None:
                                acc = new_acc
                                continue
                    if st == 403 and _code_of(raw_err) == "4100406" and grd_level < guard_cap.MAX_LEVEL:
                        grd_level += 1
                        guard_cap.note_fail()
                        sys.stderr.write("[guard] 403 4100406 → 升级护栏到 level %d（流式）\n" % grd_level)
                        sys.stderr.flush()
                        payload = chat_cap.body(slot, messages, want_stream,
                                                level=grd_level, ctx=ctx, **kw)
                        continue
                    if st == 403 and _code_of(raw_err) == "4100404" and _rotate_qimei(True):
                        continue
                    if st == 403 and _code_of(raw_err) == "4100404" and _switch_account(True):
                        continue
                    if st == 403 and _code_of(raw_err) == "4100404":
                        # 换过设备码（或换码被关掉/没换成）仍是风控码 → 不是单账号问题，整池暂停
                        _until = risk_cap.pause(config.get("risk_pause_sec") or 900,
                                                "403/4100404")
                        sys.stderr.write("[risk] 4100404 二次命中 → 池内暂停到 %s（流式）\n"
                                         % iso(_until))
                        sys.stderr.flush()
                        _record(ctx, client_key, name, slot, acc, {}, 0, True, st)
                        _rel()
                        _raise_risk_paused()
                    if st == 403 and attempt == 1:
                        sys.stderr.write("[upstream] 403 首次命中，1.0s 后重试一次（流式）\n")
                        sys.stderr.flush()
                        time.sleep(1.0)
                        continue
                    api, code, msg = _classify(ctx, acc, st, raw_err, payload)
                    if st == 401:
                        pool.on_unauthorized(acc["id"])
                    elif st == 429:
                        cd = pool.on_throttled(acc["id"])
                        sys.stderr.write("[throttle] 账号 %s 429 → 冷却 %ds（流式）\n"
                                         % (acc["id"], int(cd)))
                        sys.stderr.flush()
                    elif st >= 500:
                        pool.on_server_error(acc["id"])
                    _record(ctx, client_key, name, slot, acc, {}, 0, True, st)
                    _rel()
                    raise api
                if grd_level > 0:
                    guard_cap.remember(ctx, grd_fp, grd_level)
                    guard_cap.note_ok()
                return ("stream", name, slot, acc, resp, {"budget_raised": raised})
            status, hdrs, raw, ms = chat_cap.call(acc, config, payload, meta=meta)
        except device_cap.MarvisExtError as e:
            sys.stderr.write("[marvis_ext] %s\n" % e)
            sys.stderr.flush()
            _record(ctx, client_key, name, slot, acc, {}, 0, want_stream, 503)
            _rel()
            raise ApiError(503, str(e), "uskey_ticket_failed", "server_error")
        except ApiError:
            # _classify 已经把上游 4xx 翻译成对外的 ApiError（状态码、code、param 都在里面），
            # 原样抛给客户端；再包一层 502 会让 400 变成「连接上游失败」，排查全靠猜。
            raise
        except Exception as e:
            sys.stderr.write("[upstream] %s: %s | body_keys=%s\n" % (type(e).__name__, e, sorted(k for k in body)))
            sys.stderr.flush()
            if _is_net_error(e) and attempt < NET_RETRY_MAX:
                # 网络瞬断：账号名额在重试期间仍由本请求持有，避免重新 acquire 突破并发上限。
                delay = NET_RETRY_DELAYS[min(attempt - 1, len(NET_RETRY_DELAYS) - 1)]
                sys.stderr.write("[net] 上游不可达，%.1fs 后重试（%d/%d）\n"
                                 % (delay, attempt, NET_RETRY_MAX - 1))
                sys.stderr.flush()
                time.sleep(delay)
                continue
            _rel()
            raise ApiError(502, "连接上游失败：%s" % e, "upstream_unreachable", "server_error")

        _ti = meta.get("_timing") or {}
        _timing_set(connect_ms=_ti.get("connect_ms"), reused=_ti.get("reused"))
        if status == 200:
            if not want_stream and retried is None:
                need, new_budget = _should_retry(ctx, raw, hdrs, kw.get("max_tokens"))
                if need:
                    retried = {"budget_from": kw.get("max_tokens"), "budget_to": new_budget}
                    kw["max_tokens"] = new_budget
                    payload = chat_cap.body(slot, messages, want_stream, **kw)
                    continue
            _rel()
            if grd_level > 0:
                guard_cap.remember(ctx, grd_fp, grd_level)
                guard_cap.note_ok()
            return ("json", name, slot, acc, raw, hdrs, ms, raised, retried, why)

        if status == 403 and _code_of(raw) == "4100406" and grd_level < guard_cap.MAX_LEVEL:
            grd_level += 1
            guard_cap.note_fail()
            sys.stderr.write("[guard] 403 4100406 → 升级护栏到 level %d\n" % grd_level)
            sys.stderr.flush()
            payload = chat_cap.body(slot, messages, want_stream, level=grd_level, ctx=ctx, **kw)
            continue
        if status == 403 and _code_of(raw) == "4100404" and _rotate_qimei(False):
            continue
        if status == 403 and _code_of(raw) == "4100404" and _switch_account(False):
            continue
        if status == 403 and _code_of(raw) == "4100404":
            # 换过设备码、也试过切号，仍是风控码 → 大概率是出口 IP/环境级，整池暂停
            _until = risk_cap.pause(config.get("risk_pause_sec") or 900, "403/4100404")
            sys.stderr.write("[risk] 4100404 二次命中 → 池内暂停到 %s\n" % iso(_until))
            sys.stderr.flush()
            _record(ctx, client_key, name, slot, acc, {}, 0, False, status)
            _rel()
            _raise_risk_paused()
        if status == 403 and attempt == 1:
            # 上游偶发 403（像 WAF/风控），换一次机会，不计罚分
            sys.stderr.write("[upstream] 403 首次命中，1.0s 后重试一次\n")
            sys.stderr.flush()
            time.sleep(1.0)
            continue
        if status == 401:
            if attempt == 1:
                new_acc = ensure_token(ctx, acc)
                if new_acc is not None:
                    acc = new_acc
                    continue
        api, code, msg = _classify(ctx, acc, status, raw, payload)
        if status == 401:
            pool.on_unauthorized(acc["id"])
        elif status == 429:
            pool.on_throttled(acc["id"])
            sys.stderr.write("[throttle] 账号 %s 429（只记一次失败，不换号）\n" % (acc["id"],))
            sys.stderr.flush()
        elif status >= 500:
            pool.on_server_error(acc["id"])
        _record(ctx, client_key, name, slot, acc, {}, 0, want_stream, status)
        _rel()
        raise api


def build_json_response(ctx, name, slot, acc, raw, hdrs, ms, raised=False, retried=None, why=""):
    """把上游响应规整成对外 completion（含 SSE 聚合分支）。"""
    text = (raw or b"").decode("utf-8", "replace")
    if chat_cap.is_sse(hdrs, raw or b""):
        obj = aggregate_sse(text)
    else:
        try:
            obj = json.loads(text)
        except Exception:
            raise ApiError(502, "上游返回的不是 JSON：%s" % text[:160], "bad_upstream", "server_error")
    obj["model"] = name
    obj["id"] = obj.get("id") or ("chatcmpl-" + uuid.uuid4().hex[:24])
    obj["created"] = obj.get("created") or int(now())
    obj["_marvis"] = _marvis_meta(hdrs, slot, acc, ms)
    if raised:
        obj["_marvis"]["budget_raised"] = True
        obj["_marvis"]["budget_reason"] = why
    if retried:
        obj["_marvis"]["retried"] = True
        obj["_marvis"].update(retried)
    usage = obj.get("usage") or {}
    ctx["pool"].on_success(acc["id"])
    _record(ctx, "", name, slot, acc, usage, ms, False, 200,
            actual_model=(hdrs.get("Marvis-Actual-Model") or "") if hdrs else "")
    return obj


def aggregate_sse(text):
    """把 SSE 文本聚合成一条非流式 completion（含 tool_calls 拼装）。"""
    out = {"object": "chat.completion", "choices": []}
    content, reasoning = [], []
    finish = None
    tool_calls = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except Exception:
            continue
        if obj.get("usage"):
            out["usage"] = obj["usage"]
        for ch in obj.get("choices") or []:
            d = ch.get("delta") or ch.get("message") or {}
            if d.get("content"):
                content.append(d["content"])
            if d.get("reasoning_content"):
                reasoning.append(d["reasoning_content"])
            for tc in d.get("tool_calls") or []:
                idx = tc.get("index", 0)
                slot = tool_calls.setdefault(idx, {"id": "", "type": "function",
                                                   "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["function"]["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["function"]["arguments"] += fn["arguments"]
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
    msg = {"role": "assistant", "content": "".join(content) or None}
    if reasoning:
        msg["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        msg["tool_calls"] = [tool_calls[k] for k in sorted(tool_calls)]
        msg["content"] = None
    out["choices"] = [{"index": 0, "message": msg,
                       "finish_reason": finish or ("tool_calls" if tool_calls else "stop")}]
    return out


def stream_chunks(ctx, name, slot, acc, resp, client_key="", t0=None):
    """逐块转发上游 SSE，并把 id/model 改写成对外的。

    客户端断连时（serve 层捕获 BrokenPipe 后 close 本生成器）会走到 finally：
    关掉上游连接 → 上游请求被中止，不会在后台继续跑完。
    """
    rid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(now())
    t0 = t0 or now()
    first = True
    chars = 0          # 兜底估算（上游正常会在流里带 usage，见 usage_latest）
    first_ms = None    # 首 token 时间（ms，从 t0 起算）
    reason_chars = 0
    usage_latest = None
    saw_finish = False
    stream_status = 0
    upstream_done = False
    live.begin(rid, name, acc["id"])    # 实时输出速度：在途登记
    try:
        for kind, data in chat_cap.iter_sse(resp):
            if kind == "done":
                upstream_done = True
                break
            if kind in ("timeout", "error"):
                stream_status = 502
                break
            if kind in ("ping", "other"):
                continue
            try:
                obj = json.loads(data)
            except Exception:
                continue
            obj["id"] = rid
            obj["model"] = name
            obj["created"] = created
            if obj.get("usage"):
                # 实测：用量只在最后一包出现，前面的 chunk 里 usage 都是 null，
                # 所以中途的实时速度只能按字符估（见 core/live.py 的说明）。
                usage_latest = obj["usage"]
            if obj.get("choices"):
                d = obj["choices"][0].get("delta") or {}
                if d.get("content"):
                    chars += len(d["content"])
                if d.get("reasoning_content"):
                    reason_chars += len(d["reasoning_content"])
                if d.get("content") or d.get("reasoning_content"):
                    if first_ms is None:
                        first_ms = int((now() - t0) * 1000)
                    live.tick_chars(rid, chars + reason_chars, name, acc["id"])
                if obj["choices"][0].get("finish_reason"):
                    saw_finish = True
                if first:
                    d.setdefault("role", "assistant")
                    first = False
            yield "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"
        if not upstream_done:
            # 有的上游不发 [DONE]，最后一包带 finish_reason / usage 后直接关连接；
            # 这算正常结束（否则会误记 502，客户端也拿不到结尾）。
            if stream_status == 0 and (saw_finish or usage_latest):
                upstream_done = True
            else:
                if stream_status == 0:  # 真截断
                    stream_status = 502
                try:
                    ctx["pool"].on_server_error(acc["id"])
                except Exception:
                    pass
                return
        stream_status = 200
        ctx["pool"].on_success(acc["id"])
        yield "data: [DONE]\n\n"
    finally:
        try:
            resp.close()
        except Exception:
            pass
        # 流式请求也要落一条用量（token 数按字符估算：中文约 2 字符 = 1 token）
        try:
            est = chars // 2 + reason_chars // 2
            if usage_latest:
                u = dict(usage_latest)
                u.setdefault("completion_tokens", est)
                u["total_tokens"] = int(u.get("prompt_tokens") or 0) + int(u.get("completion_tokens") or 0)
            else:
                u = {"completion_tokens": est, "total_tokens": est,
                     "completion_tokens_details": {"reasoning_tokens": reason_chars // 2}}
            # 注意 ms 统一用毫秒（非流式那边也是毫秒），之前这里直接传了秒，统计表里
            # 流式请求的耗时一直是 2.9 这种诡异小数
            total_ms = int((now() - t0) * 1000)
            _record(ctx, client_key, name, slot, acc, u, total_ms, True,
                    stream_status,
                    actual_model=(resp.headers.get("Marvis-Actual-Model") or "") if resp else "",
                    ttft_ms=first_ms or 0)
        except Exception:
            pass
        try:
            real_tokens = (usage_latest or {}).get("completion_tokens")
            decode_ms = None
            if first_ms is not None:
                decode_ms = max(0, int((now() - t0) * 1000) - first_ms)
            live.end(rid, chars + reason_chars, real_tokens, name, decode_ms=decode_ms)
        except Exception:
            pass
        # 流结束（正常/断连）都要把并发名额还回去
        try:
            ctx["pool"].release(acc["id"])
        except Exception:
            pass


def _cache_tokens(usage):
    """上游 usage 里的缓存命中数。两种写法都见过：cache_read_tokens / cached_tokens。"""
    d = (usage or {}).get("prompt_tokens_details") or {}
    return int(d.get("cache_read_tokens") or d.get("cached_tokens") or 0)


def _record(ctx, client_key, name, slot, acc, usage, ms, stream, status, actual_model="", ttft_ms=0):
    _tm = _timing_get()
    """落一条用量。`actual_model` 是上游响应头里的真名（Marvis-Actual-Model），
    `model` 只是客户端传进来的壳子名 —— 费用估算必须认前者，判断见 console/static/js/pricing.js。"""
    try:
        ctx["store"].x(
            "INSERT INTO usage(at,iso,model,slot,account_id,prompt_tokens,completion_tokens,"
            "total_tokens,ms,stream,status,reasoning_tokens,actual_model,cache_tokens,ttft_ms,"
            "pick_ms,connect_ms)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now(), iso(), name, slot, acc["id"], int(usage.get("prompt_tokens") or 0),
             int(usage.get("completion_tokens") or 0), int(usage.get("total_tokens") or 0),
             ms, 1 if stream else 0, status,
             int(((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0),
             actual_model or "", _cache_tokens(usage), int(ttft_ms or 0),
             int(_tm.get("pick_ms") or 0), int(_tm.get("connect_ms") or 0)))
        if ms:
            sys.stderr.write("[timing] slot=%s pick=%sms connect=%sms%s ttft=%sms total=%dms\n"
                             % (slot, _tm.get("pick_ms", 0), _tm.get("connect_ms", 0),
                                "（复用）" if _tm.get("reused") else "",
                                ttft_ms or 0, ms))
            sys.stderr.flush()
    except Exception:
        pass


# ---------------- 生图 ----------------
IMAGE_MODEL = "marvis-image"

# 生图链路上游不按 model 路由（走 JSON-RPC metadata.capabilityId="vedas.image"），
# 库里这个字段纯粹是标签。为避免把对话模型名记进生图任务（按 model 统计会失真），
# 任何非生图标签一律归一成 IMAGE_MODEL。
IMAGE_MODEL_ALIASES = {"marvis-image", "marvis_image", "image", "marvis-image-1"}


def normalize_image_model(model):
    """返回 (归一后的标签, 是否发生过改写)。"""
    m = (model or "").strip()
    if not m:
        return IMAGE_MODEL, False
    if m.lower() in IMAGE_MODEL_ALIASES:
        return IMAGE_MODEL, m != IMAGE_MODEL
    return IMAGE_MODEL, True


def parse_size(size, allowed=None):
    """把 size 归一成 "宽x高"。

    2026-12-01 起支持非正方形：上游按文字里的「尺寸 WxH」出图，实测
    1024x768 直接出 1024x768（52 秒、单张）。正方形仍按 image_sizes 白名单
    收着（512/768/1024/1280 实测过），非正方形按下面的通用边界收：
    每边 256~2048、长短边比不超过 3:1、总像素不超过 2048×2048。

    allowed 为空时正方形也不查白名单（自检脚本会那样调）。
    """
    raw = str(size if size is not None else "").strip().lower().replace("*", "x")
    # 显式要「随机」：返回空串，下游不写尺寸，让上游自己挑。
    if raw in ("random", "auto", "随机", "自动"):
        return ""
    if not raw:
        raw = "1024"
    if "x" in raw:
        a, _, b = raw.partition("x")
        try:
            w, h = int(a), int(b)
        except ValueError:
            raise ApiError(400, "size 写法不对：%s（示例 1024x1024 或 1024x768）" % size, "invalid_size")
    else:
        try:
            w = h = int(raw)
        except ValueError:
            raise ApiError(400, "size 写法不对：%s" % size, "invalid_size")

    if w == h:
        if allowed and w not in allowed:
            raise ApiError(400, "不支持的尺寸 %d×%d（可用：%s）"
                           % (w, w, "、".join("%dx%d" % (x, x) for x in allowed)),
                           "invalid_size", param="size")
        return "%dx%d" % (w, h)

    lo, hi = 256, 2048
    if not (lo <= w <= hi and lo <= h <= hi):
        raise ApiError(400, "非正方形尺寸每边要在 %d~%d 之间（当前 %dx%d）" % (lo, hi, w, h),
                       "invalid_size", param="size")
    if max(w, h) / float(min(w, h)) > 3.0:
        raise ApiError(400, "长短边比不能超过 3:1（当前 %dx%d）" % (w, h),
                       "invalid_size", param="size")
    return "%dx%d" % (w, h)


def images_generation(ctx, body, client_key=""):
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        raise ApiError(400, "prompt 不能为空", "invalid_prompt", param="prompt")
    cfg = ctx["config"]
    n = int(body.get("n") or 1)
    max_n = int(cfg.get("image_max_n") or 4)
    if n < 1 or n > max_n:
        raise ApiError(400, "n 取值范围 1~%d（上游一次任务只出一张，n>1 会拆成 N 个任务）" % max_n,
                       "unsupported_n", param="n")
    size = parse_size(body.get("size"), cfg.get("image_sizes") or None)
    raw_model = body.get("model")
    model, rewritten = normalize_image_model(raw_model)
    if rewritten:
        sys.stderr.write("[image] model 归一化 %r -> %s（生图按 capabilityId 路由，模型名仅作标签）\n"
                         % (raw_model, model))
    tasks = ctx["tasks"]
    try:
        items = tasks.submit_many(prompt, str(size), n, client_key=client_key, model=model)
    except Exception as e:
        if e.__class__.__name__ == "TaskQueueFull":
            raise ApiError(429, "%s；等前面几张跑完再提交" % e,
                           "image_queue_full", "rate_limit_error",
                           headers={"Retry-After": "10"})
        raise
    task = items[0]

    if body.get("wait"):
        deadline = now() + float(cfg.get("image_timeout") or 480)
        ids = [t["id"] for t in items]
        while now() < deadline:
            cur = [tasks.get(i) for i in ids]
            if all(c["status"] in ("completed", "failed") for c in cur):
                break
            time.sleep(1.5)
        cur = [tasks.get(i) for i in ids]
        ok = [c for c in cur if c["status"] == "completed"]
        if not ok:
            raise ApiError(502, "生图失败：%s" % (cur[0]["error"] or cur[0]["status"]),
                           "image_failed", "server_error")
        out = {"created": cur[0]["created"], "data": [{"url": c["data"][0]["url"]} for c in ok]}
        if len(ok) != n:
            out["errors"] = [{"id": c["id"], "error": c["error"] or c["status"]}
                             for c in cur if c["status"] != "completed"]
        return out

    if n == 1:
        task["status_url"] = "/v1/images/tasks/" + task["id"]
        return task
    # n>1：批量形状，每张单独可查
    return {
        "id": "batch_" + uuid.uuid4().hex[:16],
        "object": "image.generation.batch",
        "created": task["created"],
        "n": n,
        "size": str(size) or "random",
        "model": model,
        "items": [{**t, "status_url": "/v1/images/tasks/" + t["id"]} for t in items],
    }


def image_task(ctx, task_id):
    t = ctx["tasks"].get(task_id)
    if t is None:
        raise ApiError(404, "任务不存在：%s" % task_id, "task_not_found")
    return t
