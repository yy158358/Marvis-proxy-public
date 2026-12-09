# 版本升级维护手册

> 面向"腾讯发新版马维斯客户端之后，反代怎么继续活"这件事。
> 结论先行：**四类依赖，三种能自动修，一种要人工。**
> 相关文档：`14-风控突破-验证报告.md`（uskey 取证全过程）、`18-uskey-票据.md`（票据结构）。

---

## 0. 一句话结论

| 依赖的东西 | 升级后会怎样 | 有工具吗 | 使用者要做什么 |
|---|---|---|---|
| **access_token**（30 天过期） | 过期 401 | ✅ `dev/recon/recon/login_link.py` + `login_exchange.py` | 手机扫码 |
| **bus_info 格式** | 字段可能加/减/改名 | ✅ `maintenance/businfo_watch.bat` | 开客户端聊一句，等 90 秒 |
| **DLL 里的 ctx getter 偏移** | `0x3E230` 变了，ctypes 通道失效 | ✅ `maintenance/relocate_ctx.py` | 跑一条命令 |
| **uskey 加密算法本体** | 腾讯换了算法（理论上） | ❌ 没有 | 人工逆向 |

**四种里只有最后一种是"没办法"。** 前三种都有脚本，任何一种失效都能在几分钟内恢复。

---

## 1. 依赖全景图

先看清楚"一次聊天请求"里，哪些东西是本项目的、哪些是借客户端的：

```
                ┌─────────────────────────────────────────┐
                │  一次 POST /v1/chat/completions          │
                └──────────────────┬──────────────────────┘
                                   │
       ┌───────────────────────────┼────────────────────────────┐
       │                           │                            │
   [账号凭证]                  [设备指纹]                    [请求上下文]
  access_token                 qimei36                        bus_info
  refresh_token                  │                              │
  openid/guid                    │                              │
       │                         │                              │
       │                    ┌────┴────┐                    ┌────┴────┐
       │                    │qimei.dll│                    │ 客户端   │
       │                    │(可选)   │                    │ 内存拼接 │
       │                    └─────────┘                    └─────────┘
       │
       │                         ┌──────────────────────────────┐
       └────────────────────────►│  uskey = f(bus_info)         │
                                 │  beacon_wrapper.dll 本地算    │
                                 └──────────────────────────────┘
```

**关键认知**：反代自己**不产生任何加密材料**。所有指纹/票据都是**调客户端自带的 DLL** 算出来的。
所以"升级会坏"的本质是：**DLL 的接口约定变了**。

---

## 2. 四类依赖，逐个说

### 2.1 access_token —— 30 天过期，扫码重铸

**会怎样**：`/v1/*` 全部 401，日志里是 `token expired` 或 `4100403`。

**为什么**：马维斯的 `access_token` 有效期 30 天（客户端换成 60 天，我们自己用 `login_type=QC` 铸的是 30 天）。

**怎么修**：

```powershell
cd E:\deepseek-work\dsh-marvis-proxy\marvis-proxy

# 第一步：出二维码（会把 URL 打到终端）
py -3 recon\login_link.py

# 第二步：手机扫码，把浏览器跳转后的整条 URL 复制下来
# 第三步：兑换成 token
py -3 recon\login_exchange.py "https://yybadaccess.3g.qq.com/marvis_client_login/marvis_oauth?code=...&state=..."
```

**注意**：
- `login_type=6`（PC 客户端类型）**这个端点不认**，会返回 `-109 RC_PARAMS_INVALID`；
- 要用 `login_type=QC`（QQ 扫码），才能成功 302；
- 铸出来的号**不会自动进池**，要手动加到 `config.json` 的 accounts 里。

**有没有更省事的**：有，用 refresh。见 `dev/recon/recon/probe_refresh3.py`，能拿 refresh_token 续期，不用扫码。

---

### 2.2 bus_info 格式 —— 从客户端内存实时捞

**会怎样**：出票返回正常长度（504），但打上游 403 `4100404`。说明票是"合法格式但内容不对"。

**为什么**：`uskey` 是 `f(bus_info)` 的结果，而 bus_info 是**客户端在运行时自己拼的字符串**：

```
marvisAgentTag=main&marvisConversationID=conv_…&marvisResponseID=resp_…
&marvisScene=memory&model=deepseek-v4-pro-external&nonce=<uuid>&originOpenID=<openid>
```

腾讯如果加一个字段（比如 `&sessionID=...`）或改一个键名（`marvisScene` → `scene`），
我们拼出来的 bus_info 就和客户端不一样了，算出的票自然对不上。

**怎么修**：

```powershell
# 双击运行（会弹 UAC 提权，因为它要读别的进程内存）
maintenance\businfo_watch.bat
```

它会：
1. 提权；
2. 以只读方式扫 `MarvisAgent.exe` 的内存；
3. 找 `marvisAgentTag=` 开头的字符串，**持续 90 秒，每秒一次**；
4. 结果写到：
   - `maintenance\out\businfo_live.txt` ← **你要看的就是这个**（捞到的明文）
   - `maintenance\out\businfo_watch.log` ← 扫描日志
   - `maintenance\out\businfo_watch_raw.txt` ← 原始内存片段（含 700 字节上下文，方便找相邻字段）

**操作要点**：**脚本跑起来之后，立刻去客户端里随便发一句话**。只有客户端真正在发请求的那一瞬间，
bus_info 才会出现在内存里。不聊天是扫不到的。

**捞到之后做什么**：把 `businfo_live.txt` 里的字符串和 `cap/uskey.py` 的 `bus_info()` 函数对比，
看字段有没有变化，改 `bus_info()` 的拼接顺序/字段名即可。

---

### 2.3 DLL 偏移 —— 自动重定位（本文重点）

**会怎样**：`cap/uskey.py` 的 `_load_ctypes()` 返回 False，日志里能看到 `_CTYPES_ERR`，
然后**自动降级到 node 通道**（如果 node 和 `beacon_napi.node` 还在，服务不中断）。

**为什么**：`cap/uskey.py:65` 有一行硬编码：

```python
_CTX_GETTER_RVA = 0x3E230
```

这个 `0x3E230` 是 `beacon_wrapper.dll` 内部"取 BeaconClient 单例指针"函数的 RVA。
DLL 一重新编译，函数位置就变了，这个值就失效。

**为什么必须用这个函数**：`beacon_get_uskey` 的真实签名是

```c
int beacon_get_uskey(void* ctx, void* in, void* out_buf, int out_len)
```

它**不接受 ctx 为 NULL**（rcx 为空直接返回 `-2`）。而 `beacon_init` 是 `void` 或 `int`，
**不把 ctx 返回给我们**。所以只能自己进 DLL 里把这个内部单例抠出来。

**怎么修**：

```powershell
# 只检测，不改文件（先看结果）
py -3 maintenance\relocate_ctx.py

# 检测 + 自动写回 cap/uskey.py
py -3 maintenance\relocate_ctx.py --apply
```

**它怎么找到新偏移**（当前版本 0x3E230 处的反汇编）：

```asm
0x18003E230  sub   rsp, 0x38
0x18003E234  mov   ecx, [rip + 0x322332]      ; TLS index
0x18003E23A  mov   rax, gs:[0x58]             ; ← 关键特征 1：TLS 数组
0x18003E243  mov   edx, 0x10
0x18003E248  mov   rcx, [rax + rcx*8]
0x18003E24C  mov   eax, [rdx + rcx]
0x18003E24F  cmp   [rip + 0x323b0b], eax      ; TLS 块头校验
0x18003E255  jg    0x18003e263
0x18003E257  lea   rax, [rip + 0x314e12]      ; ← 关键特征 2：返回单例地址
0x18003E25E  add   rsp, 0x38
0x18003E262  ret
```

识别逻辑分三步：

1. **静态扫描**：在 `.text` 段里找满足 `gs:[0x58]` → `lea rax,[rip+X]` → `ret`，
   且长度 ≤ 64 字节的薄壳函数；
2. **动态验证**（关键，不能省）：真的 `ctypes` 调用一次，检查
   - 返回指针非空；
   - `[ctx]`（vtable）可读；
   - `[vtable+0x48]` 非空，且 vtable 落在 `beacon_wrapper.dll` / `beacon_sdk.dll` 的映射区间内；
3. **优先当前值**：如果当前硬编码的 RVA 还在候选里且能过验证，直接用它，不折腾。

**为什么动态验证必须有**：当前版本静态扫出 **14 个候选**，指令模式完全一样、
长度 51–56 字节，因为**它们都是 TLS 单例取址函数**，只是取的 TLS index 和校验 magic 不同：

```
0x3E230    len=51   ← ✅ 只有这个能过
0x55620    len=51
0x61082    len=52
0x7C3C0    len=51
0x854E0    len=51
0x9E730    len=51
0xA6A60 / 0xA6C22 / 0xA6CA0
0xABE50 / 0xADF90
0xC6692
0xD02B0
0xD4F72
```

**只靠静态模式会猜错 13 次。** 动态验证把这 13 个全部排除。

**退出码含义**：

| 退出码 | 含义 | 怎么办 |
|---|---|---|
| 0 | 找到（并且如指定已写回） | 完事 |
| 1 | 一个候选都没扫到 | 腾讯改了单例实现方式，要人工看 `beacon_get_uskey` 开头 |
| 2 | 静态有候选但全部验证失败 | 模式对上了但都是别的单例，同样要人工 |
| 3 | 环境问题（缺 capstone / 找不到 DLL / 非 Windows） | 装 capstone 或检查客户端安装路径 |

**改完之后**：`_CTX_GETTER_RVA` 是**模块级常量**，改动必须**重启 serve.py** 才生效。

---

### 2.4 uskey 算法本体 —— 没有自动化办法

**会怎样**：DLL 还在、偏移也对，但算出的票上游不认。

**为什么**：腾讯改了加密算法（比如从 AES 换成 SM4，或改了密钥派生）。

**能做什么**：只有人工逆向。当前已知的信息（`riskcontrol/out/uskey_anatomy.md`）：

- 票据 376 字节；
- `[0x00–0x05]` 固定 `0ac0d50c2111`；
- `[0x06–0x17]` 共 18 字节，由 bus_info 派生且恒定；
- `[0x18–0x177]` 共 352 字节密文段，每个 16 字节块熵 15–16；
- 同输入两次出票**前 24 字节相同、后 352 字节不同** → 带随机量（IV/nonce）；
- 函数里有 `mov [rsp+0x50], 36` → **36 = qimei36 长度**，说明 qimei 参与构造；
- DLL 里高熵 32 字节块 **63830 个** → 是完整密码学实现，不是"几十行 + 一个密钥"。

**现实评估**：完整还原等于把一整个密码学库翻译成 Python，数周量级，成功率低-中。

**所以这一条的现实应对是"不改算法，只保接口"** —— 也就是为什么 2.1/2.2/2.3 都做了脚本：
只要 DLL 还在，就先继续调它。

---

## 3. 升级后的标准处置流程

腾讯发新版客户端之后，按这个顺序走：

```
① 先看服务还活不活
   curl http://127.0.0.1:8088/health
   → 如果 models 为 0 或 accounts 全 invalid，是账号问题 → 走 2.1

② 发一条测试请求
   curl -X POST http://127.0.0.1:8088/v1/chat/completions -H "Authorization: Bearer <key>" \
        -d '{"model":"deepseek-v4-1-flash-261017","messages":[{"role":"user","content":"hi"}]}'

   200  → 什么都没坏，收工
   401  → access_token 过期 → 2.1
   403 4100404 → 票不对，进 ③

③ 判断是哪一层坏了
   py -3 -c "from cap import uskey; print(uskey.status()); print(uskey._CTYPES_ERR)"

   backend == ''  → DLL 没加载起来，进 ④
   backend == 'ctypes' 但还是 403  → bus_info 变了 → 2.2

④ 重定位 DLL 偏移
   py -3 maintenance\relocate_ctx.py
   退出码 0 → 加 --apply → 重启 serve.py → 回到 ②
   退出码 1/2 → 人工逆向（2.4）
```

---

## 4. 各脚本速查

| 脚本 | 用途 | 会改文件吗 | 需要提权 |
|---|---|---|---|
| `recon\login_link.py` | 生成扫码链接 | 写 `out/` | 否 |
| `recon\login_exchange.py` | 用回调 URL 换 token | 写 `data/` | 否 |
| `recon\probe_refresh3.py` | 用 refresh_token 续期 | 写 `data/` | 否 |
| `maintenance\businfo_watch.bat` | 实时捞 bus_info 明文 | 写 `out/` | **是**（读别的进程内存） |
| `maintenance\relocate_ctx.py` | 重定位 ctx getter RVA | `--apply` 才改 `cap/uskey.py` | 否 |
| `maintenance\relocate_ctx.py --all` | 列出全部静态候选（调试） | 否 | 否 |
| `riskcontrol\memscan.py` | businfo_watch 底层实现 | 否 | 是 |
| `riskcontrol\uskey_sig.py` | 验证 get_uskey 签名（历史） | 否 | 否 |
| `riskcontrol\disasm_uskey.py` | 反汇编 get_uskey（历史） | 写 `out/` | 否 |
| `riskcontrol\dll_origin.py` | 查 DLL 签名/版本 | 否 | 否 |

---

## 5. 三种降级路径

`cap/uskey.py` 的出票优先级：

```
ctypes（直接调 DLL，22 ms/次）
   ↓ 失败（偏移错了 / DLL 不在 / 非 Windows）
node 子进程（beacon_napi.node）
   ↓ 失败（node 不在 / .node ABI 不匹配）
返回 "" → 调用方退回随机 uskey → 上游 403
```

**这意味着**：

- 客户端升级导致偏移失效 → **服务不会挂**，只是降级到 node，多一层 Node 依赖；
- 只有 `native/` 目录整体消失才会彻底没票；
- 手机端（Android）**必然走第三条**（返回空），因为 x86-64 PE 加载不了。

---

## 6. 已知限制

1. **`relocate_ctx.py` 只认当前这一种单例模式**。腾讯如果改成 `std::call_once` 或
   `__declspec(thread)`，扫描会 0 命中，需要人工重写扫描逻辑。
2. **`businfo_watch.bat` 只在 `marvisAgentTag=` 这个 key 上找**。如果腾讯改了字段名，
   要改 `--watch-key` 参数（见 `maintenance/businfo_watch.bat:22`）。
3. **`relocate_ctx.py --apply` 会覆盖 `cap/uskey.py`**，但会先存一份 `.bak-relocate`
   备份（只在没有备份时创建，所以多次运行只会保留第一次的原始版本）。
4. **所有投递都依赖客户端已安装**。没装客户端 = 没有 DLL = 没有票。这一点没有绕过方案。
5. **`beacon_wrapper.dll` 的 PE 时间戳被 /Brepro 抹过**（`0x00088664`，低 16 位恰好是
   x64 machine 值 `0x8664`），说明腾讯对这些组件有反分析意图。未来加壳/混淆不是不可能。

---

## 7. 相关文档

| 文档 | 内容 |
|---|---|
| `01-大纲-v1.md` | 项目定位 |
| `02-架构选型.md` | 整体设计 |
| `03-执行方案.md` | 落地过程 |
| `10-搬到PC怎么跑.md` | 部署 |
| `14-风控突破-验证报告.md` | 4100404 的全过程（E1–E10 实验账本） |
| `18-uskey-票据.md` | 票据结构、ctypes 通道原理 |
| `maintenance/README.md` | **本文档** |
