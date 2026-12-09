# 变更记录

按「对外可见的行为」记，不记内部重构细节。倒序。

## 0.3.1 — 2026-12-02

**部署**

- 一条命令落地：`sh install.sh --systemd --qimei <36 位>`；`--check` 只体检、`--user <名>` 以专用用户运行、`--uninstall` 停服务并删单元（保留 `data/`、`logs/`）。
- 新增 `deploy/linux/make_tarball.sh`：打出可直接拷到 Linux 的包（`dist/marvis-proxy-<ver>.tar.gz`），包内已含 aarch64 垫片与 x86_64 用的静态 qemu + aarch64 glibc，**运行时不需要联网、不需要 apt、不需要 pip**。
- 新增 `config.example.json`：仓库不再携带真实配置（指纹、shim 路径、管理口令），首次启动按示例打底再被环境变量覆盖。
- 新增 `deploy/check.py`：一次体检出「依赖闭包 / 垫片目录 / qemu 能否真出一张票 / 配置路径 / 端口占用 / 指纹有没有填」，缺什么点名。
- 新增 `deploy/remote_test.sh`：陌生机器上一条命令跑完体检、冷启动与容器链路。
- 新增 `deploy/linux/setup_qemu.sh`（原在 `deploy/` 根下）：不随包分发 qemu 时从官方源现下。
- Docker：镜像不含 `config.json`；以非 root（uid 10001）运行；x86_64 容器启动即做出票自检，失败立刻退出。

**CI**

- 三个工作流合并为一个 `.github/workflows/ci.yml`，用矩阵跑「Docker × {x86_64, arm64}」与「原生 × {x86_64, arm64}」四条链路，断言各自应有的出票通道（`qemu` / `local`）。

**运行期**

- 设备指纹只存一处：`config.json` 的 `marvis_qimei36`（`data/qimei36.txt` 废弃，残留启动时自动迁入并删除）。
- 配置文件路径统一：`--config` / `MARVIS_CONFIG` / 仓库根，由同一处解析；脚本与服务不再各读一份。
- 账号池固定使用「在岗」那一个号，行为可预期（不再自动轮换/换号重试）。
- 日志不再重复写两遍（前台输出与 `logs/serve.log` 各自一份，不再叠加）。

**前端**

- 全站卡片化 + 卡片等高；账号池额度条拉通整行。
- 「Agent」板块：智能体工具卡片自带「一键配置 / 重新配置 / 还原」，一键写全部模型与思考强度。
- 模型页：槽位探测（真实模型名以响应体为准）、按槽位合并同名模型。
- 密钥页：弹窗新建，列表只显示掩码，需要时点「复制」。
- 账号序号按当前在池顺序显示（数据库 id 不再外露）。

## 0.3.0 — 2026-11-26

- 首个可公开的打包版本：文本/视觉对话、SSE 流式、`/v1/models`、`/v1/images/generations`、控制台七页、本地出票（aarch64 垫片）。
