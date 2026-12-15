# -*- coding: utf-8 -*-
"""DeepSeek Harness（DSH）。

DSH 有两个互不相干的缝，我们只能动其中一个：

* ``$DSH_HOME/profiles/<profile>/cordis.patch.yml`` —— patch 层，加载器的静态配置。
  这是一个 YAML 数组，每个元素按 ``id`` 覆盖一条插件挂载；``llm-pi-ai`` 的
  ``config.providers`` 就是路由表，我们加一条叫 ``marvis-proxy`` 的路由，再把
  ``agent-default-model`` 指过去。
* ``$DSH_HOME/settings.yaml`` —— settings 层，用户在 UI 里改的东西，由
  ``dsh-settings-file`` 热发布。它在 patch 层之上，所以「用户选了哪个模型」只看这里。

两个事实决定写哪里、怎么写：

1. 真实机器上 ``settings.yaml`` 可能根本不存在，而路由表一定在 patch 文件里。所以
   配置写 patch 层，**并在有 settings.yaml 时同步改它的 ``agent-default-model``**。
2. DSH 读到非法 YAML 会直接启动失败。所以只做行级编辑，绝不重新序列化 —— patch 里
   常混着 GBK 乱码注释和上百行手调过的模型表。

优先级坑：DSH 先看继承来的进程环境，再看到配置文件，最后看 ``.env``。同名 shell 变量
会静默压过凭据库，所以 ``shadows_env_keys`` 要把这事报出来。
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from .atomic import newline_of, to_newline
from .base import Adapter, Entry
from .yamlutil import cred_drop, cred_get, cred_set, inline_value
from .yamldoc import YMap, YScalar, YamlDoc


class ProfileError(RuntimeError):
    """判断不出该改哪个 profile —— 宁可报错，也不静默改错文件。"""

    code = "profile_ambiguous"


def _mtime(path):
    """文件修改时间，读不到就 0。用来在多个 profile 里挑「最近在用的那个」。"""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0


#: 模型清单里 `- id: xxx` 的行。只用它判断「这条路由里已经有哪几个模型」。
_ID_LINE = re.compile(r"^\s*-\s*id:\s*(\S+)\s*$", re.M)


def _norm_base(url):
    """比 baseURL 时统一去掉尾斜杠：``/v1`` 和 ``/v1/`` 是同一个网关。"""
    return (url or "").strip().rstrip("/")


def _reuse_key(doc, base, model_ids):
    """已有的路由里，找一个「指向同一网关、且已经包含我们要写的全部模型」的。

    用户可能早就手配过一条（例如叫 ``marvisproxy``，走同一个 127.0.0.1:8088）。
    我们再补一条 ``marvis-proxy`` 只会让模型选择器里出现两组一模一样的模型：
    点「一键配置」看不出任何变化，还以为没生效。这种情况直接复用他们那条，
    只把 ``agent-default-model`` 指过去，不再新增重复条目。
    """
    want = {m for m in model_ids if m}
    if not want:
        return None
    parent = (LLM, "config", "providers")
    picked = []
    for key in doc.keys(parent):
        if key == ROUTE:
            continue
        if _norm_base(doc.scalar(parent + (key, "baseURL"))) != _norm_base(base):
            continue
        text = "\n".join(doc.text_of(parent + (key, "models")))
        have = {m.strip("\"'") for m in _ID_LINE.findall(text)}
        if want.issubset(have):
            picked.append(key)
    if not picked:
        return None
    current = doc.scalar((DEFAULT, "config", "provider"))
    return current if current in picked else picked[0]


def _when(stamp):
    """把 epoch 时间说成人话：``2026-11-21 04:16``。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))
    except (OSError, ValueError):
        return "未知时间"

PROFILES = "profiles"
PATCH = "cordis.patch.yml"
SETTINGS = "settings.yaml"
CREDENTIALS = ".credentials.yaml"

#: patch 文件是插件列表，按 id 定位条目而不是按序号：用户插一个插件，序号就全错。
LLM = {"id": "llm-pi-ai"}
DEFAULT = {"id": "agent-default-model"}
LLM_ID = "llm-pi-ai"
DEFAULT_ID = "agent-default-model"
ROUTE = "marvis-proxy"
KEY_REF = "MARVIS_PROXY_API_KEY"

MODEL_KEYS = ("provider", "model", "reasoningEffort")
DEFAULT_EFFORT = "high"
#: pi-ai 的 fallback：只在拿不到网关事实时用。
FALLBACK_CONTEXT = 200000


class DshAdapter(Adapter):

    agent_id = "dsh"
    display_name = "DeepSeek Harness"
    files = (PATCH, CREDENTIALS)
    # cordis patch 是 DSH 启动时读的：改完不重启，跑着的会话还用老的 provider/model。
    needs_restart = True
    shadows_env_keys = (KEY_REF,)

    # ---- 环境 -----------------------------------------------------------
    def _dsh_home(self):
        """``$DSH_HOME``：真实机器上它是 ``~/.dsh``，测试里常直接给临时家目录。
        先看 ``<home>/.dsh``，没有再退回 ``<home>``。"""
        nested = self.home / ".dsh"
        return nested if nested.is_dir() else self.home

    def _profile(self):
        """要写的 profile 目录，以及**我们怎么选中它的**。

        一台机器上常有多个 profile（``desktop`` 和 ``web`` 是桌面版与 Web 端各一份），
        按字母序取第一个等于赌：赌错了改的是另一份配置，当前会话毫无变化，而且不会报错
        —— 用户只会觉得「明明 apply 成功了却没生效」。

        所以按「能确定的程度」依次取，最后一步宁可报错也不猜：
        ``--profile`` 显式指定 > ``DSH_PROFILE_DIR`` > ``DSH_PROFILE`` > 只有一个 profile。
        多个又判断不出来时抛 ``ProfileError``，把候选列给用户选。

        返回 ``(Path, 来源说明)``；来源说明会被打印出来，用户不用自己猜改的是哪份。
        """
        root = self._dsh_home() / PROFILES
        if not root.is_dir():
            return self._dsh_home(), "profiles/ 不存在，直接用 %s" % self._dsh_home()

        names = sorted(p.name for p in root.iterdir() if p.is_dir())
        if not names:
            return self._dsh_home(), "profiles/ 是空的，直接用 %s" % self._dsh_home()

        # 1) 显式指定（由 wire 的 --profile 传进来，存在 DSH_PROFILE_HINT 上）
        hint = getattr(self, "profile_hint", None)
        if hint:
            if hint not in names:
                raise ProfileError(
                    "profile %r 不存在；可选的：%s" % (hint, ", ".join(names)))
            return root / hint, "显式指定"

        # 2) DSH_PROFILE_DIR：这是 DSH 自己导出的绝对路径，最贴实际运行的那个
        env_dir = os.environ.get("DSH_PROFILE_DIR")
        if env_dir:
            cand = Path(env_dir).name if not isinstance(env_dir, Path) else env_dir.name
            if cand in names:
                return root / cand, "DSH_PROFILE_DIR=%s" % env_dir

        # 3) DSH_PROFILE
        env_name = os.environ.get("DSH_PROFILE")
        if env_name and env_name in names:
            return root / env_name, "DSH_PROFILE=%s" % env_name

        # 4) 只有一个：没什么可犹豫的
        if len(names) == 1:
            return root / names[0], "profiles/ 下只有这一个"

        # 5) 多个且没有环境变量：服务进程里常常就是这种情况（run.bat 起的不带
        #    DSH_PROFILE_DIR）。按 patch 文件的修改时间挑最近的 —— 正在被用的那份
        #    才会天天动，闲置的那份停在装上那天。这是启发式，所以来源说明里写清楚
        #    「按修改时间推断」，用户看见不对可以显式指定。
        ranked = sorted(
            ((root / n, _mtime(root / n / PATCH)) for n in names),
            key=lambda pair: pair[1] or 0, reverse=True)
        best, stamp = ranked[0]
        if stamp and len(ranked) > 1 and stamp > (ranked[1][1] or 0):
            return best, "多个 profile，按 patch 最近修改时间推断（%s 改过）" % _when(stamp)
        raise ProfileError(
            "机器上有 %d 个 DSH profile（%s），且都是老文件，无法判断该改哪一个。"
            "请显式指定：在 apply 请求里加 \"profile\": \"<name>\"，"
            "或设环境变量 DSH_PROFILE_DIR=%s。"
            % (len(names), ", ".join(names), root / names[0]))


    def _profile_path(self):
        """只要路径的调用点用这个；来源说明由 ``_profile`` 一并给出。"""
        return self._profile()[0]

    def path(self, rel):
        return self._dsh_home() / rel

    def current(self):
        """patch 里 `agent-default-model` 指向的模型，以及路由表的 baseURL。

        DSH 会在运行时自己重写这个文件，所以这里只做「尽量读准」：读坏了给 None，
        不让面板因为一个读不懂的 YAML 就整页空白。
        """
        out = {"model": None, "base_url": None}
        try:
            text, newline, _ = self.load_text(self._profile_path() / PATCH)
        except (OSError, ValueError, ProfileError):
            return out
        try:
            doc = YamlDoc.parse(text, newline)
        except Exception:                             # noqa: BLE001 - 只做展示
            return out
        model = doc.scalar((DEFAULT, "config", "model")) or doc.scalar((DEFAULT, "model"))
        provider = doc.scalar((DEFAULT, "config", "provider")) or doc.scalar((DEFAULT, "provider"))
        if model:
            out["model"] = model
        providers = (LLM, "config", "providers")
        if provider:
            out["base_url"] = doc.scalar(providers + (provider, "baseURL"))
        if not out["base_url"]:
            # 没有默认模型指向时，退而取我们自己的那条路由（或第一条有 baseURL 的）。
            for key in doc.keys(providers):
                base = doc.scalar(providers + (key, "baseURL"))
                if base:
                    out["base_url"] = base
                    break
        return out

    def all_paths(self):
        return [self._profile_path() / PATCH, self.path(CREDENTIALS)]

    def extra_warnings(self):
        out = []
        profile, source = self._profile()
        patch = profile / PATCH
        # 机器上有多个 profile 时，用户必须知道我们选了哪个、凭什么选的 —— 选错就会
        # 改到另一份配置而当前会话毫无变化，这种「成功但没生效」最难查。
        others = []
        root = self._dsh_home() / PROFILES
        if root.is_dir():
            others = sorted(p.name for p in root.iterdir() if p.is_dir() and p.name != profile.name)
        if others:
            out.append(
                "DSH profile：改的是 %s（依据：%s）；机器上还有 %s，那一份不会动。"
                "改错了就在 apply 请求里加 \"profile\": \"<name>\"。"
                % (profile.name, source, ", ".join(others))
            )
        if not patch.exists():
            out.append("%s 不存在，DSH 还没有任何 patch 层；我们会在里面建一个" % patch)
        if os.environ.get(KEY_REF):
            out.append(
                "%s 出现在继承环境里，它压过 %s；DSH 会用环境里那个值，而不是这里写的网关 key"
                % (KEY_REF, CREDENTIALS)
            )
        return out

    # ---- 钩子 -----------------------------------------------------------
    def plan(self, model, effort):
        patch, _source = self._profile()
        patch = patch / PATCH
        text, _, _ = self.load_text(patch)
        entries = []
        doc = YamlDoc.parse(text, newline_of(text) or "\n")

        route = (LLM, "config", "providers", ROUTE)
        present = doc.node(route) is not None
        # 用户已经手配过一条等价路由时，不要再加一条重复的（复用它）。
        # render() 要按同一个判断写，所以这里先算好存起来。
        model_ids = [model]
        base = self.gateway_url + "/v1"
        if self.facts is not None:
            for m in self.facts.models:
                if m.id not in model_ids:
                    model_ids.append(m.id)
            base = self.facts.openai_url
        reuse = _reuse_key(doc, base, model_ids)
        self._route_key = reuse or ROUTE
        self._reuse_note = (
            "路由复用了你已有的 %s（%s，已含全部 %d 个模型），没有再新增一条重复的 marvis-proxy"
            % (reuse, _norm_base(base), len(model_ids))
        ) if reuse else None
        value = None
        if present:
            # text_of 只按「键所在列」去缩进第一行，子行是按值列（键 + 2）去的，
            # 所以这里统一还原成文件的绝对缩进再存。回滚时才能原样拼回去。
            raw = doc.text_of(route)
            col = doc.node(route).indent
            value = [raw[0]] + [(" " * col + ln) if ln.strip() else "" for ln in raw[1:]]
        entries.append(Entry(file=str(patch), path=list(route), present=present,
                             value=value, kind="yaml-block"))
        for key in MODEL_KEYS:
            # 这三个键在条目的 config: 下面（DSH 的插件 schema 就是 {provider, model,
            # reasoningEffort}）。早年这里记的是条目顶层，还原时对不上真实文件。
            found = doc.scalar((DEFAULT, "config", key))
            entries.append(Entry(file=str(patch), path=[DEFAULT, "config", key],
                                 present=found is not None, value=found, kind="yaml"))
        for section in ((LLM,), (LLM, "config"), (LLM, "config", "providers"), (DEFAULT,)):
            entries.append(Entry(
                file=str(patch), path=list(section),
                present=doc.node(section) is not None,
                value=inline_value(text, section) if section[-1] == "providers" else None,
                kind="yaml-section"))

        settings = self._dsh_home() / SETTINGS
        if settings.exists():
            s_text, _, _ = self.load_text(settings)
            s_doc = YamlDoc.parse(s_text, newline_of(s_text) or "\n")
            for key in MODEL_KEYS:
                found = s_doc.scalar((DEFAULT_ID, key))
                entries.append(Entry(file=str(settings), path=[DEFAULT_ID, key],
                                     present=found is not None, value=found,
                                     kind="yaml-settings"))
            entries.append(Entry(file=str(settings), path=[DEFAULT_ID],
                                 present=s_doc.node((DEFAULT_ID,)) is not None,
                                 kind="yaml-settings-section"))

        creds = self.path(CREDENTIALS)
        cred_text = self._read(creds)
        entries.append(Entry(file=str(creds), path=[KEY_REF],
                             present=cred_get(cred_text, KEY_REF) is not None,
                             value=cred_get(cred_text, KEY_REF), kind="flat"))
        return entries

    def render(self, path, text, newline, entries, model, effort):
        if path.name == CREDENTIALS:
            return cred_set(text, KEY_REF, self.gateway_key)

        facts = self.facts
        target = facts.require(model) if facts is not None else None
        model_id = target.id if target else model
        base = facts.openai_url if facts is not None else self.gateway_url + "/v1"
        display = facts.name if facts is not None else "Marvis Proxy"

        doc = YamlDoc.parse(text, newline)
        if path.name == SETTINGS:
            # settings 层只放用户可改的那一项，不重复整个路由表。
            doc.ensure_block((DEFAULT,))
            doc.put((DEFAULT, "provider"), getattr(self, "_route_key", ROUTE))
            doc.put((DEFAULT, "model"), model_id)
            if effort:
                doc.put((DEFAULT, "reasoningEffort"), effort)
            return to_newline(doc.render(), newline)

        # 路由表在 llm-pi-ai.config.providers；ensure_block 会把行内 `providers: {}`
        # 展开成真正的段，否则追加的子行会挂在这一行后面。
        # 全部模型都写进去，选中的那个排第一（它同时是 agent-default-model）。
        catalog = []
        if facts is not None:
            catalog.append((target, model_id, target.display if target else model_id))
            catalog += [(m, m.id, m.display) for m in facts.models if m.id != model_id]
        provider = getattr(self, "_route_key", ROUTE)
        if provider == ROUTE:
            doc.ensure_block((LLM, "config", "providers"))
            # 同名块已经在了就必须先删再插：insert 只负责追加，
            # 重复点「一键配置」会一条条堆出好几份一模一样的 marvis-proxy。
            if doc.node((LLM, "config", "providers", ROUTE)) is not None:
                doc.delete_block((LLM, "config", "providers", ROUTE))
            doc.insert((LLM, "config", "providers"),
                       _route_block(model_id, effort or DEFAULT_EFFORT, base, display, target,
                                    catalog))
        elif doc.node((LLM, "config", "providers", ROUTE)) is not None:
            # 以前我们加过一条重复的，现在改用用户自己那条：把它清掉，
            # 模型选择器里才不会出现两组一模一样的模型。
            doc.delete_block((LLM, "config", "providers", ROUTE))
        if doc.node((DEFAULT,)) is None:
            # 新 profile 里可能根本没有这条 patch：补一个只有 config 的条目。
            # （ensure_block 在「根是列表 + 路径带 id」时只会追加一个新的 `- id:`，
            #  拿它建子段会把文件写重，所以这里自己拼。）
            body = [line.rstrip("\r\n") for line in doc.lines]
            while body and not body[-1].strip():
                body.pop()
            # 别在中间插空行：回滚删掉这一块后，空行会留下来，字节就对不上原文件。
            body += ["- id: " + DEFAULT_ID, "  config:"]
            doc = YamlDoc.parse("\n".join(body) + newline, newline)
        doc.ensure_block((DEFAULT,))
        doc.ensure_block((DEFAULT, "config"))
        # 旧版本把这三个键写在条目顶层，DSH 的插件只读 config: 下的，等于白写。
        # 顺手把这些残留清掉，免得两份值打架时看不出哪份生效。
        for key in MODEL_KEYS:
            doc.delete((DEFAULT, key))
        doc.put((DEFAULT, "config", "provider"), provider)
        doc.put((DEFAULT, "config", "model"), model_id)
        if effort:
            doc.put((DEFAULT, "config", "reasoningEffort"), effort)
        return to_newline(doc.render(), newline)

    def unrender(self, path, text, newline, entries):
        if path.name == CREDENTIALS:
            return cred_drop(text, KEY_REF)

        doc = YamlDoc.parse(text, newline)
        own = [e for e in entries if e.file == str(path)]
        if path.name == SETTINGS:
            for entry in own:
                if entry.kind == "yaml-settings-section" and not entry.present:
                    doc.delete_block((DEFAULT,))
                    continue
                if entry.kind != "yaml-settings" or not entry.present:
                    continue
                doc.set(tuple(entry.path), str(entry.value))
            return to_newline(doc.render(), newline)

        # 整块还原放最后：它是直接往 doc.lines 里拼的，拼完解析出来的行号就作废了，
        # 之后再 delete/set 会按旧行号删错行。
        blocks = []
        for entry in own:
            if entry.kind == "yaml-block":
                blocks.append(entry)
                continue
            if entry.kind != "yaml" or not entry.present:
                continue
            doc.set(tuple(entry.path), str(entry.value))

        if doc.node((DEFAULT,)) is not None:
            for key in MODEL_KEYS:
                marked = next((e for e in own
                               if list(e.path) == [DEFAULT, "config", key]), None)
                if marked is not None and not marked.present:
                    doc.delete((DEFAULT, "config", key))
            section = next((e for e in own if e.kind == "yaml-section"
                            and list(e.path) == [DEFAULT]), None)
            if section is not None and not section.present:
                doc.delete_block((DEFAULT,))

        # 真实文件里通常已有 config:/providers:，但空文件上是我们建的，回滚要把这几层
        # 空壳一起拿掉。
        providers = next((e for e in own if e.kind in ("yaml-section",)
                          and list(e.path) == [LLM_ID, "config", "providers"]), None)
        if providers is not None and providers.present and providers.value == "{}":
            # 原来是 `providers: {}`，被 ensure_block 展开过，这里折回去。
            node = doc.node((LLM, "config", "providers"))
            if isinstance(node, YScalar) and node.empty:
                line = doc.lines[node.line].rstrip("\r\n")
                doc.lines[node.line] = line.rstrip() + " {}" + newline
                doc._resync()
        for section in ((LLM, "config", "providers"), (LLM, "config"), (LLM,)):
            marker = next((e for e in own if e.kind == "yaml-section"
                           and list(e.path) == list(section)), None)
            if marker is None or marker.present:
                continue
            node = doc.node(section)
            if node is None:
                continue
            if isinstance(node, YMap) and node.items:
                continue
            doc.delete_block(section)
            if section == (LLM,):
                break
        for entry in blocks:
            key = tuple(entry.path)
            if entry.present:
                # 用户本来就有同名路由：删掉我们的，把他们的字节原样放回。
                if doc.node(key) is not None:
                    doc.delete_block(key)
                _graft_block(doc, (LLM, "config", "providers"), entry.value or [])
            else:
                doc.delete_block(key)
        return to_newline(doc.render(), newline)

    @staticmethod
    def _read(path):
        try:
            return path.read_bytes().decode("utf-8", "surrogateescape")
        except OSError:
            return ""

def _graft_block(doc, parent, value):
    """把 ``text_of`` 取出来的整段源码塞回 ``parent`` 末尾。

    不用 ``YamlDoc.graft``：它是给「一行 key + 内联值」准备的，前缀会和第一个子行
    粘在一起（``marvis-proxy:      displayName: ...``），整段块用不了。这里直接往
    ``doc.lines`` 里拼：首行按父容器的子缩进，其余行恢复成文件里的绝对缩进。
    """
    value = [ln for ln in value]
    if not value:
        return
    # 第一行不知道父容器的子缩进（新建的 providers: 可能没有兄弟可参考），按父容器算；
    # 其余行已经是文件的绝对缩进（见 plan()）。
    indent = doc.child_indent(parent)
    lines = [" " * indent + value[0].strip()]
    lines += [raw if raw.strip() else "" for raw in value[1:]]
    pos = doc.end_of(parent)
    doc.lines[pos:pos] = [ln + doc.newline for ln in lines]


def _route_block(model, effort, base, display, target, models=None):
    """``marvis-proxy:`` 路由，缩进相对 ``llm-pi-ai.config.providers``。

    ``models`` 是 ``[(Model, id, 显示名), ...]``，第一条必须是被选中的默认模型。
    清单里其余模型也一并写上：DSH 的模型选择器于是能看到网关的全部模型，而不是
    只有这次点下去的那一个。
    """
    if not models:
        models = [(target, model, (target.display if target else model))]
    lines = [
        "%s:" % ROUTE,
        "  displayName: %s" % display,
        "  apiKeyEnv: %s" % KEY_REF,
        "  api: openai-completions",
        "  baseURL: %s" % base,
        "  compat:",
        "    thinkingFormat: openai",
        "    supportsReasoningEffort: true",
        "  models:",
    ]
    seen = set()
    for item, mid, label in models:
        if not mid or mid in seen:
            continue
        seen.add(mid)
        context = (item.context_window if item else 0) or FALLBACK_CONTEXT
        caps = (item.caps if item else {}) or {}
        inputs = [k for k in ("text", "image", "audio", "video") if caps.get(k)]
        lines += [
            "    - id: %s" % mid,
            "      name: %s" % (label or mid),
            "      contextWindow: %d" % context,
            # maxTokens 故意不写：pi-ai 只在模型条目显式给了上限时才限流，继承默认值
            # 会悄悄截断长回答。
        ]
        if inputs:
            lines.append("      input:")
            lines += ["        - %s" % k for k in inputs]
        # 不支持思考的模型（hy3、两个视觉模型）别给档位表 —— 给了等于承诺一个
        # 上游会忽略的开关。cap 缺失时按支持处理，保持老行为。
        if caps.get("reasoning", True):
            # 只写上游真正认的四档（见 api/openai.py 的 EFFORT_LEVELS）。
            # 不写 off：代理会把 off/none 一律抬到 reasoning_effort_floor，
            # 给用户一个「关闭思考」的开关其实关不掉，只会让人以为没生效。
            # 也不写 minimal / xhigh：那两个在代理侧会被折算成 low / max，
            # 摆出来只增加选择成本。
            lines += [
                "      reasoningEfforts:",
                "        low: low",
                "        medium: medium",
                "        high: high",
                "        max: max",
            ]
    return "\n".join(lines) + "\n"
