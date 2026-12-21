<p align="center">
  <img src="icon.svg" width="128" height="128" alt="Origin Bridge">
</p>

<h1 align="center">Origin Bridge</h1>

<p align="center">
  <b>中文说明</b> · <a href="README.en.md">English</a>
</p>

<p align="center">
  用自然语言驱动<b>本机</b> Origin / OriginPro：<br>
  丢给它一个 <code>.dat</code> / <code>.csv</code> / Excel / 电化学工作站 <code>.bin</code>，<br>
  拿回一张发表级图片和一个<b>能在 Origin 里继续编辑</b>的 <code>.opju</code> 工程。
</p>

<p align="center">
  <sub>29 个工具 · <b>1060 项随包检查全部实测通过</b> · 数据不出本机 · 支持工作站 <code>.txt</code> / <code>.bin</code></sub>
</p>

<p align="center">
  <a href="#安装"><img alt="platform" src="https://img.shields.io/badge/platform-Windows%20%2B%20Origin%202021%2B-blue"></a>
  <img alt="tests" src="https://img.shields.io/badge/tests-1060%2F1060%20passing-brightgreen">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-lightgrey">
  <a href="https://github.com/angelky7/dsh-origin-bridge/actions/workflows/offline-checks.yml"><img alt="offline checks" src="https://github.com/angelky7/dsh-origin-bridge/actions/workflows/offline-checks.yml/badge.svg"></a>
</p>

<p align="center">
  <img src="docs/preview.png" width="640" alt="两条曲线、轴标题齐全的 Origin 成图">
</p>

> 上图由 `scripts/make_preview.py` 生成：导入 → 画两条曲线 → 配色与符号 → 关掉图例 → 导出 PNG，全部走本插件自己的引擎调用，轴标题与图例可见性都读回校验后才导出。数据是 `sample.dat` 的合成序列，不含任何真实实验数据。

### 组合图与新增图型

<table>
<tr>
<td width="50%"><img src="docs/shot-composite-dual.png" alt="双 Y 轴：左轴衰减曲线，右轴残差散点"></td>
<td width="50%"><img src="docs/shot-composite-box.png" alt="箱线图：一列数据一个箱，X 轴是分类轴"></td>
</tr>
<tr>
<td align="center"><b>双 Y 轴</b><br/>左轴 0–100、右轴 −2–2，两条曲线各自独立成层</td>
<td align="center"><b>箱线图</b><br/>Q1/中位/Q3 与须线，X 轴为分类轴</td>
</tr>
<tr>
<td colspan="2"><img src="docs/shot-composite-hbar.png" alt="横向柱：条长等于数值"></td>
</tr>
<tr>
<td colspan="2" align="center"><b>横向柱</b>（0.4.27 新增）<br/>条长等于数值；数据被转置到页面，类别在 Y 轴</td>
</tr>
</table>

这三张由 `scripts/make_composites.py` 生成，同样是真实 Origin 导出：每张导出前都断言层数与该层曲线数（双 Y 轴要求 `[1, 1]`），不对齐就不落盘，导出后也没有任何图像编辑。数据是闭式合成的，不含真实实验数据。

**已知限制**：横向柱（以及所有被 Origin 转置到页面的图）的轴标题画在层外、紧贴页面边界，默认页面边距下会被裁掉一角。实测 2026-12-21：把层缩进去（origin_layer_place）也救不了，因为越出页面的是**标题本身**，不是层。所以这张图不带标题，并把它写在这里而不是藏起来。

---

## 这份代码的目标

不是"功能最多的 Origin MCP"，而是在真实实验数据上**可以被信任**的那一个。所有取舍都服从这五条：

1. **整条链路走完。** 导入 → 分析 → 成图 → 样式 → 导出 → 可编辑工程，每一环都要能在真实工作站文件上跑通，而不是只跑通合成样例。
2. **不谎报成功。** 写操作要么读回证据，要么明确失败/降级；`unknown` 就说 `unknown`，绝不把"请求发出去了"当成"事情做成了"。
3. **生命周期 fail-closed。** 会话锁、实例归属、退出、超时：拿不准就拒绝或如实报告，不猜、不静默重试写操作、不杀归属不明的进程。
4. **不碰用户的东西。** 有窗口的 Origin 永远不动；只读文件不覆盖；测试数据与提示词不上传、不进包。
5. **数字可复跑。** README 里的覆盖数字由 `check_claims.py` 对账；随包附 **1060 项**离线/边界检查，任何人都能复跑。

**明确的非目标**：工具数量竞赛、云端渲染、改写 Origin 本身。单 COM worker 是当前的有意选择——除非实测证明它隔离不了，否则不引入多 worker 的复杂度。

**取消语义（0.4.18）**：MCP 的 `notifications/cancelled` 会立即生效——排队中尚未开始的任务直接跳过并以 JSON-RPC `-32800` 答复；已经在 Origin 里执行的调用无法停止，会如实报 `executed:"unknown"`，并在 worker 空闲前拒绝新任务。

**COM 释放（0.4.19，实测）**：重置时先清句柄表，再在 COM worker 上 `gc.collect()`，并读取 originpro 自己的包装器计数 `_OBJS_COUNT`。真机 import + 两图产生 **3 个包装器，重置后归零**，且收集线程就是附着所在的 worker——包装器的 `__del__` 及其持有的 SWIG 对象在同一条线程上释放。`po.Detach()` 只在解释器退出时触发，不在这条路径上。

**读回证据（0.4.20）**：`export` / `export_all` / `origin_save_project` / 矩阵与预设出图四个落盘入口，以前把"文件存在"当成"这次写成功了"。同名重出一张图、或 Save-As 到一个用过的名字时，那个文件在 Origin 动手之前就已经存在，于是旧图被当成新结果交出（实测：`save_fig` 桩返回 True 却一个字节不写，`export` 回了 ok + 旧文件的字节数与尺寸，`export_all` 回了 `proof_level:"verified"`）。现在四个入口共用一份证据：写之前记下 `(mtime_ns, size)` 与调用时刻，写完必须证明文件**变过**且是**这次**变的——旧文件与比本次调用更早的 `#` 编号候选都不再被采信、也不再被改名，拿不出证据就报 `export_unverified` / `save_unverified`，而不是报成功。

## 为什么是它

市面上把 Origin 接进聊天的尝试，要么要求把数据上传到云端，要么是个 200 行的玩具。Origin Bridge 反着来：

- **数据不出本机。** 没有 API key、没有云端组件，dsh 拉起一个本地 Python 进程，通过 OriginLab 官方的 [`originpro`](https://pypi.org/project/originpro/) 驱动你机器上的 Origin。
- **每一步都有证据。** Origin 的 X-Function 普遍"返回成功但什么都没发生"。这里画图后读回轴范围与数据跨度比对，导出后校验文件存在/体积/文件头魔数，样式逐项读回——读不回的进 `failed` 列表，不会假装成功。
- **不是 74 个工具，是 29 个。** 每个都有实测用途，工具描述里写着实测限制，模型不会踩坑。
- **1060 项随包检查，不是自称。** 九个离线套件（asciiio 150、binio 26、lifecycle 147、paths 62、json 63、readfile 12、labtalk 47、evidence 180、sheet 75）加三个真机套件（smoke 136、edge 102、fidelity 60）**随包发布，你可以直接复跑**，本文里每一个数字都由 `check_claims.py` 重新跑一遍再对账。这一版的数字全部来自实际运行：离线 762 项在**没有 Origin** 的解释器上跑，smoke 与 edge 在装好的 OriginPro 2024 + originpro 1.1.15 上跑（**136/136、102/102、60/60**，其中 edge 里"随包启动器能拉起 server"这一条在 0.4.19 的机器上是红的）。另有开发侧资产一套 **1139 例全链路题库**（`cases/` + `run_cases.py`，含提示词与模拟数据，不随包分发）——它最后一次全绿是 0.4.19 那一轮；**本版没有复跑它**，因为它在仓库之外，本版所有新增回归都落在上面那两个随包套件里。originpro 的十几个文档陷阱全部记录在案并绕开。

## 它能做什么

| 你说 | 它做 |
|---|---|
| "把 `D:\data\spectrum.dat` 画成散点连线，X 轴 Time (s)，导出到 `D:\out`" | `origin_figure`：导入 → 画图 → 轴标题 → PNG + .opju |
| "这两个文件画在一张图上，双 Y 轴" | `origin_layer`（右 Y 轴）+ `origin_plot`（往指定层画） |
| "给这条谱图加个图例，放右上角" | `origin_legend`（文字/位置/可见性全部读回） |
| "这组 EIS 数据拟合一下" | `origin_fit`（gauss / lorentz / voigt / expdec1… 预设，参数可固定） |
| "这是 CHI 工作站导出的 cv.bin" | `origin_import` 直接读二进制，电势轴按头部方法参数重建 |
| "这是工作站导出的 txt，前面一大段参数" | `origin_import` 自动跳过参数头，紧贴数据的那行（`Potential/V, Current/A`）当表头，单位拆到列的 Units 里，参数进 `metadata` |
| "做一张 XPS 图" | `origin_chart_render`（40 个科研预设：轴标题/图类型/建议拟合） |
| "热力图显示这个矩阵" | `origin_matrix`（heat_map / cmap / mesh / contline，Origin 自带图模） |
| "把这个工程里 Book1 的数据导成 CSV 给我" | `origin_read_sheet`（读回每列 + 整表写 csv 并回读核对；Origin 自带的 expASC 走不通，见下文） |
| "我刚写进去的那列，到底在不在？" | `origin_read_sheet`（列类型/有效行数/前几行值，缺值为 null） |

数据源支持：`.dat` `.csv` `.txt` `.tsv`（`origin_read_file` 只读这些文本类；`.xls/.xlsx/.wks` 会明确报 `unsupported_file_type` 让你改用 `origin_import`。自动嗅探分隔符；编码覆盖 UTF-8 / GBK / **UTF-16（有无 BOM 都行）** / cp1252；多行表头、Fortran 指数、`NA`/`-`；还有 `<0.001` 检出限、`2.5±0.1`、`25 mV`、`1,234.5`、`(500)`、`2.5*` 这类被装饰过的数值——每解一种都会在 `warnings` 里写清代入了什么）、`.xls` `.xlsx`、电化学工作站（CH Instruments 等）导出的 `.txt`（几十行仪器说明自动收进 `metadata`，不会把首行日期当成列名），以及头部为 `80 F2 1B 00` 的电化学工作站二进制 `.bin`。

## 安装

要求：Windows、Origin/OriginPro **2021 或更高**（`originpro` 的硬性下限，实测 2018 不可用）、Python 3.10+。

### 方式 A：用 `dsh plugin` 从 npm 装（推荐）

```bash
dsh plugin --profile desktop add dsh-origin-bridge
```

> 只多装 **1 个包**（隔离 profile 实测 pnpm `Packages: +1`，620ms）。宿主自带的 `@deepseek-ai/dsh-mcp-client` 声明成**可选 peer**，不会在插件目录里再塞一份 loader 副本。

> 装的时候报 `ERR_PNPM_NO_MATCHING_VERSION`、提示 "latest release is 0.4.x"：那是**镜像滞后**，不是包没发出去。dsh 安装完全沿用你本机的 npm 配置（`npm config get registry` 看一眼），实测 0.4.5 发布 2.5 小时后 `registry.npmmirror.com` 上仍只有 0.4.4。两种解法都验证过：
> ```bash
> # 1) 显式走官方源（这个参数会透传给 pnpm；24 小时新鲜度门禁会自己写进 minimumReleaseAgeExclude）
> dsh plugin --profile desktop add dsh-origin-bridge --registry=https://registry.npmjs.org/
> # 2) 离线包，完全不经过 registry
> dsh plugin --profile desktop add file:C:\path\to\dsh-origin-bridge
> ```

```bash
dsh plugin --profile desktop add dsh-origin-bridge
```

> 旧账号下的转发壳 `@caob23/dsh-origin-bridge` 已弃用（deprecated），请直接安装上面的正式包。

本包是 bundle 包（`package.json` 的 `dsh.bundle.patch` 指向根目录的 `cordis.patch.yml`），`dsh plugin` 装完会自动把它加进 profile 的 `dsh.profile.bundles`，**重启 dsh 即加载**，不用再手写补丁。`dsh plugin` 转发给 pnpm，所以 pnpm 要在 PATH 上。

**npm 只管分发，不管你的 Python 环境**——Origin 依赖必须自己装进 dsh 实际使用的那个解释器：

```powershell
pip install originpro numpy        # 国内网络慢就加 -i https://pypi.tuna.tsinghua.edu.cn/simple
```

> **前置缺了会怎样，两种情况不一样**（2026-10-19 实测，别猜）：
> - **解释器在、`originpro` 不在**：29 个工具**照常注册**，每一次调用都返回 `code=missing_originpro` 和原因（`No module named 'originpro'`），`isError: true`——看得见、知道修什么。
> - **PATH 上没有 `python`**（补丁默认命令就是 `python`）：桥进程起不来，`failOnStartupError: false` 保证 dsh 照常启动，代价是那一轮**工具完全不注册**、也没有报错。这时先设 `ORIGIN_BRIDGE_PYTHON`。
>
> Origin 没开**不影响**注册：COM 连接是第一次工具调用时才建立的。
>
> **PATH 上的 `python` 可能是商店别名**（0 字节的 App Execution Alias，一跑就 9009，把真正的解释器挡在后面）。装完先跑一次自检：
> ```powershell
> node "$env:USERPROFILE\.dsh\profiles\desktop\node_modules\dsh-origin-bridge\bin\origin-bridge.mjs" --check
> ```
> 它会打印选中的解释器、`server.py` 是否可读、`numpy` / `originpro` 能不能导入（缺 `originpro` 只告警——工具照常注册，每次调用报 `missing_originpro`）。选错了解释器就 `setx ORIGIN_BRIDGE_PYTHON "<真解释器>"`，再彻底重启 dsh。

包内补丁的默认取值是 `python`（PATH 上那个）和 `profiles/desktop`。依赖装在 venv 里、或者你用的是别的 profile，就设这两个用户环境变量（设完要重开终端、再彻底重启 dsh）：

```powershell
setx ORIGIN_BRIDGE_PYTHON "C:\path\to\.venv\Scripts\python.exe"
setx ORIGIN_BRIDGE_HOME   "$env:USERPROFILE\.dsh\profiles\web\node_modules\dsh-origin-bridge"
```

装完自检（路径按你的 profile 名改）：

```powershell
Test-Path "$env:USERPROFILE\.dsh\profiles\desktop\node_modules\dsh-origin-bridge\server.py"
python check_patch.py "C:\Users\<你>\.dsh\profiles\desktop\cordis.patch.yml"
```

`check_patch.py` 是随包发布的小工具（只依赖 PyYAML）：它核对补丁里两个 insert 都在、并且 `server.py` 的路径来自宿主 `ctx.get('profileContext').dir`。**这一条很重要**：≤0.4.21 的补丁把 `profiles/desktop` 写死了，装进 `web` 或自定义 profile 时 python 打不开 server.py，`failOnStartupError: false` 又把这个错误降级成界面看不到的一行日志，结果是 dsh 正常启动、**一个 origin 工具都没有**，而插件卡片还写着"已安装"。现在换成宿主给的目录，任何 profile 都对。

彻底退出 dsh 再打开，新会话里说"列出 origin 开头的工具"，应看到 29 个 `mcp__origin_bridge__origin_*`。卸载：

```bash
dsh plugin --profile desktop remove dsh-origin-bridge
```

> `failOnStartupError: false` 是刻意的：Origin 没开或有模态框卡住 COM 时，只让工具这一轮不注册，不把 dsh 一起拖崩。

### 方式 B：本地 clone（要跑测试或改代码时）

```powershell
cd C:\path\to\dsh-origin-bridge
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt      # 国内网络慢就加 -i https://pypi.tuna.tsinghua.edu.cn/simple
```

先确认能独立跑通（会自己拉起 Origin）：

```powershell
.\.venv\Scripts\python.exe smoke_test.py              # 136 项，看到 ALL GOOD 才算过
.\.venv\Scripts\python.exe edge_checks.py             # 102 项边界
.\.venv\Scripts\python.exe fidelity_check.py           # 60 项，数值保真：源文件 → 工作表 → CSV 全程逐值比对
.\.venv\Scripts\python.exe test_asciiio.py            # 150 项，不需要 Origin
.\.venv\Scripts\python.exe test_binio.py              # 26 项，不需要 Origin；有真实 .bin 时会跟厂商 .txt 逐点对账
.\.venv\Scripts\python.exe test_lifecycle.py          # 147 项，不需要 Origin：实例分类/归属回收/掉线重连/超时取消/退出核实/会话锁的安全边界
.\.venv\Scripts\python.exe test_evidence.py           # 180 项，不需要 Origin：读回证据（旧文件不算证据）/改名候选的新鲜度/close_pages 空名单/探测失败时不认领实例
.\.venv\Scripts\python.exe test_paths.py              # 62 项，不需要 Origin：导出/保存目标路径的规范化与拒绝
.\.venv\Scripts\python.exe test_json_safety.py        # 63 项，不需要 Origin：返回值必须是严格 JSON，工具载荷自己的 JSON 也要严格
.\.venv\Scripts\python.exe test_readfile.py        # 12 项，不需要 Origin：read_file 的 sample 与二进制表格拒绝
.\.venv\Scripts\python.exe test_sheet.py              # 75 项，不需要 Origin：读回工作表 + 写出去的数据文件回读核对
.\.venv\Scripts\python.exe test_labtalk_guard.py    # 47 项，不需要 Origin：LabTalk 黑名单匹配
.\.venv\Scripts\python.exe check_patch.py             # 校验 cordis.patch.yml（两个 insert 都在、profile 路径来自宿主）
```

> `requirements.txt` 里除 `originpro` / `numpy` 还带 `pyyaml`：安装器要拿它校验写进 profile 的 YAML。少了它安装器只能降级成"没校验"并警告，所以别删。
>
> 想让**官方 MCP SDK**（而不是这里的裸 JSON-RPC 客户端）验证一遍：`pip install "mcp>=1.0"` 再 `python client_check.py`。它不在 requirements 里是有意的（桥本身不依赖 SDK）；没装时会给出可读的安装提示而不是 traceback。

上面这 1060 项随包发布，你可以自己复跑。那 **1139 例全链路题库是开发侧资产**（`cases/` + `run_cases.py`），跑的是真实 stdio 服务器 + 本机 Origin，用它的提示词和你的原始数据都不适合公开，所以没有进仓库、也没有进 npm 包；它的最后一次全绿是 0.4.19 那轮，此后没有再复跑过它（不在本仓库里）。这一版的所有数字都是上面那两组套件的实际运行结果。

### 不是 dsh，是别的 MCP 客户端

npm 装完会生成 `origin-bridge` 这个可执行入口（`bin/origin-bridge.mjs`），stdio 直连，配置里把 `command` 指向它或指向 `node_modules/dsh-origin-bridge/bin/origin-bridge.mjs`，`serverName` 保持 `origin_bridge` 即可，工具名仍是 `mcp__origin_bridge__origin_*`。

## 挂进 dsh（只针对方式 B）

走方式 A 的话这一段可以整个跳过——`dsh plugin` 已经替你写好了。下面是本地 clone 时的两种接法。

自动（推荐，会先备份再写入）：

```powershell
powershell -ExecutionPolicy Bypass -File .\install_dsh.ps1 -Profile desktop
```

手动：编辑 `C:\Users\<你>\.dsh\profiles\desktop\cordis.patch.yml`（**先备份**），在文件**末尾**追加：

```yaml
- insert:
    - id: mcp-origin-bridge
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: origin_bridge
        transport: stdio
        command: 'C:\path\to\dsh-origin-bridge\.venv\Scripts\python.exe'
        args: ['-u', '-X', 'utf8', 'C:\path\to\dsh-origin-bridge\server.py']
        env:
          PYTHONIOENCODING: utf-8
          PYTHONUNBUFFERED: '1'
        failOnStartupError: false
        toolCallTimeoutMs: 180000
```

然后**彻底退出 dsh 再打开**（配置只在启动时读一次）。新会话里说"列出 origin 开头的工具"应能看到 29 个 `mcp__origin_bridge__origin_*`。

> 三个必须对的点，都是踩过的坑：
> 1. **必须以 `- insert:` 开头。** 直接写 `- id: 新名字` 是"覆盖下层已存在条目"的语法，对全新 id 会被 dsh **静默忽略**——症状就是改了配置、重启了、什么都没发生。
> 2. `name:` 那行必须是 `@deepseek-ai/dsh-mcp-client`（dsh 的 app 包里自带这个 loader），少了它条目不会被任何加载器接管。
> 3. `serverName` 只能是标识符：工具名是 `mcp__<serverName>__<tool>`，写成 `origin-plot` 这种带连字符的名字会得到没法寻址的工具。
>
> `failOnStartupError: false` 别省：Origin 没装或卡在弹窗时，它保证 dsh 照常启动，只是那一次不注册工具。

不想用 `install_dsh.ps1` 也不用 npm 的话，可以把整个目录拷进 `<DSH_HOME>\profiles\<profile>\node_modules\dsh-origin-bridge\`，仓库自带的 `cordis.patch.yml` 就是 bundle 层补丁——但这只是方式 A 的手动等价物，路径与解释器仍靠 `ORIGIN_BRIDGE_HOME` / `ORIGIN_BRIDGE_PYTHON` 指定，正常情况请直接走方式 A。卡片图标与显示名来自 `icon.svg` 和 `locale/en.json`、`locale/zh.json`。

## 工具（29 个）

| 工具 | 用途 |
|---|---|
| `origin_status` | 连接检查、Origin 版本、已开页面。**动手前先调它** |
| `origin_read_file` | 只解析文件不碰 Origin：编码、分隔符、表头行、每列长名/单位/有效行数、**前 3 个原始值（`sample`，缺值为 null，用来抽查没串列）**；`.xls/.xlsx/.wks` 明确拒绝并让你改用 `origin_import`；`.bin` 走另一条路线给出技术/点数/方法参数/轴来源 |
| `origin_import` | 导入 `.dat/.csv/.txt/.tsv/.xls/.xlsx/.wks` 和工作站二进制 `.bin`，返回 `ws-N` 句柄和列清单。多工作表的 Excel 用 `sheet="名字"` 选（Origin 只认名字，数字序号会得到 0 行；给错名字报 `sheet_not_found` 并列出实际的工作表）。前导零编号列按文本导入保住 `007` |
| `origin_read_sheet` | **import 的反向**：把工作表里的数据读回来——长名/单位/显示格式/列类型（numeric、text、mixed、empty、**code**）/有效行数，加前 `rows` 行（1–200）的值（缺值为 null）；给 `path` 就把整张表写成 csv/tsv/txt 并**回读核对**（表头、行数、每行格数、抽查格子），返回字节数与 sha256。`dates="iso"` 时把日期列的序列号换算成 ISO 文本（只对 D 标签是日期格式的列、原始值留在 `sample_raw`）。`worksheet` 也接受**名字**：`Book1` / `Sheet1` / `Book1/Sheet1` / `[Book1]Sheet1`，所以 `origin_open` 打开的工程里的数据现在读得出来 |
| `origin_write` | 内联数据建表：窄表 `columns={列名:[值…]}`，宽表 `headers`+`rows`（一次写完） |
| `origin_formula` | 给列设计算公式（Fx）做派生列：设完公式**重算一次**再读回行数与首末值（`recalculated`），并给 `previous_formula`。实测边界：Origin 不会在源列被外部修改后自动重算，之后要自己 `origin_labtalk("run -p au;")` |
| `origin_plot` | 单条或**多条**曲线；`template` 走 Origin 自带图模；`graph`+`layer` 往指定层画。`plot_type` 支持 `line`/`scatter`/`line_symbol`/`column`，以及 0.4.27 起实测可画的 `box`（箱线，X 轴是分类轴，分位数用 Origin 自己的算法）、`horizontal_bar`（横向柱）、`scatter_arrow`（每个点一个**固定朝右的装饰箭头**，不是矢量/相邻点差值）；后三种只能单序列调用 |
| `origin_layer` | 加层（右 Y 轴、上下多面板），返回 Origin 给这层起的名字作为证据 |
| `origin_layer_place` | 把**已有**的一层移到页面指定矩形 `position=[left,bottom,right,top]`（百分比）。上下多面板时必须挪开第 0 层，否则两层叠在一起。层矩形是 `left/width/top/height`，不是 `x.from/x.to`（那是坐标轴范围）——读回这四个、核对坐标轴未变、曲线数未减，三者都对才 verified |
| `origin_legend` | 图例：按列长名自动生成或写死，13 个位置，文字/可见性/坐标都读回。自动生成那一路按"行数 == 本层曲线数"验收，不是"命令没报错就算成功" |
| `origin_style` | 轴标题、**对数轴**、范围与步长、逐曲线颜色/线宽/符号形状/大小/填充/透明度，**每项读回验证** |
| `origin_annotate` | 图上文字标注与参考线（数据坐标） |
| `origin_matrix` | 网格数据 → 矩阵 → **热力图 / 等高线 / 3D 彩色映射面**（模板驱动） |
| `origin_fit` | `linear`（标准版可用）；预设 `gauss/lorentz/voigt/expdec1/expdec2/sine/power/logistic/boltzmann/doseresp/cubic`；或 `nlfitsing`+`func`。`fixed/starts/bounds` 逐项**回读验证**（`constraints` 统一 `{param, action, ok, readback, why}`）；未收敛（`fitstatus<0` 或迭代撞上限）报 `converged:false` + warnings，不当成功；`make_report` 真的产报告页并回 `report_pages`；非线性结果带参数误差与派生量 |
| `origin_chart_presets` | 40 个科研图表预设（XPS/XRD/UV-Vis/荧光/循环伏安/Arrhenius…） |
| `origin_chart_preset` | 单个预设的完整约定：要哪些列、默认轴标题、建议拟合、轴向提示 |
| `origin_chart_check` | 拿数据列名对预设做 dry-run，不碰 Origin |
| `origin_chart_render` | 按预设一步出图（轴标题/图类型/图例/图片/opju） |
| `origin_export` | 出图，带文件存在/体积/文件头校验，PNG 还回读宽高；`all_graphs=true` 一次把工程里所有图页导出到目录（逐页验证，单页失败不拖累其余） |
| `origin_view` | 把图渲染成小图以 **MCP image content 回传给模型自己看** |
| `origin_save_project` | 存 `.opju`（可编辑工程，不是截图） |
| `origin_open` | 打开已有工程 |
| `origin_inspect` | 读回页面/图层/曲线数与已分配句柄——**改图前先看它，别猜索引**。每个工作簿还带 `books` 摘要：每张工作表的行数，以及每列的列名/单位/**类型**（numeric、text、mixed、empty、code）与有效值个数，所以"哪本书里有我的数、那列是数字还是文字"不用再逐表 `origin_read_sheet`（实测 65 个句柄时 106 ms） |
| `origin_close_pages` | 清理攒下来的页面（长会话里这是"无效指针"的根因），支持 dry_run |
| `origin_labtalk` | 逃生舱：原始 LabTalk + 强制读回 |
| `origin_exit` | 关 Origin，可选先存盘；默认只退本桥启动的实例，连上的是用户自己开的 Origin 时报 `foreign_instance`，确认要关用 `force:true` |
| `origin_instances` | 清点机器上的 Origin 实例：后台无窗口（客户端退出后的残留）vs 前台有窗口（可能是用户自己的项目），并标出哪些是本进程起的 |
| `origin_reclaim` | 回收残留实例：默认**只关本桥能证明是自己启动的**（本会话记录，或上次运行留下的 pid+启动时间记录），且只关没有窗口的；归属不明的无窗口实例只在 `unowned` 里报告，确认可用 `include_orphans:true` 才关；有窗口的一律不动。强杀后会核实进程确实退出，没退报 `stuck`。`close_background:false` 只看不动手 |
| `origin_figure` | 主路径：导入→画图→轴标题→图例→图片+opju 一次完成 |

## 工作站 `.bin` 是怎么回事

那种头部以 `80 F2 1B 00` 开头、写着 `Cyclic Voltammetry` / `A.C. Impedance` / `Amperometric i-t Curve` 的文件（CHI660E 一类工作站导出），尾部是**一个** float32 数组 = 测量通道（电流 A），**电势轴不在文件里**。

Origin Bridge 的做法：

1. 从头部"数据起点前 600 字节"的参数块读 Init/High/Low E、步长、段数；
2. 按"正向起步的三角波"重建电势轴，**重建点数必须与文件点数完全相等**才采信，否则退回 `axis=none` 并说明原因，绝不拿错的 X 轴画图；
3. i-t / CA / CP 的时间轴直接由采样间隔展开；EIS 的频率表是另一套参数，明说拿不到，不猜。

这条重建规则对着厂商自己导出的 `.txt` 逐点核过：5 个文件、每个 600 点，电势和电流 **0 处不符**。

## 设计取舍

**为什么不用 `mcp` SDK 的 stdio 传输。** SDK 建的是 asyncio `ProactorEventLoop`，其 self-pipe 在 Windows 上回落到 `socketpair()`（127.0.0.1 listen+connect+accept）。防火墙拦回环 accept 的机器上这一步永久阻塞 → initialize 永不返回 → 客户端等满 60 秒超时。`server.py` 用同步换行分隔 JSON-RPC，握手毫秒级，零事件循环依赖。

**宿主注入的包走 peerDependencies，不走 dependencies。** 以前 `@deepseek-ai/dsh-mcp-client` 写在 `dependencies` 里，`>=0.1.0-rc.1` 这个范围在 pnpm/npm 的默认语义下**够不到** 0.2.0-rc.2 这种新预发布（同元组才允许比预发布），于是安装器只会去挑 0.1.0-rc.8 那份老 loader：隔离 profile 实测旧形状 `Packages: +101` 并落下 `@deepseek-ai/dsh-mcp-client@0.1.0-rc.8`，新形状 `Packages: +1`、`@deepseek-ai` 目录为空。范围写成 `0.2.0-rc.2 || >=0.1.0-rc.1 <1` 是必要的——宿主门禁读 peer 时带 `includePrerelease`（拿运行中的宿主版本比），pnpm 读同一个字符串时不带，只有这种"精确 + 宽松"的并集两边都满足；改成单一 `>=0.1.0-rc.1` 会在安装器侧退回过期版本。`peerDependenciesMeta.optional: true` 则是让 npm 7+ 连自动装 peer 都不做。**别把它"简化"回 dependencies。**

**为什么返回句柄而不是 Origin 引用字符串。** `[Book1]Sheet1!` 这类引用对大小写、空格、活动页状态都敏感，写错了不报错只静默失败。引擎内部持有真实对象，把 `ws-1` / `gr-2` 交给模型原样传回。

**为什么进程探测失败要报 `probe: "unavailable"` 而不是空列表。** `origin_instances` / `origin_reclaim` 靠读进程表区分"没人看的后台实例"和"用户正开着的窗口"。如果 powershell 不可用或超时就让它们返回空集合，调用方读到的是"没有残留、没有前台窗口"——一个假的清白结论。宁可说"我没看清、这次什么都没做"，也不能把"未知"报成"没事"。

**为什么连接时不自动回收既存的无窗口实例。** 被 dsh 驱动的那个 Origin **本身就是无窗口的**：可见性只说明"没有人在屏幕前看它"，不说明"没有客户端在用它"。开机时顺手杀掉所有无窗口实例，会直接砍掉用户当前会话正在跑的任务。所以只有显式 `origin_reclaim` 才动手，且只动无窗口的；有窗口的一律留给用户自己关。

**两条画图路径，各自实测过。** 单 x/单 y 走 LabTalk `plotxy`——那是 Origin 工具栏自己的路径，主题、配色、自动缩放都对。多条曲线 / 指定层 / 指定模板走 `layer.add_plot()` + `layer.rescale()`：`add_plot` 不 rescale 就是 0..10 空轴，但 rescale 之后颜色/符号/线宽全部正确，且**只有它能精确投到某一层**——`plotxy` 给限定范围时返回 True 却画到别的页/层上去了。

**为什么每次写入都读回。** `plot()` 读回轴范围和数据跨度比对，不符就报 `plot_axis_degenerate`；`origin_export` 校验文件存在、体积、文件头魔数；`style()` / `legend()` 每项读回，读不进的进 `failed`。

**缺失值消毒。** Origin 用 `-1.23456789e-300` 表示 missing，直接吐给模型会被当成真实拟合参数。`sanitize()` 统一转成 `null`。

## originpro 1.1.15 / OriginPro 2024 实测陷阱（维护者必读）

这几条都是文档和实际行为不一致，靠读 API 文档写会静默出错：

| 陷阱 | 实际行为 | 处置 |
|---|---|---|
| `lay.add_plot(...)` | 返回 Plot 对象、不报错，但轴停在 0..10 的**空图** | 只在 `rescale()` 之后使用，并用轴范围读回反证 |
| `plotxy` 的 `plot:=` 代码 | 200 线、201 散点、202 线+符号、203 柱（**不是**常见的 201=line） | `PLOT_CODES` 常量，逐个导图目视确认 |
| `plotxy` 往指定层画 | 给限定范围返回 True，曲线却不在目标层（甚至多出一层重叠轴） | 指定层一律用 `add_plot` + `rescale` |
| `add_layer(t)` | t=0 BottomXLeftY、1 TopX、**2 RightY**、3 LeftY、4 TopXRightY、5 BottomXRightY、6 Inset | `LAYER_TYPES` 名字表 + 读回 `layer.name` 当证据 |
| `plot.set_cmd("w=2.5")` | 设线宽**静默无效**（`get_float('line.width')` 仍 0.5） | 用 `set_float('line.width', v)` 并读回比对 |
| `legend` X-Function | `legend 1;` 把图例写成 "111"；`legend -s Graph1` 写成 "Graph1Graph1Graph1"；`legend -p br` 不挪图例反而多出写着 "br" 的文本框 | `legend -r;` 自动生成，文字走 `layer.label('Legend').text`，位置写 `Legend.x/Legend.y`（该层**数据坐标**，锚点是图例中心） |
| `obj.is_open` | 含义是"没被最小化/隐藏"，**不是**"页面还存在" | `close_pages` 用关闭后重新枚举页面名单作为证据 |
| `op.pages()` | 是**生成器**：迭代第二次静默返回空 | 一律 `list(...)` 落地 |
| `WSheet.set_formula(col, …)` | 文档写 1-offset，实际 **0-based**；传 `idx+1` 在 `SetStrProp` 上抛 NoneType | 传 0-based `idx`，列不够先扩列 |
| `WSheet.from_list2(data)` | 内层列表是**列**不是行 | `write_block` 内部转置 |
| `Axis.scale` / `lay.xscale` | setter 收 `'log10'`，getter 返回**整数** 2 | `SCALE_TYPES` 映射后按整数比对 |
| `lt_exec('layer.x.title$="…"')` | 返回 **False**；字符串赋值类 LabTalk 走不通 | 轴标题走对象模型 `origin_style` |
| `op.NLFit(name)` | **区分大小写**且无别名：`Gauss` 可用，`gauss1`/`Linear`/`Quadratic`/`FRADA` 直接抛 Invalid fitting function | `FIT_PRESETS` 只收逐个构造成功的名字 |
| `op.path('p')` | 返回工程**所在文件夹**，不是工程文件 | 自己用 `_project_file` 记录绑定 |
| `op.save(file)` | 语义是 Save-As；绑定后再存同名返回 False（不是失败） | 同路径改用无参 `op.save()`，并比对 mtime |
| COM 线程亲和 | 连接必须在**专用 COM 线程**上建立；在 stdio 读线程上连接会跨 apartment 复用对象 | `_resolve()` 只查句柄表不碰 COM；有"图工具作为首个调用"的回归项守着 |
| 已销毁对象的 `.name` | 留下 C 层待处理异常，之后一个不相干的 `len()` 才炸成 `SystemError` | 句柄登记时顺手存页面名，清理句柄表不再回摸 COM |
| 桥坏到一定程度 | `op.path()` 抛 "returned a result with an exception set"，此时连 `op.exit()` 都跑不动；自动 `detach()/attach()` 会把可诊断的报错变成**进程直接崩** | 不自愈，抛 `connection_error` 并写明要外部重启 Origin |
| 工作站 `.bin` 的数组布局 | 看着像两列（各 N/2），其实厂商 `.txt` 里那 600 行电流正好等于整个数组——只有测量通道 | `binio.py` 按单通道 + 方法参数重建轴，点数相等做门禁 |
| 矩阵图的色标标题 | 色条标题是模板占位文字；`lt_exec` 字符串赋值返回 False，而 originpro 1.1.15 里静态搜 `colorscale / colorbar / cbtitle` **一个 API 都没有**（2026-10-12 查过） | `origin_matrix` 只给模板选择（heat_map / cmap / mesh / contline / contgray / 3d）与 `xy_range`；色标区间、配色、标题都没做，标题要改只能事后在 Origin 里手点——不假装能设 |
| 导出滤镜对文件名的改写 | 要 `100%_a#b[1].png` 实际写出 `100%_a1b[1].png`：**`#` 被当成编号 token 换成了数字**（`%`、`[]`、空格、中文都活着）。另外 Windows 会静默截掉路径组件尾部的空格/点，于是 `isfile()` 对我们请求的字面路径说 False，而字节确实在盘上 | `_norm_target` 先按 Win32 的规则规范化，`_written_or_mangled` 用 `#+ → \d+` 匹配实际落名的唯一候选、`os.replace` 改回用户要的名字并在 `warnings` 里说明；匹配有歧义就不猜 |
| 没有文件名的 path | `path="   "` 曾经 `abspath` 到进程 CWD，变成插件目录里一个叫 `.png` 的隐形文件（dsh 下就是 node_modules 安装目录）；`path="."` 同理 | `_norm_target` 要求"第一个点之前有真字符"，否则 `bad_path`；目录、盘根、UNC、未映射盘一律 `bad_path`；已存在但只读/被占用返回 `target_locked`，不覆盖也不假装成功（`test_paths.py` 28 项离线锁住） |
| 编码候选顺序 | 仪器"另存为 Unicode 文本"导出的 UTF-16（有/无 BOM）此前直接报 `找不到数值数据行`；而 cp1252 写的 `µ`/`°` 会被 gb18030 **抢先**解成 `祍`/`癈`——它不报错，所以错误一路静默到列名 | `read_text` 先认 BOM，无 BOM 时按 NUL 占比猜 utf-16 并在 `encoding` 里写明是猜的；再用"高位字节成对=GBK、孤立单字节=cp1252"决定候选顺序（`high_byte_runs`） |
| 装饰过的数值格子 | `<0.001`、`2.5±0.1`、`25 mV`、`1,234.5`、`2.5*`、`(500)`、`1e400` 这些形态此前让整列被判"全为空"直接丢弃——用户看到的是少一列数据，不是报错 | `cell_number` 逐形态解开并回一条 `warnings` 说明代入了什么；溢出/Infinity 一律按缺值，绝不把 inf 送出桥 |
| 分隔符嗅探 | 欧陆 `Zeit;Signal / 0,0;1,5` 会被逗号拆开，而且错的拆法因为"列更多"在评分里胜出 | 评分改成：数值列数 → 行宽一致性 → 列数更少者优先；表头行不参与数值比 |
| `origin_open` 与句柄 | 开工程会替换所有页面，之前发出去的 `ws-/gr-` 句柄全部指向已销毁的对象；死对象上的 `save_fig` 会"成功"但什么都不写（1124 例跑里正是它让连续三个导出失败） | `open_project` 成功与失败都清空句柄表并在返回里给 `handles_reset: true`；旧句柄再用会得到 `worksheet_not_found`/`graph_not_found`，不会静默操作死页面 |
| LabTalk 黑名单 | 原来按子串匹配，2026-10-20 用 45 条高危语句实测 **37 条能过**：`win -cd` 销毁页面、`doc -n` 新建工程丢当前项目、`del/delete` 删数据集、`run -p`/`run.file` 执行外部程序、`exit`、以及能绕过句柄重置的 `doc -o`。2026-12-02 又实测出**第二类绕过**：规则要求 `\s+`，而 LabTalk 的选项字母经常紧贴命令词——`win-c Graph1`、`win-cdGraph1`、`page-d`、`layer-d1`、`doc-s`、`del-all` 全部放行，`win-c Graph1` 真的把图页销毁了 | 改成按语句（`;`/换行/`{}` 切分）+ 词边界规则，且选项前的空白改成**零或更多**：`doc\s*-`、`win\s*-c`、`del/delete`、`layer\s*-d`、`page\s*-d`、`quit/exit`、`run.`/`run\s*-`、`system/shell`、`rmdir/mkdir`、`type\s*-`、`close`、`new\s*-`、`saveas` 全拦；`test_labtalk_guard.py` 47 项锁住"该拦的拦、该放的放"。仍是劝告式护栏，不是沙箱——所以 `origin_labtalk` 还会对比执行前后的页面数，少了就在 `warnings` 里点名 |
| dsh 新 profile 的补丁模板 | `cordis.patch.yml` 模板内容就是一行 `[]`（顶层数组占位）。往它后面**追加** `- insert:` 会得到两个 YAML 文档，dsh 直接 `failed to parse overlay` 起不来——`install_dsh.ps1` 2026-10-20 前正是这样，全新环境按 README 用脚本装会把配置写坏 | 安装器现在把"只有注释/只有一个 `[]`"的文件当空文件处理，插块成为数组本身；装完会用 PyYAML 校验一次，解析失败就提示从备份恢复 |
| `save_fig` 的 `width` | 传了也不生效：`save_fig(path)` 只有 path 时用页面尺寸，**必须同时给 type** 才认 width （实测 400 和 12000 导出都是 3216×2461、字节数相同）。我们的 `origin_export` 以前恰好只传 path | `save_fig(path, fmt, width=N)` + 缺文件时回退纯 path；PNG 导完比对 `dimensions.0` 与请求值，不一致就回 warning。题库宽度用例从"有 dimensions"改成**断言等于请求宽度** |
| 非标准 JSON | `json.dumps` 默认把 inf/nan 写成裸 `Infinity`/`NaN`，那不是合法 JSON——dsh 侧整条响应解析失败，看起来像"桥挂了"而不是"一个数不对" | `sanitize()` 把 ±inf/nan 归 None；`server.py` 写出走 `allow_nan=False`，兜不住就降级成带原 id 的 JSON-RPC 错误；`smoke_test` 客户端用 `strict_loads` 拒绝，测试不会替产品掩盖它（`test_json_safety.py` 29 项，含幻觉工具名与未知方法的协议层断言） |
| 关闭一个正被自动化的 Origin | Origin 拒绝并弹「正由另一个程序控制」的模态框；之后**所有** COM 调用在这个框后面排队，直到有人点确定——桥的表现就是连串 `com_timeout`（2026-11-08 实测复现：拟合进行中发 WM_CLOSE，弹出的框与用户截图逐字一致） | 桥按**正文文本**匹配这个框：超时路径先点掉再给 15 秒宽限，每次调用完成后顺手清一遍自己起的实例；`origin_instances` 会逐个报告弹窗，`origin_reclaim`/`origin_exit` 动手前先清障。其他对话框（保存提示、许可证）只报告、绝不代点——点错会丢工作 |
| `WSheet.as_date(col, fmt)` / `as_time` | **会把整列数据毁掉**：2026-11-26 实测，一个数值列 `[45292.0, 45293.5, 45294.25]` 调完变成 `[nan, nan, nan]`，`D` 标签也变空（先调 `as_date` 再写值则值还在、但显示为空）。它做的是"把列改成日期类型并重设格式"，不是"把数字解释成日期" | **任何地方都不许调用**（全仓库零引用）。只想标一个显示格式就 `set_label(col, 'yyyy-MM-dd', 'D')`——实测这么写值不变，但列仍是 double，Origin 显示的还是原始数值，所以 `D` 标签只是"声明的格式"，别当成已生效的日期显示 |
| Origin 自带的文本导出 `expASC` | 通过 `lt_exec` **完全走不通**：`expASC type:=0/1/2 path:="…"`、`path:=%(fname)`（配合 `set_lt_str`）、`path:=fname` 全部返回 False 且一个文件都不落（2026-11-26 实测六种写法）——是 `lt_exec` 那个"字符串参数一律返回 False"的老陷阱的同族 | 不从 Origin 导出数据：`origin_read_sheet` 用 `to_list` 取值、自己写字节，再回读核对（表头/行数/每行格数/抽查格子）。顺带好处：没有 `#` 被滤镜改名那套问题 |
| 读回数据的三条 API | `to_list(col)` 给原始值（缺值是 `nan`、不是 None；文本列原样、前导零保留）；`cell(r,c)` 给**显示文字**（约 0.4 ms/次，抽样够用、整表太慢）；`to_list2(r1,r2,c1,c2)` 是有界块读。实测 20000×3 `to_list` 0.07 s、50000×3 整表写 CSV 0.40 s | `origin_read_sheet` 按这个分工设计：整表用 `to_list`、显示文字只取前 3 行 |
| `set_label` 的参数顺序 | 是 `set_label(col, val, type='L')`，不是 `(col, type, val)`。写反了不报错，只是标签安静地变成 `'L'`（2026-11-26 踩到） | 一律 `set_label(i, 文本, 'L')`；`_sheet_info` 返回的 `get_label(i, 'D')` 才是显示格式 |
| `op.exit()` | **只是"请求"，不一定生效**：2026-11-26 实测，做过一次 `_reset_connection` 之后再 `origin()` 重连，originpro 会**另外再拉起一个 Origin**（原来的那个继续无窗口跑着），于是 `op.exit()` 关掉新的、老的还在；8 秒后进程表里仍有它 | `origin_exit` 先验（`_wait_pid_gone`），确认不下来就对**本会话启动的**实例按 `origin_reclaim` 那套升级（先礼貌 taskkill，再强制），并在结果里写 `forced: true` 与实际 pid；不是自己启动的一律不动 |
| `GLayer` 的曲线清单 | 没有 `.plots()` 这个方法（`dir()` 里只有 `plot_list` / `add_plot` / `remove_plot`）。写成 `len(l.plots())` 会被 `_safe` 吞成 0，于是 `origin_inspect` 对一张刚画好的图报"每层 0 条曲线"，模型据此以为图是空的并重画 | 一律 `len(l.plot_list())`。这类"吞异常返回默认值"的地方，0 与"读不到"必须分开 |
| `powershell -Command "Get-Process X ..."` 的退出码 | **没有匹配的进程时它退出 1**（`$?` 为 false），stdout 与 stderr 都是空——2026-11-26 实测。"机器上没有 Origin"这个最常见的答案因此和一个真的 powershell 失败长得一模一样 | 探测脚本末尾写一个哨兵行并 `exit 0`；判定用「退出码 0 **且** 哨兵在」，不看裸退出码。踩过的具体后果：按退出码判失败 → `_process_rows` 返回 None → 会话不认领自己的实例 → `origin_exit` 全部误报 `foreign_instance` |
| `cordis.patch.yml` 里的 profile 路径 | 写死 `profiles/desktop/...` 只在 desktop profile 成立；装进 `web` 或自定义 profile 时 python 打不开 server.py，`failOnStartupError: false` 把错误降级成 UI 看不到的一行日志，dsh 照常启动、**工具数为 0**，而插件卡片仍显示已安装（2026-11-26 在 dsh 0.2.2-rc.5 上实测） | `!!js` 表达式里用 `ctx.get('profileContext').dir`（宿主提供；dsh 自己的文档就写着 `!!js dshHomePath('sessions')`、`ctx.get('profileContext')` 都是合法用法）。`process.env.DSH_PROFILE` / `DSH_HOME` 宿主进程里拿不到，不能当主来源 |
| `WSheet.from_list` 与"看起来像数字的字符串" | 传 `["007","008"]` 存进去是 **`[7.0, 8.0]`**：Origin 的 `SetData` 把形似数字的字符串转成数值，前导零丢掉（2026-11-27 实测） | 先把列格式设成文本：`ws.obj.Columns[i].SetDataFormat(1)`，**再** `from_list([...字符串])` —— 实测读回 `['007','008']`。顺带否掉一条错路：`lt_exec("wks.col1.type=1")` 返回 True 但列仍是数值 |
| `originpro` 的层数 | `GPage` **没有** `nlayers`；`len(gr)` 只给 1；唯一可靠的办法是 `gr[i]` 递增直到不存在。旧代码把上限写死 16（`_layer_count`）与 8（`origin_inspect`），超过就不数了——实测 25 层可用，于是 `layer_index` 恒为 15、`next_actions` 指向一个早先加的层 | 上限放到 100（Origin 自己的上限），并在结果里报 `layer_count` 供核对。重复同类层 Origin 起的名字是 `RightY1` / `Inset1`，判"加层成功"要用**前缀**而不是 `endswith` |
| 未设置轴标题时读回什么 | 不是空串，而是**令牌** `%(?X)` / `%(?Y)`；`origin_inspect` 以前原样报出，模型会以为标题坏了或"已经设过" | 纯令牌按"未设置"处理：`x_title: ""` + 原样保留 `x_title_raw`，并在 `axis_titles_unset` 里列出层号。另外这类字符串拼进 Python `%` 格式化会炸（`%(?X` 被当成映射键），必须 `%%` 转义 |
| `Plot.color` 的颜色名 | 不是 CSS 表：`navy` / `#123456` 生效，`lightblue` / `darkred` / `gold` / 任何不认识的名字**静默变成黑色 (0,0,0)** | 桥自己把名字翻译成 `#RRGGBB`（再交给 Origin），读回 RGB 元组逐个比对；不认识的色名直接 `bad_arguments`。面积图填充 `fill_area` 没有读回接口 → 只报 `readback_only`，不假装验证过 |
| Origin 对越界值的"钳位" | `transparency=101` → 1、`-5` → 95；`symbol_size=-3` → 128.072；`xlim=[0,0]` → 0..1；对数轴设 `xlim=[-5,5]` → `1e-12..5`。旧代码不比对读回，全部报 `applied` + `verified` | 所有可读回的样式项都比对读回值（带容差），不一致进 `failed` 并给出 `wanted`；越界值在**碰 COM 之前**就 `bad_arguments` |
| `.xlsx` 的三种静默改值 | ① 没有缓存值的公式单元格导入成 **0**；② 只导**第一个**工作表，其余一个字都不说；③ 日期单元格变成**儒略日**（`2024-01-01` = 2460310，不是 Origin 的 45292） | 导入前用 stdlib（`zipfile` + `ElementTree`）读一遍容器，把这三件事写进 `warnings`。纯离线、不依赖 Excel，改坏容器也不会挡住导入 |
| 超过 2^53 的整数 | `9007199254740993` → `9007199254740992.0`、`1234567890123456789` → `1.2345678901234568e+18`，**没有任何提示** | `cell_number` 对比"字面整数"与"double 真正存下的整数"，不一致就记 `超精度整数` 并警告（样本号/批号/时间戳请写成编码或文本列） |
| `expASC` 与"按显示格式导出" | 仍然做不到（见上一条）。`origin_read_sheet` 导出的是原始值，日期列是 Origin 序列号 | 工具在 `warnings` 里点名是哪几列、并给前 3 行的屏幕文本（`sample_display`）；要日期文本请先在 Origin 里转成文本列 |
| NLFit 的 `set_lbound/set_ubound` | `ctrl` 参数**必须**给 `">="` / `"<="`：originpro 的 `_set_bound` 只在 `ctrl` 命中时才把 `lbon_/ubon_` 置 1，传 `None` 等于"没有边界"（2026-12-02 实测，此前 `bounds` 从未生效）。而且 `val` 是**falsy 判断**——边界值 0 会被静默跳过，得直接写 `lb_<p>` | 传 `ctrl`，值为 0 时补一次直接写；拟合后读回 `lbon_/ubon_` 与 `lb_/ub_` 验证，未生效就 `ok:false` |
| NLFit 的 `report()` 与 `result()` 的顺序 | 先 `result()` 再 `report()` 会抛 `You must call report() before calling result().`，报告页**一个都不会产生**（被 `_safe` 吞掉后表现为"报成功但没报告"） | 先 `report()`（返回 `('[Book]FitNL1!', ...)`）再 `result()`，并把页面名放进返回的 `report_pages` |
| 未知参数名的 `set_param` / `fix_param` | Origin 对不存在的参数**不抛异常也不生效**（返回 None），`_safe` 判不出来 → 以前 `starts={"nope":1}` / `fixed={"nope":1}` 都报 `ok:true` | 拟合后回读：参数名必须出现在结果的 `n_<p>` 里，固定要看 `f_<p>`，边界看 `lbon_/ubon_` 与 `lb_/ub_` 的值 |
| 非线性 `fitstatus` | `-200`/`-201` 这些负值表示**没收敛**（`niter` 同时撞到 `maxiter` 时尤其明显）：参数是迭代过程中的值、`r_squared` 看着很漂亮也不能用。旧代码直接把 `fitstatus` 原样丢给调用方、不判定 | 负 `fitstatus` 或 `niter>=maxiter` → `converged:false` + `warnings` + `proof_level:"unverified"`。`-201` 是"精确拟合"（chisqr≈0），也照此标注 |
| 非线性结果的 `e_*` / `edp_*` | 参数误差在 `e_<p>`、派生量（FWHM/Height/Area）在 `edp_*`、固定标记在 `f_<p>`；旧裁剪按"含下划线就丢"把它们全扔了，还把 `nsets/maxiter/tolerance` 这些内部控制量当成参数交出去 | 用 `n_<p>` 认参数，把 `error`/`fixed`/生效的边界挂到参数上，`edp_*` 单独给 `derived`，控制量过滤掉 |
| `WSheet.get_formula` 不存在 | originpro 的 `Worksheet` **没有** `get_formula`（`hasattr` 为 False），读旧公式只能走 `ws._find_col(i).GetStrProp('formula')`；以前 `prev_formula` 恒空，重设同一公式会被误报"数值没变，Origin 可能没执行" | 用 `GetStrProp` 读回，并在返回里给 `previous_formula`；同公式同值只提示"属正常"，不进 `unverified` |
| `col(2).recalc = N` | `lt_exec` 返回 False、`col(2).recalc` 读回 0 —— 这条属性设不动；而源列改了之后 Fx 列**不会**自动重算 | 重算用 `run -p au`（返回 True 且值真的更新）。`origin_formula` 设完公式就重算一次，`recalculated` 字段说明做了没有 |
| `from_file(sel=…)` 只认工作表名 | `sel="Second"` 有效，`sel="2"` / `"Second!"` / `"Second!A1:B3"` 都是 0 行（2026-12-02 实测） | `origin_import(sheet="Second")`；给错名字报 `sheet_not_found` 并列出实际的工作表 |
| 文本格式的魔数 | `IMAGE_MAGIC` 里 svg 只查首字节 `<`、pdf 只查 `%PDF`——而 `<` 也正好是 `<!DOCTYPE html>` 的开头，一个失败导出的 HTML 错误页放在 `.svg` 路径上就能通过校验（2026-12-02 实测） | svg 还要求前 1KB 出现 `<svg`，pdf 要求 `%PDF-`；其余格式按文件头判定。校验失败报 `export_suspect` |
| Origin 的日期序列号 | 是"自 **1899-12-30** 起的天数"（所以 `45292 = 2024-01-01`，与 Excel 一致）。Excel 把序列号 1 显示成 1900-01-01，是因为它算了一个不存在的 1900 闰日；换算 <61 的序列号会差一天 | `origin_read_sheet(dates="iso")` 只在列的 D 标签是日期格式时换算，并且**拒绝** <61 的序列号（报"太早，不换算"），不做平移 |
| `origin_chart_render` 的 y 列 | 三列预设（`stacked_bar`/`grouped_bar`/`percent_stacked_bar`/`tga_dtg`）取的是**最后一列**作值列。以前取 `required_columns[1]`，实测把 `group`（1,2,3,4）当柱高画出来、图例写着 group，而调用方的 `value`（100,200,300,400）根本没用到，还报 `verified` | 值列 = `required_columns[-1]`（或预设的 `value_column`），中间列作分组；分组没体现在图上时写进 `warnings` |
| `chart_check` 与被拒的预设 | 40 个预设里 13 个画不出来（box/radar/sankey/3d…）、2 个只要一列，而 `chart_check` 对它们全答 `status: ok`——先调它"省一次失败"反而给了通行证 | `chart_check` 现在会试一次 `_preset_kind`、检查必需列数，把"渲染会拒绝"写进 `issues`；列长不一致、全 NaN 也在这里报 |
| `origin_labtalk` 的 `numeric` 读回 | 对不存在的变量返回 0（LabTalk 的语义），旧代码把"有读回"就判 `verified`——一个常量 0 被当成证据 | 读回值为 0/空/None 时降级并警告"LabTalk 对不存在的变量也返回 0，不能当证据"；同时对比执行前后的页面数 |
| `origin_plot` 的 `source_sheet` | 返回裸表名（`Sheet1`），而 `origin_fit(worksheet=…)` 只认句柄 → 照着 hint 做报 `worksheet_not_found` | `source_sheet` 现在返回**句柄**，表名单独放 `source_sheet_name` |
| 图类型"能画"的判断 | `plotxy ... plot:=N` 对很多 id 都返回 `True`，但画出来是**空图**；`new_graph(template="radar")` 也照样返回一个页面，而页面里 **0 条曲线**（2026-12-03 实测 radar/box/pie 全是空页，模板名不存在时返回 None 或空页）。所以"拿到页面"或"命令返回 True"都不是证据 | 每个新类型都**导出成 PNG 逐张目视**后才认定：`206`=箱线（数据正确）、`215`=横向柱（条长=值）、`208`=带箭头散点。判定用 `plots_in_layer` + 导出文件结构校验，不看返回值 |
| 箱线图的 X 轴 | 是**分类轴**：一列数据画一个箱，箱的位置与 x 数值无关。0.4.27 加进去时被"X 轴跨度必须匹配数据范围"的防空图校验误判成"图是空的"（实测 0.5..1.5 vs 数据 1..6） | 这条校验只对 `plot_type="box"` 豁免，并在结果里回 `x_axis_kind: "category"` 说明原因；其余类型照旧检查 |
| `origin_view` 的 width 回退 | 带尺寸的 `save_fig` 失败时会回退到不带尺寸的那次调用，返回的图就变成页面自有尺寸——旧代码不比对、也没有 `width` 字段，900 px 的"预览"可能是 3216 px | 返回 `width` / `width_applied`；没生效（回退或尺寸差 >2%）时进 `warnings` 并写明实际尺寸 |

## 已知边界

- `originpro` 要求 Origin **2021+**。实测 OriginPro 2018C：能连、能存空工程，但导入返回 0 行、`add_plot` 直接打死连接器。
- 非线性拟合需要 **OriginPro** 授权；标准版调 `origin_fit(kind='gauss')` 会明确报 `fit_function_unavailable`。
- `.bin` 只覆盖 `80 F2 1B 00` 头的工作站导出；**EIS 的频率表在另一套参数里，所以 `.bin` 的 EIS 只有测量列**。Gamry / Autolab / Pine 等其它厂商二进制没做，也不猜。
- **数据出去（`origin_read_sheet`）的两条实测边界**：① 带显示格式的列导出的是 Origin 的原始数值——日期/时间列是序列号（`1 = 1900-01-01`，`45292.0 = 2024-01-01`），不是屏幕上那段文字，工具会在 `warnings` 里点名哪几列、并给出前 3 行的显示文本（`sample_display`）；② Origin 自带的 `expASC` 通过 `lt_exec` 完全驱动不了（六种写法实测全返回 False 且不落盘），所以文件是桥自己按 `to_list` 的值写的——好处是没有 `#` 被滤镜改名那套问题，代价是"显示格式"不参与导出。整表回读核对覆盖表头、行数、每行格数与抽查格子，`op.exit()` 之外不依赖 Origin 的写出器。
- **"读回核对"只证明了一半的链**：`origin_read_sheet` 的核对证明 CSV 文件 == 工作表里的值；**工作表 == 源文件** 这一半由 `fidelity_check.py`（真机，60 项）单独核：17 位有效数字、`1e-300`/`9.99e307`/`5e-324`、`-0.0`、`NA`/`-`/空/`1e400`、千分位、欧洲小数、`±`、`<LOD`、`(500)`、前导零编码、GBK 列名、2000 行 double 扫描逐值比对。它证明的是"没变"，不是"Origin 里没被后续操作改过"。
| `origin_layer_place` 的矩形属性 | 0.4.27 把 `[left,bottom,right,top]` 写进了 `layerN.x.from/x.to/y.from/y.to`——那是**坐标轴范围**，不是层矩形。真机实测：层一点没动，数据被踢出新轴范围后从图上消失，而 `plot_list()` 仍报 1，读回同一批错属性还自证 `verified` | 改成写 `layerN.left/width/top/height`（`top = 100 - top`），并三查：矩形匹配、坐标轴范围未变、曲线数未减。0.4.29 起三者任一不符就报 `layer_position_failed` |
| `dates="iso"` 从不转换 | 判定条件用的是 `ws.get_label(i,"D")`，而 originpro 1.1.15 对任何列都返回 `""`，于是永远不转换、也不报错，静静地把 45292 这种序号原样给你 | 改成读列对象 `col.GetDataFormat()`（`DF_DATE=3`/`DF_TIME=2`），与 originpro 自己的 `to_list` 同一判据；`dates_converted` 报 `date`/`time`。注意：对已有数值列改日期格式会**被 Origin 清空数值**，要先把格式设好再写值 |
| `style()` 清轴标题令牌 | 清 `%(?X)` 用的是 `xb.text$=""`——那是**活动窗口**的属性。实测在 A 图活动时给 B 设 Y 标题，把 A 的真标题 `"AAA"` 清成了 `""`，B 的脏字符还留着 | 改走层对象 `lay.axis("x").title = ""`（作用域明确），清完再读回，仍在就记进 `failed` 而不是假装清掉了 |
- **40 个科研预设里 11 个的图类型这条路径画不了**（box / ridgeline / radar / sankey / forest / matrix / heatmap / 3d_line / bubble / paired_line）：`origin_chart_render` 会明确报 `preset_kind_unsupported` 并指出该换哪个工具，**不会**再静默降级成折线（旧版正是这样把直方图交成折线、甚至交出一张空图还标 `verified`）。其余 29 个里有一部分只兑现主体——双 Y 轴、误差棒、对数轴、拟合叠加要另外用 `origin_layer` / `origin_fit` / `origin_style` 补，`warnings` 会逐条说明缺了什么。
- 图例位置是"按数据坐标摆放"，对数轴上分数位置会偏；没有"避让数据点"的智能摆放。
- 交付路径：中文目录、中文文件名、含空格、200+ 字符长路径、自动建多级目录、`tiff→tif`/`jpeg→jpg` 改名——2026-10-12 在真机上逐条实测可用（PNG/TIF/PDF/SVG/EMF 和 `.opju` 都试过）。**不行的是网络路径**：UNC 与未映射盘返回 `bad_path`，不去猜认证。另有两条 Origin 自己的怪脾气已经兜住：文件名里的 `#` 会被导出滤镜换成编号（桥发现后会改名回你要的名字并在 `warnings` 里说明），路径组件尾部的空格/点会被 Windows 悄悄截掉（桥先截一遍再比较，不会报"文件不存在"）。
- 千分位和逗号分隔符同形的文件（不加引号的 `0,1,234.5`）没法机械还原：桥按最宽行补齐并报"行长度不一致"，不会假装列数对得上。欧陆小数点（`0,5`）只在分隔符是 `;` 或 tab 时才认。
- Origin 以管理员运行而 Python 不是（或反之）时 COM 连不上，两侧权限要一致。
- 长会话攒太多页面会让 COM 桥报"无效指针"。`origin_close_pages` 能清，根治是 `origin_exit` 后重连。2026-10-20 实测到 300 页仍不崩，但每张图的耗时从 0.7 秒（前 100 页）涨到 2.8 秒（200–300 页）——所以 `origin_plot`/`origin_matrix` 每新建 50 个页面会在 `warnings` 里提醒一次（计数不花额外 COM 调用，`origin_close_pages`/`origin_exit`/`origin_open` 会清零）。
- **Origin 实例不会跟着客户端退出**：originpro 需要时自己拉一个 Origin，Python 进程结束那个实例还在。攒够就会报"实例超过上限"。现在插件在进程退出时回收**自己起的、且没有窗口的**实例（`atexit`），历史残留用 `origin_reclaim` 清；归属用 pid + 进程启动时间双匹配，pid 被复用也不会误杀；有窗口的实例永远不动，因为那可能是你正开着的项目。
- 统计批处理（t 检验 / ANOVA / PCA / 生存分析）没有，originpro 本身也不提供。
- **并发由锁守护**：两个会话同时驱动 Origin 会互相踩页面和句柄——现在第一个接入的桥持有 `%LOCALAPPDATA%\origin-bridge\session.lock`，后来的活桥会得到具名的 `origin_busy`（报出占用方 pid），持有方退出或 `origin_exit` 自动释放，死进程的旧锁经 rename 仲裁只有一个赢家接管。**读不出来/写一半的锁不再被当成死锁抢占**：报 `lock_unreadable` 并保持原样；锁目录不可写时报 `lock_unavailable`，宁可拒绝也不在无法确认独占时驱动 Origin（`ORIGIN_BRIDGE_LOCK_DIR` 可改目录）。这是进程间的君子协定，锁文件本身可以删。
- **取消由服务端就地处理**：MCP `notifications/cancelled` 由 stdin 读线程直接置取消事件，不等当前工具让出执行权。还没开始的排队任务会被跳过并回 JSON-RPC `-32800`；已经在 Origin 里的 COM 调用停不下来，报 `executed:"unknown"`，并在 worker 空闲前暂时拒绝新任务。
- **Windows 上第一次加载 numpy 的死锁**：如果另有线程正阻塞在读 stdin，worker 里第一次 `import originpro`（内部加载 numpy 的 C 扩展）会卡死在 `_multiarray_umath` 的 DLL 加载，实测可复现。服务在启动读线程之前先导入 numpy，绕开这个加载器层面的死锁。
- 40 个图表预设只取元数据；预设自带的 `render_template()` 会先 `op.new()`——那会把用户正在编辑的工程整个丢掉，所以这里换成自己的渲染路径。

## 排障

| 现象 | 先查 |
|---|---|
| dsh 里看不到工具 | 配置是不是漏了 `- insert:`；`name:` 有没有写成 `@deepseek-ai/dsh-mcp-client`；有没有彻底退出重启 dsh；`python server.py --tools` 能否列出 29 个 |
| `connection_error` | Origin 是否 ≥2021；`pip show originpro`；任务管理器里 `Origin64.exe` 是否只有一个 |
| 报"实例超过上限" | `origin_instances` 看有几个、哪些没窗口；`origin_reclaim` 关残留的后台实例；有窗口的那些要用户自己关（可能有未保存的东西） |
| `import_empty` | 先 `origin_read_file` 看结构；空格/多行表头已由自研解析器处理，走到这个报错说明文件本身没有数值行 |
| `com_timeout` | Origin 窗口是否卡在其他对话框或许可证弹窗；「正由另一个程序控制」的框桥会替你点掉并多给 15 秒宽限。超时只结束**等待**：排队未开始的任务会被取消（`executed:"cancelled"`），已经在跑的任务报 `executed:"unknown"` 且**不会自动重放**——先 `origin_inspect` 确认真实状态，再决定要不要重做写操作。客户端主动取消（`notifications/cancelled`）走同一套语义，并以 JSON-RPC `-32800` 答复 |
| `foreign_instance` | 当前连着的 Origin 不是本桥启动的（可能是你手动开的工程）。确认要关就 `origin_exit(force=true)`；否则先 `origin_save_project`，或只关残留实例用 `origin_reclaim` |
| `无效指针` | 页面攒太多：`origin_close_pages`，或 `origin_exit` 让它重开 |
| 图片没出来 | `origin_inspect` 看 `plots` 是否为 0；中文/空格/长路径实测可用，不用刻意改 ASCII |
| 图是空的但没报错 | 看返回里的 `proof_level`；`plot_axis_degenerate` 会主动抛出 |
| `bad_path` | 路径本身不行：把目录当文件名、盘符没映射、UNC 主机不可达、或路径里没有真正的文件名。换可写的绝对路径，别原样重试 |
| `target_locked` | 目标文件已存在且不可写（只读属性或正被 Origin/图片查看器占用）。去掉只读或换名，桥不会覆盖它 |
| `origin_busy` | 另一个桥会话正持有 Origin（锁在 `%LOCALAPPDATA%\origin-bridge\session.lock`）。等那边结束；确认卡死了就删锁文件重试 |
| 导出报了 `export_failed` 但目录里有张图 | 看 `warnings`：文件名里的 `#` 会被 Origin 换成编号，桥认出后会改名回你要的名字；认出多个候选时不会猜，直接报错让你换名 |
| `ERR_PNPM_NO_MATCHING_VERSION`（装不上） | 镜像滞后，不是没发布：`npm config get registry` 看一眼，加 `--registry=https://registry.npmjs.org/` 或改用 `file:` 离线包 |
| `export_unverified` / `save_unverified` | Origin 回了"成功"，但目标文件没有任何变化——最常见的原因就是那个路径上**已经有上一次的旧图/旧工程**。换一个文件名（加时间戳最省事），或先删掉旧文件；文件也可能被图片查看器、Origin 或同步盘占用着无法覆盖 |
| 第一次 `origin_instances` 里 `ownership: "uncertain"` | 连接前的进程探测失败过（powershell 被杀软拦住/超时），本会话**不认领任何实例**，`origin_exit` 会因此报 `foreign_instance`。确认确实是桥自己拉起的实例，就用 `origin_exit(force=true)`；重启 dsh 后探测正常即恢复 |
| `origin_close_pages(names=[])` 什么都没关 | 这是**故意的**：空列表 = 一个都没选中。要关该类型的全部页面请**省略** `names`，先用 `dry_run: true` 看一眼 `would_close` 更稳 |
| 解释器找不到 / `origin-bridge` 一启动就退出（9009） | PATH 上第一个 `python` 常是 Windows 商店的"应用执行别名"（0 字节，一跑就 9009），把真解释器挡在后面。先跑 `node bin/origin-bridge.mjs --check` 看它选了谁、`import numpy/originpro` 是否 OK；用 `setx ORIGIN_BRIDGE_PYTHON "<真解释器路径>"` 指定即可。dsh 侧同理：`cordis.patch.yml` 的默认命令是 PATH 上的 `python` |
| `unknown_arguments` | 参数名拼错了（`colour` 而不是 `color`、`xscale` 而不是 `x_scale`）。0.4.22 起这类键会被**明确拒绝**并列出可用参数——以前是被静默接受、什么也没改，看起来像调用成功 |
| `plot_empty_column` | 指定的 y 列一个数值都没有（文本列或整列空）。以前会画出一张 0..10 的空图还报 `verified`。用 `origin_read_sheet` 看列里到底是什么 |
| preset_kind_unsupported | 这个预设要的图类型 Origin 画不出来（radar / sankey / heatmap / 3d / ridgeline / forest / bubble / paired_line / matrix…）。报错里会指出该用哪个工具（origin_matrix / origin_layer+origin_plot / origin_fit）。ox、horizontal_bar、scatter_arrow 从 0.4.27 起**能画**（实测导出后逐张看过）；iolin 没有可画类型，画的是**箱线图并在 warnings 里说明**（0.4.29 起不再谎报 kind_faithful）；其余可直接传 plot_type= 用折线/散点/点线/柱状 |
| `plot_type_needs_single_series` | `box` / `horizontal_bar` / `scatter_arrow` 只有单序列 plotxy 路径支持；一次画多列、指定 `layer`/`graph`/`template` 会走 `add_plot`，而它没有这三种的字母选项。拆成单独一次调用即可 |
| `linear_ignored_starts` | `origin_fit(kind="linear")` 没有"初值"这回事，`starts` 会被当成把参数**钉死**（旧行为），现在直接拒绝。要固定截距/斜率用 `fixed={"Intercept": 0}`；要初值用 `kind=nlfitsing` 的非线性拟合 |
| 装好了但一个 origin 工具都没有（尤其非 desktop profile） | 先 `python check_patch.py` 验证补丁：`server.py` 的路径必须来自 `ctx.get('profileContext').dir`，写死 `profiles/desktop` 会让其它 profile 静默丢光工具。老版本（≤0.4.21）的补丁就是写死的，升级后需要重装或把那一行改掉 |
| 安装器说"已经装过了"但工具没有 | ≤0.4.21 的 `install_dsh.ps1` 用整文件子串匹配 id，注释里出现 id 就算命中，于是它什么都没写就 `exit 0`。0.4.22 起改成按 YAML 行锚定，且每次写完都用 PyYAML 校验、失败自动从备份回滚 |
| `client_check.py` 报 No module named 'mcp' | 那个检查用的是**官方 MCP SDK**，桥本身刻意不用它（原因见"设计取舍"）。只跑它需要 `python -m pip install "mcp>=1.0"`；不装也能用 `python smoke_test.py` 覆盖同样的协议面 |
| `matrix_empty` | `rows` 里一个有效数值都没有（全 `null`）：以前会画一张空图还报 `verified`。至少给一个数值格子 |
| `plot_non_numeric_x` | x 指定的列一个数值都没有（文本/编码列）。先用 `origin_read_sheet` 看它到底是什么；要拿它当轴得先编码成数字 |
| `bad_column: 列名 'A' 对应多列` | 两列长名相同（`origin_write(headers=["A","A"])` 会这样）。以前静默取第一列，现在点名所有匹配列号，让你改用列号 |
| `com_state_error` | Origin 的 COM 层留下了未处理错误（典型是旧句柄指向已销毁的页面）。换新句柄；会话会被标为可疑，下一次调用先重连 |
| 导入的 `007` 变成 `7` | 0.4.23 起，整列都是前导零编码时按**文本列**导入（保留 `007`）；只有部分带前导零时仍是数字，并在 `warnings` 里说明前导零会丢 |
| `style` 报 `failed` 且带 `wanted` | 那就是读回值和你请求的不一样（Origin 钳位、色名不支持、对数轴吞负半轴等）。按 `wanted` 和 `readback` 决定下一步，别把它当成"已经生效" |
| `origin_read_sheet` 里 `kind: code` | 那是前导零编号列，按文本导入。要画它得先编码成数字（`origin_formula`） |
| 导出的日期列是一串七位数（45292 这种） | 那是 Origin 的日期序列号（自 1899-12-30 起的天数）。要 ISO 文本就传 `dates="iso"`：只对 D 标签是日期格式的列生效，返回里给 `dates_converted` 说明换算过哪几列，原始值仍在 `sample_raw` |
| `origin_view` 的 `width_applied: false` | 带尺寸的导出失败了，Origin 回退到页面自有尺寸。图能看，但尺寸不是你要求的——`warnings` 里写了实际尺寸 |
| `fit_no_data` | 拟合的两列里有效数值少于 2 个（文本列、空列、单点）。以前会返回一个全是 null 的"成功"拟合 |
| `export_suspect` / `save_suspect` | 导出的文件不是它声称的格式：可能是被截断（网络盘、杀软、磁盘满）或被替换成了错误页。校验不只看文件头，还看结构（PNG 的 IEND、PDF 的 `%%EOF`、JPG 的 `FFD9`、EMF 头部 nBytes 与文件大小一致、SVG 根节点真的是 `<svg>`、opju 的 `CPYUA` 签名） |
| `legacy_format` | Origin 2024 写不出老格式 `.opj`（实测 `op.save` 返回 False 且不落盘）。改存 `.opju`；老的 `.opj` 仍然能 `origin_open` 打开 |
| `sheet_not_found` | `origin_import(sheet=…)` 给的工作表名在文件里不存在（Origin 的 `sel=` 只认名字，数字序号会导进来 0 行）。报错里列出实际的工作表名 |
| 拟合返回 `converged: false` | Origin 的 `fitstatus` 为负或迭代次数撞到上限：参数只是迭代过程中的值，`proof_level` 会是 `unverified`。换初值 / 固定一个参数 / 换函数 |
| `origin_fit` 的 `constraints` | 0.4.24 起统一成 `{param, action, ok, readback, why}`：`action` 是 `start` / `fix` / `bounds`，`ok:false` 会带 `why`。以前三种形状（`fix_slope`/`fix_intercept`/`param+ok`）混着来，没法统一判失败 |
| 公式列读到旧值 | Origin **不会**在源列被外部修改后重算 Fx 列（实测 `read_sheet` 仍是旧值）。`origin_formula` 设公式时会重算一次并回 `recalculated: true`；之后再改数据要自己触发：`origin_labtalk(script="run -p au;")` |

## 给维护者

```
dsh-origin-bridge/
├── server.py            # 同步 stdio JSON-RPC，29 个工具的分发与 schema
├── originlab.py         # 引擎：COM 专用线程、句柄表、每个操作及其读回验证
├── asciiio.py           # 健壮的 ASCII 读取（分隔符嗅探 / GBK / 多行表头）
├── binio.py             # 工作站 .bin：单测量通道 + 方法参数重建电势轴
├── templates_catalog.py # 40 个科研图表预设（纯元数据）
├── cordis.patch.yml     # dsh bundle 补丁（serverName: origin_bridge，路径取 ctx.get('profileContext').dir）
├── install_dsh.ps1      # 一键装入 dsh（备份 + 写 profile 层 + PyYAML 自检，失败自动回滚）
├── check_patch.py       # 单独校验 profile 补丁（两个 insert 都在、profile 路径来自宿主）
├── icon.svg             # 卡片图标（scripts/make_icon.py 生成）
├── locale/*.json        # dsh 卡片显示名与描述
├── scripts/make_preview.py # 重新生成 docs/preview.png（关掉图例后才导出）
├── scripts/make_composites.py # 重新生成 docs/shot-composite-*.png（双 Y 轴/箱线/横向柱）
└── test_*.py / smoke_test.py / edge_checks.py / fidelity_check.py   # 1060 项离线与真机检查（随包发布）
    （check_claims.py 重测各套件并核对两份 README 的覆盖数字，CI 也跑）
```

开发侧另有 `cases/` + `run_cases.py` 的 1139 例全链路题库和 `render_realdata.py` 的真实数据逐文件出图脚本，两者都不随包发布（见上文）；题库每跑完一次会自动核对本文的全部数字（`verify_readme_claims`），对不上就以实测为准。

重新生成图标：`python scripts/make_icon.py`（只需要 numpy，PNG 由 stdlib 手写）。

## 商标声明与许可

本项目是独立的第三方工具，与 OriginLab Corporation **无关联、无合作、未获认可**。Origin、OriginPro 为 OriginLab Corporation 的商标；本工具通过 OriginLab 官方公开发布的 `originpro` Python 包以正常方式使用其产品，未分发其任何二进制、图标或文档。

MIT © Origin Bridge Contributors
