#!/bin/sh
# 校验一个发布包能不能真的用：解开 → 跑自检 → 打印关键二进制大小。
#
#   sh deploy/linux/verify_release.sh dist/marvis-proxy-0.3.4.tar.gz
#
# 为什么要有这一步：v0.3.3 的包里若干二进制被打包环节截断（loader 少 1 字节、
# 随包 qemu 一跑就段错误、libqimei 少 84 字节），而当时的 CI 只做了语法检查，
# 没有真正执行过一次出票，所以没能拦住。这里把「装完能不能出票」变成发布前的硬门禁。
set -e

TGZ=${1:?用法: sh deploy/linux/verify_release.sh <tarball>}
[ -f "$TGZ" ] || { echo "找不到 $TGZ" >&2; exit 2; }

TMP=$(mktemp -d "${TMPDIR:-/tmp}/mp-verify.XXXXXX")
trap 'rm -rf "$TMP"' EXIT INT TERM

echo "== 解开 $TGZ =="
mkdir -p "$TMP/x"
tar -xzf "$TGZ" -C "$TMP/x"
ROOT="$TMP/x"
[ -d "$ROOT" ] || { echo "解包失败" >&2; exit 2; }

echo "== 关键二进制大小 =="
for f in tools/qemu/qemu-aarch64 \
         tools/qemu/rootfs/lib/ld-linux-aarch64.so.1 \
         tools/qemu/rootfs/lib/libc.so.6 \
         tools/bionic_shim/libqimei_patched.so \
         tools/bionic_shim/mint_uk; do
    if [ -f "$ROOT/$f" ]; then
        printf '  %-46s %10s 字节\n' "$f" "$(wc -c <"$ROOT/$f")"
    else
        echo "  缺文件：$f" >&2
        exit 1
    fi
done

echo
echo "== 包内实跑自检（真执行一次 aarch64 出票）=="
# 指纹用占位值：自检只验证「能不能算出票」，不联网、不校验票的真伪。
cd "$ROOT"
MARVIS_QIMEI36=${MARVIS_QIMEI36:-0123456789abcdef0123456789abcdef0123} \
    python3 deploy/check.py

echo
echo "== 通过：$TGZ 可以发布 =="
