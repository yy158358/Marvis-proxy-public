# -*- coding: utf-8 -*-
"""OpenAI Responses API 兼容层：/v1/responses。

为什么单独一层：Responses 与 Chat Completions 的请求/响应形状不同（input/output
条目、事件流），但上游只有一套对话通道。所以这里做「翻译」——把 Responses 请求
翻成 chat 请求，内部直接复用 api/openai.py 的那条链路（取号、重试、护栏、用量、
实时速度全都照旧），再把结果翻回 Responses 形状。

覆盖范围（够用就好，不追求全字段）：
  · input：字符串 / 消息条目 / function_call / function_call_output
  · instructions、max_output_tokens、temperature、top_p、tools、tool_choice
  · text.format（json_object / json_schema）→ chat 的 response_format
  · previous_response_id：进程内保存最近若干轮，能接着上一轮说；重启即失效
  · 流式：response.created / output_text.delta / function_call_arguments.delta /
    response.completed 等事件
不支持（明确忽略，不假装支持）：store 落盘、background、include、音频/文件输入。
"""
import json
import threading
import time
import uuid
from collections import OrderedDict

import api.openai as openai_api

# previous_response_id 的会话缓存：只活在进程里，重启后旧 id 一律 404。
# 存 32 轮足够客户端「上一轮 + 这一轮」的用法，不落库是有意的（不替用户留对话）。
_STORE = OrderedDict()
_STORE_LOCK = threading.Lock()
_STORE_MAX = 32


def _new_id(prefix):
    return prefix + uuid.uuid4().hex[:24]


def _remember(rid, messages, obj):
    with _STORE_LOCK:
        _STORE[rid] = {"messages": messages, "response": obj, "at": time.time()}
        while len(_STORE) > _STORE_MAX:
            _STORE.popitem(last=False)


def recall(rid):
    with _STORE_LOCK:
        hit = _STORE.get(rid)
        if not hit:
            return None
        _STORE.move_to_end(rid)
        return hit


# ---------------- 请求翻译 ----------------

def _part_text(part):
    t = part.get("type") or ""
    if t in ("input_text", "output_text", "text"):
        return {"type": "text", "text": part.get("text") or ""}
    if t in ("input_image", "image_url"):
        url = part.get("image_url") or part.get("url") or ""
        if isinstance(url, dict):
            url = url.get("url") or ""
        return {"type": "image_url", "image_url": {"url": url}}
    if t == "refusal":
        return {"type": "text", "text": part.get("refusal") or ""}
    return None


def _content_parts(content):
    """Responses 的 content 可以是字符串或 part 数组；统一成 chat 的 content。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    out, only_text = [], True
    for part in content:
        if not isinstance(part, dict):
            continue
        conv = _part_text(part)
        if conv is None:
            continue
        if conv["type"] != "text":
            only_text = False
        out.append(conv)
    if only_text:
        return "".join(p.get("text") or "" for p in out)
    return out


def _messages_from_input(body):
    """Responses 的 input → chat messages。"""
    ins = body.get("input")
    msgs = []
    if isinstance(ins, str):
        msgs.append({"role": "user", "content": ins})
    elif isinstance(ins, list):
        for item in ins:
            if isinstance(item, str):
                msgs.append({"role": "user", "content": item})
                continue
            if not isinstance(item, dict):
                continue
            typ = item.get("type") or ("message" if item.get("role") else "")
            if typ == "message":
                msgs.append({"role": item.get("role") or "user",
                             "content": _content_parts(item.get("content"))})
            elif typ == "function_call":
                call = {"id": item.get("call_id") or item.get("id") or _new_id("call_"),
                        "type": "function",
                        "function": {"name": item.get("name") or "",
                                     "arguments": item.get("arguments") or "{}"}}
                # 连续多个 function_call 属于同一条 assistant 消息
                if msgs and msgs[-1].get("role") == "assistant" and msgs[-1].get("tool_calls"):
                    msgs[-1]["tool_calls"].append(call)
                else:
                    msgs.append({"role": "assistant", "content": "", "tool_calls": [call]})
            elif typ == "function_call_output":
                out = item.get("output")
                if not isinstance(out, str):
                    out = json.dumps(out, ensure_ascii=False)
                msgs.append({"role": "tool",
                             "tool_call_id": item.get("call_id") or "",
                             "content": out})
            # reasoning / item_reference 等：跳过（上游没有对应概念）
    else:
        raise openai_api.ApiError(400, "input 必须是字符串或数组", "invalid_input", param="input")

    if body.get("instructions"):
        msgs.insert(0, {"role": "system", "content": str(body["instructions"])})
    return msgs


def _tools_from_responses(tools):
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if (t.get("type") or "function") != "function":
            continue                      # web_search 之类上游不支持，直接略过
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        out.append({"type": "function",
                    "function": {"name": fn.get("name") or "",
                                 "description": fn.get("description") or "",
                                 "parameters": fn.get("parameters") or {"type": "object"}}})
    return out


def _tool_choice(choice):
    if choice in (None, "auto", "none", "required"):
        return choice
    if isinstance(choice, dict):
        name = (choice.get("function") or {}).get("name") or choice.get("name")
        if name:
            return {"type": "function", "function": {"name": name}}
    return None


def _response_format(body):
    text = body.get("text") or {}
    fmt = text.get("format") if isinstance(text, dict) else None
    if not isinstance(fmt, dict):
        return None
    t = fmt.get("type")
    if t == "json_object":
        return {"type": "json_object"}
    if t == "json_schema":
        sch = fmt.get("schema") or {}
        return {"type": "json_schema",
                "json_schema": {"name": fmt.get("name") or "response",
                                "schema": sch,
                                "strict": bool(fmt.get("strict"))}}
    return None


def _chat_body(body, messages):
    cb = {"model": body.get("model"),
          "messages": messages,
          "stream": bool(body.get("stream"))}
    for src, dst in (("max_output_tokens", "max_tokens"),
                     ("temperature", "temperature"),
                     ("top_p", "top_p"),
                     ("parallel_tool_calls", "parallel_tool_calls")):
        if body.get(src) is not None:
            cb[dst] = body[src]
    tools = _tools_from_responses(body.get("tools"))
    if tools:
        cb["tools"] = tools
        tc = _tool_choice(body.get("tool_choice"))
        if tc is not None:
            cb["tool_choice"] = tc
    rf = _response_format(body)
    if rf:
        cb["response_format"] = rf
    reasoning = body.get("reasoning") or {}
    if isinstance(reasoning, dict) and reasoning.get("effort"):
        cb["reasoning_effort"] = reasoning["effort"]
    if body.get("user"):
        cb["user"] = body["user"]
    return cb


# ---------------- 响应翻译 ----------------

def _usage(u):
    u = u or {}
    inp = int(u.get("prompt_tokens") or 0)
    out = int(u.get("completion_tokens") or 0)
    det = u.get("prompt_tokens_details") or {}
    rdet = u.get("completion_tokens_details") or {}
    return {"input_tokens": inp,
            "input_tokens_details": {"cached_tokens": int(det.get("cached_tokens") or det.get("cache_read_tokens") or 0)},
            "output_tokens": out,
            "output_tokens_details": {"reasoning_tokens": int(rdet.get("reasoning_tokens") or 0)},
            "total_tokens": int(u.get("total_tokens") or (inp + out))}


def _skeleton(rid, name, status="in_progress"):
    return {"id": rid, "object": "response", "created_at": int(time.time()),
            "status": status, "model": name, "output": [], "output_text": "",
            "error": None, "incomplete_details": None,
            "usage": None, "parallel_tool_calls": True, "store": False}


def _text_item(item_id, text, status="completed"):
    return {"type": "message", "id": item_id, "role": "assistant", "status": status,
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def _fc_item(item_id, call_id, name, args, status="completed"):
    return {"type": "function_call", "id": item_id, "call_id": call_id,
            "name": name, "arguments": args, "status": status}


def _product(chat_obj):
    """非流式 chat 响应 → Responses 响应。"""
    rid = _new_id("resp_")
    choice = (chat_obj.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    text = msg.get("content")
    if isinstance(text, list):
        text = "".join(p.get("text") or "" for p in text if isinstance(p, dict))
    text = text or ""
    out = []
    if text or not msg.get("tool_calls"):
        out.append(_text_item(_new_id("msg_"), text))
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        out.append(_fc_item(_new_id("fc_"), tc.get("id") or _new_id("call_"),
                            fn.get("name") or "", fn.get("arguments") or ""))
    finish = choice.get("finish_reason") or "stop"
    status = "incomplete" if finish == "length" else "completed"
    obj = _skeleton(rid, chat_obj.get("model") or "", status)
    obj["output"] = out
    obj["output_text"] = text
    obj["usage"] = _usage(chat_obj.get("usage"))
    if status == "incomplete":
        obj["incomplete_details"] = {"reason": "max_output_tokens"}
    return obj


def _assistant_turns(text, calls):
    """把本轮结果还原成 chat messages，供下一轮 previous_response_id 续接。"""
    if calls:
        return [{"role": "assistant", "content": text or "",
                 "tool_calls": [{"id": c["call_id"], "type": "function",
                                 "function": {"name": c["name"], "arguments": c["arguments"]}}
                                for c in calls]}]
    return [{"role": "assistant", "content": text}]


class _Streamer:
    """把 chat 的 SSE 文本流翻译成 Responses 事件流。"""

    def __init__(self, ctx, name, rid, history):
        self.ctx = ctx
        self.name = name
        self.rid = rid
        self.history = history
        self.seq = 0
        self.text = ""
        self.calls = OrderedDict()      # chat tool_calls 的 index → 累积结果
        self.usage = None
        self.finish = "stop"
        self.msg_id = _new_id("msg_")
        self.msg_open = False
        self.part_open = False

    def _ev(self, name, payload):
        payload["type"] = name
        payload["sequence_number"] = self.seq
        self.seq += 1
        return "event: %s\ndata: %s\n\n" % (name, json.dumps(payload, ensure_ascii=False))

    def head(self):
        yield self._ev("response.created", {"response": _skeleton(self.rid, self.name)})
        yield self._ev("response.in_progress", {"response": _skeleton(self.rid, self.name)})

    def _open_text(self):
        if self.msg_open:
            return
        self.msg_open = True
        yield self._ev("response.output_item.added", {
            "output_index": 0, "item": _text_item(self.msg_id, "", "in_progress")})
        self.part_open = True
        yield self._ev("response.content_part.added", {
            "item_id": self.msg_id, "output_index": 0, "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []}})

    def feed(self, obj):
        """吃一个 chat chunk，吐出若干 Responses 事件。"""
        if obj.get("usage"):
            self.usage = obj["usage"]
        ch = (obj.get("choices") or [{}])[0]
        d = ch.get("delta") or {}
        if ch.get("finish_reason"):
            self.finish = ch["finish_reason"]
        delta = d.get("content")
        if isinstance(delta, str) and delta:
            if not self.msg_open:
                yield from self._open_text()
            self.text += delta
            yield self._ev("response.output_text.delta", {
                "item_id": self.msg_id, "output_index": 0, "content_index": 0, "delta": delta})
        for tc in d.get("tool_calls") or []:
            idx = tc.get("index", 0)
            slot = self.calls.setdefault(idx, {"id": _new_id("fc_"), "call_id": "",
                                               "name": "", "args": "", "announced": False,
                                               "output_index": 0})
            fn = tc.get("function") or {}
            if tc.get("id"):
                slot["call_id"] = tc["id"]
            if fn.get("name"):
                slot["name"] = fn["name"]
            if not slot["announced"]:
                slot["announced"] = True
                slot["output_index"] = 1 + list(self.calls.keys()).index(idx)
                yield self._ev("response.output_item.added", {
                    "output_index": slot["output_index"],
                    "item": _fc_item(slot["id"], slot["call_id"] or slot["id"],
                                     slot["name"], "", "in_progress")})
            piece = fn.get("arguments") or ""
            if piece:
                slot["args"] += piece
                yield self._ev("response.function_call_arguments.delta", {
                    "item_id": slot["id"], "output_index": slot["output_index"], "delta": piece})

    def tail(self):
        """流结束：补齐 item 收尾与 response.completed。"""
        out = []
        if self.msg_open:
            out.append(self._ev("response.output_text.done", {
                "item_id": self.msg_id, "output_index": 0, "content_index": 0, "text": self.text}))
            out.append(self._ev("response.content_part.done", {
                "item_id": self.msg_id, "output_index": 0, "content_index": 0,
                "part": {"type": "output_text", "text": self.text, "annotations": []}}))
            out.append(self._ev("response.output_item.done", {
                "output_index": 0, "item": _text_item(self.msg_id, self.text)}))
        elif not self.calls:
            # 上游一个字都没给：仍要交一个空消息，别让客户端等
            out.append(self._ev("response.output_item.added", {
                "output_index": 0, "item": _text_item(self.msg_id, "", "in_progress")}))
            out.append(self._ev("response.output_item.done", {
                "output_index": 0, "item": _text_item(self.msg_id, "")}))
        calls = []
        for slot in self.calls.values():
            call_id = slot["call_id"] or slot["id"]
            out.append(self._ev("response.function_call_arguments.done", {
                "item_id": slot["id"], "output_index": slot["output_index"],
                "arguments": slot["args"]}))
            out.append(self._ev("response.output_item.done", {
                "output_index": slot["output_index"],
                "item": _fc_item(slot["id"], call_id, slot["name"], slot["args"])}))
            calls.append({"call_id": call_id, "name": slot["name"], "arguments": slot["args"]})
        status = "incomplete" if self.finish == "length" else "completed"
        obj = _skeleton(self.rid, self.name, status)
        items = []
        if self.msg_open or not calls:
            items.append(_text_item(self.msg_id, self.text))
        items.extend(_fc_item(s["id"], s["call_id"] or s["id"], s["name"], s["args"])
                     for s in self.calls.values())
        obj["output"] = items
        obj["output_text"] = self.text
        obj["usage"] = _usage(self.usage)
        if status == "incomplete":
            obj["incomplete_details"] = {"reason": "max_output_tokens"}
        out.append(self._ev("response.completed", {"response": obj}))
        return out, obj, _assistant_turns(self.text, calls)


def create(ctx, body, client_key=""):
    """入口：返回 ("json", obj) 或 ("stream", generator)。与 anthropic_api 同构。"""
    if not isinstance(body, dict):
        raise openai_api.ApiError(400, "请求体必须是 JSON 对象", "invalid_body")

    prev = body.get("previous_response_id")
    history = []
    if prev:
        hit = recall(str(prev))
        if hit is None:
            raise openai_api.ApiError(
                400, "previous_response_id 不存在或已过期（服务重启会清空），请把完整 input 传上来",
                "previous_response_not_found", param="previous_response_id")
        history = list(hit["messages"])

    messages = _messages_from_input(body)
    if not messages and not history:
        raise openai_api.ApiError(400, "input 不能为空", "invalid_input", param="input")
    full = history + messages
    chat_body = _chat_body(body, full)

    result = openai_api.chat(ctx, chat_body, client_key)

    if result[0] == "json":
        _, name, slot, acc, raw, hdrs, ms, raised, retried, why = result
        chat_obj = openai_api.build_json_response(ctx, name, slot, acc, raw, hdrs, ms,
                                                  raised, retried, why)
        obj = _product(chat_obj)
        _remember(obj["id"], full + _assistant_turns(obj["output_text"], [
            {"call_id": i["call_id"], "name": i["name"], "arguments": i["arguments"]}
            for i in obj["output"] if i["type"] == "function_call"]), obj)
        return "json", obj

    # 流式：复用 chat 的上游流 + 用量/收尾逻辑，只换输出格式
    _, name, slot, acc, resp, _meta = result
    rid = _new_id("resp_")
    st = _Streamer(ctx, name, rid, full)
    raw_gen = openai_api.stream_chunks(ctx, name, slot, acc, resp, client_key, time.time())

    def gen():
        for chunk in st.head():
            yield chunk
        finished = False
        try:
            for line in raw_gen:
                if not line.startswith("data: "):
                    continue
                data = line[6:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                for ev in st.feed(obj):
                    yield ev
            finished = True
        finally:
            try:
                raw_gen.close()
            except Exception:
                pass
            if finished:
                tail, resp_obj, turns = st.tail()
                for ev in tail:
                    yield ev
                _remember(rid, st.history + turns, resp_obj)

    return "stream", gen()


def retrieve(ctx, rid):
    hit = recall(rid)
    if hit is None:
        raise openai_api.ApiError(404, "response 不存在或已过期（只保存在进程内）",
                                  "response_not_found")
    return hit["response"]
