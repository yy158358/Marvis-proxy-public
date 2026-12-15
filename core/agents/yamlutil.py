# -*- coding: utf-8 -*-
"""``YamlDoc`` 之外的小工具：行内 ``{}`` 探测、块缩进、扁平凭据编辑。"""
from __future__ import annotations

from .atomic import newline_of, to_newline


def inline_value(text, path):
    """``path`` 若写成行内的 ``{}``/``[]`` 就返回那个符号，否则 None。

    ``YamlDoc`` 把 ``providers: {}`` 当空映射，``ensure_block`` 会展开它才能追加
    子节点。记住原拼写，回滚才放得回大括号。
    """
    key = str(path[-1])
    want = 2 * (len(path) - 1)
    for line in text.splitlines():
        body = line.rstrip()
        stripped = body.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(body) - len(stripped) != want:
            continue
        if not stripped.startswith(key + ":"):
            continue
        tail = stripped[len(key) + 1:].strip()
        if tail in ("{}", "[]"):
            return tail
    return None


def block_indent(lines):
    """一块 YAML 源码自身的缩进（第一个非空行的前导空格数）。"""
    for line in lines:
        if line.strip():
            return len(line) - len(line.lstrip(" "))
    return 6


# ---- 凭据库：``version: 1`` + ``refs:`` 段里一层 ``REF: value`` --------------
#
# 旧版 DSH 的凭据文件是扁平的 ``REF: value``；现在的格式是
#
#     version: 1
#     refs:
#       REF: value
#
# 顶级多出来的同名键会被当成「忽略的未知键」静默丢掉 —— 于是文件里明明写着 key，
# 界面还是报「未检测到环境变量」。所以这里只往 ``refs:`` 里写，并顺手清掉旧位置。

def _refs_span(lines):
    """``refs:`` 段的 (header, end) 行号，end 开区间；没有就 None。"""
    start = None
    for index, line in enumerate(lines):
        if line.strip() == "refs:":
            start = index
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if not line.strip():
            continue
        if len(line) - len(line.lstrip(" ")) == 0:
            end = index
            break
    return start, end


def _refs_insert_at(lines, span):
    """新条目插在 ``refs:`` 段最后一个非空行之后（保留段尾空行）。"""
    start, end = span
    pos = start + 1
    for index in range(start + 1, end):
        if lines[index].strip():
            pos = index + 1
    return pos


def cred_get(text, ref):
    lines = text.splitlines()
    span = _refs_span(lines)
    if span is not None:
        for line in lines[span[0] + 1:span[1]]:
            body = line.strip()
            if body.startswith(ref + ":"):
                return body.split(":", 1)[1].strip()
    # 兼容旧文件：顶级那行也认，读得到照样能用来判断是否需要改写。
    for line in lines:
        if line.startswith(ref + ":"):
            return line.split(":", 1)[1].strip()
    return None


def cred_set(text, ref, value):
    newline = newline_of(text) if text else "\n"
    lines = text.splitlines()
    stray = any(line.startswith(ref + ":") and not line.startswith(" ") for line in lines)
    if not stray and _refs_span(lines) is not None and cred_get(text, ref) == value:
        return text
    # 旧格式留下的顶级键必须先清掉，否则同一份文件里出现两个同名值。
    before = len(lines)
    lines = [line for line in lines
             if not (line.startswith(ref + ":") and not line.startswith(" "))]
    # 旧键清掉后行号会变，refs 段要重新定位。
    span = _refs_span(lines)
    if span is None:
        # 没有 refs 段：先补 version，再在末尾起一段。
        if not any(line.startswith("version:") for line in lines):
            lines.insert(0, "version: 1")
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["refs:", "  %s: %s" % (ref, value)]
    else:
        replaced = False
        for index in range(span[0] + 1, span[1]):
            line = lines[index]
            if line.strip().startswith(ref + ":"):
                indent = " " * (len(line) - len(line.lstrip(" ")))
                lines[index] = "%s%s: %s" % (indent, ref, value)
                replaced = True
                break
        if not replaced:
            lines.insert(_refs_insert_at(lines, span), "  %s: %s" % (ref, value))
    return to_newline(newline.join(lines) + newline, newline)


def cred_drop(text, ref):
    newline = newline_of(text) if text else "\n"
    lines = text.splitlines()
    span = _refs_span(lines)
    if span is not None:
        drop = set()
        for index in range(span[0] + 1, span[1]):
            if lines[index].strip().startswith(ref + ":"):
                drop.add(index)
        lines = [line for index, line in enumerate(lines) if index not in drop]
    lines = [line for line in lines
             if not (line.startswith(ref + ":") and not line.startswith(" "))]
    body = newline.join(lines)
    return to_newline(body + newline, newline) if body else ""


def reorder(obj, order):
    """按 ``order`` 重排已知键，未知键按原顺序跟在后面。"""
    known = [k for k in order if k in obj]
    extra = [k for k in obj if k not in order]
    rebuilt = {k: obj[k] for k in (*known, *extra)}
    obj.clear()
    obj.update(rebuilt)


__all__ = [
    "inline_value",
    "block_indent",
    "cred_get",
    "cred_set",
    "cred_drop",
    "reorder",
]
