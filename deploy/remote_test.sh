#!/bin/sh
# 在一台陌生 Linux 上跑完整自检 —— 不需要密钥、不联网、不改系统。
#
#   sh deploy/remote_test.sh            # 在仓库根目录里跑
#   sh deploy/remote_test.sh /path/repo # 或者指定仓库位置
#
# 结论会打印成一张表，把整段输出贴回来即可。
# 检查项：脚本语法 → 部署回归 → 文件体检 → 真容器链路（有 docker 才跑）。
# 部署回归有两条路：开发仓库里有完整回归（26 项）就跑它；
# 发布包里没有，改为「冷启动到临时目录 + install.sh --check」——同样能发现坏包。
set -u

ROOT=${1:-$(cd "$(dirname "$0")/.." && pwd)}
cd "$ROOT" || { echo "进不去 $ROOT"; exit 2; }

PORT=${RT_PORT:-18088}
CNAME=marvis-rt-$$
IMG=marvis-proxy:remote-test
FAKE_QIMEI=0123456789abcdef0123456789abcdef

PASS=0; FAIL=0; SKIP=0
note() { printf '%s\n' "$*"; }
ok()   { PASS=$((PASS+1)); note "[通过] $1"; }
bad()  { FAIL=$((FAIL+1)); note "[失败] $1"; }
skip() { SKIP=$((SKIP+1)); note "[跳过] $1"; }

cleanup() {
  if command -v docker >/dev/null 2>&1; then
    docker rm -f "$CNAME" >/dev/null 2>&1 || true
  fi
  rm -rf "$ROOT/.rt-tmp" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

note "=============================================================="
note " Marvis Proxy 远程自检"
note " 目录   : $ROOT"
note " 时间   : $(date -u '+%Y-%m-%d %H:%M:%SZ')"
note " 架构   : $(uname -s) / $(uname -m)"
note " 内核   : $(uname -r)"
if [ -r /etc/os-release ]; then
  note " 系统   : $(. /etc/os-release; echo "${PRETTY_NAME:-$ID $VERSION_ID}")"
fi
note " Python : $(python3 -V 2>&1)"
if command -v docker >/dev/null 2>&1; then
  note " Docker : $(docker -v 2>&1 | head -1)"
else
  note " Docker : 未安装"
fi
note " 端口   : $PORT"
note "=============================================================="

# ---------- 1. 脚本语法 ----------
note ""
note "--- 1. 脚本语法 ---"
for f in run.sh deploy/docker/entrypoint.sh deploy/linux/install.sh; do
  if [ -f "$f" ]; then
    if sh -n "$f" 2>/tmp/rt-syntax.err; then ok "$f 语法"; else bad "$f 语法：$(cat /tmp/rt-syntax.err)"; fi
  else
    bad "$f 不存在"
  fi
done

# ---------- 2. 部署回归 ----------
note ""
note "--- 2. 部署回归 ---"
if [ -f tools/tests/deploy_test.sh ]; then
  if sh tools/tests/deploy_test.sh >/tmp/rt-deploy.out 2>&1; then
    ok "deploy_test.sh：$(grep -a '全部通过' /tmp/rt-deploy.out | tail -1)"
  else
    bad "deploy_test.sh 失败，最后 20 行："
    tail -20 /tmp/rt-deploy.out | sed 's/^/    /'
  fi
else
  # 发布包里没有 dev/，用「只读自检 + 临时目录冷启动」替代，照样能发现坏包
  skip "发布包里没有完整回归，改跑冷启动 + install.sh --check"
  if sh deploy/linux/install.sh --check >/tmp/rt-check2.out 2>&1; then
    ok "install.sh --check：$(grep -a '结论' /tmp/rt-check2.out | tail -1)"
  else
    bad "install.sh --check 失败：$(tail -3 /tmp/rt-check2.out | tr '\n' ' ')"
  fi

  COLD="$ROOT/.rt-tmp/cold"
  rm -rf "$COLD"; mkdir -p "$COLD/data"
  # 后台起，不等它自己退出（服务是常驻的）；用 SKIP_SELFTEST 缩短这里的等待，
  # 出票能力由上面 3b 段单独验。
  env APP_DIR="$COLD" MARVIS_DATA_DIR="$COLD/data" MARVIS_PORT=18077 \
      MARVIS_USKEY_BACKEND=auto MARVIS_QIMEI36="$FAKE_QIMEI" \
      MARVIS_SKIP_SELFTEST=1 sh deploy/docker/entrypoint.sh >/tmp/rt-cold.out 2>&1 &
  COLD_PID=$!
  j=0; coldok=0
  while [ $j -lt 25 ]; do
    if curl -fsS -m 2 "http://127.0.0.1:18077/health" -o /tmp/rt-cold.json 2>/dev/null; then coldok=1; break; fi
    j=$((j+1)); sleep 1
  done
  if [ $coldok = 1 ]; then
    ok "冷启动 /health 有响应（${j}s）：$(python3 -c 'import json;d=json.load(open("/tmp/rt-cold.json"));print("ok=%s backend=%s" % (d.get("ok"), (d.get("uskey") or {}).get("backend")))' 2>/dev/null)"
  else
    bad "冷启动 25 秒内没起来，最后 12 行："
    tail -12 /tmp/rt-cold.out | sed 's/^/    /'
  fi
  kill "$COLD_PID" 2>/dev/null || true
  wait "$COLD_PID" 2>/dev/null || true
fi

# ---------- 3. 文件体检 ----------
note ""
note "--- 3. 文件体检（deploy/check.py） ---"
if [ -f deploy/check.py ]; then
  if python3 deploy/check.py >/tmp/rt-check.out 2>&1; then
    ok "check.py：$(tail -2 /tmp/rt-check.out | tr '\n' ' ')"
  else
    bad "check.py 报出缺失："
    grep -a -E '\[缺失\]|\[提示\]|结论' /tmp/rt-check.out | head -12 | sed 's/^/    /'
  fi
else
  bad "没有 deploy/check.py"
fi

# ---------- 3b. 异构执行环境（x86_64 + 随包 qemu 才相关） ----------
note ""
note "--- 3b. 异构执行环境 ---"
if [ "$(uname -m)" = "x86_64" ] && [ -f tools/qemu/qemu-aarch64 ]; then
  if [ -r /proc/sys/fs/binfmt_misc/status ] && [ -s /proc/sys/fs/binfmt_misc/status ]; then
    ok "binfmt_misc 已挂载（$(head -1 /proc/sys/fs/binfmt_misc/status)）"
  else
    skip "binfmt_misc 没挂载 —— 不影响我们：自带的是静态 qemu，只用它的 -L，不依赖内核 binfmt"
  fi
  if QOUT=$(tools/qemu/qemu-aarch64 -L tools/qemu/rootfs tools/bionic_shim/mint_uk bus_info=1 2>&1); then
    case "$QOUT" in
      *'"ok":true'*|*'"ok": true'*) ok "qemu 能出票：$(printf '%s' "$QOUT" | tail -c 90)" ;;
      *) bad "qemu 能跑但出票不对：$(printf '%s' "$QOUT" | tail -c 200)" ;;
    esac
  else
    case "$QOUT" in
      *"Exec format error"*|*"cannot execute"*)
        bad "内核不允许执行异构 ELF（Exec format error）——容器沙箱常见，换真机/真 VM" ;;
      *)
        bad "qemu 跑不起来：$(printf '%s' "$QOUT" | tail -c 200)" ;;
    esac
  fi
else
  skip "本机不是 x86_64 或包里没有 qemu（arm64 走原生垫片，不需要这段）"
fi

# ---------- 4. 真容器链路 ----------
note ""
note "--- 4. 容器链路 ---"
ARCH=$(uname -m)
if ! command -v docker >/dev/null 2>&1; then
  skip "没有 docker，跳过容器链路（这条正是最想看的一段，建议装一个 docker-ce 再跑一次）"
else
  case "$ARCH" in
    x86_64|amd64) WANT=qemu ;;
    aarch64|arm64) WANT=local ;;
    *) WANT=""; skip "架构 $ARCH 不是 x86_64/aarch64，跳过" ;;
  esac

  if [ -n "$WANT" ]; then
    note " 构建镜像（可能几分钟，取决于网速）…"
    if docker build -q -f deploy/docker/Dockerfile -t "$IMG" . >/tmp/rt-build.out 2>&1; then
      ok "docker build"
    else
      bad "docker build 失败，最后 25 行："
      tail -25 /tmp/rt-build.out | sed 's/^/    /'
      WANT=""
    fi
  fi

  if [ -n "$WANT" ]; then
    mkdir -p .rt-tmp/data .rt-tmp/logs
    if [ "$(id -u)" = 0 ]; then chown -R 10001:10001 .rt-tmp/data .rt-tmp/logs 2>/dev/null || true; fi
    note " 起容器（架构 $ARCH，预期通道 $WANT）…"
    if docker run -d --name "$CNAME" --user 10001:10001 \
         -p "127.0.0.1:$PORT:8088" \
         -e "MARVIS_QIMEI36=$FAKE_QIMEI" \
         -v "$ROOT/.rt-tmp/data:/app/data" \
         -v "$ROOT/.rt-tmp/logs:/app/logs" \
         "$IMG" >/tmp/rt-run.out 2>&1; then
      ok "容器已启动"
    else
      bad "docker run 失败：$(tail -3 /tmp/rt-run.out)"
      WANT=""
    fi
  fi

  if [ -n "$WANT" ]; then
    i=0; up=0
    while [ $i -lt 45 ]; do
      if curl -fsS -m 2 "http://127.0.0.1:$PORT/health" -o /tmp/rt-health.json 2>/dev/null; then up=1; break; fi
      i=$((i+1)); sleep 1
    done
    if [ $up = 1 ]; then
      ok "GET /health 有响应（${i}s）"
      RES=$(python3 - "$WANT" <<'PY'
import json, sys
want = sys.argv[1]
try:
    d = json.load(open("/tmp/rt-health.json"))
except Exception as e:
    print("FAIL 读不出 JSON：%s" % e); raise SystemExit
u = d.get("uskey") or {}
got = u.get("backend")
line = "ok=%s backend=%s uskey_ok=%s accounts=%s" % (
    d.get("ok"), got, u.get("ok"), (d.get("accounts") or {}).get("active"))
print(("OK " if (d.get("ok") is True and got == want and u.get("ok") is True) else "FAIL ") + line
      + ("" if got == want else "（期望 backend=%s）" % want))
PY
)
      case "$RES" in
        OK*) ok "/health 断言：${RES#OK }" ;;
        *)   bad "/health 断言：${RES#FAIL }" ;;
      esac
    else
      bad "/health 45 秒内没起来"
    fi

    if docker logs "$CNAME" 2>&1 | grep -q "qemu 自检通过"; then
      ok "启动日志含「qemu 自检通过」"
    else
      if [ "$WANT" = qemu ]; then
        bad "启动日志里没有「qemu 自检通过」"
        docker logs "$CNAME" 2>&1 | tail -15 | sed 's/^/    /'
      else
        skip "arm64 走 local，没有 qemu 自检行（正常）"
      fi
    fi

    if curl -fsS -m 5 "http://127.0.0.1:$PORT/v1/models" -o /tmp/rt-models.json 2>/dev/null \
       && python3 -c 'import json,sys;d=json.load(open("/tmp/rt-models.json"));sys.exit(0 if d.get("data") else 1)'; then
      ok "/v1/models 非空（$(python3 -c 'import json;print(len(json.load(open("/tmp/rt-models.json"))["data"]))') 个）"
    else
      bad "/v1/models 空或取不到"
    fi

    if curl -fsS -m 5 -o /dev/null "http://127.0.0.1:$PORT/console/" \
       && curl -fsS -m 5 -o /dev/null "http://127.0.0.1:$PORT/console/css/console.css"; then
      ok "控制台静态资源可访问"
    else
      bad "控制台静态资源取不到"
    fi

    note " 容器日志最后 8 行："
    docker logs "$CNAME" 2>&1 | tail -8 | sed 's/^/    /'
  fi
fi

# ---------- 汇总 ----------
note ""
note "=============================================================="
note " 汇总：通过 $PASS / 失败 $FAIL / 跳过 $SKIP"
if [ "$FAIL" = 0 ]; then
  note " 结论：这台机器上该验的都过了。"
else
  note " 结论：有 $FAIL 项没过，把上面的输出整段贴回去。"
fi
note "=============================================================="
[ "$FAIL" = 0 ] || exit 1
