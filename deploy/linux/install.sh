#!/bin/sh
# marvis-proxy —— 在原生 Linux 上准备运行环境（不做安装包，只改到能跑）
#
#   sh deploy/linux/install.sh             # 自动判断架构，缺什么装什么
#   sh deploy/linux/install.sh --check     # 只看现状，不装不改
#   sh deploy/linux/install.sh --systemd   # 装完顺手装 systemd 单元并启动
#   sh deploy/linux/install.sh --qimei <36位十六进制>   # 同时写入本机设备指纹
#   sh deploy/linux/install.sh --systemd --user marvis  # 用专用用户跑（默认仍是 root）
#   sh deploy/linux/install.sh --uninstall              # 停服务、删单元（保留 data/logs）
#
# 做三件事：
#   1) 检查 python3 >= 3.8
#   2) 准备出票：aarch64 用仓库里的垫片；x86_64 用随包的静态 qemu + aarch64 glibc
#      （随包缺失时才回退到 apt 装 qemu-user-static + libc6:arm64，需要 root）
#   3) 把 shim_dir / uskey_backend（x86_64 还有 qemu_bin、qemu_rootfs）写进 config.json
set -e
export PYTHONDONTWRITEBYTECODE=1   # 导入 core.cfgpath 时别在仓库里留 __pycache__

CHECK=0
SYSTEMD=0
UNINSTALL=0
RUN_USER=""
QIMEI=${MARVIS_QIMEI36:-}
while [ $# -gt 0 ]; do
  case "$1" in
    --check) CHECK=1; shift ;;
    --systemd) SYSTEMD=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --user) shift; RUN_USER=${1:-}; shift || true ;;
    --qimei) shift; QIMEI=${1:-}; shift || true ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

ROOT=$(cd "$(dirname "$0")/../.." && pwd)

SHIM=${MARVIS_SHIM_DIR:-$ROOT/tools/bionic_shim}
ARCH=$(uname -m)
say() { printf '%s\n' "$*"; }
die() { printf '错误：%s\n' "$*" >&2; exit 1; }

if [ "$UNINSTALL" = 1 ]; then
  [ "$(id -u)" = 0 ] || die "--uninstall 需要 root（sudo 跑一次）"
  if systemctl list-unit-files marvis-proxy.service >/dev/null 2>&1; then
    systemctl disable --now marvis-proxy 2>/dev/null || true
    say "已停止并禁用 marvis-proxy"
  else
    say "没有装过 marvis-proxy.service（跳过停止）"
  fi
  rm -f /etc/systemd/system/marvis-proxy.service /etc/logrotate.d/marvis-proxy
  systemctl daemon-reload 2>/dev/null || true
  say "已删除 systemd 单元与 logrotate 配置"
  say "数据与日志保留在：$ROOT/data  $ROOT/logs"
  say "整目录不需要时自行 rm -rf $ROOT"
  exit 0
fi

say "== marvis-proxy Linux 环境检查 =="
say "目录   : $ROOT"
say "架构   : $ARCH"
say "垫片   : $SHIM"

# ── 1. Python ────────────────────────────────────────────────────────────
PY=""
for c in python3 python3.12 python3.11 python3.10 python3.9; do
  command -v "$c" >/dev/null 2>&1 || continue
  "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null && { PY=$c; break; }
done
[ -n "$PY" ] || die "找不到 Python 3.8+（apt install python3 或从源码装）"
say "Python : $($PY -V 2>&1) -> $(command -v "$PY")"

# 配置文件位置与服务端同一套规则（core/cfgpath.py）：MARVIS_CONFIG > <repo>/config.json
CONFIG=$("$PY" - "$ROOT" <<'PYEOF'
import os, sys
root = sys.argv[1]
sys.path.insert(0, root)
try:
    from core.cfgpath import config_file
    print(config_file(root))
except Exception:
    print(os.path.join(root, "config.json"))
PYEOF
)
say "配置   : $CONFIG"

# 首次落地：拿 config.example.json 打底（不含任何设备指纹与路径），
# 后面的步骤再把 shim_dir / uskey_backend / qemu_* 写进去。
if [ ! -f "$CONFIG" ]; then
  if [ -f "$ROOT/config.example.json" ] && [ "$CHECK" != 1 ]; then
    mkdir -p "$(dirname "$CONFIG")"
    cp "$ROOT/config.example.json" "$CONFIG"
    say "配置   : 不存在，已用 config.example.json 初始化"
  elif [ "$CHECK" = 1 ]; then
    say "配置   : 还不存在（正式跑一次 install.sh 会用 config.example.json 初始化）"
  fi
fi

# ── 2. 出票模块 ──────────────────────────────────────────────────────────
need_qemu=0
case "$ARCH" in
  aarch64|arm64) say "出票   : 本机就是 aarch64，用 local 通道（垫片 + libqimei）" ;;
  x86_64|amd64)  need_qemu=1; say "出票   : x86_64 宿主加载不了 aarch64 的 .so，走 qemu 通道" ;;
  *) die "不支持的架构 $ARCH（目前只有 aarch64 / x86_64 两条路）" ;;
esac

if [ "$need_qemu" = 1 ]; then
  QBIN=""
  ROOTFS=""
  if [ -f "$ROOT/tools/qemu/qemu-aarch64" ] && [ -f "$ROOT/tools/qemu/rootfs/lib/libc.so.6" ]; then
    # 随包自带：静态 qemu（musl，任意 glibc 发行版都能跑）+ aarch64 glibc
    mkdir -p "$ROOT/data/.qemu"
    cp -f "$ROOT/tools/qemu/qemu-aarch64" "$ROOT/data/.qemu/qemu-aarch64"
    chmod +x "$ROOT/data/.qemu/qemu-aarch64" 2>/dev/null || true
    QBIN="$ROOT/data/.qemu/qemu-aarch64"
    ROOTFS="$ROOT/tools/qemu/rootfs"
    say "出票   : 用随包的静态 qemu（不用装任何系统包）"
  else
    QBIN=$(command -v qemu-aarch64-static || command -v qemu-aarch64 || true)
    [ -f /lib/ld-linux-aarch64.so.1 ] && ROOTFS=/
    [ -n "$MARVIS_QEMU_ROOTFS" ] && ROOTFS=$MARVIS_QEMU_ROOTFS
    if [ -z "$QBIN" ]; then
      say ""
      say "x86_64 上出票要靠 qemu 跑 aarch64 的小程序。两条路："
      say "  1) 用随包的（推荐）：把 tools/qemu/ 一起带上就行，本仓库已包含；"
      say "  2) 用系统的： sudo apt install -y qemu-user-static"
      say "              sudo dpkg --add-architecture arm64 && sudo apt update"
      say "              sudo apt install -y libc6:arm64"
      if [ "$CHECK" = 1 ]; then
        say ""
        say "检查完成：缺 qemu（未改动任何文件）"
        exit 0
      fi
      [ "$(id -u)" = 0 ] || die "装系统包需要 root，用 sudo 跑一次（或加 --check 只看现状）"
      say "开始安装 qemu-user-static + libc6:arm64 …"
      apt-get update && apt-get install -y qemu-user-static
      dpkg --add-architecture arm64 && apt-get update && apt-get install -y libc6:arm64
      QBIN=$(command -v qemu-aarch64-static || command -v qemu-aarch64 || true)
      [ -f /lib/ld-linux-aarch64.so.1 ] && ROOTFS=/
      [ -n "$QBIN" ] && [ -n "$ROOTFS" ] || die "装完仍缺 qemu 或 arm64 的 ld-linux，请把上面的输出发我"
    fi
  fi
  [ -n "$ROOTFS" ] || die "qemu 通道缺 rootfs（要有 ld-linux-aarch64.so.1 的目录）"
  say "qemu   : $QBIN"
  say "rootfs : $ROOTFS"
else
  if [ -f "$SHIM/libqimei_patched.so" ] && [ -f "$SHIM/libc.so" ]; then
    say "垫片   : 用仓库里那份（$SHIM）"
  else
    if ! command -v gcc >/dev/null 2>&1; then
      say ""
      say "仓库里的垫片不完整，需要 gcc 现编：apt install -y gcc libc6-dev"
      [ "$CHECK" = 1 ] && exit 0
      die "缺 gcc"
    fi
    [ "$CHECK" = 1 ] && { say "垫片   : 缺文件（跑一次不带 --check 就会编）"; exit 0; }
    say "编译垫片 -> $SHIM"
    sh "$ROOT/deploy/docker/build_shims.sh" "$SHIM"
  fi
fi

if [ "$CHECK" = 1 ]; then
  say ""
  # 顺带把文件清单点一遍（deploy/check.py 只读）
  if [ -f "$ROOT/deploy/check.py" ]; then
    say "== 文件体检（deploy/check.py）=="
    "$PY" "$ROOT/deploy/check.py" "$ROOT" || true
    say ""
  fi
  say "检查完成（未改动任何文件）"
  exit 0
fi

# ── 3. 写配置 ────────────────────────────────────────────────────────────
say "更新配置：$CONFIG"
mkdir -p "$(dirname "$CONFIG")"
"$PY" - "$CONFIG" "$SHIM" "$need_qemu" "${ROOTFS:-${MARVIS_QEMU_ROOTFS:-/opt/arm64}}" "${QBIN:-}" "$QIMEI" <<'PYEOF'
import json, os, sys
path, shim, need_qemu, rootfs = sys.argv[1], sys.argv[2], sys.argv[3] == "1", sys.argv[4]
qbin = sys.argv[5] if len(sys.argv) > 5 else ""
qimei = (sys.argv[6] if len(sys.argv) > 6 else "").strip().lower()
cfg = {}
if os.path.exists(path):
    with open(path, encoding="utf-8-sig") as f:
        cfg = json.load(f) or {}
cfg["shim_dir"] = shim
want = "qemu" if need_qemu else "local"
cur = str(cfg.get("uskey_backend") or "").strip().lower()
if cur in ("", "auto", "local", "qemu"):
    cfg["uskey_backend"] = want
else:
    print("  注意：config.json 里 uskey_backend=%r 是你显式选的，保留不改（本次建议值 %r）" % (cur, want))
if need_qemu:
    cfg["qemu_bin"] = qbin or cfg.get("qemu_bin") or "qemu-aarch64-static"
    cfg["qemu_rootfs"] = rootfs
    cfg["qemu_mode"] = "exe"
if qimei:
    if len(qimei) != 36 or any(ch not in "0123456789abcdef" for ch in qimei):
        sys.stderr.write("  --qimei 不是 36 位十六进制，忽略：%r\n" % qimei)
        qimei = ""
    else:
        cfg["marvis_qimei36"] = qimei
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
    f.write("\n")
print("  shim_dir =", cfg.get("shim_dir"))
print("  marvis_qimei36 =", cfg.get("marvis_qimei36") or "（空：服务能起，但对话会被上游 403）")
if need_qemu:
    print("  qemu_bin =", cfg.get("qemu_bin"), " qemu_rootfs =", cfg.get("qemu_rootfs"))
PYEOF

# ── 4. 收尾提示 ──────────────────────────────────────────────────────────
say ""
say "== 就绪 =="
say "前台跑   : cd $ROOT && $PY -u serve.py"
say "后台跑   : MARVIS_SHIM_DIR=$SHIM nohup $PY -u serve.py >> logs/serve.log 2>&1 &"
say "控制台   : http://127.0.0.1:8088/"
# 设备指纹：没有它服务能起，但每条对话都会 403 —— 这里必须说清楚
if ! "$PY" - "$CONFIG" <<'PYEOF'
import json, sys
c = json.load(open(sys.argv[1], encoding="utf-8-sig"))
sys.exit(0 if (c.get("marvis_qimei36") or "").strip() else 1)
PYEOF
then
  say ""
  say "⚠ 还差设备指纹（marvis_qimei36）"
  say "   现在服务能启动、控制台能开，但上游会拒掉每一次对话（403 / 4100404）。"
  say "   取一个真实客户端里的值（36 位十六进制）后，任选一种写进去："
  say "     sh deploy/linux/install.sh --qimei <36位>"
  say "     MARVIS_QIMEI36=<36位> python3 -u serve.py"
  say "   Windows / Android 客户端上的值一般在它的日志或配置里；用手机那台能跑通的值也可以。"
fi
if [ -f "$ROOT/tools/tests/selfcheck.py" ]; then
  say "自检     : $PY $ROOT/tools/tests/selfcheck.py"
else
  say "自检     : $PY $ROOT/deploy/check.py"
fi
UNIT_SRC="$ROOT/deploy/linux/marvis-proxy.service"
if [ "$SYSTEMD" = 1 ]; then
  # 把 unit 里的路径换成这台机器的真实路径再装
  [ "$(id -u)" = 0 ] || die "装 systemd 单元需要 root（sudo 跑一次，或自己 cp）"
  UNIT_DST=/etc/systemd/system/marvis-proxy.service
  if [ -n "$RUN_USER" ]; then
    if ! id "$RUN_USER" >/dev/null 2>&1; then
      die "用户 $RUN_USER 不存在；先 useradd --system --no-create-home $RUN_USER"
    fi
    # 专用用户要能写 data/ logs/，否则启动即失败
    chown -R "$RUN_USER" "$ROOT/data" "$ROOT/logs" 2>/dev/null || true
    UNIT_USER_LINE="User=$RUN_USER"
    say "以用户 $RUN_USER 运行（已把 data/logs 的属主改成它）"
  else
    UNIT_USER_LINE="User="
    say "以 root 运行（默认）。要降权：加 --user <专用用户>，注意 data/logs 属主"
  fi
  sed -e "s#/opt/marvis-proxy#$ROOT#g" \
      -e "s#^ExecStart=.*#ExecStart=$ROOT/deploy/docker/entrypoint.sh#" \
      -e "s#^User=.*#$UNIT_USER_LINE#" \
      "$UNIT_SRC" > "$UNIT_DST"
  say "已写入 $UNIT_DST（ExecStart=$ROOT/deploy/docker/entrypoint.sh）"
  systemctl daemon-reload
  systemctl enable --now marvis-proxy
  say "已启动。看日志：journalctl -u marvis-proxy -f"
  # 日志轮转（原生跑时 serve.log 不会自己滚）
  if [ -d /etc/logrotate.d ] && [ -f "$ROOT/logs/serve.log" ]; then
    cat > /etc/logrotate.d/marvis-proxy <<LOGROTATE
$ROOT/logs/*.log {
    daily
    rotate 7
    missingok
    notifempty
    compress
    delaycompress
    copytruncate
}
LOGROTATE
    say "已写入 /etc/logrotate.d/marvis-proxy（按天轮转，留 7 份）"
  fi
  say "等 3 秒查健康："
  i=0
  while [ $i -lt 15 ]; do
    if "$PY" - <<'PYEOF' 2>/dev/null
import json, sys, urllib.request
try:
    d = json.load(urllib.request.urlopen("http://127.0.0.1:8088/health", timeout=2))
    print("  /health ok=%s uskey=%s" % (d.get("ok"), (d.get("uskey") or {}).get("ok")))
    sys.exit(0 if d.get("ok") else 1)
except Exception:
    sys.exit(1)
PYEOF
    then break; fi
    i=$((i + 1)); sleep 1
  done
  [ $i -lt 15 ] || say "  15 秒内没等到 /health，看 journalctl -u marvis-proxy -n 50"
elif [ -f "$UNIT_SRC" ]; then
  say "systemd  : sudo sh $0 --systemd   （自动改写路径并启动）"
  say "           或手动 cp deploy/linux/marvis-proxy.service /etc/systemd/system/ 后改 ExecStart"
fi
