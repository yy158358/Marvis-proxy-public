# -*- coding: utf-8 -*-
"""生图任务机：线程池跑长任务，请求线程只拿 id / 查状态。

状态：queued → submitted（拿到上游 task id）→ working（轮询中）→ completed / failed
产物：先写 *.part 再 os.replace 成正式文件名，避免客户端拿到半个文件。
"""
import os
import random
import struct
import threading
import time
import traceback
import uuid

from cap import image as image_cap
from core.imgmeter import ImageMeter
from core.store import iso, now


def _img_dims(data):
    """从 PNG / JPEG 头部读宽高，返回 "宽x高"；读不出来返回空串。

    「随机尺寸」的任务提交时没有尺寸，成品落盘后把上游真正给的尺寸补回库里，
    列表和详情就不用一直显示「随机尺寸」。
    """
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", data[16:24])
            return "%dx%d" % (w, h)
        if data[:2] == b"\xff\xd8":
            i, n = 2, len(data)
            while i + 9 < n:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", data[i + 5:i + 9])
                    return "%dx%d" % (w, h)
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg = struct.unpack(">H", data[i + 2:i + 4])[0]
                i += 2 + seg
    except Exception:
        pass
    return ""


class TaskQueueFull(Exception):
    """排队任务达到上限。由 API 层翻成 429，避免请求线程无限入队把库和内存撑爆。"""

    def __init__(self, queued, limit):
        Exception.__init__(self, "生图队列已满：%d/%d" % (queued, limit))
        self.queued = queued
        self.limit = limit


class TaskManager(object):
    def __init__(self, store, pool, config, data_dir, models=None):
        from concurrent.futures import ThreadPoolExecutor
        self.store = store
        self.pool = pool
        self.config = config
        self.models = models or {}
        self.files_dir = os.path.join(data_dir, "files")
        if not os.path.isdir(self.files_dir):
            os.makedirs(self.files_dir)
        workers = int(config.get("image_workers") or 3)
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="img")
        self._lock = threading.Lock()
        self._stopping = False   # 优雅退出：置位后正在轮询的任务立刻中止并如实标 interrupted
        # 生图的额度点只能靠钱包差值量，见 core/imgmeter.py
        self.meter = ImageMeter(store, config)
        self._recover()

    def _recover(self):
        """重启恢复：queued 重新排队；submitted/working 已丢上游关联，只能如实标失败。"""
        try:
            for row in self.store.q("SELECT id FROM tasks WHERE state='queued'"):
                self.executor.submit(self._run, row["id"])
            self.store.x("UPDATE tasks SET state='failed', error=?, updated_at=? "
                         "WHERE state IN ('submitted','working')",
                         ("interrupted: 服务重启导致任务中断，请重新提交", now()))
            # 重启时还没收口的那条生图用量：状态留 0（未知），点位窗口丢了，写明原因
            self.store.x("UPDATE usage SET detail=detail||? WHERE kind='image' AND status=0",
                         ("；进程重启，结果未知",))
        except Exception:
            traceback.print_exc()

    # ---------- 对外 ----------
    def queued_count(self):
        row = self.store.q1("SELECT COUNT(*) AS n FROM tasks WHERE state='queued'")
        return int(row["n"] or 0)

    def submit(self, prompt, size, client_key="", model=""):
        # 队列上限：worker 只有个位数，单张最长 480s，不限的话压一批就从内存到磁盘全堆住。
        # 默认 32 是「大约能忍十几分钟」的量级，可在 config 里用 image_queue_max 调。
        limit = int(self.config.get("image_queue_max") or 32)
        if limit > 0:
            q = self.queued_count()
            if q >= limit:
                raise TaskQueueFull(q, limit)
        task_id = "img_" + uuid.uuid4().hex[:20]
        ts = now()
        self.store.x(
            "INSERT INTO tasks(id,client_key,model,size,prompt,state,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'queued',?,?)",
            (task_id, client_key, model, size, prompt, ts, ts))
        self.executor.submit(self._run, task_id)
        return self.get(task_id)

    def get(self, task_id):
        row = self.store.q1("SELECT * FROM tasks WHERE id=?", (task_id,))
        if row is None:
            return None
        return self.public(row)

    def public(self, row):
        url = ""
        if row["file"]:
            url = "/files/" + row["file"]
        out = {
            "id": row["id"],
            "object": "image.generation.task",
            "created": int(row["created_at"]),
            "status": row["state"],
            "model": row["model"],
            "size": row["size"],
            "prompt": row["prompt"],
            "error": row["error"] or None,
            "file": row["file"] or None,
            "data": [{"url": url}] if url else [],
            "upstream_id": row["upstream_id"] or None,
            "retries": int(row["retries"] or 0) if "retries" in row.keys() else 0,
            "error_kind": (row["error_kind"] or None) if "error_kind" in row.keys() else None,
            "updated": iso(row["updated_at"]),
        }
        if row["state"] == "queued":
            out["queue_pos"] = self.queue_pos(row["id"], row["created_at"])
        return out

    def queue_pos(self, task_id, created_at=None):
        """排队位次：同一时刻按 (created_at, id) 排序，前面还有几张算几张。

        只对 queued 有意义；查不到/出错回 None，别让展示拖垮轮询。
        """
        try:
            if created_at is None:
                row = self.store.q1("SELECT created_at FROM tasks WHERE id=?", (task_id,))
                if row is None:
                    return None
                created_at = row["created_at"]
            q = self.store.q1(
                "SELECT COUNT(*) AS n FROM tasks WHERE state='queued'"
                " AND (created_at < ? OR (created_at = ? AND id < ?))",
                (created_at, created_at, task_id))
            return int(q["n"] or 0) + 1
        except Exception:
            return None

    def _canceled(self, task_id):
        row = self.store.q1("SELECT state FROM tasks WHERE id=?", (task_id,))
        return bool(row) and row["state"] == "canceled"

    def cancel(self, task_id):
        """取消任务。

        queued：还没提交到上游，直接撤，不花钱。
        submitted / working：上游可能已经开始并计费，只能「本地放弃」——不再等结果、
        不落盘成品；那条 usage 会在收尾时标成结果未知。
        """
        row = self.store.q1("SELECT * FROM tasks WHERE id=?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        st = row["state"]
        if st == "queued":
            self._set(task_id, state="canceled", error="canceled: 已取消（未提交到上游）")
        elif st in ("submitted", "working"):
            self._set(task_id, state="canceled",
                      error="canceled: 已取消（上游可能已开始并计费）")
        else:
            raise ValueError("任务已经结束，不能取消（%s）" % st)
        return self.get(task_id)

    # ---------- 执行 ----------
    def _set(self, task_id, **fields):
        fields["updated_at"] = now()
        keys = ", ".join([k + "=?" for k in fields])
        self.store.x("UPDATE tasks SET %s WHERE id=?" % keys,
                     tuple(fields.values()) + (task_id,))

    def stop(self):
        """进程收到 SIGTERM 时调用：让在跑的任务别死等 image_timeout。"""
        self._stopping = True

    def _run(self, task_id):
        if self._stopping:
            self._set(task_id, state="failed", error="interrupted: 服务正在退出，任务未开始执行")
            return
        row = self.store.q1("SELECT * FROM tasks WHERE id=?", (task_id,))
        if row is None:
            return
        # 云端沙箱失败是偶发：默认重提一次。重试仍失败才判死。
        max_retry = int(self.config.get("image_retries") or 0)
        err = ""
        for attempt in range(max_retry + 1):
            outcome, err = self._attempt(task_id, row)
            if outcome == "done":
                return
            if outcome == "canceled":
                return          # cancel() 已经写好终态，别在这里覆盖成 failed
            if outcome == "fatal":
                if self._canceled(task_id):
                    return      # 取消优先：别让退出/失败把终态改回 failed
                suffix = "（重试 %d 次后仍失败）" % attempt if attempt else ""
                self._set(task_id, state="failed", error="%s%s" % (err, suffix))
                return
            # outcome == "retry"：还有额度才再提一次（最后一轮不再排队，直接落到下面的 failed）
            if self._stopping:
                self._set(task_id, state="failed", error="interrupted: 服务正在退出，任务中断")
                return
            if attempt < max_retry:
                if self._canceled(task_id):
                    return
                self._set(task_id, state="queued", retries=attempt + 1, error="")
                # 指数退避 + 抖动：云端偶发失败往往几秒内还没恢复，
                # 固定 3s 重试等于白花一次额度。抖动避免一批任务同时重提又同时撞墙。
                base = float(self.config.get("image_retry_delay") or 3)
                delay = min(base * (2 ** attempt), 60.0) * (0.75 + 0.5 * random.random())
                time.sleep(delay)
        self._set(task_id, state="failed",
                  error="%s（已重试 %d 次）" % (err or "failed", max_retry))

    def _attempt(self, task_id, row):
        """返回 ('done'|'retry'|'fatal', 错误串)。done=已成功落盘。

        每一次真正提交到上游的尝试都会落一条 kind='image' 的用量（上游按次扣额度，
        重试就是又花一份钱），状态与耗时在尝试结束时补写，点位由 imgmeter 事后回填。
        """
        if self._canceled(task_id):
            return "canceled", ""
        acc = None
        win = None      # 计量窗口
        uid = None      # 这条尝试对应的 usage 行
        t_submit = 0.0
        finished = False
        try:
            acc = self.pool.pick(row["client_key"], None)
            if acc is None:
                return "fatal", "no_account: 账号池里没有可用账号"
            conv_id = image_cap.new_conv()
            self._set(task_id, account_id=acc["id"], conv_id=conv_id, state="submitted")

            def on_event(kind, data):
                if kind == "stage" and data.get("title") and not self._canceled(task_id):
                    self._set(task_id, state="working")

            win = self.meter.begin(acc)
            t_submit = time.time()
            # size 为空 = 「随机」：不往提示词里写尺寸，让上游自己挑（hints=False）。
            # 实测不写尺寸时上游会自己决定，甚至一次回两张不同比例的图。
            size = (row["size"] or "").strip()
            r = image_cap.submit(acc, self.config, row["prompt"] or "", size or "1024",
                                 conv_id, on_event=on_event,
                                 hints=bool(self.config.get("image_prompt_hints", True)) and bool(size))
            if not r.get("ok"):
                if r.get("status") == 401:
                    self.pool.on_unauthorized(acc["id"])
                    return "fatal", "submit_failed: 401 登录态过期"
                return "retry", "submit_failed: %s" % (r.get("error") or r.get("status"))
            if self._canceled(task_id):
                # 提交期间用户取消了：上游已经受理，费用可能已经发生，
                # 所以这条用量必须落（状态 0 = 未知），不能假装没这回事。
                self._set(task_id, upstream_id=r["task_id"])
                uid = self._log_image(acc, row)
                self._finish_image(uid, 0, t_submit, "提交后用户取消，上游可能已计费")
                finished = True     # 已经写明原因，finally 别再追加一次「结果未知」
                return "canceled", "canceled: 用户取消"
            self._set(task_id, upstream_id=r["task_id"], state="working")
            uid = self._log_image(acc, row)

            deadline = time.time() + float(self.config.get("image_timeout") or 480)
            interval = float(self.config.get("image_poll_interval") or 3)
            while True:
                if self._canceled(task_id):
                    return "canceled", "canceled: 用户取消"
                if self._stopping:
                    # 退出时不再等：如实记成中断，而不是让用户在 480s 后看到 timeout
                    return "fatal", "interrupted: 服务正在退出，任务中断（请重新提交）"
                left = deadline - time.time()
                if left <= 0:
                    break
                time.sleep(min(interval, max(0.2, left)))
                left = deadline - time.time()
                if left <= 0:
                    break
                # 单次轮询的超时不能超过剩余预算，否则 deadline 形同虚设
                t = image_cap.get_task(acc, self.config, r["task_id"], conv_id,
                                       timeout=max(1.0, min(30.0, left)))
                if not t.get("ok"):
                    continue
                if t.get("stage") and not self._canceled(task_id):
                    # 取消是终态：上游这时再报进度也不能把状态改回 working，
                    # 否则取消就被「复活」了，后面还会正常落盘。
                    self._set(task_id, state="working")
                arts = t.get("artifacts") or []
                if arts:
                    self._save(task_id, acc, conv_id, arts[0])
                    self._finish_image(uid, 200, t_submit)
                    finished = True
                    return "done", ""
                state = t.get("state") or ""
                if state in ("TASK_STATE_FAILED", "TASK_STATE_CANCELED"):
                    # 云端沙箱内部失败：任务照常受理，属于正常分支，不扣账号分
                    self.pool.on_success(acc["id"])
                    self._finish_image(uid, 502, t_submit, "上游 %s" % state)
                    finished = True
                    return "retry", "image_task_failed: %s" % (t.get("error") or state)
            self._finish_image(uid, 504, t_submit, "本地等待超时")
            finished = True
            return "retry", "timeout: 超过 %ss 未完成" % self.config.get("image_timeout")
        except Exception as e:
            traceback.print_exc()
            self._finish_image(uid, 500, t_submit, "异常 %s" % type(e).__name__)
            finished = True
            return "retry", "exception: %s" % e
        finally:
            # 无论哪条路退出，窗口都要收口，否则同账号后面的任务永远等不到结算
            self.meter.end(win, uid)
            if uid and not finished:
                # 提交成功但没走到终态（进程中断/异常）：点数照量，状态留 0 表示未知
                try:
                    self.store.x("UPDATE usage SET detail=detail||? WHERE id=?", ("；结果未知", uid))
                except Exception:
                    pass

    def _log_image(self, acc, row):
        """提交成功就落一条 usage：上游按次扣额度，重试也要各记一条。"""
        try:
            size_label = (row["size"] or "").strip()
            if size_label:
                w, h = image_cap.parse_dims(size_label)
                slot = "%dx%d" % (w, h)
            else:
                slot = "随机"   # 没写尺寸：slot 如实标成随机，别记账成 1024
            prompt = (row["prompt"] or "").strip().replace("\n", " ")
            if len(prompt) > 60:
                prompt = prompt[:60] + "…"
            # detail 带任务号：补记脚本与页面都靠它把 usage 与 tasks 对上
            detail = "[%s] %s" % (row["id"], prompt)
            cur = self.store.conn().execute(
                "INSERT INTO usage(at,iso,model,slot,account_id,prompt_tokens,"
                "completion_tokens,total_tokens,ms,stream,status,kind,detail)"
                " VALUES(?,?,?,?,?,0,0,0,0,0,0,'image',?)",
                (now(), iso(), row["model"] or "marvis-image", slot,
                 acc["id"], detail))
            return cur.lastrowid
        except Exception:
            traceback.print_exc()
            return None

    def _finish_image(self, uid, status, t_submit, note=""):
        """补写这条尝试的终态。点数由 imgmeter 在钱包入账后回填。"""
        if not uid:
            return
        ms = int((time.time() - t_submit) * 1000) if t_submit else 0
        try:
            detail = ("；" + note) if note else ""
            self.store.x("UPDATE usage SET status=?, ms=?, detail=detail||? WHERE id=?",
                         (int(status), ms, detail, int(uid)))
        except Exception:
            traceback.print_exc()

    def _save(self, task_id, acc, conv_id, art):
        if self._canceled(task_id):
            # 取消后才到的成品：不落盘，省磁盘也免得列表里冒出一张"已取消的图"。
            return
        url = image_cap.artifact_url(art)
        if not url:
            self._set(task_id, state="failed", error="artifact 里没有 url")
            return
        data, _ctype = image_cap.download(acc, self.config, url, conv_id)
        mime, ext = image_cap.sniff_mime(data[:16])
        name = task_id + ext
        tmp = os.path.join(self.files_dir, name + ".part")
        final = os.path.join(self.files_dir, name)
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, final)
        self._set(task_id, state="completed", file=name, error="")
        # 随机尺寸的任务没有原始 size，补上成品真实宽高（读不出来就维持空）。
        cur = self.store.q1("SELECT size FROM tasks WHERE id=?", (task_id,))
        if cur is None or not cur["size"]:
            dims = _img_dims(data)
            if dims:
                self._set(task_id, size=dims)
        self.pool.on_success(acc["id"])
