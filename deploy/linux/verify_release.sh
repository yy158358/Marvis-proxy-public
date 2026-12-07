#!/bin/sh
# 校验一个发布包能不能真的用：解开 → 比对关键二进制大小 → 跑自检 → 真执行一次出票。
#
#   sh deploy/linux/verify_release.sh dist/marvis-proxy-0.3.4.tar.gz
#
# 为什么要有这一步：v0.3.3 的包里若干二进制被打包环节截断（loader 少 1 字节、
# 随包 qemu 一跑就段错误、libqimei 少 84 字节），而当时的 CI 只做了语法检查，
# 没有真正执行过一次出票，所以没能拦住。这里把「字节数对得上」和「装完能出票」
# 都变成发布前的硬门禁。
#
# 重建过下面的二进制（比如换了 mint_uk 的编译器）后，用这条命令重新生成清单，
# 把输出贴回 SIZES 再提交——大小变化应当是一次有意识的改动，不是悄悄发生的。
#
#   sh deploy/linux/verify_release.sh --print-sizes
#
# 确实要跳过大小比对（仅限本地排查）：MARVIS_SKIP_SIZE_CHECK=1
set -e

# 期望字节数。格式：<size> <path>，顺序即检查顺序。
SIZES="5615456 tools/qemu/qemu-aarch64
202912 tools/qemu/rootfs/lib/ld-linux-aarch64.so.1
1651408 tools/qemu/rootfs/lib/libc.so.6
591960 tools/qemu/rootfs/lib/libm.so.6
67528 tools/qemu/rootfs/lib/libdl.so.2
1621192 tools/bionic_shim/libqimei_patched.so
14360 tools/bionic_shim/mint_uk"

# 从当前仓库生成一份清单（改完二进制后用它更新上面的 SIZES）
if [ "$1" = "--print-sizes" ]; then
    echo "$SIZES" | while read -r _ f; do
        [ -n "$f" ] || continue
        [ -f "$f" ] || { echo "缺文件：$f" >&2; exit 1; }
        printf '%s %s\n' "$(wc -c <"$f" | tr -d ' ')" "$f"
    done
    exit 0
fi

TGZ=${1:?用法: sh deploy/linux/verify_release.sh <tarball>  或  --print-sizes}
[ -f "$TGZ" ] || { echo "找不到 $TGZ" >&2; exit 2; }

TMP=$(mktemp -d "${TMPDIR:-/tmp}/mp-verify.XXXXXX")
trap 'rm -rf "$TMP"' EXIT INT TERM

echo "== 解开 $TGZ =="
mkdir -p "$TMP/x"
tar -xzf "$TGZ" -C "$TMP/x"
ROOT="$TMP/x"
[ -d "$ROOT" ] || { echo "解包失败" >&2; exit 2; }

echo "== 关键二进制大小（硬校验）=="
if [ "${MARVIS_SKIP_SIZE_CHECK:-0}" = 1 ]; then
    echo "  [跳过] MARVIS_SKIP_SIZE_CHECK=1"
else
    # while 在子 shell 里跑，失败标记写文件再回来判断
    fail="$TMP/size-fail"
    : >"$fail"
    echo "$SIZES" | while read -r want f; do
        [ -n "$f" ] || continue
        if [ ! -f "$ROOT/$f" ]; then
            echo "  [缺失] $f" >&2
            echo 1 >>"$fail"
            continue
        fi
        got=$(wc -c <"$ROOT/$f" | tr -d ' ')
        if [ "$got" = "$want" ]; then
            printf '  [OK  ] %-46s %10s 字节\n' "$f" "$got"
        else
            printf '  [不符] %-46s 期望 %s，实际 %s（差 %s 字节）\n' \
                "$f" "$want" "$got" "$((got - want))" >&2
            echo 1 >>"$fail"
        fi
    done
    if [ -s "$fail" ]; then
        echo "" >&2
        echo "结论：包内二进制与仓库里的不一致，拒绝发布。" >&2
        echo "      要么是打包/传输损坏（重打一次），要么是有意重建（更新 SIZES 后重提）。" >&2
        exit 1
    fi
fi

echo
echo "== 包内实跑自检（真执行一次 aarch64 出票）=="
# 指纹用占位值：自检只验证「能不能算出票」，不联网、不校验票的真伪。
cd "$ROOT"
MARVIS_QIMEI36=${MARVIS_QIMEI36:-0123456789abcdef0123456789abcdef0123} \
    python3 deploy/check.py

echo
echo "== 通过：$TGZ 可以发布 =="
