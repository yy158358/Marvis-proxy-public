# -*- coding: utf-8 -*-
"""服务的版本号，唯一来源。

以前这个号写了三份：``serve.py`` 的 ``PROVIDER_VERSION``（0.2.0）、
``api/admin.py`` 的 ``"version"``（0.1.0）、``Handler.server_version``
（``marvis-proxy/0.1``）。``/provider`` 和 ``/admin/health`` 报的号对不上，
查问题时第一件事是先分辨该信哪个 —— 所以收到这里来。

放在 ``core/`` 而不是 ``serve.py``：``serve.py`` 导入 ``api.admin``，反过来 import
会成环。``core`` 是两边共同的下游，不依赖任何一方。

0.3.1 起改成读仓库根的 ``VERSION`` 文件：打包脚本 ``deploy/linux/make_tarball.sh``
也是 ``cat $ROOT/VERSION`` 取版本号，一个常量文件、一个硬编码常量，迟早对不上
——0.3.1 就是这样发出去的：``VERSION`` 写着 0.3.1，``/health`` 报 0.3.0。
"""
import os

#: 找不到 VERSION 文件时用它。只在「core/ 被单独拷走」这种残包场景下生效，
#: 正常安装/打包/容器里都能读到文件。改版本时顺手把它一起改，别让它落后。
FALLBACK_VERSION = "0.3.7"

#: HTTP ``Server:`` 头里的产品名。用 ``名字/版本`` 的常规形式。
SERVER_ID = "marvis-proxy"


def _read_version_file():
    """读仓库根的 VERSION。返回空串表示没读到。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, os.pardir, "VERSION"),   # 正常布局：<root>/core/version.py
                 os.path.join(here, "VERSION")):             # 扁平布局兜底
        try:
            with open(cand, encoding="utf-8") as fh:
                v = (fh.read() or "").strip()
        except OSError:
            continue
        if v:
            return v.splitlines()[0].strip()
    return ""


#: 改了行为就动 ``VERSION`` 文件。语义版本，``/provider``、``/health``、``Server`` 头三处同源。
VERSION = _read_version_file() or FALLBACK_VERSION
