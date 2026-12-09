#!/bin/sh
# 打一个「可以直接拷到 Linux 上落地」的包。
#
#   sh deploy/linux/make_tarball.sh              # 产物在 dist/
#   sh deploy/linux/make_tarball.sh /tmp/out     # 指定输出目录
#
# 包里包含：代码、控制台、垫片、随包 qemu、deploy 脚本、config.example.json、models.example.json
# 不包含：data/ logs/ backups/ config.json models.json dev/ docs/ __pycache__（这些是运行数据与本机资产）
#
# 为什么要在 staging 里过一遍：Android 的 /sdcard 存不住执行位，
# 直接从原地 tar 出去的 qemu / mint_uk 会变成 644，落地后还得手动 chmod。
set -e
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
OUT=${1:-$ROOT/dist}
mkdir -p "$OUT"

VER=$(cat "$ROOT/VERSION" 2>/dev/null || echo "0.0.0")
ARCH=$(uname -m)
STAGE=$(mktemp -d "${TMPDIR:-/tmp}/mp-pack.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT INT TERM

# 1) 拷一份干净的工作树到真实文件系统（顺便去掉运行数据）
tar -C "$ROOT" \
    --exclude=./data --exclude=./logs --exclude=./backups \
    --exclude=./config.json --exclude=./models.json --exclude=./dev --exclude=./docs \
    --exclude=./START-HERE.md \
    --exclude=./dist --exclude='./*.tar.gz' --exclude='./*.zip' \
    --exclude='*/__pycache__' --exclude='*.pyc' --exclude=./.git \
    --exclude=./wire-backup --exclude=./native --exclude=./serve.pid \
    -cf - . | tar -C "$STAGE" -xf -

# 2) 规范化权限位（Android 上 chmod 存不住，打包必须显式设）
#    - 目录 755、脚本/二进制 755、其它文件 644
#    - 关键：.so 必须是 644。源目录里是 660（同组可读写），落地后若以 root 装、
#      再以 --user 的专用用户跑，helper 就读不到这些库，报 cannot open shared object。
find "$STAGE" -type d -exec chmod 755 {} +
find "$STAGE" -type f -exec chmod 644 {} +
for f in install.sh run.sh deploy/docker/entrypoint.sh deploy/linux/install.sh \
         deploy/linux/make_tarball.sh deploy/linux/setup_qemu.sh \
         deploy/docker/build_shims.sh deploy/check.py deploy/remote_test.sh \
         tools/bionic_shim/mint_uk tools/qemu/qemu-aarch64; do
  [ -f "$STAGE/$f" ] && chmod 755 "$STAGE/$f"
done

# 2b) Windows 批处理必须是 CRLF：cmd.exe 读 LF 结尾的 .bat 会吞掉行首字符，
#     把 `rem ... foreground` 这种注释当成命令执行（实测报「'foreground' 不是内部
#     或外部命令」）。仓库里 eol=lf，检出到这层可能已经是 LF，所以打包时统一转。
if command -v python3 >/dev/null 2>&1; then
  python3 - "$STAGE" <<'PYBAT'
import os, sys
root = sys.argv[1]
for base, _dirs, files in os.walk(root):
    for name in files:
        if name.lower().endswith(".bat"):
            p = os.path.join(base, name)
            b = open(p, "rb").read().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            open(p, "wb").write(b.replace(b"\n", b"\r\n"))
PYBAT
fi

# 3) 首次落地用的空目录 + 说明
mkdir -p "$STAGE/data" "$STAGE/logs"
cat > "$STAGE/INSTALL.txt" <<'TXT'
marvis-proxy —— Linux 落地三步

  0) 准备设备指纹（36 位十六进制）
       从你自己的 Windows / Android 客户端里取一个真实值，或直接复用已经跑通的那台。
       没有它服务也能起，但每条对话都会被上游拒绝（403 / 4100404）。

  1) 装环境（按架构自动选 local / qemu，写 config.json）
       sudo sh deploy/linux/install.sh --check                        # 先看现状，什么都不改
       sudo sh deploy/linux/install.sh --systemd --qimei <36位>       # 装成服务并启动

  2) 看健康
       curl -s http://127.0.0.1:8088/health
       关心两个字段：uskey.backend（local / qemu）与 uskey.ok（true）

  3) 加账号、拿客户端 key
       浏览器打开 http://127.0.0.1:8088/console/
       账号池 → ＋ → 按提示登录；密钥页 → 新建 key

  常用环境变量（三条路通用）
       MARVIS_HOST / MARVIS_PORT        监听（默认 127.0.0.1:8088；要对局域网开放改 0.0.0.0）
       MARVIS_ADMIN_TOKEN               控制台口令（对外开放时务必设）
       MARVIS_QIMEI36                   本机设备指纹（不填则首次启动自动探测）
       MARVIS_USKEY_BACKEND             local / qemu / auto
       MARVIS_CONFIG / MARVIS_DATA_DIR  配置文件与数据目录

  没有 systemd 的机器：sh run.sh start / status / stop / logs
  只想跑容器：docker compose -f deploy/docker/docker-compose.yml up -d

TXT

# 4) 打包
NAME="marvis-proxy-${VER}"   # 一个包同时含 aarch64 垫片与 x86_64 用的 qemu，不按打包机架构命名
tar -C "$STAGE" -czf "$OUT/${NAME}.tar.gz" .
SIZE=$(wc -c < "$OUT/${NAME}.tar.gz")
SHA=$(sha256sum "$OUT/${NAME}.tar.gz" 2>/dev/null | cut -d' ' -f1 || shasum -a 256 "$OUT/${NAME}.tar.gz" | cut -d' ' -f1)
printf '%s\n' "$NAME.tar.gz" "大小  : $((SIZE / 1024)) KB（含 aarch64 垫片与 x86_64 用的 qemu + glibc rootfs）" "sha256: $SHA" "路径  : $OUT/${NAME}.tar.gz"
