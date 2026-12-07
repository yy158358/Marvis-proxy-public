# 第三方组件

本仓库自带几个不是本项目编写的二进制，用于在 x86_64 上「借道」执行 aarch64 的出票程序。列出用途、来源、版本与许可，便于核对与替换。

| 文件 | 是什么 | 版本 / 来源 | 许可 |
| --- | --- | --- | --- |
| `tools/qemu/qemu-aarch64` | 用户态模拟器（静态链接、无动态依赖），把 aarch64 指令翻译给 x86_64 内核执行 | QEMU **9.0.2-r0**，取自 Alpine `main` 仓库的 `qemu-aarch64` 包（`https://dl-cdn.alpinelinux.org/alpine/v3.20/main/x86_64/qemu-aarch64-9.0.2-r0.apk`） | **GPL-2.0**（QEMU 整体） |
| `tools/qemu/rootfs/lib/ld-linux-aarch64.so.1`<br>`tools/qemu/rootfs/lib/libc.so.6`<br>`tools/qemu/rootfs/lib/libm.so.6`<br>`tools/qemu/rootfs/lib/libdl.so.2` | aarch64 版 glibc 运行库，供上面的 qemu 作为目标系统根（`-L tools/qemu/rootfs`）使用 | Debian 12 `libc6` **2.36-9+deb12u14**（arm64）包内同名文件（`https://deb.debian.org/debian/pool/main/g/glibc/libc6_2.36-9+deb12u14_arm64.deb`） | **LGPL-2.1**（glibc） |
| `tools/bionic_shim/libqimei_patched.so` | 出票的实际实现。原始库是腾讯 QIMEI 系 Android 原生库（符号表含 `com/tencent/qimei/*`、`com.tencent.mtt` 等，取自 Marvis 客户端），本项目只做了版本表补丁（见 `tools/bionic_shim/patch_versym.py`），**不是本项目自研**，SONAME 仍为 `libqimei.so` | 随客户端版本走，本项目未固定版本 | **归腾讯所有**，不在本项目 MIT 授权范围内；再分发限制以上游条款为准 |
| `tools/bionic_shim/libc.so` / `libm.so` / `libdl.so` / `libandroid.so` / `libjni_stub.so` | 为在 glibc 上 `dlopen` 上面那个 Android 库而写的**转发垫片**（源码在同目录：`shim.c`、`build.sh`、`ver.map`） | 本项目自写 | 见仓库 `LICENSE` |

## 关于 `libqimei_patched.so`

此前这张表把它写成“自有产物、见仓库 LICENSE”，不准确，已更正：它的符号表里有 `com/tencent/qimei/*`、`com.tencent.mtt` 等，是腾讯 QIMEI 相关 Android 原生库的改造版；本项目只对它加了版本表补丁（`patch_versym.py`），不主张该文件的著作权，仓库的 MIT 许可也不覆盖它。

如果你要再分发本仓库或它的发布包：

- 保留这条说明，不要把该文件描述成 MIT 或本项目原创；
- 如果所在平台或地区不接受这类再分发，直接删掉 `tools/bionic_shim/libqimei_patched.so` 即可，其余文件照常；出票功能需要你自备库，或改用 `phone` / `ctypes` 通道。

## 关于 GPL 与 LGPL

- QEMU 与 glibc 的二进制**保持各自原许可**，不因放在本仓库而变成仓库的许可。
- 需要源码时按上面的包地址取同名源码包（`apk` → 对应 `qemu` 源码；`libc6` → `glibc` 源码），或直接访问上游：
  - QEMU：<https://www.qemu.org/download/>（9.0.2 版源码与 git tag）
  - glibc：<https://www.gnu.org/software/libc/>

  更细的来源说明与校验信息见 `tools/qemu/NOTICE.md`。
- 如果只是自己用，不需要额外动作；**如果你要再分发**这个仓库或它的二进制包，请把上面的来源与许可一并带上（`THIRD-PARTY.md` + `tools/qemu/NOTICE.md` 已随包）。

## 想避开这些二进制

- aarch64 机器：不需要 qemu 与 aarch64 glibc，删掉 `tools/qemu/` 即可（走原生垫片 `local` 通道）。
- x86_64 机器：可以删掉随包的 `tools/qemu/`，改用系统包：
  ```sh
  sudo apt install qemu-user-static
  sudo dpkg --add-architecture arm64 && sudo apt update && sudo apt install libc6:arm64
  ```
  然后设 `MARVIS_QEMU_BIN=/usr/bin/qemu-aarch64-static`、`MARVIS_QEMU_ROOTFS=/`（或 arm64 libc 所在目录）。
- 完全不想要异构执行：用 arm64 机器部署，或只使用 `phone` / `ctypes` 通道（需要官方客户端在场）。
