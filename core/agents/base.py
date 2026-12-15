# -*- coding: utf-8 -*-
"""适配器基类：apply / restore / drift 的契约，以及每个 agent 都要共用的机械工作。

一个适配器就是一个 agent 的小类，它声明：自己占哪些配置文件、这次要写哪些 *entry*
（文件 + 键路径 + 原值）、怎么折进文件文本、怎么撤销。

基类管必须处处一致的部分：

* 只在**第一次** apply 时建快照 —— 换模型重跑不会覆盖记下的原值，用户怎么来回切都能
  回到第一次 apply 之前的状态；
* 首次写之前做逐字节备份（entry 表达不了的重写，靠它兜底回滚）；
* 原子写，并保留文件权限；
* 漂移检测：文件必须还是我们上次写的样子，否则要先拿到 ``force`` 才动。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .atomic import (
    atomic_write_bytes,
    content_hash,
    decode,
    encode,
    file_mode,
    has_bom,
    is_utf16,
    newline_of,
    read_bytes,
)
from .snapshot import SnapshotStore, make_entry  # noqa: F401  (re-exported)


class DriftError(RuntimeError):
    """文件在上次写入之后被外部改过。"""


@dataclass
class ApplyResult:
    agent: str
    changed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    needs_restart: bool = False
    files_created: list[str] = field(default_factory=list)


@dataclass
class RollbackResult:
    agent: str
    restored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    needs_restart: bool = False


@dataclass
class Entry:
    """适配器要写的一个键，连同它替换掉的原值。"""

    file: str
    path: list[str]
    present: bool
    value: Any = None
    kind: str = "json"
    #: 可选的位置提示（例如这张表前面是哪张 TOML 表），回滚时好放回原位
    after: str | None = None


class Adapter:
    """单个 agent 的配置接线。"""

    agent_id: str = ""
    display_name: str = ""
    #: 本适配器占的配置文件，相对于用户家目录
    files: tuple[str, ...] = ()
    #: agent 启动时缓存模型清单/设置，改完必须重启
    needs_restart: bool = False
    #: agent 会先读 shell 环境里的同名变量，静默压掉我们写的一切
    shadows_env_keys: tuple[str, ...] = ()

    def __init__(self, home: Path, gateway_url: str, gateway_key: str, store: SnapshotStore,
                 facts: Any = None):
        self.home = Path(home)
        self.gateway_url = gateway_url.rstrip("/")
        self.gateway_key = gateway_key
        self.store = store
        #: 网关事实（地址、模型表、档位映射）。能拿到网关自己那份 models.json 就传进来；
        #: 为 None 时适配器退回写死的常量。
        self.facts = facts

    # ---- 路径 -----------------------------------------------------------
    def path(self, rel: str) -> Path:
        return self.home / rel

    def all_paths(self) -> list[Path]:
        return [self.path(rel) for rel in self.files]

    def present(self) -> bool:
        return any(p.exists() for p in self.all_paths())

    def current(self) -> dict[str, Any]:
        """现在配置里写的是哪个模型 / 哪个地址 —— 给人看的摘要。

        默认读不出来（返回两个 None）；各适配器按自己的格式覆盖。这里只读不写，
        读坏了也不能抛：面板上一张卡读失败，不该让整页空白。
        """
        return {"model": None, "base_url": None}

    # ---- 绝不规整文件的文本读写 -----------------------------------------
    @staticmethod
    def load_text(path: Path) -> tuple[str, str, bool]:
        """(text, newline, bom)，文本能逐字节往返。"""
        data = read_bytes(path)
        if is_utf16(data):
            raise ValueError(f"{path}: UTF-16 config files are not supported (rewrite as UTF-8 first)")
        bom = has_bom(data)
        if bom:
            data = data[3:]
        text = decode(data)
        return text, newline_of(text), bom

    @staticmethod
    def load_meta(path: Path) -> dict[str, Any]:
        """回滚需要、但键清单装不下的形态信息。"""
        data = read_bytes(path)
        return {"trailing_newline": data.endswith(b"\n")}

    @staticmethod
    def dump_text(text: str, bom: bool) -> bytes:
        return (b"\xef\xbb\xbf" if bom else b"") + encode(text)

    # ---- 子类实现的钩子 -------------------------------------------------
    #: 是否允许往「原本没有结尾换行」的文件里加行；默认保留用户的选择。
    keep_final_newline: bool = True

    def plan(self, model: str, effort: str | None) -> list[Entry]:
        """本次要写的每个键，附带从磁盘读到的当前值。"""
        raise NotImplementedError

    def render(self, path: Path, text: str, newline: str, entries: list[Entry], model: str,
               effort: str | None) -> str:
        """把这些 entry 折进文件后的新文本。"""
        raise NotImplementedError

    def unrender(self, path: Path, text: str, newline: str, entries: list[Entry]) -> str:
        """把这些 entry 还原成快照值后的新文本。"""
        raise NotImplementedError

    def extra_warnings(self) -> list[str]:
        return []

    # ---- 共用编排 -------------------------------------------------------
    def _backup(self, snap: dict[str, Any], path: Path, data: bytes) -> bool:
        """记下某文件首次写入前的状态，返回它原本是否存在。"""
        existed = path.exists()
        rec = snap["files"].setdefault(
            str(path), {"existed": existed, "mode": file_mode(path), "hash_original": None,
                        "hash_written": None, "backup": None}
        )
        if rec.get("backup") is None and rec.get("existed"):
            index = len(snap["files"]) - 1
            rec["backup"] = str(self.store.write_backup(self.agent_id, index, path, data, rec.get("mode")))
        rec["hash_original"] = content_hash(data)
        return existed

    def _check_drift(self, path: Path, data: bytes, snap: dict[str, Any], force: bool) -> bool:
        """文件在我们上次写完以后有没有被外部改过 —— 只记录，不拦。

        以前这里直接抛 ``DriftError``。但 DSH 这类客户端会在运行时自己重写配置
        文件（``cordis.patch.yml`` 就是），整文件哈希永远对不上，于是每次点
        「一键配置」都被拦下、只能 force，界面上还只留一行红字。

        现在照 wb_agents 的做法：比对结果写成 ``rec["external"]`` 交给界面显示，
        写入前照常备份当前内容，回滚也照常可用。``force`` 保留只为兼容旧调用。
        """
        rec = snap["files"].get(str(path))
        if not rec:
            return False
        expected = rec.get("hash_written")
        if expected is None:
            return False
        rec["external"] = content_hash(data) != expected
        return rec["external"]

    def apply(self, model: str, effort: str | None = None, force: bool = False) -> ApplyResult:
        res = ApplyResult(agent=self.agent_id)
        res.warnings.extend(self.extra_warnings())

        entries = self.plan(model, effort)
        # plan() 里可能发现「用户已经有等价配置」之类的事，记在实例上；这里统一
        # 并进结果的警告，界面和命令行都能看到，不用各自去问适配器。
        note = getattr(self, "_reuse_note", None)
        if note and note not in res.warnings:
            res.warnings.append(note)
        own_files = [e for e in entries if e.path == ["*"]]
        entries = [e for e in entries if e.path != ["*"]]
        by_file: dict[str, list[Entry]] = {}
        for entry in entries:
            by_file.setdefault(entry.file, []).append(entry)

        snap = self.store.load(self.agent_id)
        fresh = snap is None
        if snap is None:
            snap = {"agent": self.agent_id, "created_at": _now(), "files": {},
                    "entries": [], "created_files": [],
                    "gateway": {"url": self.gateway_url, "key": self.gateway_key}}
        # 记下这次用的是哪个家目录：回滚时按它把快照里的绝对路径换算到当前 home，
        # 否则「换一个 home 试试」会直接写回真实用户目录。
        snap["home"] = str(self.home)

        # 先完成所有读盘、漂移检查和渲染，再落任何一个文件。首次 apply 的原值快照
        # 必须在第一处写入之前持久化，否则多文件 apply 中途失败会留下半成品而没有
        # 可用的恢复点。prepared 保存待写数据，避免预检后再次读取到不同内容。
        prepared: list[tuple[Path, bytes, bytes, dict[str, Any], bool]] = []
        #: 这次发现被外部改过的文件；写完后拼成一条提示，不阻断。
        drift_files: list[str] = []

        def prepare(path: Path, file_entries: list[Entry], own: bool = False) -> None:
            data = read_bytes(path)
            existed = path.exists()
            if fresh:
                existed = self._backup(snap, path, data)
                rec = snap["files"][str(path)]
                rec["meta"] = self.load_meta(path)
                if not existed and str(path) not in snap["created_files"]:
                    snap["created_files"].append(str(path))
                if not own:
                    # 原值只在首次写入前记一次。
                    for entry in file_entries:
                        if entry.kind == "own-file":
                            continue
                        record = {"file": entry.file, "path": entry.path, "present": entry.present,
                                  "value": entry.value, "kind": entry.kind}
                        if entry.after is not None:
                            record["after"] = entry.after
                        snap["entries"].append(record)
            # 我们上次创建的文件如果被外部改过，就不再算「我们的」：把现在的字节
            # 备份下来、转成用户文件，回滚时还原成这份内容而不是直接删掉。
            rec0 = snap["files"].get(str(path))
            if rec0 and not rec0.get("existed") and rec0.get("hash_written") \
                    and content_hash(data) != rec0["hash_written"]:
                rec0["existed"] = True
                existed = True
                index = len(snap["files"]) - 1
                rec0["backup"] = str(self.store.write_backup(
                    self.agent_id, index, path, data, rec0.get("mode")))
                if str(path) in snap.get("created_files", []):
                    snap["created_files"].remove(str(path))

            if self._check_drift(path, data, snap, force):
                drift_files.append(str(path))

            if own:
                text = decode(data)
                new_data = encode(self.render(path, text, newline_of(text), file_entries, model, effort))
            else:
                text, newline, bom = self.load_text(path)
                new_text = self.render(path, text, newline, file_entries, model, effort)
                meta = (snap["files"].get(str(path)) or {}).get("meta") or {}
                new_data = self.dump_text(_final_newline(new_text, newline, meta), bom)
            rec = snap["files"].setdefault(
                str(path), {"existed": existed, "mode": file_mode(path),
                            "hash_original": content_hash(data), "hash_written": None, "backup": None}
            )
            if own:
                rec["kind"] = "own-file"
            prepared.append((path, data, new_data, rec, not existed))

        for rel_file, file_entries in by_file.items():
            prepare(Path(rel_file), file_entries)
        # 整份归我们的文件（例如模型清单）没有键可接：按请求的模型整体渲染，回滚时删掉。
        for entry in own_files:
            prepare(Path(entry.file), [entry], own=True)

        # 这是首次 apply 的关键持久化点：快照和逐字节备份已经就绪，但任何配置文件
        # 尚未改变。后续每次成功写入也会更新 hash_written，进程中途失败时仍可回滚
        # 已应用的前缀文件。
        self.store.save(snap)

        # 写的时候是一个文件一个文件落盘的：任何一个失败就把已经写过的还原，
        # 不能留下「改了一半」的配置。创建类的文件（原来不存在）直接删掉。
        written: list[tuple[Path, bytes, bool]] = []
        try:
            for path, data, new_data, rec, created in prepared:
                if new_data == data:
                    res.skipped.append(str(path))
                    rec["hash_written"] = content_hash(data)
                    self.store.save(snap)
                    continue
                atomic_write_bytes(path, new_data, rec.get("mode"))
                written.append((path, data, created))
                rec["hash_written"] = content_hash(new_data)
                self.store.save(snap)
                res.changed.append(str(path))
                if created:
                    res.files_created.append(str(path))
        except Exception:
            for w_path, w_data, w_created in reversed(written):
                try:
                    if w_created and not w_data:
                        w_path.unlink()
                    else:
                        atomic_write_bytes(w_path, w_data)
                    rec2 = snap["files"].get(str(w_path)) or {}
                    rec2["hash_written"] = content_hash(w_data) if w_data else None
                except Exception:                     # noqa: BLE001 - 尽力而为
                    pass
            try:
                self.store.save(snap)
            except Exception:                         # noqa: BLE001 - 尽力而为
                pass
            raise

        if drift_files:
            res.warnings.append(
                "这些文件在我们上次写完后被外部改过，已按当前内容继续写（原样已备份）：%s"
                % "、".join(drift_files))

        snap["applied"] = {"model": model, "effort": effort, "at": _now()}
        self.store.save(snap)
        res.needs_restart = self.needs_restart
        return res

    def preview(self, model: str, effort: str | None = None) -> dict:
        """只算不写：每个文件将要变成什么样。

        和 :meth:`apply` 共用 ``plan()`` / ``render()``，所以预览里看到的就是真
        执行会写的内容（``apply`` 的 --dry-run 也走它）。返回 unified diff，面板
        上直接摊给用户看。
        """
        import difflib

        entries = self.plan(model, effort)
        own_files = [e for e in entries if e.path == ["*"]]
        entries = [e for e in entries if e.path != ["*"]]
        by_file: dict[str, list[Entry]] = {}
        for entry in entries:
            by_file.setdefault(entry.file, []).append(entry)

        snap = self.store.load(self.agent_id) or {}
        out: list[dict[str, Any]] = []

        def _one(path: Path, file_entries: list[Entry], own: bool) -> None:
            data = read_bytes(path)
            if own:
                text, newline = decode(data), newline_of(decode(data))
                new_data = encode(self.render(path, text, newline, file_entries, model, effort))
            else:
                text, newline, bom = self.load_text(path)
                new_text = self.render(path, text, newline, file_entries, model, effort)
                meta = ((snap.get("files") or {}).get(str(path)) or {}).get("meta") or {}
                new_data = self.dump_text(_final_newline(new_text, newline, meta), bom)
            old, new = decode(data), decode(new_data)
            diff = list(difflib.unified_diff(
                old.splitlines(), new.splitlines(),
                fromfile=str(path), tofile=str(path) + "（写入后）", lineterm=""))
            out.append({"path": str(path), "existed": path.exists(),
                        "changed": new_data != data, "diff": diff})

        for file_str, file_entries in by_file.items():
            _one(Path(file_str), file_entries, False)
        for entry in own_files:
            _one(Path(entry.file), [entry], True)
        return {"agent": self.agent_id, "model": model, "effort": effort,
                "files": out, "changed": any(f["changed"] for f in out)}

    def rollback(self, force: bool = False) -> RollbackResult:
        res = RollbackResult(agent=self.agent_id)
        snap = self.store.load(self.agent_id)
        if snap is None:
            res.warnings.append("no snapshot for this agent: nothing to restore")
            return res

        # 快照里的路径是上次 apply 时的绝对路径。换一个 home（隔离测试，或用户
        # 换了用户名）时若照旧写，就会打到真实文件上；这里按快照记下的 home 把
        # 前缀换成本次 home，保证 home 参数对回滚同样有效。
        snap_home = str(snap.get("home") or self.home)
        new_home = str(self.home)

        def _local(raw_path: str) -> str:
            if snap_home and new_home != snap_home and raw_path.startswith(snap_home):
                return new_home + raw_path[len(snap_home):]
            return raw_path

        created = {_local(c) for c in snap.get("created_files", [])}
        entries_by_file: dict[str, list[Entry]] = {}
        for raw in snap.get("entries", []):
            file_str = _local(raw["file"])
            entries_by_file.setdefault(file_str, []).append(
                Entry(file=file_str, path=raw["path"], present=raw["present"],
                      value=raw["value"], kind=raw["kind"], after=raw.get("after"))
            )

        for raw_file, rec in snap["files"].items():
            file_str = _local(raw_file)
            path = Path(file_str)
            data = read_bytes(path)
            # 即使文件是本次首次创建的，也必须先检查它是否被用户改过；不能因为
            # created_files 就无条件 unlink，否则会静默删除用户后来写入的内容。
            # 漂移只记录不拦：这类客户端自己会重写配置，拦下来就没法还原了。
            rec["external"] = bool(rec.get("hash_written") and content_hash(data) != rec["hash_written"])
            if file_str in created and not rec.get("existed"):
                # 我们动手之前这个 agent 没有配置：只删除仍保持我们最后写入内容的文件。
                if path.exists():
                    path.unlink()
                    res.removed.append(str(path))
                continue
            own = entries_by_file.get(file_str, [])
            kind_own = rec.get("kind") == "own-file" or any(e.kind == "own-file" for e in own)
            if kind_own:
                # 整份内容都是我们的：备份里的字节就是真相。
                if not rec.get("existed"):
                    if path.exists():
                        path.unlink()
                        res.removed.append(str(path))
                    continue
                original = self.store.read_backup(rec["backup"]) if rec.get("backup") else b""
                if data != original:
                    atomic_write_bytes(path, original, rec.get("mode"))
                    res.restored.append(str(path))
                continue
            text, newline, bom = self.load_text(path)
            new_text = self.unrender(path, text, newline, own)
            new_data = self.dump_text(_final_newline(new_text, newline, rec.get("meta") or {}), bom)
            if new_data != data:
                atomic_write_bytes(path, new_data, rec.get("mode"))
                res.restored.append(str(path))

        if not res.restored and not res.removed:
            res.warnings.append("config already matches the snapshot")
        self.store.delete(self.agent_id)
        self.store.purge_backups(self.agent_id)
        res.needs_restart = self.needs_restart
        return res

    # ---- 子类小工具 -----------------------------------------------------
    def current(self, path: Path) -> str:
        text, _, _ = self.load_text(path)
        return text

    def exists(self, rel: str) -> bool:
        return self.path(rel).exists()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _final_newline(text: str, newline: str, meta: dict[str, Any]) -> str:
    """对齐文件原本的结尾换行。

    用户没写结尾换行的文件，不能因为我们加了键就长出一个，也不能回滚后留着：这一个
    字节就是「已还原」和「脏 diff」的全部差别。新文件默认带换行。
    """
    if meta.get("trailing_newline", True):
        return text if text.endswith("\n") else text + newline
    return text.rstrip("\r\n")


__all__ = [
    "Adapter",
    "ApplyResult",
    "RollbackResult",
    "DriftError",
    "Entry",
    "SnapshotStore",
    "make_entry",
]
