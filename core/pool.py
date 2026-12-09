# -*- coding: utf-8 -*-
"""账号池：只用「在岗号」，不轮换。

规则只有一条：所有请求都走 ``active_account_id`` 指定的那个号（没配过、或那个号
已被删，就回落到最小 id 的 active 号）。要换号就在控制台「账号池」点「切到此号」。

为什么不再有自动轮换：2026-12-02 按用户要求删掉 auto 模式（会话粘性 + 加权轮询 +
401 自动 failover）。理由很直接——自动换号会把「这个号登录过期了」这类问题掩盖掉，
日志里只剩一堆换号记录，人不知道到底哪台设备该重新登录。现在 401/403/429 都原样
抛给调用方，由人决定切哪个号。

并发限制仍然生效：单号最多 ``account_max_concurrency`` 个在途请求，打满就报 503
（不换号）。
"""
import sys
import json
import os
import threading

from core.store import now


class Pool(object):
    def __init__(self, store, config):
        self.store = store
        self.config = config
        self._lock = threading.Lock()          # 保护 refresh 单飞
        self._refreshing = set()                # openid
        self._inflight = {}                     # account_id -> 计数

    # ---------- 增删查 ----------
    def add_account(self, info, note=""):
        """按 openid upsert。info 至少要有 openid/access_token。返回 account id。"""
        openid = info.get("openid")
        token = info.get("access_token") or info.get("accessToken")
        if not openid or not token:
            raise ValueError("缺少 openid 或 access_token")
        ts = now()
        exists = self.store.q1("SELECT id FROM accounts WHERE openid=?", (openid,))
        if exists:
            self.store.x(
                "UPDATE accounts SET access_token=?, refresh_token=COALESCE(NULLIF(?,''),refresh_token),"
                " guid=COALESCE(NULLIF(?,''),guid), login_type=COALESCE(NULLIF(?,''),login_type),"
                " appid=COALESCE(NULLIF(?,''),appid), scope=COALESCE(NULLIF(?,''),scope),"
                " status='active', weight=100, cooldown_until=0, refreshed_at=?, expires_in=?,"
                " note=COALESCE(NULLIF(?,''),note) WHERE id=?",
                (token, info.get("refresh_token", ""), info.get("guid", ""), info.get("login_type", ""),
                 info.get("appid", ""), info.get("scope", ""), ts, int(info.get("expires_in") or 0),
                 note or "", exists["id"]))
            return exists["id"]
        cur = self.store.conn().execute(
            "INSERT INTO accounts(openid,access_token,refresh_token,guid,login_type,appid,scope,"
            "created_at,refreshed_at,expires_in,note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (openid, token, info.get("refresh_token", ""), info.get("guid", ""),
             info.get("login_type", "QC"), info.get("appid", ""), info.get("scope", ""),
             ts, ts, int(info.get("expires_in") or 0), note))
        return cur.lastrowid

    def get(self, account_id):
        return self.store.q1("SELECT * FROM accounts WHERE id=?", (account_id,))

    def all(self):
        return self.store.q("SELECT * FROM accounts ORDER BY id")

    def masked(self):
        out = []
        for r in self.all():
            exp_in = int(r["expires_in"] or 0)
            base = r["refreshed_at"] or r["created_at"] or 0
            expires_at = (base + exp_in) if (exp_in > 0 and base) else 0
            days_left = round((expires_at - now()) / 86400.0, 1) if expires_at else None
            warn = None
            if days_left is not None:
                if days_left <= 0:
                    warn = "已过期，下次请求会触发续期（失败则需重新加号）"
                elif days_left <= max(3.0, exp_in / 86400.0 * 0.1):
                    warn = "剩余 %.1f 天，建议提前重新加号" % days_left
            out.append({
                "id": r["id"],
                "openid": (r["openid"] or "")[:6] + "…",
                "status": r["status"],
                "weight": r["weight"],
                "cooldown": max(0, int(r["cooldown_until"] - now())),
                "ok_count": r["ok_count"],
                "fail_count": r["fail_count"],
                "last_used": int(r["last_used_at"]) or 0,
                "token_len": len(r["access_token"] or ""),
                "has_refresh": bool(r["refresh_token"]),
                "expires_at": int(expires_at) or 0,
                "days_left": days_left,
                "expiry_warn": warn,
                "note": r["note"],
            })
        return out

    def counts(self):
        """expired = 登录态过期、必须人工重新加号的号。

        ``cooling`` 恒为 0 —— 2026-12-02 删掉自动轮换后不再有「冷却」这个概念，
        保留这个键是为了不让控制台旧代码读到 undefined。
        """
        rows = self.all()
        return {"total": len(rows),
                "active": len([r for r in rows if r["status"] == "active"]),
                "cooling": 0,
                "expired": len([r for r in rows if r["status"] == "expired"])}

    # ---------- 调度 ----------
    # ---- 手动模式：谁在岗由人决定，服务端不轮换 ----
    def current_id(self):
        """当前在岗号：优先 ``active_account_id``，没配过就取最小 id 的 active 号。

        配的那个号被删了也回落到最小 id，避免「切过号又删号」之后整个池子哑掉。
        """
        want = self.config.get("active_account_id")
        try:
            want = int(want)
        except (TypeError, ValueError):
            want = 0
        if want and self.get(want) is not None:
            return want
        row = self.store.q1("SELECT id FROM accounts WHERE status='active' ORDER BY id LIMIT 1")
        return int(row["id"]) if row is not None else 0

    def set_current(self, account_id):
        """把某个号设为在岗。写回 config.json，重启后仍然生效。"""
        row = self.get(account_id)
        if row is None:
            raise ValueError("账号不存在：%s" % account_id)
        if row["status"] != "active":
            raise ValueError("只能切到正常状态的号（当前状态：%s）" % row["status"])
        self.config["active_account_id"] = int(account_id)
        self._save_config({"active_account_id": int(account_id)})
        return int(account_id)

    def _save_config(self, patch):
        """把几个键写回 config.json（临时文件 + os.replace，避免写一半断电把配置弄坏）。"""
        data_dir = self.config.get("data_dir") or "data"
        from core.cfgpath import config_file
        path = config_file(os.path.dirname(os.path.abspath(data_dir)), self.config)
        try:
            with open(path, encoding="utf-8-sig") as f:
                raw = json.load(f)
        except Exception:
            raw = {}
        raw.update(patch)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)

    def _currently_designated(self):
        """手动模式选号：只认 status，不看权重/冷却/在途（在岗是人的决定）。"""
        cid = self.current_id()
        if not cid:
            return None
        row = self.get(cid)
        return row if (row is not None and row["status"] == "active") else None

    # ---- 并发计数：单号最多 account_max_concurrency 个在途请求 ----
    def inflight(self, acc_id):
        with self._lock:
            return self._inflight.get(int(acc_id), 0)

    def acquire(self, acc_id):
        with self._lock:
            self._inflight[int(acc_id)] = self._inflight.get(int(acc_id), 0) + 1

    def release(self, acc_id):
        with self._lock:
            k = int(acc_id)
            n = self._inflight.get(k, 0) - 1
            if n <= 0:
                self._inflight.pop(k, None)
            else:
                self._inflight[k] = n

    def total_inflight(self):
        with self._lock:
            return sum(self._inflight.values())

    def _over_limit(self, acc_id):
        cap = int(self.config.get("account_max_concurrency") or 0)
        return cap > 0 and self.inflight(acc_id) >= cap

    def over_limit(self, acc_id):
        """这个号是不是只是「并发打满」——用来区分 429（退避可重试）与 503（号坏了）。"""
        try:
            return self._over_limit(int(acc_id))
        except Exception:
            return False

    def pick(self, client_key="", session_id=None, respect_limit=False, exclude=None):
        """返回在岗号那一行，或 None。

        2026-12-02 起只有手动模式：永远是在岗号，不轮换、不粘性、不 failover。
        ``respect_limit=True`` 且这个号并发打满时返回 None，由调用方报 503 让人处理。
        ``exclude`` 只在历史上给 failover 用过，现在命中在岗号即返回 None（= 不换号）。
        """
        row = self._currently_designated()
        if row is None:
            return None
        if exclude and int(row["id"]) == int(exclude):
            return None
        if respect_limit and self._over_limit(row["id"]):
            return None
        self._touch(row["id"])
        return row

    def _touch(self, account_id):
        self.store.x("UPDATE accounts SET last_used_at=? WHERE id=?", (now(), account_id))

    # ---------- 反馈（只记次数，不参与选号） ----------
    def on_success(self, account_id):
        # 成功就把连续 401 计数清零：偶发一次 401 不该在每小时窗口里累积成 expired。
        self.store.x("UPDATE accounts SET ok_count=ok_count+1, fail_count=0, auth_fails=0 WHERE id=?",
                     (account_id,))

    def on_unauthorized(self, account_id):
        """401（登录态过期）：记一次失败，连续够多次就把号标成 expired。

        不冷却、不降权、不换号——换号/重新登录是人的事，这里只是让控制台把
        「这个号必须重新加」显示出来，而不是一直 active 但每次请求都 401。
        """
        self.store.x(
            "UPDATE accounts SET fail_count=fail_count+1, auth_fails=auth_fails+1 WHERE id=?",
            (account_id,))
        limit = int(self.config.get("auth_fail_limit") or 3)
        row = self.store.q1("SELECT auth_fails, status FROM accounts WHERE id=?", (account_id,))
        if row is not None and int(row["auth_fails"] or 0) >= limit and row["status"] == "active":
            self.set_status(account_id, "expired",
                            "连续 %d 次 401，登录态已失效，请重新加号" % int(row["auth_fails"]))
            self.store.x("UPDATE accounts SET auth_fails=0 WHERE id=?", (account_id,))
            sys.stderr.write("[pool] 账号 #%d 连续 %d 次 401，已标记 expired（需重新登录）\n"
                             % (account_id, limit))

    def on_throttled(self, account_id):
        """429：记一次失败。返回 0 表示不再有「冷却秒数」这个概念（调用方只用它写日志）。"""
        self.store.x("UPDATE accounts SET fail_count=fail_count+1 WHERE id=?", (account_id,))
        return 0

    def on_server_error(self, account_id):
        self.store.x("UPDATE accounts SET fail_count=fail_count+1 WHERE id=?", (account_id,))

    def set_status(self, account_id, status, note=None):
        """status: active / disabled / expired。note 给了就一起改（用于「需重新加号」这类说明）。"""
        if note is None:
            self.store.x("UPDATE accounts SET status=? WHERE id=?", (status, account_id))
        else:
            self.store.x("UPDATE accounts SET status=?, note=? WHERE id=?", (status, note, account_id))

    def delete(self, account_id):
        self.store.x("DELETE FROM sessions WHERE account_id=?", (account_id,))
        self.store.x("DELETE FROM accounts WHERE id=?", (account_id,))

    # ---------- 续期（单飞锁） ----------
    def lock_refresh(self, openid):
        """拿到锁返回 True；别人正在续这个号返回 False。"""
        with self._lock:
            if openid in self._refreshing:
                return False
            self._refreshing.add(openid)
            return True

    def unlock_refresh(self, openid):
        with self._lock:
            self._refreshing.discard(openid)

    def save_refreshed(self, account_id, info):
        self.store.x(
            "UPDATE accounts SET access_token=?, refresh_token=COALESCE(NULLIF(?,''),refresh_token),"
            " refreshed_at=?, expires_in=?, weight=MAX(weight,80), cooldown_until=0, auth_fails=0"
            " WHERE id=?",
            (info["access_token"], info.get("refresh_token", ""), now(),
             int(info.get("expires_in") or 0), account_id))

    # ---------- 提前主动续期 ----------
    def refresh_due(self, ratio=None):
        """返回「token 年龄已超过寿命 ratio，该主动刷一次」的号。

        为什么不等 401：实测 refresh 接口在 token 有效时会把同一个 token 送回来，
        等它真的失效再刷，很可能刷不活（见 05 报告 10.3.1）。所以提前打点。
        """
        ratio = float(ratio if ratio is not None else (self.config.get("refresh_ahead_ratio") or 0.5))
        t = now()
        out = []
        for r in self.all():
            if r["status"] != "active":
                continue
            life = float(r["expires_in"] or 0)
            if life <= 0:
                continue
            born = float(r["refreshed_at"] or r["created_at"] or 0)
            if born <= 0:
                continue
            if (t - born) / life >= ratio:
                out.append(r)
        return out
