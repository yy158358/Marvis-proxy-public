# -*- coding: utf-8 -*-
"""生图额度点的测量。

上游生图接口不回任何 token/费用字段（`cap/image.py:get_task` 的原始响应只有
artifacts/contextId/history/id/status），所以单张图花了多少额度点，只能拿钱包
`used_tokens` 的差值量。

三条已知的坑，决定了这里的做法：

1. **入账有延迟**。实测任务 completed 的瞬间钱包增量为 0，60 秒后才出现，150 秒
   才补齐（`docs/09-验证与工作记录.md` 的失败计费实验）。所以窗口结束后要等
   `DELAY_SECONDS` 再读，不能立刻读。
2. **失败也照扣**。本地超时拿到 500 的任务，上游仍在跑并全额扣款。
3. **差值不纯**。同一个号同时还在跑对话请求，那些消耗也进同一个钱包。所以窗口
   的差值要减掉窗口内我们自己记录的对话点数（与 `api/admin.py` 的 spend 同一公式）。

窗口 = 同一个账号上「没有别的图片任务在跑」的一段连续时间。窗口里的总额在窗口
结束后按条数均摊 —— 上游不告诉我们每条多少，均摊是最不容易出错的口径，写进
`detail` 的备注会标「窗口均摊」，看的人知道这是估值。
"""
import threading
import time

from cap import wallet as wallet_cap

# 钱包入账延迟 60–150s，取上限再留余量
DELAY_SECONDS = 150.0
# 基线超过这么久就不用了（早被别的消耗冲掉，差值会失真）
BASELINE_TTL = 600.0


def chat_points(store, account_id, since, until):
    """窗口内对话请求的额度点，与 `api/admin.py:usage_report` 的 spend 同一条公式。"""
    rows = store.q(
        "SELECT prompt_tokens, cache_tokens, completion_tokens FROM usage"
        " WHERE account_id=? AND at>=? AND at<=? AND kind='chat'",
        (int(account_id), float(since), float(until)))
    total = 0.0
    for r in rows:
        total += ((r["prompt_tokens"] or 0) - (r["cache_tokens"] or 0)
                  + (r["completion_tokens"] or 0)) / 2.0
    return total


class ImageMeter(object):
    def __init__(self, store, config):
        self.store = store
        self.config = config
        self._lock = threading.Lock()
        self._win = {}       # account_id -> 窗口
        self._baseline = {}  # account_id -> (used, at)

    # ---- 窗口 ----
    def begin(self, acc):
        """一条图片任务即将提交。返回窗口对象，任务结束时原样传给 end()。"""
        aid = int(acc["id"])
        with self._lock:
            w = self._win.get(aid)
            if w is not None:
                w["count"] += 1
                return w
            w = {"account": dict(acc), "t0": time.time(), "used0": None,
                 "count": 1, "rows": []}
            base = self._baseline.get(aid)
            if base and w["t0"] - base[1] <= BASELINE_TTL:
                w["used0"] = base[0]
            self._win[aid] = w
        if w["used0"] is None:
            # 没有新鲜基线：后台补一个。任务本身要跑几十秒，通常赶得上。
            self._read_baseline(w)
        return w

    def _read_baseline(self, w):
        def run():
            res = wallet_cap.fetch(w["account"], self.config)
            if not res.get("ok"):
                return
            with self._lock:
                if w["used0"] is None:
                    w["used0"] = res["used"]
                self._baseline[int(w["account"]["id"])] = (res["used"], time.time())
        threading.Thread(target=run, daemon=True).start()

    def end(self, w, usage_id=None):
        """一条图片任务结束（成功/失败/异常都要调）。最后一条收口后起结算线程。"""
        if w is None:
            return
        with self._lock:
            if usage_id:
                w["rows"].append(int(usage_id))
            w["count"] -= 1
            last = w["count"] <= 0
            if last:
                self._win.pop(int(w["account"]["id"]), None)
        if last:
            threading.Thread(target=self._settle, args=(w,), daemon=True).start()

    # ---- 结算 ----
    def _settle(self, w):
        time.sleep(DELAY_SECONDS)
        if not w["rows"]:
            return
        res = wallet_cap.fetch(w["account"], self.config)
        if not res.get("ok"):
            self._note(w["rows"], "钱包读数失败，点数未知")
            return
        used1 = res["used"]
        with self._lock:
            self._baseline[int(w["account"]["id"])] = (used1, time.time())
        used0 = w["used0"]
        if used0 is None:
            self._note(w["rows"], "没有拿到窗口前的钱包基线，点数未知")
            return
        chat = chat_points(self.store, w["account"]["id"], w["t0"], time.time())
        delta = used1 - used0 - chat
        if delta <= 0:
            self._note(w["rows"], "钱包差值不大于 0（可能还在入账），点数未知")
            return
        share = delta / float(len(w["rows"]))
        note = "窗口均摊 %d 张" % len(w["rows"]) if len(w["rows"]) > 1 else "钱包差值"
        for rid in w["rows"]:
            try:
                self.store.x("UPDATE usage SET points=?, detail=detail||? WHERE id=?",
                             (round(share, 1), "；" + note, rid))
            except Exception:
                pass

    def _note(self, rows, text):
        for rid in rows:
            try:
                self.store.x("UPDATE usage SET detail=detail||? WHERE id=?", ("；" + text, rid))
            except Exception:
                pass
