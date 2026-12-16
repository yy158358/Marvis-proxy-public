#!/usr/bin/env python3
"""下载量与仓库流量的每日快照。

跑在 GitHub Actions 里（`.github/workflows/stats.yml`），也可以本地手动跑：

    GITHUB_TOKEN=ghp_xxx python3 dev/tools/stats_snapshot.py

输出两个文件：

    stats/history.json   每日一条记录（同一天重复跑会覆盖当天那条）
    stats/README.md      给人看的表格（最近 30 天 + 当前各版本）

只用标准库，不引第三方依赖。

流量接口（views / clones）需要 push 权限的 PAT：Actions 自带的 GITHUB_TOKEN
访问 /traffic/* 会被拒（403），这时脚本只跳过流量、不影响下载量统计。想让
流量也进表，在仓库 Secrets 里加一个 `TRAFFIC_TOKEN`（classic PAT，勾 repo）。
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API = "https://api.github.com"
REPO = os.environ.get("GITHUB_REPOSITORY") or "yy158358/Marvis-proxy-public"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STATS = os.path.join(ROOT, "stats")
HISTORY = os.path.join(STATS, "history.json")
PAGE = os.path.join(STATS, "README.md")
README = os.path.join(ROOT, "README.md")
CHART_START = "<!-- stats-chart:start -->"
CHART_END = "<!-- stats-chart:end -->"
CHART_DAYS = 30
CHART_BASE = "https://quickchart.io/chart"
KEEP_DAYS = 400          # history.json 里保留多少天
SHOW_DAYS = 30           # README 里展示多少天


def token():
    return os.environ.get("TRAFFIC_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""


def fetch(url, auth=None):
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "marvis-proxy-stats")
    if auth:
        req.add_header("Authorization", "Bearer " + auth)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp), resp.headers.get("Link", "")


def get(path, auth=None):
    return fetch(API + path, auth)


def get_all(path):
    """按 Link 头翻页，返回全部记录。"""
    url, out = API + path, []
    for _ in range(20):
        data, link = fetch(url)
        out.extend(data if isinstance(data, list) else [data])
        nxt = [p for p in link.split(",") if 'rel="next"' in p]
        if not nxt:
            break
        url = nxt[0].split(";")[0].strip().strip("<>")
    return out


def safe(path, auth=None):
    try:
        return get(path, auth)[0]
    except urllib.error.HTTPError as exc:
        print("跳过 %s：HTTP %s" % (path, exc.code), file=sys.stderr)
    except Exception as exc:  # 网络抖动不该让整个快照失败
        print("跳过 %s：%s" % (path, exc), file=sys.stderr)
    return None


def collect():
    releases = get_all("/repos/%s/releases?per_page=100" % REPO)
    versions = {}
    for rel in releases:
        tag = rel.get("tag_name") or "?"
        item = {"total": 0, "packages": 0, "checksums": 0, "assets": {}}
        for asset in rel.get("assets") or []:
            n = asset.get("download_count") or 0
            item["assets"][asset.get("name") or "?"] = n
            item["total"] += n
            if "SHA256" in (asset.get("name") or ""):
                item["checksums"] += n
            else:
                item["packages"] += n
        versions[tag] = item

    repo = safe("/repos/%s" % REPO) or {}
    traffic = {}
    for key, path in (("views", "/traffic/views"), ("clones", "/traffic/clones")):
        data = safe("/repos/%s%s" % (REPO, path), token())
        if data:
            traffic[key] = data.get("count") or 0
            traffic[key + "_unique"] = data.get("uniques") or 0

    return {
        "versions": versions,
        "total": sum(v["total"] for v in versions.values()),
        "packages": sum(v["packages"] for v in versions.values()),
        "checksums": sum(v["checksums"] for v in versions.values()),
        "assets": sum(len(v["assets"]) for v in versions.values()),
        "stars": repo.get("stargazers_count"),
        "forks": repo.get("forks_count"),
        "open_issues": repo.get("open_issues_count"),
        "traffic": traffic,
    }


def load_history():
    try:
        with open(HISTORY, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("days"), list):
            return data
        if isinstance(data, list):
            return {"updated": None, "days": data}
    except (OSError, ValueError):
        pass
    return {"updated": None, "days": []}


def today():
    return os.environ.get("STATS_DATE") or datetime.now(timezone.utc).strftime("%Y-%m-%d")


def save_history(hist, snap, day):
    row = {"date": day}
    for key in ("total", "packages", "checksums", "assets", "stars", "forks", "open_issues"):
        if snap.get(key) is not None:
            row[key] = snap[key]
    row.update({k: v for k, v in snap["traffic"].items()})
    days = [d for d in hist["days"] if d.get("date") != day]
    days.append(row)
    days.sort(key=lambda d: d.get("date") or "")
    hist["days"] = days[-KEEP_DAYS:]
    hist["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    hist["latest"] = {k: snap[k] for k in ("total", "packages", "checksums", "assets", "stars",
                                           "forks", "open_issues") if snap.get(k) is not None}
    hist["latest"]["versions"] = snap["versions"]
    return hist


def delta(rows, idx, key):
    """第 idx 条相对前一天的差值（rows 按日期升序）。"""
    if idx <= 0:
        return None
    cur, prev = rows[idx].get(key), rows[idx - 1].get(key)
    if cur is None or prev is None:
        return None
    return cur - prev


def fmt(value):
    return "—" if value is None else "{:,}".format(value)


def render(hist, snap):
    rows = hist["days"][-SHOW_DAYS:]
    lines = [
        "# 下载量统计",
        "",
        "每天由 [`.github/workflows/stats.yml`](../.github/workflows/stats.yml) 抓一次，"
        "数据来自 GitHub REST API（release 附件的 `download_count`），原始记录见 "
        "[`history.json`](history.json)。",
        "",
        "**统计口径**：只算 release 附件。源码自动生成的 zip/tar.gz（GitHub 不提供计数）"
        "和 clone 都不在内；`SHA256SUMS` 单独列出，不当成一次安装。",
        "",
        "## 当前合计",
        "",
        "| 项目 | 数量 |",
        "| --- | ---: |",
        "| 总下载 | **%s** |" % fmt(snap["total"]),
        "| 安装包 | %s |" % fmt(snap["packages"]),
        "| 校验文件 | %s |" % fmt(snap["checksums"]),
        "| 附件数 | %s |" % fmt(snap["assets"]),
    ]
    if snap.get("stars") is not None:
        lines.append("| Star / Fork | %s / %s |" % (fmt(snap["stars"]), fmt(snap["forks"])))
    lines += ["", "## 各版本", "", "| 版本 | 合计 | 安装包 | 校验 |", "| --- | ---: | ---: | ---: |"]
    for tag, item in sorted(snap["versions"].items(), key=lambda kv: -(kv[1]["total"])):
        lines.append("| %s | %s | %s | %s |" % (tag, fmt(item["total"]),
                                                fmt(item["packages"]), fmt(item["checksums"])))
    if snap["traffic"]:
        lines += ["", "## 最近 14 天流量", "", "| 项目 | 次数 | 独立访客 |", "| --- | ---: | ---: |"]
        if "views" in snap["traffic"]:
            lines.append("| 浏览 | %s | %s |" % (fmt(snap["traffic"]["views"]),
                                                 fmt(snap["traffic"].get("views_unique"))))
        if "clones" in snap["traffic"]:
            lines.append("| 克隆 | %s | %s |" % (fmt(snap["traffic"]["clones"]),
                                                 fmt(snap["traffic"].get("clones_unique"))))
    lines += ["", "## 每日增量（最近 %d 天）" % SHOW_DAYS, "",
              "「新增」是相对上一条快照的差值；两次快照之间如果有人删了 release，"
              "差值会是负数，属正常。", "",
              "| 日期 | 总下载 | 新增 | Star | 浏览 | 克隆 |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for idx in range(len(rows) - 1, -1, -1):
        r = rows[idx]
        d_total = delta(rows, idx, "total")
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            r.get("date"), fmt(r.get("total")),
            "—" if d_total is None else ("+%d" % d_total if d_total >= 0 else str(d_total)),
            fmt(r.get("stars")), fmt(r.get("views")), fmt(r.get("clones"))))
    lines += ["", "> 更新时间：%s（UTC）" % (hist.get("updated") or ""), ""]
    return "\n".join(lines)


def chart_url(hist):
    """每日累计下载的折线图地址（QuickChart 按 URL 里的数据画，仓库不放图片）。"""
    rows = hist["days"][-CHART_DAYS:]
    labels = [str(r.get("date") or "")[5:] for r in rows]
    data = [int(r.get("total") or 0) for r in rows]
    cfg = {
        "type": "line",
        "data": {
            "labels": labels,
            "datasets": [{
                "label": "累计下载",
                "data": data,
                "borderColor": "#1f6feb",
                "backgroundColor": "rgba(31,111,235,0.12)",
                "fill": True,
                "tension": 0.3,
                "borderWidth": 2,
                "pointRadius": 2,
            }],
        },
        "options": {
            "legend": {"display": False},
            "plugins": {"datalabels": {"display": False}},
            # y 轴不强制从 0 起，否则几百次的增长在图上几乎是一条直线
            "scales": {"yAxes": [{"ticks": {"beginAtZero": False}}]},
        },
    }
    query = urllib.parse.urlencode({
        "c": json.dumps(cfg, ensure_ascii=False, separators=(",", ":")),
        "w": "760", "h": "280", "bkg": "white", "f": "png",
    })
    return CHART_BASE + "?" + query


def render_chart(hist):
    """README 里的曲线图：一张外链图片 + 一行说明，仓库里不落文件。"""
    return ("![每日累计下载](%s)\n\n"
            "最近 %d 天每天的累计下载次数；数据点为空的日子说明那天没有抓到快照。"
            % (chart_url(hist), CHART_DAYS))


def update_readme(hist):
    try:
        with open(README, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        print("跳过 README：%s" % exc, file=sys.stderr)
        return
    start, end = text.find(CHART_START), text.find(CHART_END)
    if start < 0 or end < start:
        print("跳过 README：没找到 %s / %s 标记" % (CHART_START, CHART_END), file=sys.stderr)
        return
    block = CHART_START + "\n" + render_chart(hist) + "\n" + CHART_END
    new = text[:start] + block + text[end + len(CHART_END):]
    if new != text:
        with open(README, "w", encoding="utf-8") as fh:
            fh.write(new)


def main():
    snap = collect()
    hist = save_history(load_history(), snap, today())
    os.makedirs(STATS, exist_ok=True)
    with open(HISTORY, "w", encoding="utf-8") as fh:
        json.dump(hist, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    with open(PAGE, "w", encoding="utf-8") as fh:
        fh.write(render(hist, snap))
    update_readme(hist)
    print("总下载 %d（包 %d + 校验 %d），%d 个版本，已写入 stats/"
          % (snap["total"], snap["packages"], snap["checksums"], len(snap["versions"])))
    if not snap["traffic"]:
        print("提示：没拿到流量数据（Actions 默认 token 无 /traffic 权限），本次只记下载量。",
              file=sys.stderr)


if __name__ == "__main__":
    main()
