#!/usr/bin/env python3
"""models.json 模板合并的回归测试：改名、删除、指纹不变。

    python3 tools/tests/models_merge_test.py        # 0 = 全过
    python3 tools/tests/models_merge_test.py -v     # 顺带打印每次合并后的日志

只碰临时目录，不动仓库里的 models.json / models.example.json。
"""

import io
import json
import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)

import serve  # noqa: E402


def _alias(name, slot="hy3", alts=None, display=None):
    return {
        "name": name,
        "slot": slot,
        "desc": "测试用",
        "reasoning_budget": 0,
        "caps": {"text": True, "image": True, "tools": True, "reasoning": False},
        "display": display or name,
        "context_window": 192000,
        "alts": list(alts or []),
    }


def _tpl(names):
    return {"aliases": [_alias(n) for n in names], "slot_budgets": {}}


def _run(d, tpl, cur, verbose=False):
    """在目录 d 里放模板和当前表，跑一次 _ensure_models，返回合并后的表。"""
    json.dump(tpl, open(os.path.join(d, "models.example.json"), "w"), ensure_ascii=False)
    json.dump(cur, open(os.path.join(d, "models.json"), "w"), ensure_ascii=False)
    old_root = serve.ROOT
    serve.ROOT = d
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            serve._ensure_models()
    finally:
        serve.ROOT = old_root
    if verbose:
        sys.stdout.write(buf.getvalue())
    return json.load(open(os.path.join(d, "models.json"), encoding="utf-8"))


def _names(obj):
    return [a["name"] for a in obj.get("aliases") or []]


CASES = []


def case(fn):
    CASES.append(fn)
    return fn


@case
def rename_drops_old_name(d):
    """模板把 hy3 改名成 hy4-flash：旧条目删掉，新条目补上。"""
    tpl = _tpl(["hy4-flash"])
    tpl["aliases"][0]["alts"] = ["hy3", "hy3-native"]
    cur = {
        "aliases": [_alias("hy3", alts=["hy3-native", "hy4-flash"])],
        "_template": "old0000000000000",
        "_known": ["hy3"],
        "_removed": [],
    }
    got = _run(d, tpl, json.loads(json.dumps(cur)))
    assert _names(got) == ["hy4-flash"], _names(got)
    assert "hy3" in (got.get("_removed") or []), got.get("_removed")


@case
def rename_keeps_user_aliases_with_same_slot(d):
    """同槽位的用户自建别名不能被误删。"""
    tpl = _tpl(["hy4-flash"])
    tpl["aliases"][0]["alts"] = ["hy3"]
    cur = {
        "aliases": [
            _alias("hy3", alts=["hy3-native"]),
            _alias("我的别名", alts=[]),
        ],
        "_template": "old0000000000000",
        "_known": ["hy3", "我的别名"],
        "_removed": [],
    }
    got = _run(d, tpl, json.loads(json.dumps(cur)))
    assert "hy3" not in _names(got), _names(got)
    assert "我的别名" in _names(got), _names(got)


@case
def no_rename_without_evidence(d):
    """同槽位但 alts 毫无交集时按「新增」处理，旧条目保留。"""
    tpl = _tpl(["new-name"])
    cur = {
        "aliases": [_alias("old-name", alts=["x"])],
        "_template": "old0000000000000",
        "_known": ["old-name"],
        "_removed": [],
    }
    got = _run(d, tpl, json.loads(json.dumps(cur)))
    assert set(_names(got)) == {"old-name", "new-name"}, _names(got)


@case
def user_deleted_entry_stays_deleted(d):
    """用户主动删掉的条目，模板里还有也不会被塞回来。"""
    tpl = _tpl(["keep", "gone"])
    cur = {
        "aliases": [_alias("keep")],
        "_template": "old0000000000000",
        "_known": ["keep", "gone"],
        "_removed": ["gone"],
    }
    got = _run(d, tpl, json.loads(json.dumps(cur)))
    assert _names(got) == ["keep"], _names(got)


@case
def same_fingerprint_does_nothing(d):
    """模板没变时完全不写文件（连备份都不生成）。"""
    tpl = _tpl(["a"])
    cur = {"aliases": [_alias("a")], "_removed": []}
    cur["_template"] = serve._models_template_hash(tpl)
    cur["_known"] = serve._models_names(tpl)
    path = os.path.join(d, "models.json")
    json.dump(tpl, open(os.path.join(d, "models.example.json"), "w"), ensure_ascii=False)
    json.dump(cur, open(path, "w"), ensure_ascii=False)
    before = os.stat(path).st_mtime_ns
    old_root = serve.ROOT
    serve.ROOT = d
    try:
        with redirect_stdout(io.StringIO()):
            serve._ensure_models()
    finally:
        serve.ROOT = old_root
    got = json.load(open(path, encoding="utf-8"))
    assert _names(got) == ["a"], _names(got)
    assert not [f for f in os.listdir(d) if ".bak." in f], os.listdir(d)
    assert os.stat(path).st_mtime_ns == before


@case
def rename_tombstone_blocks_revival(d):
    """改名后即使模板又写回旧名，也不会复活（旧名进了 _removed）。"""
    tpl = _tpl(["hy4-flash"])
    tpl["aliases"][0]["alts"] = ["hy3"]
    cur = {
        "aliases": [_alias("hy3", alts=["hy4-flash"])],
        "_template": "old0000000000000",
        "_known": ["hy3"],
        "_removed": [],
    }
    got = _run(d, tpl, json.loads(json.dumps(cur)))
    assert _names(got) == ["hy4-flash"], _names(got)
    # 模板回退到 hy3
    tpl2 = _tpl(["hy3"])
    got2 = _run(d, tpl2, json.loads(json.dumps(got)))
    assert "hy3" not in _names(got2), _names(got2)


def main(argv):
    verbose = "-v" in argv[1:]
    failed = 0
    for fn in CASES:
        d = tempfile.mkdtemp(prefix="models-merge-")
        try:
            fn(d)
            print("ok   %s" % fn.__name__)
        except AssertionError as e:
            failed += 1
            print("FAIL %s: %s" % (fn.__name__, e))
            if verbose:
                for f in sorted(os.listdir(d)):
                    print("   ", f, open(os.path.join(d, f), encoding="utf-8").read()[:300])
        finally:
            shutil.rmtree(d, ignore_errors=True)
    print("\n%d ok / %d failed" % (len(CASES) - failed, failed))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
