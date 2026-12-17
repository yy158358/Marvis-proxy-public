## 0.4.3 — 2026-12-17

**风控自动换设备码**

- 账号被上游判定风控（403 / 4100404）时，除了暂停该账号，现在会自动生成一枚新的设备码写回账号并放行一次重试；同一个请求最多换一次，不会反复重试。开关是 `config.json` 的 `risk_rotate_qimei`（默认开）。
- 换码有时间预算：风控自愈最多等 12 秒、后台自动分配最多 45 秒，单次生成按剩余时间给超时，剩不到 1.5 秒就不再发起，避免用户请求卡在生成上。
- 账号详情页的「设备指纹」那一行末尾加了刷新图标，点一下立刻换一枚新设备码并重新探活；生成失败会提示原因，不会静默。
- 顺手修掉自查出来的三处问题：账号页的图标点击监听器原来每进一次页面就多挂一个（点一次会连换好几枚）；生成器没有总预算（最坏 45 秒全压在请求上）；换码没成功时日志仍写「换过设备码」的误导文案。

## 0.4.2 — 2026-12-17

**模型表**

- 顺序调整：`deepseek-v4-pro-external`（DeepSeek-V4.1-Flash 防降级）排到第一位成为默认模型，`main-auto`（DeepSeek-V4.1-Flash-1017，随机路由）退到第二位。
- 补数值：`hy4` 上下文 1M、单次输出 64K；`hy4-flash` 上下文从 192K 改为 1M（腾讯官方口径 Hy4 / Hy4 flash 均支持 1M 上下文）。`hy4` 的输出上限官方未公布，64K 取自第三方规格页，已在 `desc` 注明。
- 移除两个不可用槽位：`deepseek-v4-flash-external`（上游已返回 `4130001 无效模型id`）与 `memory-episode-rewrite`；原指向前者的 `claude-3-5-haiku` / `claude-3-haiku` 别名改指 `main-auto`。

## 0.4.1 — 2026-12-16（12-16 重打包）

**一键配置（接线）改成与官方客户端一致的语义**

- 漂移不再拦写入：配置被外部（客户端自身、编辑器、云同步）改过时，以前整文件 hash 对不上就报错要求 force，实际上永远过不去；现在只在结果里标记「被外部改过」并提示，照常写入，原文件另有备份。
- 写入失败会回滚：一次接线要改多个文件，中途任何一个写失败，已写的部分按备份倒序还原，不再留下半套配置。
- 新增预览：`POST /v1/wire/preview` 返回每个目标文件的 unified diff，与真正写入共用同一套规划逻辑，预览不会落盘。
- 还原不再写错 profile：`rollback` 以前按快照里记的绝对路径写回，换个 `home` 演练也会改到真实配置；现在把路径重定位到本次的 `home`。
- 归属规则：我们创建的文件在内容未被改动时，还原会删掉；被手改过的则转成用户文件并留备份，不再直接删。
- 网关地址不再写 `0.0.0.0`：`host` 配成 `0.0.0.0` 时对外报 `127.0.0.1`，也可用 `wire_base_url` 指定；以前会把客户端配置写成一个多数系统不认的地址。
- 面板确认换成页面内弹窗：手机浏览器/内嵌 WebView 里 `window.confirm` 可能静默返回 false，导致「仍然写入」永远走不到，只剩一行红字。
- `current` 能读出真实值：四个适配器各自实现 `current()`，`/v1/wire/agents` 不再永远返回 `model: null`，状态也不再误报「已接入」。
- 修重复写入：连续点「应用」会把 `marvis-proxy:` 路由块叠加多份；现在先删旧块再插入，重复执行文件字节不变。
- 修 YAML 结构：目标条目不存在时 `ensure_block()` 会写出两条同名 `- id: llm-pi-ai`，已修。
- 修凭据层级：凭据以前写在 `.credentials.yaml` 顶层，DSH 只认 `version: 1` 下的 `refs:` 段，写进去等于没写；现在按正确层级读写，并顺手清掉顶层残留。
- 思考档位从七档收到四档（`low/medium/high/max`）：代理侧本来就会把 `off`/`none` 抬到下限、`minimal` 折成 `low`、`xhigh` 折成 `max`，多余档位只会让界面更乱。
- `off` 档位写成 `null` 而不是空串：pi-ai 只允许 `off` 不带线值，空串会被判成非法配置（界面上表现为模型前面一个红点）。

**模型命名**

- 槽位 `hy3` 的主名从 `hy3` 改为 `hy4-flash`（该槽位实际落的模型一直是 `hy4-flash`），`hy3` 与 `hy3-native` 保留在 `alts` 里，老调用不受影响。

**观测**

- 上游返回 400 时多打一行 `[input] est=… msgs=… tools=… imgs=…`：`3000100 max input token error` 只说明超了、不说超多少，请求体积又没别处可查，这行给个量级估算。只写日志，不参与任何决策。
- 模板改名时同步删掉旧条目：`models.example.json` 里某个模型改名后（比如 `hy3` → `hy4-flash`），升级时不再只是把新名字补进去、把旧名字留着，而是直接删掉旧条目，模型列表不会出现两份同槽位的别名。判定要同时满足「旧名是上次模板带来的」「旧名不在新模板里」「新条目同槽位且两边 `alts` 对得上」，用户自建的别名和被主动删掉的条目都不受影响。旧名会记进 `_removed`，模板以后写回来也不会复活。

## 0.4.0 — 2026-12-15

**修复**

- `/v1/messages` 的流式用量不再失真：以前只用「输出字符数 ÷ 2」估输出、`prompt_tokens` 完全不传（记成 0），上游最后一包其实带了真实 usage。现在优先用真实值，拿不到才退回估算，输入按首帧估算兜底。
- 流式耗时单位修正：原来把 `time.time() - t0`（秒）当毫秒写进用量表，面板里显示成「2 毫秒」。现在统一换算成毫秒。
- 不再把正常结束误判成 502：`main-auto` 上游不发 `data: [DONE]`，最后一包带 `finish_reason`/`usage` 后直接关连接。以前会被当成断流——用量表记 502，Anthropic 客户端也收不到 `message_delta`/`message_stop`。现在流里出现过 `finish_reason` 或 `usage` 即视为正常结束，`/v1/chat/completions` 与 `/v1/messages` 两条路径都已修。

**CI**

- `ci.yml` 触发路径补上 `api/**`、`core/**`、`cap/**`、`console/static/js/**`：业务代码改动以前完全不跑 CI，现在会走完整的六路（脚本 / Windows / 镜像×2 / 原生×2）。

# 变更记录

按「对外可见的行为」记，不记内部重构细节。倒序。

## 0.3.9 — 2026-12-15 修复（未改版本号）

- **Anthropic 流式请求的用量不再写错**：`/v1/messages` 的流式落库以前只用「输出字符数 ÷ 2」估输出、`prompt_tokens` 完全不传（记成 0），而上游最后一包其实带了真实 usage。现在优先用真实值，拿不到才退回估算，输入按首帧估算值兜底。
- **耗时单位修正**：同一处把 `time.time() - t0`（秒）直接当毫秒传给了 `_record`，导致面板里流式请求的耗时显示成「2 毫秒」。现在统一换算成毫秒。
- **不再把正常结束误判成 502**：`main-auto` 这条上游不发 `data: [DONE]`，最后一包带 `finish_reason`/`usage` 后直接关连接。以前这会被当成断流：用量表记 502，Anthropic 客户端也收不到 `message_delta`/`message_stop`。现在只要流里出现过 `finish_reason` 或 `usage` 就按正常结束处理，两条路径（`/v1/chat/completions`、`/v1/messages`）都已修。

## 0.3.9 — 2026-12-14（12-15 重打包）

- 控制台账号卡片改版：身份行加「指纹」项（完整 36 位，账号没单独设置时显示「全局」）；右侧合并成一列按钮（停用/启用、切到此号、⋯ 详情）；新增「有效期 N 天」与过期提示；窄屏（≤720px）改单列、按钮落到底部，「使用中」移到卡片左下角。
- 修探活没用自己的指纹：`/admin/accounts/<id>/probe` 以前只传 `openid/access_token/guid/login_type`，探活会回退到全局 `qimei36`，看到的 200 不代表账号自己的指纹可用；现在把账号级指纹一起带上。
- 修日志写两遍：`run.sh` 在 stdout 后面接了日志过滤器并设置 `MARVIS_LOG_EXTERNAL=1`，程序自己又开一份文件，每行会写两次；现在看到这个变量就不再重复打开。
- 流式响应在 EOF 没收到 `[DONE]` 时按 502 处理：以前这种截断会被当成正常结束（`200` + 半截内容），现在判为上游异常、归还并发位，并让客户端知道没完成。

- 一个账号一枚设备指纹：加号（新号入库、旧号重新登录）时后台申请一枚新的 `qimei36` 写进该账号，生成失败或本机没有生成器就静默跳过、回退到 `config.marvis_qimei36`，不影响加号本身；加号后的探活会等指纹就位再发。
- 新增配置 `auto_qimei36`（默认 `true`），关掉就回到「所有账号共用全局指纹」的老行为。
- 新增 `tools/qimei36_gen.py`：不经官方客户端、只用标准库直接向注册接口申请一枚 `qimei36`，支持指定网卡地址、批量取、给账号批量分配（`--assign`），并把「画像 → 结果」记进 `tools/q36_log.tsv`。
- `tools/qimei36_fetch.py` 文档补充：没有官方客户端的环境可以直接用上面这个生成器，有客户端时仍优先从客户端里取真值。

## 0.3.8 — 2026-12-10

- 修 `/v1/messages` 的 token 口径：`input_tokens` 以前直接塞上游「含缓存的总量」，又单列 `cache_read_input_tokens`，按 Anthropic 规范相加的客户端会把输入算成两倍（实测真实 2031，客户端读到 3951）。现在 `input_tokens` 只算新增输入（2031−1920=111），另补 `cache_creation_input_tokens: 0`。
- 流式 `message_start` 的 `input_tokens` 估算分语种：以前一律「字符数 ÷ 2」，英文高估 2.2 倍；现在英文按 4.4 字符/token、中文按 1.5 字/token、JSON 按 3.5 字符/token，实测英文偏差 0.7%、中文 +14.9%。同上，`count_tokens` 一起变准。
- 流式 `message_delta` 额外带上真实 `input_tokens` / `cache_read_input_tokens`（非标准字段，客户端可据此校正首帧估算）。
- 修升级丢模型：以前 `models.json` 已存在就不会再看模板，新版本加的模型永远进不来；现在启动会比对模板指纹，把「你表里没有的」条目增量补进去（同名以你为准，你删过的记进 `_removed` 不再复活），写前备份 `models.json.bak.<时间>`。
- 顺带：改模型描述不再触发合并（指纹只算别名 name 集合）。
- 修 `role: "developer"` 被上游拒：OpenAI 新版用 `developer` 作为 `system` 的新名字，上游不认识，收到就回 400 `code 3000101 invalid parameter`（实测 `ms=0` 秒拒）。现在发之前逐条把 `developer` 降级成 `system`，其余角色与内容不动；命中时日志打一行 `[norm] developer -> system xN`。
- 上游 4xx 不再被包成 502「连接上游失败」：状态码、`code`、`param` 原样透传给客户端（同一个坏请求由 502 变成 `400 {"code":"3000101"}`），排查不用再靠猜。
- 修并发位双重归还：流式请求遇上游 4xx 时，原代码会 `release` 两次，账号并发计数被减成负数；现在改成一进一出（`_rel()` 只生效一次），`ApiError` 透传前也兜底归还。
- `400 shape` 日志补 `roles=` / `content=` / `tools=` / `max_tokens=`（只记形状不记内容），角色、内容类型这类问题一眼可见。
- 客户端同时传 `max_tokens` 与 `max_completion_tokens` 时统一只用前者，后者必定丢弃。

## 0.3.7 — 2026-12-10

- 仓库与发布包都不再带 `models.json`，只放 `models.example.json`；首次启动自动生成，升级不覆盖。想改模型表就改本机那份，不会再被发布包盖掉。
- README 顶部补充「可接入 Magpie」，并加一节接入说明：一键导入链接、`magpie import` 命令、手动填法。

## 0.3.6 — 2026-12-10

**协议面**

- `/v1/models` 增加 `ETag` / `If-None-Match` 304 协商缓存；新增 `/v1/models/<id>` 单模型详情，传别名时响应头回 `X-Marvis-Resolved-From`。
- `/v1` 的错误统一成结构化错误体：OpenAI 形状 `{"error":{message,type,code,param}}`，`/v1/messages*` 用 Anthropic 形状 `{"type":"error","error":{...}}`；500 只回「服务内部错误（request_id=…）」，细节留在日志。
- 未实现的端点（`/v1/embeddings`、`/v1/moderations`、`/v1/completions`、`/v1/audio/*`）返回 501 `not_implemented`，不再 404 让人误以为路径写错。
- 新增 OpenAI Responses 子集：`POST /v1/responses`（文本 / 工具 / 流式）与 `GET /v1/responses/<id>`。

**生图**

- 控制台「图片」页可直接生图：提示词 + 尺寸（默认「随机」，即不写尺寸由上游决定）、在途进度、取消、失败重试、再来一张、批量删除、全屏预览。
- 尺寸留空即随机，任务完成后回填上游实际返回的宽高；`size` 传 `random` / `auto` / `随机` 等价。
- 取消边界：`queued` 撤回不产生调用；`submitted` / `working` 只能本地放弃，用量记「结果未知」。

**运行期**

- 上游 HTTPS 连接复用（按账号分池、最多 3 条空闲、45 秒过期），省掉每次 80–150ms 的握手。
- 分段计时落库：`usage.pick_ms` / `connect_ms`，日志打一行 `[timing]`；`/health` 增加 `upstream_pool`。
- 关掉 Nagle（`Server.disable_nagle_algorithm`）。
- 版本号只认 `VERSION` 文件（`core/version.py`），不再各处写死。
- 模型表改为模板：发布包只带 `models.example.json`，首次启动自动生成 `models.json`，升级不覆盖。

**模型**

- 新增 `hy4`（视觉 + 推理）与 `deepseek-v4-pro`（slot `memory-episode-rewrite`）两个对外模型名，均可传别名。

**安全**

- 删掉 CI 里的真机 `qimei36` 默认值与开发者本机绝对路径，README/第三方声明补齐上游归属。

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
