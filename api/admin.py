# -*- coding: utf-8 -*-
"""管理面：加号（出链接 / 收回填）、账号池、用量、清理。只监听 127.0.0.1。"""
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from cap import chat as chat_cap
from cap import login as login_cap
from cap import guard as guard_cap
from cap import uskey as uskey_cap
from core.store import iso, now
from core import risk as risk_cap
from core.version import VERSION


class AdminError(Exception):
    def __init__(self, status, message):
        Exception.__init__(self, message)
        self.status = status
        self.message = message


def _public_note(hint):
    """账号备注是否该露给用户看。

    "recon 实测链路取得的凭证"、"added by exchange-url" 这类是实现细节/取证痕迹，
    外露只会让人以为这台机器在被谁用。只放行「人写的说明」，并截到 24 字以免撑坏表格。
    用量明细与最近请求两处共用这一口径（原来是各写一遍同样的条件）。
    """
    h = (hint or "").strip().lower()
    if not h or "recon" in h or "added by" in h:
        return ""
    return h[:24]


# ---------------- 加号 ----------------
def login_start(ctx, body=None):
    store = ctx["store"]
    lt = str((body or {}).get("type") or (body or {}).get("login_type") or "QC").upper()
    if lt not in login_cap.LOGIN_TYPE:
        raise AdminError(400, "type 只能是 QC 或 WX")
    state = uuid.uuid4().hex[:8]
    guid = uuid.uuid4().hex
    store.x("INSERT OR REPLACE INTO login_pending(state,guid,login_type,at) VALUES(?,?,?,?)",
            (state, guid, lt, now()))
    # 只留最近 10 条「还没走完的」。
    # 早先只按 at 保留 10 条，成功兑换或放弃的记录没人删，7 条里最老的一条躺了 4 天 ——
    # 它不会撞上别人（state 是随机 8 位），但会让 --state 缺省的 exchange 落到一条
    # 早就过期的记录上（L72 就是「没有 state 就取最近一条」），拿旧的 guid 去兑换必失败。
    # 所以这里顺带清掉 24 小时前的：微信授权 5 分钟就过期，留一天已经够宽容。
    store.x("DELETE FROM login_pending WHERE at < ?", (now() - 24 * 3600,))
    store.x("DELETE FROM login_pending WHERE state NOT IN "
            "(SELECT state FROM login_pending ORDER BY at DESC LIMIT 10)")
    hint = ("这个链接在手机浏览器里打开 → 登录 → 授权 → 复制落地页的整段内容（JSON 正文优先，"
            "其次是地址栏整条 URL）→ POST /admin/login/exchange {\"text\": \"...\"}")
    if lt == "WX":
        hint = ("微信登录：把链接发到另一台设备用微信扫码/打开（同机浏览器通常会要求「用微信打开」）"
                "→ 授权后同样把落地页整段内容回填 POST /admin/login/exchange")
    return {
        "ok": True, "state": state, "guid": guid,
        "login_type": lt,
        "url": login_cap.authorize_url(state, lt),
        "hint": hint,
        "expires_note": "本链接约 5 分钟有效，别重复点 start（会换 state）",
    }


def login_exchange(ctx, body):
    text = (body.get("text") or body.get("url") or body.get("code") or "").strip()
    if not text:
        raise AdminError(400, "text 不能为空：把落地页整段内容或地址栏 URL 整个发过来")
    store, pool = ctx["store"], ctx["pool"]

    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except Exception as e:
            raise AdminError(400, "看起来是 JSON 但解析失败：%s" % e)
        info = login_cap._normalize(obj.get("user_info") or obj.get("userInfo") or {})
        if not info:
            raise AdminError(400, "这段 JSON 里没有 user_info/access_token")
        return _save(ctx, info, "paste-json")

    code, state = login_cap.parse_callback(text)
    if not code:
        raise AdminError(400, "没找到 code：确认复制的是落地页地址栏，或整段 JSON")
    pend = None
    if state:
        pend = store.q1("SELECT * FROM login_pending WHERE state=?", (state,))
    if pend is None:
        pend = store.q1("SELECT * FROM login_pending ORDER BY at DESC LIMIT 1")
    guid = (pend["guid"] if pend else "") or uuid.uuid4().hex
    login_type = pend["login_type"] if pend else "QC"

    r = login_cap.exchange(code, state, guid, login_type,
                           config=ctx.get("config"), ctx=ctx)
    if not r.get("ok"):
        raise AdminError(400, "兑换失败：%s (status=%s code=%s msg=%s)"
                         % (r.get("error"), r.get("status"), r.get("code"), r.get("msg")))
    info = r["info"]
    info["guid"] = guid
    info["login_type"] = login_type
    if pend:
        store.x("DELETE FROM login_pending WHERE state=?", (pend["state"],))
    return _save(ctx, info, "login-here")


def _save(ctx, info, source):
    pool = ctx["pool"]
    if not info.get("openid") or not info.get("access_token"):
        raise AdminError(400, "缺 openid 或 access_token")
    acc_id = pool.add_account(info, note="added by " + source)
    pool.wait_qimei36(acc_id)          # 新号在场时先拿到它的设备指纹，探活才有意义
    row = pool.get(acc_id)
    probe = chat_cap.probe({"openid": row["openid"], "access_token": row["access_token"],
                            "guid": row["guid"], "login_type": row["login_type"],
                            "qimei36": row["qimei36"]}, ctx["config"])
    return {"ok": True, "id": acc_id, "openid": (row["openid"] or "")[:6] + "…",
            "token_len": len(row["access_token"] or ""),
            "has_refresh": bool(row["refresh_token"]),
            "probe": probe, "source": source}


# ---------------- 账号池 ----------------
def accounts(ctx, body=None, detail=False):
    """账号池。detail=True 时额外带上「今天用了多少」和「上游额度还剩多少」。

    额度是上游网络调用（最慢 25 秒），所以页面先按基础字段渲染，钱包那一段后到再填；
    snapshot_all 自带 60 秒缓存，和概览页共用同一份，不会因为多开一页多打上游。
    """
    pool = ctx["pool"]
    rows = pool.masked()
    active_id = pool.current_id()
    for r in rows:
        r["inflight"] = pool.inflight(r["id"])
        r["current"] = (int(r["id"]) == active_id)
        real = pool.get(r["id"])
        r["tail"] = (real["openid"] or "")[-6:] if real is not None else ""
        # 账号级设备指纹；空串 = 沿用 config.marvis_qimei36 的全局值
        q36 = (real["qimei36"] or "") if real is not None else ""
        r["qimei36"] = q36
        r["qimei_short"] = (q36[:8] + "…") if q36 else ""
    out = {"ok": True, "counts": pool.counts(), "accounts": rows,
           "account_mode": "manual",
           "active_id": active_id}
    if not detail:
        return out

    since = _local_midnight()
    agg = {}
    for row in ctx["store"].q(
            "SELECT account_id, prompt_tokens, cache_tokens, completion_tokens"
            " FROM usage WHERE at >= ?", (since,)):
        a = agg.setdefault(int(row["account_id"] or 0),
                           {"requests": 0, "prompt": 0, "completion": 0, "spend": 0.0})
        p_tok = int(row["prompt_tokens"] or 0)
        c_tok = int(row["completion_tokens"] or 0)
        k_tok = int(row["cache_tokens"] or 0)
        a["requests"] += 1
        a["prompt"] += p_tok
        a["completion"] += c_tok
        a["spend"] += (p_tok - k_tok + c_tok) / 2.0
    for r in rows:
        t = agg.get(int(r["id"]), {"requests": 0, "prompt": 0, "completion": 0, "spend": 0.0})
        t["spend"] = int(t["spend"])
        r["today"] = t

    try:
        from cap import wallet as wallet_cap
        snap = wallet_cap.snapshot_all(ctx)
        by_id = {int(w["id"]): w for w in (snap.get("accounts") or [])}
    except Exception as e:
        by_id = {}
        out["wallet_error"] = str(e)[:200]
    for r in rows:
        w = by_id.get(int(r["id"]))
        r["wallet"] = ({"ok": bool(w.get("ok")), "used": w.get("used"),
                        "total": w.get("total"), "percent": w.get("percent"),
                        "cached": bool(w.get("cached"))} if w
                       else {"ok": False, "used": None, "total": None,
                             "percent": None, "cached": False})
    return out


# ---------------- 路由视角 ----------------
def routing(ctx):
    """路由视角：只有一个在岗号，不会轮换（2026-12-02 删掉自动轮换后重写）。

    回包保留 ``accounts`` / ``last_hop`` / ``totals`` 三个键，概览页只用到这些：
    每个号的身份摘要、在途数、可用性，以及「最后一轮请求落在谁身上」。
    以前那套「最小负载 + 权重加权 + 会话粘性」的概率计算整段删了——
    既然不再轮换，算中签概率是假信息。
    """
    pool, config, store = ctx["pool"], ctx["config"], ctx["store"]
    cap = int(config.get("account_max_concurrency") or 0)
    window_sec = 15 * 60

    # 近 15 分钟各号承接的请求数：看「谁在扛流量」
    share, total_req = {}, 0
    try:
        for row in store.q("SELECT account_id, COUNT(*) n FROM usage WHERE at > ? GROUP BY account_id",
                           (now() - window_sec,)):
            n = int(row["n"])
            share[int(row["account_id"])] = n
            total_req += n
    except Exception:
        pass

    cur = pool.current_id()
    out = []
    for r in pool.masked():
        rid = int(r["id"])
        inflight = pool.inflight(rid)
        reqs = share.get(rid, 0)
        if r["status"] == "expired":
            reason, reason_short, kind = (r["expiry_warn"] or "已失效，需要重新加号"), "已过期，需重新加号", "失效"
        elif r["status"] == "disabled":
            reason, reason_short, kind = "已停用", "已停用", "停用"
        elif cap > 0 and inflight >= cap:
            reason, reason_short, kind = ("并发已满（%d / %d）" % (inflight, cap),
                                          "并发已满 %d/%d" % (inflight, cap), "满载")
        else:
            reason, reason_short, kind = "", "", ""
        out.append({
            "id": rid,
            "label": r["openid"],
            "note": r["note"],
            "status": r["status"],
            "usable": rid == cur and r["status"] == "active" and not reason,
            "reason": reason,
            "reason_short": reason_short,
            "reason_kind": kind,
            "inflight": inflight,
            "traffic": round(reqs * 100.0 / total_req, 1) if total_req else 0.0,
            "ok_count": r["ok_count"],
            "fail_count": r["fail_count"],
            "last_used": r["last_used"],
            "days_left": r["days_left"],
        })

    # 最后一轮请求的实际落点
    last_hop = None
    try:
        row = store.q1(
            "SELECT u.at AS at, u.model AS model, u.slot AS slot, u.status AS status,"
            " u.ms AS ms, u.account_id AS account_id, a.openid AS openid"
            " FROM usage u LEFT JOIN accounts a ON a.id = u.account_id"
            " ORDER BY u.id DESC LIMIT 1")
        if row is not None:
            d = dict(row)
            raw = d.get("openid") or ""
            last_hop = {"at": d.get("at") or 0, "model": d.get("model") or "",
                        "slot": d.get("slot") or "", "status": d.get("status") or 0,
                        "ms": d.get("ms") or 0,
                        "account_id": int(d.get("account_id") or 0) or None,
                        "label": (raw[:6] + "…") if raw else ""}
    except Exception:
        pass

    try:
        from api import wire as wire_api
        gateway = wire_api.base_url_of(ctx)
    except Exception:
        gateway = "http://%s:%s/v1" % (config.get("host") or "127.0.0.1", config.get("port") or 8088)

    return {
        "ok": True,
        "provider": config.get("provider_name") or "Marvis Proxy",
        "gateway": gateway,
        "strategy": {
            "id": "manual",
            "name": "固定号（手动）",
            "rules": ["所有请求都走「在岗」那个号（控制台「账号池」可切换）",
                      "401/403/429 原样返回，不自动换号"],
            "capacity": cap,
            "chain": [],
        },
        "accounts": out,
        "active_id": cur,
        "last_hop": last_hop,
        "totals": {
            "total": len(out),
            "usable": len([a for a in out if a["usable"]]),
            "inflight": pool.total_inflight(),
            "requests": total_req,
            "window_minutes": window_sec // 60,
        },
    }


def probe_all(ctx, body=None):
    """一键探测：池里每个号都打一次 max_tokens=1 的探活，并发 4 路。

    以前是每行一个「探测」按钮，号一多就得点 N 次；现在列表头一个按钮全打。
    探活只验 token 还能不能用，不改号的状态——失败也不自动禁用，交给人判断。
    """
    pool, config = ctx["pool"], ctx["config"]
    rows = pool.all()
    if not rows:
        return {"ok": True, "total": 0, "passed": 0, "ms": 0, "results": []}

    def one(row):
        t0 = time.time()
        # 必须带账号自己的设备码：不带就回退到全局那枚，四个号共用同一指纹，
        # 上游按「多设备共用」直接 403 4100404，一键探测就永远 0/4（2026-12-17）。
        r = chat_cap.probe({"openid": row["openid"], "access_token": row["access_token"],
                            "guid": row["guid"], "login_type": row["login_type"],
                            "qimei36": row["qimei36"]}, config)
        return {
            "id": row["id"],
            "openid": (row["openid"] or "")[:6] + "…",
            "ok": bool(r.get("ok")),
            "status": r.get("status"),
            "ms": int(r.get("ms") or int((time.time() - t0) * 1000)),
            "code": r.get("code") or "",
            "msg": str(r.get("msg") or r.get("error") or "")[:200],
            "actual_model": r.get("actual_model") or "",
        }

    t0 = time.time()
    out = []
    with ThreadPoolExecutor(max_workers=min(4, len(rows))) as ex:
        for r in ex.map(one, rows):
            out.append(r)
    out.sort(key=lambda x: x["id"])
    return {"ok": True, "total": len(out), "passed": len([x for x in out if x["ok"]]),
            "ms": int((time.time() - t0) * 1000), "results": out}


# ---------------- 槽位探测 ----------------
SLOT_PROBE_FILE = "slot_probe.json"


def _slot_probe_path(ctx):
    return os.path.join(ctx.get("data_dir") or "data", SLOT_PROBE_FILE)


def load_slot_probe(ctx):
    """读上次的槽位探测结果；没探过就是空 dict。文件坏了也当没探过，不拦页面。"""
    try:
        with open(_slot_probe_path(ctx), "r", encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _save_slot_probe(ctx, obj):
    path = _slot_probe_path(ctx)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# 自动探测：后台线程每隔一会儿看一次「上次探测过去多久了」，到点就重跑。
# 手动按钮和自动任务共用同一把锁——探测要真打发请求，不能叠着跑。
_SLOT_PROBE_GUARD = threading.Lock()
_SLOT_PROBE_STATE = {"running": False, "last_auto_at": "", "last_error": ""}


def slot_probe_due(ctx):
    """自动探测该不该跑：看 slot_probe.json 里的 at 距现在多久。

    返回 (bool, 原因)；原因只用于日志，不参与判断。
    """
    config = ctx.get("config") or {}
    if not config.get("slot_probe_auto", True):
        return False, "slot_probe_auto=false"
    last = (load_slot_probe(ctx).get("at") or "")
    if not last:
        return True, "还没探测过"
    try:
        at = time.mktime(time.strptime(last, "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return True, "上次探测时间读不懂：%s" % last
    hours = float(config.get("slot_probe_interval_hours") or 6)
    age = time.time() - at
    if age >= hours * 3600:
        return True, "上次 %.1f 小时前" % (age / 3600.0)
    return False, "上次 %.1f 小时前，未到 %.0f 小时" % (age / 3600.0, hours)


def slot_probe_status(ctx):
    """给 /health 和日志用的一小段状态：是否在跑、上次自动/手动、下次大概什么时候。"""
    st = dict(_SLOT_PROBE_STATE)
    probe = load_slot_probe(ctx)
    enabled = bool((ctx.get("config") or {}).get("slot_probe_auto", True))
    st.update({"at": probe.get("at") or "", "auto": bool(probe.get("auto")),
               "ok": probe.get("ok"), "passed": probe.get("passed"),
               "total": probe.get("total"),
               "enabled": enabled,
               "interval_hours": float((ctx.get("config") or {}).get("slot_probe_interval_hours") or 6)})
    return st


def auto_probe_slots(ctx):
    """到点就在后台跑一遍槽位探测；返回 {ran, ok, why, ...}。

    不抛异常给调用方：后台线程里崩了不该带走清理/续期。
    """
    due, why = slot_probe_due(ctx)
    if not due:
        return {"ran": False, "why": why}
    res = probe_slots(ctx, auto=True)
    if not res.get("ok"):
        msg = res.get("error") or "探测失败"
        _SLOT_PROBE_STATE["last_error"] = msg
        return {"ran": True, "ok": False, "why": msg}
    _SLOT_PROBE_STATE["last_auto_at"] = res.get("at") or iso()
    _SLOT_PROBE_STATE["last_error"] = ""
    return {"ran": True, "ok": True, "passed": res.get("passed"),
            "total": res.get("total"), "ms": res.get("ms"),
            "at": res.get("at"), "why": why}


def slot_order(models):
    """槽位顺序：模型清单里的先后 → claude 兼容名用到的 → 预算表里剩下的。"""
    order = []

    def bump(name):
        if name and name not in order:
            order.append(name)

    for a in models.get("aliases") or []:
        bump(a.get("slot"))
    for a in models.get("claude_aliases") or []:
        bump(a.get("slot"))
    for name in models.get("slot_budgets") or {}:
        bump(name)
    return order


def slot_routes(models):
    """槽位 → 路由到它的名字（我们的别名 + claude 兼容名）。"""
    routes = {}
    for a in models.get("aliases") or []:
        routes.setdefault(a.get("slot"), {"aliases": [], "claude": []})
        routes[a.get("slot")]["aliases"].append(a["name"])
    for a in models.get("claude_aliases") or []:
        routes.setdefault(a.get("slot"), {"aliases": [], "claude": []})
        routes[a.get("slot")]["claude"].append(a["name"])
    return routes


def _probe_account(pool):
    """挑一个号去打探测：手动模式下用当前号，否则用第一个可用号。"""
    rows = pool.all()
    if not rows:
        return None
    cur = pool.current_id()
    if cur is not None:
        for r in rows:
            if r["id"] == cur and r["status"] == "active":
                return r
    for r in rows:
        if r["status"] == "active":
            return r
    return rows[0]


def _probe_extras(body):
    """从请求体里取「临时槽位」：`extras: ["名字", ...]`（最多 20 个）。

    只探测、不写进 models.json，也不混进 slot_probe.json —— 用来在登记之前先问
    一句「上游到底认不认这个名字、落到哪个模型」。空/格式不对就返回空列表。
    """
    raw = (body or {}).get("extras")
    if not isinstance(raw, list):
        return []
    out = []
    for x in raw:
        name = str(x or "").strip()
        if not name or len(name) > 64 or name in out:
            continue
        out.append(name)
        if len(out) >= 20:
            break
    return out


def probe_slots(ctx, body=None, auto=False):
    """重新探测：逐个上游槽位打一发 max_tokens=1，读回 Marvis-Actual-Model。

    上游的槽位名是我们自己起的（main-auto 之类），真正落到哪个模型只有它回的头
    才知道——`/v1/models` 里那张表是按 models.json 写的，属于「我们以为的路由」，
    这个接口探的是「实际的路由」。结果落 data/slot_probe.json，页面下次打开直接显示。

    可选的 `extras` 传临时槽位名：连同已登记槽位一起探测，结果只回不回存。
    """
    if not _SLOT_PROBE_GUARD.acquire(False):
        return {"ok": False, "auto": bool(auto), "error": "上一轮探测还在跑"}
    _SLOT_PROBE_STATE["running"] = True
    try:
        return _probe_slots_locked(ctx, auto, extras=_probe_extras(body))
    finally:
        _SLOT_PROBE_STATE["running"] = False
        _SLOT_PROBE_GUARD.release()


def _probe_slots_locked(ctx, auto, extras=None):
    pool, config, models = ctx["pool"], ctx["config"], ctx["models"]
    slots = slot_order(models)
    extra_slots = [x for x in (extras or []) if x not in slots][:20]
    routes = slot_routes(models)
    row = _probe_account(pool)
    if row is None:
        return {"ok": True, "auto": bool(auto), "at": "", "total": 0, "passed": 0,
                "ms": 0, "slots": [], "error": "池里没有账号，探不了"}
    acc = {"openid": row["openid"], "access_token": row["access_token"],
           "guid": row["guid"], "login_type": row["login_type"],
           "qimei36": row["qimei36"]}
    timeout = float(config.get("slot_probe_timeout") or 45)

    def one(slot):
        r = chat_cap.probe_slot(acc, config, slot, timeout=timeout)
        rt = routes.get(slot) or {"aliases": [], "claude": []}
        actual = r.get("actual_model") or ""
        body_model = r.get("body_model") or ""
        # venus-vision-llm 这类槽位打进来会回 server:279790 / model=default，
        # 那是网关内部编号，不是模型名——标出来，别让人以为真探到了。
        odd = bool(actual.startswith("server:") or body_model.strip().lower() == "default")
        return {"slot": slot, "ok": bool(r.get("ok")), "status": r.get("status"),
                "ms": r.get("ms"), "actual_model": actual,
                "body_model": body_model, "odd": odd,
                "code": r.get("code"), "msg": str(r.get("msg") or "")[:200],
                "aliases": rt["aliases"], "claude": rt["claude"]}

    t0 = time.time()
    out = []
    all_slots = list(slots) + extra_slots
    with ThreadPoolExecutor(max_workers=min(3, max(1, len(all_slots)))) as ex:
        for r in ex.map(one, all_slots):
            out.append(r)
    keep = [x for x in out if x["slot"] in slots]
    extra = [x for x in out if x["slot"] not in slots]
    keep.sort(key=lambda x: slots.index(x["slot"]))
    res = {"ok": True, "auto": bool(auto), "at": iso(),
           "account": {"id": row["id"], "openid": (row["openid"] or "")[:6] + "…"},
           "total": len(keep), "passed": len([x for x in keep if x["ok"]]),
           "ms": int((time.time() - t0) * 1000), "slots": keep}
    if extra:
        res["extras"] = extra
    try:
        _save_slot_probe(ctx, res)
    except OSError as e:
        res["warning"] = "结果没写进 %s：%s" % (_slot_probe_path(ctx), e)
    return res


def account_action(ctx, account_id, action, body=None):
    pool, config = ctx["pool"], ctx["config"]
    row = pool.get(account_id)
    if row is None:
        raise AdminError(404, "账号不存在：%s" % account_id)
    if action == "probe":
        return {"ok": True, "probe": chat_cap.probe(
            {"openid": row["openid"], "access_token": row["access_token"],
             "guid": row["guid"], "login_type": row["login_type"],
             "qimei36": row["qimei36"]}, config)}
    if action == "refresh":
        from api.openai import ensure_token
        new_row = ensure_token({"pool": pool, "store": ctx["store"], "config": config}, row)
        if new_row is None:
            raise AdminError(400, "续期失败（可能 refresh_token 已失效，需要重新加号）")
        return {"ok": True, "refreshed": True, "token_len": len(new_row["access_token"] or "")}
    if action == "disable":
        pool.set_status(account_id, "disabled")
        return {"ok": True, "status": "disabled"}
    if action == "enable":
        pool.set_status(account_id, "active")
        return {"ok": True, "status": "active"}
    if action == "delete":
        pool.delete(account_id)
        return {"ok": True, "deleted": account_id}
    if action == "use":
        try:
            active_id = pool.set_current(account_id)
        except ValueError as e:
            raise AdminError(400, str(e))
        return {"ok": True, "active_id": active_id}
    if action == "qimei":
        q36 = str((body or {}).get("qimei36") or "").strip()
        if q36 and (len(q36) != 36 or any(c not in "0123456789abcdefABCDEF" for c in q36)):
            raise AdminError(400, "qimei36 必须是 36 位十六进制（留空表示用全局值）")
        ctx["store"].x("UPDATE accounts SET qimei36=? WHERE id=?", (q36.lower(), account_id))
        return {"ok": True, "qimei36": q36.lower()}
    if action == "rotate_qimei":
        # 换一枚新设备码（控制台按钮 / 风控自愈的手动版本）。生成器缺失或上游拒绝时 503。
        newq = pool.rotate_qimei36(account_id)
        if not newq:
            raise AdminError(503, "生成设备码失败（缺 tools/qimei36_gen.py 或上游拒绝），稍后再试")
        return {"ok": True, "qimei36": newq}
    if action == "note":
        note = str((body or {}).get("note") or "").strip()[:200]
        ctx["store"].x("UPDATE accounts SET note=? WHERE id=?", (note, account_id))
        return {"ok": True, "note": note}
    raise AdminError(400, "未知动作：%s（use/probe/refresh/disable/enable/delete/note/qimei/rotate_qimei）" % action)


# ---------------- 其它 ----------------
def usage(ctx, limit=50):
    rows = ctx["store"].q("SELECT * FROM usage ORDER BY id DESC LIMIT ?", (int(limit),))
    return {"ok": True, "items": [dict(r) for r in rows]}


REPORT_BUCKETS = {
    "day": "strftime('%Y-%m-%d', at, 'unixepoch', 'localtime')",
    "model": "model",
    "account": "CAST(account_id AS TEXT)",
}


def _p95(vals):
    """耗时 p95：vals 已按升序排好。空列表返回 0。

    int(n*0.95) 对 n>=1 恒小于 n，所以不会越界；n=20 时取第 19 个元素（0 基），
    与「最慢 5%」的直觉一致。四处都该用这一份，免得有人只改其中一处。
    """
    return vals[int(len(vals) * 0.95)] if vals else 0


def usage_report(ctx, days=7, by="day", today=False):
    """按天 / 按模型 / 按账号聚合。纯 SQL GROUP BY，不需要新表。

    ``days`` 是「最近 N×24 小时」的滚动窗口；``today=True`` 改成「本机时区的今天零点起」，
    概览页的「今日」必须用后者，否则过了零点还会把昨天后半段算进来。
    """
    if by not in REPORT_BUCKETS:
        raise AdminError(400, "by 只能是 day / model / account")
    expr = REPORT_BUCKETS[by]
    if today:
        import time as _time
        t = _time.localtime()
        since = _time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    else:
        since = now() - float(days) * 86400
    rows = ctx["store"].q(
        "SELECT {e} AS bucket, COUNT(*) AS requests,"
        " COALESCE(SUM(prompt_tokens),0) AS prompt_tokens,"
        " COALESCE(SUM(completion_tokens),0) AS completion_tokens,"
        " COALESCE(SUM(total_tokens),0) AS total_tokens,"
        " COALESCE(SUM(reasoning_tokens),0) AS reasoning_tokens,"
        " COALESCE(SUM(cache_tokens),0) AS cache_tokens,"
        " CAST(COALESCE(AVG(ms),0) AS INTEGER) AS avg_ms,"
        " COALESCE(SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END),0) AS errors,"
        " COALESCE(SUM(CASE WHEN status=429 THEN 1 ELSE 0 END),0) AS throttled,"
        " COALESCE(SUM(CASE WHEN stream=1 THEN 1 ELSE 0 END),0) AS streaming"
        " FROM usage WHERE at >= ? AND COALESCE(kind,'chat') != 'image'"
        " GROUP BY bucket ORDER BY bucket".format(e=expr),
        (since,))
    items = [dict(r) for r in rows]
    for it in items:                       # 生图另算：它们没有 token，混进均值/p95 会毁掉口径
        it["images"] = 0
        it["points"] = 0.0
    imgrows = ctx["store"].q(
        "SELECT {e} AS bucket, COUNT(*) AS images, COALESCE(SUM(points),0) AS points"
        " FROM usage WHERE at >= ? AND kind='image' GROUP BY bucket".format(e=expr),
        (since,))
    by_bucket = {r["bucket"]: r for r in imgrows}
    for it in items:
        ir = by_bucket.get(it["bucket"])
        if ir:
            it["images"] = ir["images"]
            it["points"] = ir["points"]
    for it in items:                       # p95 单独取，避免在 SQL 里算分位
        b = ctx["store"].q(
            "SELECT ms FROM usage WHERE at >= ? AND {e} IS NOT NULL AND {e} = ?"
            " AND COALESCE(kind,'chat') != 'image' AND ms IS NOT NULL"
            " ORDER BY ms".format(e=expr), (since, it["bucket"]))
        vals = [x["ms"] for x in b if x["ms"] is not None]
        it["p95_ms"] = _p95(vals)
    # ---- 按「模型 × 账号」的明细（明细表用）----
    # 一张表里既有模型又有账号：同模型的多行在页面上用 rowspan 合并，
    # 所以这里必须按模型分组返回（前端不排序，照着顺序渲染）。
    mrows = ctx["store"].q(
        "SELECT CASE WHEN model = '' THEN '未知' ELSE model END AS name,"
        " account_id AS account_id,"
        " COUNT(*) AS requests,"
        " COALESCE(SUM(prompt_tokens),0) AS prompt_tokens,"
        " COALESCE(SUM(completion_tokens),0) AS completion_tokens,"
        " COALESCE(SUM(total_tokens),0) AS total_tokens,"
        " COALESCE(SUM(reasoning_tokens),0) AS reasoning_tokens,"
        " COALESCE(SUM(cache_tokens),0) AS cache_tokens,"
        " CAST(COALESCE(AVG(ms),0) AS INTEGER) AS avg_ms,"
        " COALESCE(SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END),0) AS errors,"
        " COALESCE(SUM(CASE WHEN status=429 THEN 1 ELSE 0 END),0) AS throttled,"
        " COALESCE(SUM(CASE WHEN stream=1 THEN 1 ELSE 0 END),0) AS streaming,"
        " COALESCE(SUM(CASE WHEN kind='image' THEN 1 ELSE 0 END),0) AS images,"
        " COALESCE(SUM(points),0) AS points"
        " FROM usage WHERE at >= ? GROUP BY name, account_id", (since,))
    model_rows = [dict(r) for r in mrows]
    # 模型总计决定模型之间的顺序（token 多的在前），组内按各行 token 降序
    model_total = {}
    for r in model_rows:
        model_total[r["name"]] = model_total.get(r["name"], 0) + (r["total_tokens"] or 0)
    model_rows.sort(key=lambda r: (-model_total[r["name"]], r["name"],
                                   -(r["total_tokens"] or 0), r["account_id"] or 0))
    # 账号列只给序号 #N；备注按 trace 同一套口径遮掉实现痕迹
    notes = {}
    for a in ctx["store"].q("SELECT id, note FROM accounts"):
        notes[a["id"]] = _public_note(a["note"])
    for r in model_rows:
        aid = r.get("account_id")
        r["acc_no"] = ("#%d" % aid) if aid else ""
        r["account"] = notes.get(aid, "") if aid else ""
        # 号被删了但历史用量还在：标出来，别让页面上出现一个账号列表里找不到的 #5
        r["acc_gone"] = bool(aid) and aid not in notes
        # 对话行的额度点：与 spend 同一条公式（缓存输入不计费、结果除 2）；
        # 生图行用 points（钱包差值量的），两条加起来就是卡片里的消耗
        r["spend"] = ((r.get("prompt_tokens") or 0) - (r.get("cache_tokens") or 0)
                      + (r.get("completion_tokens") or 0)) / 2.0
    mms = ctx["store"].q(
        "SELECT CASE WHEN model = '' THEN '未知' ELSE model END AS name,"
        " account_id, ms"
        " FROM usage WHERE at >= ? AND ms IS NOT NULL", (since,))
    bucket_ms = {}
    for r in mms:
        bucket_ms.setdefault((r["name"], r["account_id"]), []).append(r["ms"])
    for r in model_rows:
        vals = bucket_ms.get((r["name"], r["account_id"]), [])
        r["p95_ms"] = _p95(vals)

    # 整区间 p95：把窗口内所有请求的耗时放一起重算，才是「最慢 5%」的真实门槛。
    # 各组 p95 再取 max 是错的口径（少请求的组会被单条慢请求放大）。
    allms = ctx["store"].q(
        "SELECT ms FROM usage WHERE at >= ? AND ms IS NOT NULL"
        " AND COALESCE(kind,'chat') != 'image' ORDER BY ms", (since,))
    allvals = [x["ms"] for x in allms]
    overall_p95 = _p95(allvals)

    tot = ctx["store"].q1(
        "SELECT COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS total_tokens"
        " FROM usage WHERE at >= ? AND COALESCE(kind,'chat') != 'image'", (since,))

    # ---- 下面几块是给卡片化图表用的汇总，一次查询算完，别在循环里再打库 ----
    import time as _time
    wrows = ctx["store"].q(
        "SELECT at, ms, ttft_ms, prompt_tokens, cache_tokens, total_tokens, completion_tokens,"
        " kind, points FROM usage WHERE at >= ?", (since,))
    ttfts = sorted(x["ttft_ms"] for x in wrows if x["ttft_ms"])
    ttft_p50 = ttfts[len(ttfts) // 2] if ttfts else 0
    ttft_p95 = _p95(ttfts)
    # 输出速度：只算「首字之后」的解码时间，攒批样本（解码 < 600ms）不计入
    sp_tokens = 0
    sp_ms = 0
    sp_n = 0
    for x in wrows:
        c = x["completion_tokens"] or 0
        ms = x["ms"] or 0
        ttft = x["ttft_ms"] or 0
        dec = ms - ttft
        if c > 0 and ttft > 0 and dec >= 600:
            sp_tokens += c
            sp_ms += dec
            sp_n += 1
    out_speed = round(sp_tokens / (sp_ms / 1000.0), 1) if sp_ms else 0.0
    # 上游计费口径：对话消耗 = (非缓存输入 + 输出) / 2；生图那条链不回 token，
    # 只能用它事后量到的额度点（kind='image' 的 points，见 core/imgmeter.py）。
    spend = sum(((x["prompt_tokens"] or 0) - (x["cache_tokens"] or 0) + (x["completion_tokens"] or 0)) / 2.0
                for x in wrows if (x["kind"] or "chat") != "image")
    image_points = sum((x["points"] or 0) for x in wrows if (x["kind"] or "chat") == "image")
    spend += image_points
    images = sum(1 for x in wrows if (x["kind"] or "chat") == "image")
    # 「待入账」只算还在等钱包回填的；改造前补记的行点数无从回溯，不算待入账
    images_pending = 0
    for x in ctx["store"].q(
            "SELECT detail FROM usage WHERE at >= ? AND kind='image' AND points IS NULL",
            (since,)):
        if "历史补记" not in (x["detail"] or ""):
            images_pending += 1
    try:
        n_acc = int(ctx["store"].q1("SELECT COUNT(*) AS n FROM accounts")["n"] or 0)
    except Exception:
        n_acc = 0
    prompt_sum = sum(x["prompt_tokens"] or 0 for x in wrows)
    cache_sum = sum(x["cache_tokens"] or 0 for x in wrows)
    hourly = [0] * 24
    hms_sum = [0] * 24
    hms_cnt = [0] * 24
    for x in wrows:
        hh = _time.localtime(x["at"]).tm_hour
        hourly[hh] += 1
        if x["ms"]:
            hms_sum[hh] += x["ms"]
            hms_cnt[hh] += 1
    hourly_ms = [int(hms_sum[i] / hms_cnt[i]) if hms_cnt[i] else 0 for i in range(24)]
    top = ctx["store"].q(
        "SELECT CASE WHEN model = '' THEN '未知' ELSE model END AS name,"
        " COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS tokens"
        " FROM usage WHERE at >= ? AND COALESCE(kind,'chat')!='image'"
        " GROUP BY name ORDER BY tokens DESC LIMIT 8", (since,))
    top_list = [dict(r) for r in top]

    return {"ok": True, "days": days, "by": by, "today": bool(today), "since": int(since), "items": items,
            "p95_ms": overall_p95, "p95_n": len(allvals),
            "ttft_p50": ttft_p50, "ttft_p95": ttft_p95,
            "out_speed": out_speed, "out_speed_n": sp_n, "out_speed_ms": sp_ms,
            "spend": int(spend), "quota": 10000000 * n_acc, "accounts": n_acc,
            "images": images, "image_points": int(image_points), "images_pending": images_pending,
            "cache_tokens": cache_sum,
            "cache_pct": round(cache_sum * 100.0 / prompt_sum, 1) if prompt_sum else 0.0,
            "hourly": hourly,
            "hourly_ms": hourly_ms,
            "top_models": top_list,
            "model_rows": model_rows,
            "total": dict(tot) if tot else {"requests": 0, "total_tokens": 0}}


TRACE_FIELDS = ("at", "time", "model", "slot", "prompt_tokens",
                "completion_tokens", "reasoning_tokens", "total_tokens", "ms",
                "stream", "status", "kind", "cache_tokens", "points", "detail")


def _local_midnight():
    import time as _time
    t = _time.localtime()
    return _time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def _is_peak(ts):
    """北京时间周一至周五 09:00-12:00 / 14:00-18:00 计高峰价，其余半价。

    与前端 `pricing.js` 的 `isPeak()` 是同一条规则；改一处必须改另一处。
    """
    import time as _time
    t = _time.localtime(ts)
    if t.tm_wday >= 5:
        return False
    return 9 <= t.tm_hour < 12 or 14 <= t.tm_hour < 18


def day_summary(ctx, today=True):
    """今日聚合：给概览页用。

    逐条行（/admin/usage?limit=1000）动辄 380 KB，手机上要等几秒才有内容；
    这里在服务端把「按模型 × 高峰/空闲」的 token 拆好，再单独算一个解码速度，
    回给页面只有几百字节。金额仍由前端价目表乘出来（价格只放一处）。
    """
    days = 1
    since = _local_midnight() if today else now() - days * 86400
    rows = ctx["store"].q(
        # 生图行没有 token，混进来会把「按模型金额」算成 0 还占请求数，
        # 它的额度点在 /admin/usage 的 points 里，不进这张 token 表。
        "SELECT at, COALESCE(NULLIF(actual_model,''), model) AS model,"
        " prompt_tokens, completion_tokens, cache_tokens, ms, ttft_ms, status"
        " FROM usage WHERE at >= ? AND COALESCE(kind,'chat')!='image'", (since,))

    models = {}
    total = {"requests": 0, "prompt": 0, "completion": 0, "cache": 0, "errors": 0}
    sp_since = _local_midnight()   # 速度口径固定为今天 00:00–23:59
    sp_until = sp_since + 86399
    sp_tokens = 0
    sp_decode_ms = 0
    sp_n = 0
    for r in rows:
        m = r["model"] or "unknown"
        peak = _is_peak(r["at"])
        slot = models.setdefault(m, {
            "model": m,
            "requests": 0,
            "prompt": 0, "completion": 0, "cache": 0, "errors": 0,
            "peak": {"prompt": 0, "completion": 0, "cache": 0},
            "off": {"prompt": 0, "completion": 0, "cache": 0},
        })
        b = slot["peak"] if peak else slot["off"]
        p_tok = int(r["prompt_tokens"] or 0)
        c_tok = int(r["completion_tokens"] or 0)
        k_tok = int(r["cache_tokens"] or 0)
        b["prompt"] += p_tok
        b["completion"] += c_tok
        b["cache"] += k_tok
        slot["requests"] += 1
        slot["prompt"] += p_tok
        slot["completion"] += c_tok
        slot["cache"] += k_tok
        total["requests"] += 1
        total["prompt"] += p_tok
        total["completion"] += c_tok
        total["cache"] += k_tok
        if int(r["status"] or 0) >= 400:
            slot["errors"] += 1
            total["errors"] += 1
        # 解码速度按自然日统计：00:00–23:59，不管外面查的是几天
        ttft = int(r["ttft_ms"] or 0)
        ms = int(r["ms"] or 0)
        if r["at"] >= sp_since and c_tok > 0 and ttft > 0 and ms - ttft >= 600:
            sp_tokens += c_tok
            sp_decode_ms += ms - ttft
            sp_n += 1

    items = sorted(models.values(), key=lambda x: -x["requests"])

    return {
        "ok": True,
        "today": bool(today),
        "since": int(since),
        "total": total,
        "models": items,
        "speed": {
            "from": int(sp_since),
            "to": int(sp_until),
            "n": sp_n,
            "tokens": sp_tokens,
            "decode_ms": sp_decode_ms,
            "tps": (sp_tokens / (sp_decode_ms / 1000.0)) if sp_decode_ms else 0,
        },
    }


def trace(ctx, limit=20, minutes=60, kind=None):
    """最近 N 轮请求摘要，给「另一个人 / 另一个 agent」看链路用。

    只读 usage 表。**不含** uskey/票据（按用户要求不加），**不含** prompt 正文，
    **不含** openid / access_token / 内部 account_id —— 只给账号备注当提示，
    避免把账号指纹带出去。
    """
    limit = max(1, min(int(limit or 20), 200))
    try:
        minutes = float(minutes or 60)
    except (TypeError, ValueError):
        minutes = 60.0
    since = now() - minutes * 60
    rows = ctx["store"].q(
        "SELECT u.at AS at, u.iso AS time, u.model AS model, u.slot AS slot,"
        " u.prompt_tokens AS prompt_tokens, u.completion_tokens AS completion_tokens,"
        " u.reasoning_tokens AS reasoning_tokens, u.total_tokens AS total_tokens,"
        " u.ms AS ms, u.stream AS stream, u.status AS status, u.kind AS kind,"
        " u.cache_tokens AS cache_tokens, u.points AS points, u.detail AS detail,"
        " a.note AS acc_hint, a.id AS acc_id"
        " FROM usage u LEFT JOIN accounts a ON a.id = u.account_id"
        " WHERE u.at >= ?" + (" AND u.kind = ?" if kind else "")
        + " ORDER BY u.at DESC, u.id DESC LIMIT ?",
        (since, kind, limit) if kind else (since, limit))
    items = []
    for r in rows:
        d = dict(r)
        hint = d.pop("acc_hint", "")
        aid = d.pop("acc_id", None)
        # 备注只在「是正常人写的说明」时才外露（口径见 _public_note）
        d["account"] = _public_note(hint)
        # 账号编号只给「#1」这种序号，不带 openid/token；控制台的账号页用的也是这个号
        d["acc_no"] = ("#%d" % aid) if aid else ""
        items.append({k: d.get(k) for k in TRACE_FIELDS + ("account", "acc_no")})
    acc = ctx["store"].q1("SELECT COUNT(*) n FROM accounts")
    return {
        "ok": True,
        "provider": ctx["config"].get("provider_name") or "Marvis Proxy",
        "upstream": "yybadaccess.3g.qq.com",
        "window_minutes": minutes,
        "limit": limit,
        "count": len(items),
        "accounts_total": acc["n"] if acc else 0,
        "items": items,
        "how_to_read": {
            "route": "客户端请求 /v1/chat/completions 带 model=你传的名字 → "
                     "slot 是解析出的槽位 → 上游按槽位路由到真实模型",
            "model": "客户端传进来（或回显）的名字，包含友好别名",
            "slot": "内部槽位名（main-auto / deepseek-v4-pro-external / …）",
            "paused": "本接口不提供票据(uskey)、prompt 正文、openid/access_token",
        },
        "note": "只含请求摘要：不含票据(uskey)、不含 prompt 正文、不含凭证明文。",
    }


def health(ctx):
    pool = ctx["pool"]
    store = ctx["store"]
    tasks = store.q1("SELECT COUNT(*) n FROM tasks WHERE state IN ('queued','submitted','working')")
    rows = pool.masked()
    since = now() - 300
    try:
        r = store.q1("SELECT COUNT(*) n, SUM(CASE WHEN status>=400 THEN 1 ELSE 0 END) bad "
                     "FROM usage WHERE at>=?", (since,))
        reqs = int(r["n"] or 0) if r else 0
        bad = int(r["bad"] or 0) if r else 0
        ttfts = [int(x["ttft_ms"]) for x in store.q(
            "SELECT ttft_ms FROM usage WHERE at>=? AND ttft_ms>0 ORDER BY ttft_ms", (since,))]
        p95 = ttfts[int(len(ttfts) * 0.95)] if ttfts else 0
        recent = {"window_s": 300, "requests": reqs, "errors": bad,
                  "error_rate": round(bad / reqs, 4) if reqs else 0.0,
                  "ttft_p95_ms": p95}
    except Exception as e:
        recent = {"error": str(e)}
    try:
        qlimit = int(ctx["config"].get("image_queue_max") or 32)
        queued = int(store.q1("SELECT COUNT(*) n FROM tasks WHERE state='queued'")["n"] or 0)
    except Exception:
        qlimit, queued = 32, 0
    return {
        "ok": True, "time": iso(), "pid": os.getpid(),
        "accounts": pool.counts(),
        "accounts_expiring": len([r for r in rows if r.get("expiry_warn")]),
        "accounts_expired": pool.counts().get("expired", 0),
        # 选号模式固定 manual：只用 active_account_id（在岗号），不自动换号
        "account_mode": "manual",
        "active_account": pool.current_id(),
        "models": [a["name"] for a in ctx["models"].get("aliases") or []],
        "tasks_running": tasks["n"] if tasks else 0,
        "tasks_queued": queued,
        "image_queue": {"queued": queued, "limit": qlimit},
        "recent": recent,
        "inflight": pool.total_inflight(),
        # 上游连接池：idle>0 说明下个请求不用再付 TLS 握手（见 cap/chat.py 的池）
        "upstream_pool": chat_cap.pool_stats(),
        # 模型自动探测：at=上次结果时间，auto=那次是不是自动跑的，enabled=配置开关
        "slot_probe": slot_probe_status(ctx),
        "last_cleanup": ctx.get("last_cleanup"),
        "last_backup": ctx.get("last_backup"),
        "uskey": _uskey_brief(),
        # 风控熔断状态：paused=true 时所有对话请求直接 503，不碰上游
        "risk": risk_cap.status(),
        "bind": _bind_brief(ctx),
        "version": VERSION,
    }


def risk_status(ctx, body=None):
    """风控熔断状态。"""
    return {"ok": True, "risk": risk_cap.status()}


def risk_resume(ctx, body=None):
    """手动解除熔断（自动到期之外的口子）。"""
    before = risk_cap.status()
    risk_cap.reset()
    return {"ok": True, "before": before, "now": risk_cap.status()}


def _bind_brief(ctx):
    """监听地址一览。host 若是 127.0.0.1，手机就连不上——这里能一眼看出来。

    config.json 的 host 曾被外部改写回 127.0.0.1，导致手机那条路静默失效，
    所以把它放进 /health，每次核对都不必再去翻配置文件。
    """
    cfg = ctx.get("config") or {}
    host = str(cfg.get("host") or "")
    port = cfg.get("port")
    lan_ok = host in ("0.0.0.0", "::", "")
    return {"host": host, "port": port, "lan_reachable": lan_ok}


def _uskey_brief():
    """出票后端一览。ticket ok=False 时上游必 403，看这里就能定位。

    app_ver / ctx_getter 是客户端升级后最先失效的两样东西：
    版本号对不上或 getter 偏移变了，ctypes 通道要么 403 要么直接把进程崩掉。
    这里暴露出来，升级后一眼就能看出是不是又漂移了。

    selected / pure / last 是后端切换状态：
    selected 是配置值（auto/ctypes/pure/node），pure 表示纯 Python 通道可用，
    last 是各通道最近一次成败 —— ctypes 挂了但 pure 在撑，这里看得见。
    """
    try:
        st = uskey_cap.status()
    except Exception as e:          # 出票模块自己挂了也不能让 /health 500
        return {"ok": False, "backend": "", "error": str(e)[:120]}
    out = {"ok": bool(st.get("ok")), "backend": st.get("backend") or ""}
    for k in ("app_ver", "ctx_getter", "selected"):
        if st.get(k):
            out[k] = st[k]
    det = st.get("detail") or {}
    if det:
        out["channels"] = {k: bool(v) for k, v in det.items()}
    # 每个通道自己的失败原因都要透出：只报「全不可用」等于让用户去猜是哪个挂了。
    # pure 和 local 是两条独立的纯 Python 路线，挂的原因完全不同。
    for channel in ("pure", "local", "node"):
        reason = st.get(channel + "_err")
        if reason:
            out[channel + "_err"] = str(reason)[:160]
    # 各通道最近一次成败：ctypes 挂了但 pure 在撑，这里看得见
    last = st.get("last") or {}
    if last:
        out["last"] = last
    if not out["ok"]:
        dead = [k for k, v in (det or {}).items() if not v]
        out["error"] = (
            "无可用出票通道（%s 全不可用），将退回随机 uskey，上游必然 403。"
            "逐条原因见 channels / *_err 字段。" % ("、".join(dead) or "DLL、纯 Python、node、local")
        )
    return out


def images_list(ctx, q="", limit=60, offset=0):
    """控制台「图片」页：生图产物清单（分页 + 关键词 + 占用统计）。"""
    store = ctx["store"]
    files_dir = ctx["files_dir"]
    where = "WHERE file IS NOT NULL AND file <> ''"
    args = []
    q = (q or "").strip()
    if q:
        where += " AND (prompt LIKE ? OR model LIKE ? OR id LIKE ?)"
        args += ["%" + q + "%"] * 3
    row = store.q1("SELECT COUNT(*) AS n FROM tasks " + where, tuple(args))
    total = int(row["n"] if row else 0)
    limit = max(1, min(int(limit or 60), 200))
    offset = max(0, int(offset or 0))
    rows = store.q(
        "SELECT id,prompt,model,size,file,state,created_at,error FROM tasks " + where +
        " ORDER BY created_at DESC LIMIT ? OFFSET ?", tuple(list(args) + [limit, offset]))
    keep = int(ctx["config"].get("artifact_keep_days") or 30)
    items, page_bytes = [], 0
    for r in rows:
        p = os.path.join(files_dir, os.path.basename(r["file"]))
        try:
            size_bytes = os.path.getsize(p)
        except OSError:
            size_bytes = 0
        page_bytes += size_bytes
        created = float(r["created_at"] or 0)
        items.append({
            "id": r["id"],
            "prompt": r["prompt"] or "",
            "model": r["model"] or "",
            "size": r["size"] or "",
            "url": ("/files/" + r["file"]) if r["file"] else "",
            "file": r["file"],
            "bytes": size_bytes,
            "created": int(created),
            "expires": int(created + keep * 86400),
            "state": r["state"],
            "error": r["error"] or None,
        })
    # 目录总占用（含还没写进库的残片），比逐行相加更接近磁盘实际
    total_bytes = 0
    if os.path.isdir(files_dir):
        for name in os.listdir(files_dir):
            try:
                fp = os.path.join(files_dir, name)
                if os.path.isfile(fp):
                    total_bytes += os.path.getsize(fp)
            except OSError:
                pass
    # 失败记录单独一列，不混进分页：它们没有文件，不该算进「图片 N 张」，
    # 但控制台要能看见并一键重试。只给最近 20 条，老的由 cleanup 按天清。
    failed = []
    # 只看最近一周、最多 5 条：失败记录不带文件，翻旧账没有意义，多了反而挡路。
    fwhere = "WHERE state='failed' AND updated_at > ?"
    fargs = [now() - 7 * 86400]
    if q:
        fwhere += " AND (prompt LIKE ? OR model LIKE ? OR id LIKE ?)"
        fargs += ["%" + q + "%"] * 3
    for r in store.q("SELECT id,prompt,model,size,state,created_at,error FROM tasks "
                     + fwhere + " ORDER BY updated_at DESC LIMIT 5", tuple(fargs)):
        failed.append({
            "id": r["id"],
            "prompt": r["prompt"] or "",
            "model": r["model"] or "",
            "size": r["size"] or "",
            "url": "",
            "bytes": 0,
            "created": int(float(r["created_at"] or 0)),
            "state": "failed",
            "error": r["error"] or "未知原因",
        })
    return {"items": items, "failed": failed, "total": total, "offset": offset, "limit": limit,
            "page_bytes": page_bytes, "total_bytes": total_bytes, "keep_days": keep,
            "sizes": [int(x) for x in (ctx["config"].get("image_sizes") or [])]}


def image_delete(ctx, task_id):
    """删一张图：先删文件再删记录。文件名只取 basename，杜绝 ../。"""
    store = ctx["store"]
    row = store.q1("SELECT id,file FROM tasks WHERE id=?", (task_id,))
    if row is None:
        raise AdminError(404, "没有这张图：%s" % task_id)
    removed = False
    if row["file"]:
        p = os.path.join(ctx["files_dir"], os.path.basename(row["file"]))
        try:
            if os.path.isfile(p):
                os.remove(p)
                removed = True
        except OSError as e:
            raise AdminError(500, "删文件失败：%s" % e)
    store.x("DELETE FROM tasks WHERE id=?", (task_id,))
    return {"ok": True, "id": task_id, "file_removed": removed}


def images_delete_many(ctx, body=None):
    """批量删图：body 里给 ids 数组，逐张删文件 + 删记录。

    单张失败不影响其他张，失败的进 failed 里带原因。最多一次 500 张，
    免得一条请求干太久把控制台连接拖死。
    """
    store = ctx["store"]
    files_dir = ctx["files_dir"]
    ids = (body or {}).get("ids") or []
    if not isinstance(ids, list):
        raise AdminError(400, "ids 要是数组")
    ids = [str(x).strip() for x in ids if str(x or "").strip()]
    if not ids:
        raise AdminError(400, "没给要删的 id")
    if len(ids) > 500:
        raise AdminError(400, "一次最多删 500 张，这次给了 %d 张" % len(ids))
    deleted, failed, freed = [], [], 0
    for task_id in ids:
        row = store.q1("SELECT id,file FROM tasks WHERE id=?", (task_id,))
        if row is None:
            failed.append({"id": task_id, "error": "没有这张图"})
            continue
        size = 0
        if row["file"]:
            p = os.path.join(files_dir, os.path.basename(row["file"]))
            try:
                if os.path.isfile(p):
                    size = os.path.getsize(p)
                    os.remove(p)
            except OSError as e:
                failed.append({"id": task_id, "error": "删文件失败：%s" % e})
                continue
        store.x("DELETE FROM tasks WHERE id=?", (task_id,))
        deleted.append(task_id)
        freed += size
    return {"ok": True, "deleted": deleted, "failed": failed,
            "deleted_n": len(deleted), "bytes_freed": freed}


def images_active(ctx):
    """控制台用的在途清单：queued / submitted / working 三种状态都算在飞。"""
    rows = ctx["store"].q(
        "SELECT id,prompt,size,state,created_at FROM tasks "
        "WHERE state IN ('queued','submitted','working') ORDER BY created_at LIMIT 50")
    items = [{
        "id": r["id"],
        "prompt": r["prompt"] or "",
        "size": r["size"] or "",
        "state": r["state"],
        "created": int(float(r["created_at"] or 0)),
        "queue_pos": (ctx["tasks"].queue_pos(r["id"], r["created_at"])
                      if r["state"] == "queued" else None),
    } for r in rows]
    # 最近 5 分钟失败的：控制台要能立刻说"这一张没成"，而不是等用户发现卡没了。
    lost = ctx["store"].q(
        "SELECT id,prompt,error,updated_at FROM tasks "
        "WHERE state='failed' AND updated_at > ? ORDER BY updated_at DESC LIMIT 5",
        (now() - 300,))
    failed = [{
        "id": r["id"],
        "prompt": r["prompt"] or "",
        "error": r["error"] or "未知原因",
        "updated": int(float(r["updated_at"] or 0)),
    } for r in lost]
    return {"ok": True, "items": items, "n": len(items), "failed_recent": failed}


def image_cancel(ctx, task_id):
    """取消一张在途的图。queued 直接撤；已提交的只能本地放弃（上游可能已计费）。"""
    try:
        task = ctx["tasks"].cancel(task_id)
    except KeyError:
        raise AdminError(404, "没有这个任务：%s" % task_id)
    except ValueError as e:
        raise AdminError(400, str(e))
    return {"ok": True, "task": task}


def image_retry(ctx, task_id):
    """失败/取消/已完成的任务，按原提示词和尺寸再提交一次。"""
    row = ctx["store"].q1("SELECT * FROM tasks WHERE id=?", (task_id,))
    if row is None:
        raise AdminError(404, "没有这个任务：%s" % task_id)
    if row["state"] in ("queued", "submitted", "working"):
        raise AdminError(400, "这张还在跑，先取消再重试")
    try:
        task = ctx["tasks"].submit(row["prompt"] or "", row["size"] or "",
                                   client_key="", model=row["model"] or "marvis-image")
    except Exception as e:
        if e.__class__.__name__ == "TaskQueueFull":
            raise AdminError(429, "%s；等前面几张跑完再提交" % e)
        raise AdminError(500, "提交失败：%s" % e)
    return {"ok": True, "task": task}


def _console_size(raw, allowed):
    """控制台填的尺寸归一成 "宽x高"；正方形必须落在 image_sizes 白名单里。"""
    if "x" in raw:
        a, _, b = raw.partition("x")
        try:
            w, h = int(a), int(b)
        except ValueError:
            raise AdminError(400, "尺寸格式不对，写 1024 或 1024x768")
    else:
        try:
            w = h = int(raw)
        except ValueError:
            raise AdminError(400, "尺寸要传整数，例如 1024")
    if allowed and w == h and w not in allowed:
        raise AdminError(400, "尺寸只能是 %s 之一（或 宽x高）" % " / ".join(str(x) for x in allowed))
    return "%dx%d" % (w, h)


def images_generate(ctx, body=None):
    """控制台里直接生图。

    不走 /v1：那条路要客户端 key，而控制台本身已经被 admin 门锁着。
    直接复用 TaskManager，和 /v1/images/generations 落的是同一条队列、同一张表，
    所以这里提交的图，跟 API 提交的图在「图片」页里没有区别。
    """
    body = body or {}
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise AdminError(400, "提示词不能为空")
    if len(prompt) > 2000:
        raise AdminError(400, "提示词太长了（最多 2000 字）")
    cfg = ctx["config"]
    allowed = [int(x) for x in (cfg.get("image_sizes") or [])]
    raw = str(body.get("size") or "").strip().lower()
    # 「随机」= 不写尺寸，让上游自己挑。前端传空串，也认 random/auto/随机 这些写法。
    if raw in ("", "random", "auto", "随机", "自动"):
        size = ""
    else:
        size = _console_size(raw, allowed)
    model = str(body.get("model") or "marvis-image").strip() or "marvis-image"
    try:
        task = ctx["tasks"].submit(prompt, size, client_key="", model=model)
    except Exception as e:
        if e.__class__.__name__ == "TaskQueueFull":
            raise AdminError(429, "%s；等前面几张跑完再提交" % e)
        raise AdminError(500, "提交失败：%s" % e)
    return {"ok": True, "task": task}


def cleanup(ctx):
    """清理过期产物与过期记录。手动接口和后台清理线程跑的是同一段代码。"""
    keep = int(ctx["config"].get("artifact_keep_days") or 30)
    cutoff = now() - keep * 86400
    files_dir = ctx["files_dir"]
    removed = 0
    if os.path.isdir(files_dir):
        for name in os.listdir(files_dir):
            p = os.path.join(files_dir, name)
            try:
                if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                    os.remove(p)
                    removed += 1
            except Exception:
                pass
    store = ctx["store"]
    usage_keep = int(ctx["config"].get("usage_keep_days") or 90)
    kept_usage = store.conn().execute(
        "SELECT COUNT(*) FROM usage WHERE at < ?", (now() - usage_keep * 86400,)).fetchone()[0]
    store.x("DELETE FROM usage WHERE at < ?", (now() - usage_keep * 86400,))
    # 会话绑定表已经不用了（2026-12-02 删掉自动轮换），顺手把历史行清干净
    store.x("DELETE FROM sessions", ())
    # tasks 只增不减，老记录一并清掉（只删已终态、且超过保留期的）
    task_keep = int(ctx["config"].get("task_keep_days") or 90)
    # canceled 也是终态：不一起清掉的话，取消过的行会永久留在库里。
    store.x("DELETE FROM tasks WHERE state IN ('completed','failed','canceled') AND created_at < ?",
            (now() - task_keep * 86400,))
    removed_tasks = store.conn().execute("SELECT changes()").fetchone()[0]
    # 只删行不回收页，库文件会一直胖着。free list 超过阈值时做一次增量回收，
    # 不阻塞请求，也不用独占锁整库 VACUUM。
    vacuumed = 0
    try:
        free_pages = int(store.conn().execute("PRAGMA freelist_count").fetchone()[0] or 0)
        page_size = int(store.conn().execute("PRAGMA page_size").fetchone()[0] or 4096)
        free_bytes = free_pages * page_size
        auto = int(store.conn().execute("PRAGMA auto_vacuum").fetchone()[0] or 0)
        if auto == 2 and free_bytes > 8 * 1024 * 1024:
            # 开过 incremental 模式才能边跑边回收
            store.conn().execute("PRAGMA incremental_vacuum")
            store.conn().commit()
            vacuumed = free_pages
        elif auto == 0 and free_bytes > 32 * 1024 * 1024:
            # 默认模式只能整库 VACUUM（会拿排他锁），阈值放高、失败就算了
            store.conn().execute("VACUUM")
            store.conn().commit()
            vacuumed = free_pages
    except Exception:
        pass
    result = {"ok": True, "removed_files": removed, "removed_tasks": removed_tasks,
              "removed_usage": kept_usage, "usage_keep_days": usage_keep,
              "vacuumed_pages": vacuumed,
              "keep_days": keep, "at": iso()}
    ctx["last_cleanup"] = result
    return result

def sanitize_info(ctx):
    """护栏现状：规则、策略、记忆条数、熔断。"""
    cfg = guard_cap.load_rules(ctx)
    rules = [{"id": r["id"], "where": r["where"], "pattern": r["rx"].pattern,
              "replace": r["replace"]} for r in cfg["rules"]]
    plans = []
    try:
        rows = ctx["store"].q(
            "SELECT fp, level, rule_ver, updated_at FROM sanitize_plan ORDER BY updated_at DESC LIMIT 50")
        plans = [{"fp": r["fp"], "level": r["level"], "rule_ver": r["rule_ver"],
                  "updated": iso(r["updated_at"])} for r in rows]
    except Exception:
        pass
    return {"ok": True, "path": cfg["path"], "rule_ver": cfg["mtime"],
            "policy": cfg["policy"], "rules": rules, "plans": plans,
            "stats": guard_cap.stats()}


def sanitize_reset(ctx):
    return guard_cap.reset_plans(ctx)


def _esc(v):
    """Prometheus 标签值转义：只处理反斜杠、引号、换行。"""
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _quantile(vals, q):
    if not vals:
        return 0
    idx = int(len(vals) * q)
    if idx >= len(vals):
        idx = len(vals) - 1
    return int(vals[idx])


def metrics_text(ctx, window=60):
    """Prometheus 文本格式（纯文本，curl | grep 就能读）。

    数据源只有 usage 表 + 内存瞬时值，不引入计数器，因此重启不归零。
    """
    window = max(5.0, min(float(window), 86400.0))
    since = now() - window
    out = []

    rows = ctx["store"].q(
        "SELECT model, status, COUNT(*) AS n,"
        " COALESCE(SUM(prompt_tokens),0) AS pt,"
        " COALESCE(SUM(completion_tokens),0) AS ct,"
        " COALESCE(SUM(reasoning_tokens),0) AS rt"
        " FROM usage WHERE at >= ? GROUP BY model, status ORDER BY model, status", (since,))
    for r in rows:
        m = _esc(r["model"] or "unknown")
        st = _esc(int(r["status"] or 0))
        out.append('marvis_requests_total{model="%s",status="%s"} %d' % (m, st, r["n"]))
        out.append('marvis_tokens_total{model="%s",kind="prompt"} %d' % (m, r["pt"]))
        out.append('marvis_tokens_total{model="%s",kind="completion"} %d' % (m, r["ct"]))
        out.append('marvis_tokens_total{model="%s",kind="reasoning"} %d' % (m, r["rt"]))

    for mrow in ctx["store"].q(
            "SELECT model FROM usage WHERE at >= ? GROUP BY model ORDER BY model", (since,)):
        m = _esc(mrow["model"] or "unknown")
        vals = [x["ms"] for x in ctx["store"].q(
            "SELECT ms FROM usage WHERE at >= ? AND model IS ? ORDER BY ms",
            (since, mrow["model"])) if x["ms"] is not None]
        for q in (0.5, 0.9, 0.99):
            out.append('marvis_duration_ms{model="%s",quantile="%s"} %d' % (m, q, _quantile(vals, q)))

    all_ms = [x["ms"] for x in ctx["store"].q(
        "SELECT ms FROM usage WHERE at >= ? ORDER BY ms", (since,)) if x["ms"] is not None]
    for q in (0.5, 0.9, 0.99):
        out.append('marvis_duration_ms{model="",quantile="%s"} %d' % (q, _quantile(all_ms, q)))

    try:
        out.append("marvis_inflight %d" % int(ctx["pool"].total_inflight()))
    except Exception:
        out.append("marvis_inflight 0")
    try:
        for k, v in sorted(ctx["pool"].counts().items()):
            if isinstance(v, int):
                out.append('marvis_accounts{state="%s"} %d' % (_esc(k), v))
    except Exception:
        pass
    for r in ctx["store"].q("SELECT state, COUNT(*) n FROM tasks GROUP BY state"):
        out.append('marvis_tasks{state="%s"} %d' % (_esc(r["state"]), r["n"]))

    # 首字延迟单列：对话体验主要卡在第一个 token，总耗时会被长输出稀释。
    ttft = [int(x["ttft_ms"]) for x in ctx["store"].q(
        "SELECT ttft_ms FROM usage WHERE at >= ? AND ttft_ms > 0 ORDER BY ttft_ms", (since,))]
    for q in (0.5, 0.9, 0.99):
        out.append('marvis_ttft_ms{quantile="%s"} %d' % (q, _quantile(ttft, q)))

    # 连续 401 计数：>0 的号就是「快过期了」，告警可以直接盯这条。
    for r in ctx["store"].q("SELECT id, auth_fails FROM accounts WHERE auth_fails > 0 ORDER BY id"):
        out.append('marvis_auth_fails{account="%d"} %d' % (int(r["id"]), int(r["auth_fails"])))

    started = ctx.get("started") or 0
    out.append("marvis_uptime_seconds %d" % (int(time.time() - started) if started else 0))
    out.append("marvis_usage_window_seconds %d" % int(window))
    return "\n".join(out) + "\n"
