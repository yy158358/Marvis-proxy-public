# 第三方组件

本仓库随包带了几份不是本项目编写的二进制，只用于在 x86_64 上「借道」执行 aarch64 的出票程序。来源与归属：

| 文件 | 来源 | 许可 / 归属 |
| --- | --- | --- |
| `tools/qemu/qemu-aarch64` | QEMU **9.0.2-r0**，取自 Alpine v3.20 `main` 的 `qemu-aarch64` 包 | **GPL-2.0** |
| `tools/qemu/rootfs/lib/ld-linux-aarch64.so.1`<br>`tools/qemu/rootfs/lib/libc.so.6`<br>`tools/qemu/rootfs/lib/libm.so.6`<br>`tools/qemu/rootfs/lib/libdl.so.2` | Debian 12 `libc6` **2.36-9+deb12u14**（arm64）包内同名文件 | **LGPL-2.1** |
| `tools/bionic_shim/libqimei_patched.so` | 腾讯 QIMEI 系 Android 原生库（取自 Marvis 客户端），本项目只加了版本表补丁（`patch_versym.py`） | **归腾讯所有**，不在本项目 MIT 授权范围内 |
| `tools/bionic_shim/libc.so` / `libm.so` / `libdl.so` / `libandroid.so` / `libjni_stub.so` | 本项目自写（`shim.c`、`build.sh`、`ver.map`） | MIT（同仓库） |

## 提醒

- QEMU 与 glibc 的二进制保持各自原许可，不因放在本仓库而改变；需要源码请到上游取（<https://www.qemu.org/download/>、<https://www.gnu.org/software/libc/>），更细的来源与校验见 `tools/qemu/NOTICE.md`。
- `libqimei_patched.so` 的著作权归腾讯，仓库的 MIT 许可不覆盖它；再分发时不要把它描述成「本项目原创 / 自有产物」。
- 该 `.so` 内嵌了腾讯播放器 SDK（`com.tencent.qqlive.tvkplayer.vinfo.ckey.CKeyFacade`）自带的一段 RSA 私钥字符串，属于上游产物、非本仓库凭证；本项目未使用、未替换它，仅原样随包。
- 如果你所在的平台或地区不接受这类再分发，删掉 `tools/bionic_shim/libqimei_patched.so` 即可，其余文件照常；出票功能需自备库，或改用 `phone` / `ctypes` 通道。
- 不想用随包的 qemu：aarch64 机器直接删 `tools/qemu/`；x86_64 可改用系统包 `qemu-user-static` + `libc6:arm64`，再设 `MARVIS_QEMU_BIN` / `MARVIS_QEMU_ROOTFS`。
- 本项目仅用于**协议学习、研究与个人自用**。请优先使用官方客户端，**不要使用主账号，不要共享账号，也不要用于商业转售**。
