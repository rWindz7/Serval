# Serval

[English](README.md) | 简体中文

Serval 让 AI agent、shell 脚本或人在命令行里编辑 DaVinci Resolve Studio 21.2 及以上版本。它由三部分组成：一个小巧的 Rust CLI，一个常驻的 `ResolvePython` 守护进程，以及一份教 agent 怎么用它的 [`SKILL.md`](SKILL.md)。

```text
agent 或终端
    │   serval  （Rust，单个 540 KB 二进制，不依赖任何 crate）
    ▼
Unix socket  /tmp/serval-<uid>.sock      Windows：127.0.0.1 TCP + 256 位令牌
    │
    ▼
常驻 ResolvePython 守护进程（一直持有同一个 scriptapp("Resolve") 句柄）
    │
    ▼
DaVinci Resolve Studio 21.2+
```

## 能做什么

- **一次调用读完整个工作区。** `serval inspect` 返回项目、当前时间线、每条轨道的元数据、片段，以及可选的 `--include-transcript` 转写文本与说话人。`serval audit` 返回只读的 conform 体检报告，包括离线素材、变速和倒放片段、分辨率和帧率不一致、启用中的 take，以及复合片段。`serval fusion`、`serval grade`（支持时间线、片段、照片、节点栈层及按时间码/轨道选片）、`serval luts`（含 `--read` 读取 DCTL 源文件）和 `serval jobs` 分别读取 Fusion 合成、带当前色彩管理设置的节点图、LUT/DCTL 文件，以及 AI 任务和渲染任务的状态。
- **一次调用跑完一批编辑。** `serval do` 接收一个 JSON 操作列表，一次往返全部执行。它支持 95 种操作，覆盖修剪、变速、淡入淡出、转场、CDL 调色（含 ASC `.cc`/`.ccc`/`.cdl` 文件）、标记、复合片段内部编辑、渲染任务、基于 take 的 conform、Fusion 合成编辑、LUT/DCTL 文件、转写读取和 Resolve 的 AI 任务。默认在首个操作失败（包括返回结构化 `ok: false`）时停止后续步骤；传入 `--continue-on-error` 可继续执行。
- **每次写入都能先预览、先备份。** `--dry-run` 只报告会改什么，不向 Resolve 写入任何东西。`--snapshot` 先复制一份时间线。Serval 从不自行调用 `SaveProject()`。
- **agent 能看到结果。** `serval frame` 和 `serval thumbs` 用 Resolve 原生的 `ExportFrame` 和 `ExportThumbnails` 导出单帧或带标注的缩略图拼板，支持时间线（含时间码范围）、时间线片段、媒体池源片和相册，在任何页面都能用。`serval diff` 用 PSNR 逐帧比较两条时间线，比较的是缩放到 `--max-dim`（默认 640）的 JPEG。
- **不开 Resolve 也能查 API。** `serval api` 搜索本地的 `DaVinciResolveScript.pyi`、`FusionTools.md`，以及 ResolveMCP 自带的 `fusion_api.pyi` 和 `ui_api.pyi`（`--stub resolve|fusion|ui|all`）。它不需要 Resolve 在运行，也不会启动守护进程。`serval api --doc` 和 `--changelog` 读取本地 Developer 目录里的 README、DCTL 与 Fusion 工具参考，以及脚本 API 更新日志。
- **agent 能据此行动的错误信息。** 错误以 `{code, message, fix, retryable}` 返回。写错操作名时会给出最接近的几个名字。每次实际执行的 `serval do` 都会在本地 JSONL 审计日志里记一条，`serval audit --history` 可以读回。

## 为什么用 CLI 而不是 MCP server

通过 MCP server 驱动 Resolve 的 agent，通常要为每个可能用到的 API 加载一份工具 schema，每次调用还要花一个模型回合。Serval 的做法不同：

- agent 读一份 `SKILL.md`（约 26 KB），然后只调用一个二进制，没有工具 schema 要加载。
- 一次典型的编辑只要两个 agent 回合：先用 `serval inspect` 读状态，再用 `serval do --dry-run` 和 `serval do --snapshot` 预览并应用整批修改。
- 守护进程一直连着 Resolve。需要 Resolve 的命令不用启动 Python 进程，也不用重新做 `scriptapp("Resolve")` 握手。
- 守护进程处理了 Resolve 脚本接口的各种怪癖，agent 不用自己再踩一遍。[针对 Resolve 实际行为的护栏](#针对-resolve-实际行为的护栏)一节列出了这些情况。

只要 agent 能执行 shell 命令就能用 Serval，比如 Claude Code、Codex、Cursor 和 Antigravity。

## 实测性能

### macOS

Apple M2 Ultra，macOS 27.3，DaVinci Resolve Studio 21.2.1.7，2026-12-11 用 Serval 0.0.1 实测。项目在网络项目库里，当前时间线有 30 条轨道、677 个片段。端到端时间包含启动 `serval` 进程。每条命令跑 20 次（冷启动跑 10 次），表中是中位数。

![macOS 单次调用端到端耗时条形图](assets/bench/macos-latency.zh.svg)

| 命令 | 端到端中位数 | 说明 |
| :--- | ---: | :--- |
| `serval daemon status` | 5.0 ms | 不调用 Resolve。 |
| `serval api ExportFrame` | 6.2 ms | 当时由 Rust 搜索。现在由运行中的守护进程搜索，没有守护进程时新起一个 Python 进程。 |
| `serval status` | 14.5 ms | |
| `serval exec`（一行脚本） | 13.5 ms | |
| 新起一个 `ResolvePython` 进程，连上 Resolve 读同样的状态 | 65.5 ms | 不用守护进程时每次调用的代价。 |

需要读取每个片段的命令，时间都花在 Resolve 的 API 上，所以耗时随时间线规模增长。在 0.0.1 里，每个值都要单独调用一次 API，每次约 0.2 ms。同一条 677 片段时间线上，守护进程端的中位数（各跑 15 次）：

![macOS 读取每个片段的命令在守护进程端的耗时条形图](assets/bench/macos-full-timeline.zh.svg)

| 命令 | 守护进程端中位数 |
| :--- | ---: |
| `serval inspect` | 287 ms |
| `serval audit` | 597 ms |
| `serval inspect --all-clips --rich` | 1,788 ms |

#### 更少的 Resolve 调用

0.0.3 之后的版本用一段在 Resolve 里运行的 Lua 脚本一次读取多个值，同一批操作还会共用已经查到的内容。在 Resolve 21.2.2.9 上，读一个值最快时，单独调用约 0.12 ms，在脚本里约 0.025 ms。下表是在一条模拟时间线上数出的调用次数，它有 30 条轨道、677 个片段，所在项目有 21 条时间线，媒体池里有 1,000 个片段：

| 命令 | 之前的调用次数 | 现在的调用次数 |
| :--- | ---: | ---: |
| `serval status` | 11 | 1 段脚本 |
| `serval inspect` | 1,492 | 1 次和 3 段脚本 |
| `serval audit` | 4,373 | 3 次和 4 段脚本 |
| `serval inspect --all-clips --rich --edit` | 14,077 | 1 次和 8 段脚本 |
| 按 id 操作一个片段 | 747 | 8 |
| 按 id 操作片段，共 50 个操作 | 36,860 | 155 |
| 50 个 `append_clips` 操作 | 152,010 | 355 次和 1 段脚本 |

脚本仍然要读取每个值，但按 id 指定片段的操作不再需要在时间线里逐个查找。我们还在同样规模的真实时间线上交替运行了新旧两个版本（macOS，Resolve 21.2.2.9，本地项目库，媒体池 200 个片段，每条命令 2 到 12 次）。当时这台 Mac 很忙，所以只列最快一次的倍数：

| 命令 | 快多少倍 |
| :--- | ---: |
| `serval inspect` | 4 |
| `serval inspect --all-clips --rich` | 9 |
| `serval audit` | 17 |
| 按 id 操作一个片段 | 157 |
| 按 id 操作片段，共 50 个操作 | 137 |
| 按名称操作片段，共 50 个操作 | 52 |
| 50 个 `append_clips` 操作 | 53 |

时间线小的时候收益也小：11 个片段时，`serval inspect` 约快 2 倍；`serval status` 几乎不变，因为时间主要花在启动 `serval` 进程上。

### Windows 11

Intel Core i9-14900K，DaVinci Resolve Studio 21.2.1.7，本地项目库，2026-12-09 用一个小型测试项目实测。最后一列是新起一个 `ResolvePython` 进程的时间，还没有连接 Resolve。

![Windows 11 上 serval 与新起 ResolvePython 进程的耗时对比条形图](assets/bench/windows-latency.zh.svg)

| 命令 | 端到端中位数 | 新起 `ResolvePython` 进程 |
| :--- | ---: | ---: |
| `serval status` | 8.7 到 10.4 ms | 47.5 ms |
| `serval exec` | 12.0 ms | 47.5 ms |
| 10 个操作的 `serval do` 批处理 | 20.9 ms | 拆成 10 次冷启动调用共 407.7 ms |
| `serval frame`，1280 px | 23.7 ms | |
| `serval thumbs`，2×2 拼板 | 39.9 ms | |

## 针对 Resolve 实际行为的护栏

每一行是 Resolve 21.2 中会让简单脚本出错的一种行为，以及 Serval 的处理方式。测试套件用一个能复现这些行为的 mock 逐条覆盖。

| Resolve 的行为 | Serval 的处理 |
| :--- | :--- |
| `DuplicateTimeline()` 会把当前时间线切到副本上，之后的编辑会落到备份里。 | `--snapshot` 复制后立即切回原时间线。 |
| 非英文界面的 Resolve 会返回翻译过的 `ClipProperty("Type")`，比如静帧返回 `"静帧"`。 | Serval 能识别英文、中文、日文、德文、法文和西班牙文的静帧类型，并按文件扩展名兜底判断。复合片段类型能识别英文、中文和日文；在 21.2.2 或更高版本上通过 `GetCompoundClip` 识别，不受语言影响。 |
| `AddTake` 和 `SelectTakeByIndex` 会把 1 帧静帧钳住，不带范围的 `AddTake` 会截成 250 帧。 | Serval 显式传入范围，再用 `SetStart` 和 `SetEnd` 恢复原来的起止点，先扩后缩。 |
| 对视音频链接的片段调用 `AddTake`，可能覆盖音频或造成音画不同步。 | Serval 先解除整个链接组，返回 `savedLinkGroups`，在 `finalize_takes` 里重新链接。 |
| `AddTake` 对转场会失败，或者把转场弄坏。 | Serval 跳过转场，并比较修改前后每条轨道的转场数量。 |
| `ReplaceClipPreserveSubClip` 会替换所有用到该素材的地方，包括倒放片段和帧率不同的片段。 | `replace_clip_safe --dry-run` 报告该片段在整个项目和当前时间线里的使用次数，标出当前时间线上的倒放片段，并用 `ffprobe` 比较帧率和帧数。实际执行时会比较修改前后视频轨上的片段位置。 |
| `AppendToTimeline` 会覆盖目标位置上已有的片段。 | `batch_append` 先检查目标轨道，遇到冲突就拦下，或在 `--dry-run` 里报告。静帧必须写明帧范围。 |
| `MoveClips` 大批量移动时可能漏掉片段。 | `batch_move_clips` 每次最多移动 60 个片段，并逐个读回片段所在的文件夹。 |
| `SetRenderSettings` 收到 `ReplaceExistingFilesInPlace` 时会返回 `False`，`MarkOut` 是闭区间，前一个任务的设置会带到下一个任务。 | Serval 去掉这个键并给出警告，`MarkOut` 设为 `endFrame - 1`；如果某个任务漏写了前面任务设过的键，就拒绝执行；指定了 `preset` 时改为在该任务前重新加载预设。 |
| 对复合片段（21.2.2），`SetTrackLock`、`SetTrackEnable`、`DeleteClips` 和 `SetCurrentTimecode` 要先用 `OpenInTimeline` 在时间线标签页里打开才会生效。 | 需要打开的 `compound_*` 操作会先打开复合片段，完成后切回原时间线和原页面，并返回 `restored`。 |
| 有些操作（比如 `ApplyAutoColor`）不在调色页面时不起作用。 | Serval 切到操作需要的页面，完成后切回原页面。 |
| Resolve 的脚本对象遇到不存在的方法名时返回 `None`，拼错的方法名要到调用时才报 `'NoneType' object is not callable`。 | 操作返回 `UNSUPPORTED_API`，并写明类名和方法名。`serval exec` 会附上提示，建议用 `serval api` 核对。 |
| Text+ 延长后，不带时间参数的 `SetInput` 不起作用，因为合成的当前时间已经超出范围。 | `fusion_set_inputs` 总是传入合成的渲染起点（或你给的 `time`），并逐个读回检查。 |
| `ImportFusionComp` 会替换当前加载的合成，而不是新增一个，与 API stub 的说明不符。 | `import_fusion_comp` 返回导入后的合成列表和 `added: false`。先加载要被替换的合成。 |
| 在新启动的进程里，Fusion 桥接层还不能构建有序的 Lua 表，此时 `CopySettings` 读不到任何工具。 | Serval 在每次读取 Fusion 之前准备好桥接层。 |
| 连接断开后重试写操作，可能把同一次写入执行两遍。 | 守护进程只对只读命令和 `--dry-run` 命令重连并重试一次。写操作失败时返回错误，提示先运行 `serval inspect` 再决定是否重试。 |

## 环境要求与平台

- DaVinci Resolve **Studio** 21.2 或更高版本。`SetStart`、`SetEnd`、`Folder.SetName`、`DecomposeInPlace` 和 21.2.1 新增的渲染选项需要 21.2.1 或更高版本。`compound_*` 操作和 `inspect --edit` 里的复合片段内容需要 21.2.2；在 21.2.1 上，`inspect` 不输出这部分内容。
- 在 Resolve 里打开外部脚本：**偏好设置 > 系统 > 常规 > 外部脚本使用 > 本地**。
- 用 Rust 工具链（`cargo`）编译 CLI。

| 平台 | 状态 | 通信方式 |
| :--- | :--- | :--- |
| macOS（Apple Silicon） | 已在 Resolve Studio 21.2.1.7 上测试，在 21.2.2.9 上做过冒烟测试 | Unix socket `/tmp/serval-<uid>.sock` |
| Windows 11（`x86_64-pc-windows-msvc`） | 已在 Resolve Studio 21.2.1.7 上测试 | `127.0.0.1` 随机端口 TCP，256 位令牌存放在 `%LOCALAPPDATA%\serval\serval.endpoint` |
| Linux | 未测试。Serval 会在 `/opt/resolve` 下查找 Resolve。 | Unix socket `/tmp/serval-<uid>.sock` |

## 快速开始

### 1. 编译 CLI

```bash
git clone https://github.com/rWindz7/Serval.git
cd Serval
cargo build --release
```

在 macOS 或 Linux 上，把二进制链接到 `PATH`。用链接而不是复制，守护进程脚本 `daemon/serval_daemon.py` 才能按仓库位置找到。

```bash
mkdir -p ~/.local/bin
ln -sf "$(pwd)/target/release/serval" ~/.local/bin/serval
```

在 Windows 上，把 `target\release` 加到用户 `PATH`，或者把 `SERVAL_DAEMON` 设为 `daemon\serval_daemon.py` 的完整路径。

### 2. 安装 agent skill

在 Claude Code 里从插件市场安装：

```bash
claude plugin marketplace add rWindz7/Serval
claude plugin install serval@serval
```

在 Codex 里安装：

```bash
codex plugin marketplace add rWindz7/Serval
codex plugin add serval@serval
```

让任何读取 `~/.agents/skills` 的 agent 使用本地仓库：

```bash
mkdir -p ~/.agents/skills/serval
ln -sf "$(pwd)/SKILL.md" ~/.agents/skills/serval/SKILL.md
```

### 3. 检查连接

```bash
serval doctor
serval status
```

`serval doctor` 检查 Resolve 路径、两项脚本偏好设置（External scripting 和 Automatic scripted actions）、守护进程和实际连接。能用但会放宽安全性的设置（Network 脚本模式、Allow all）列在 `warnings` 里。`serval status` 会在守护进程没运行时启动它。`serval launch` 会在 Resolve 没运行时启动它，并等到 Serval 连上。

更新 Serval 之后，运行 `serval daemon restart` 让新版本生效。

## 示例

读取工作区：

```bash
serval inspect --window 30          # 播放头前后 30 秒内的片段
serval inspect --all-clips --rich   # 全部片段，含合成模式和链接数
serval audit                        # 只读的 conform 体检报告
serval audit --history 20           # 最新的 20 条审计日志
serval inspect --edit --tracks V1,A1 --range 01:00:00:00..01:00:10:00   # 源范围、速度、淡入淡出、片段标记、复合片段内容
serval inspect --include-transcript # 按片段区间映射的转写文本和说话人
serval grade --target V1:0          # 节点图和色彩管理（支持 --source item|timeline|photo、--layer N、--tc TC、--track N）
serval luts --read Film/look.dctl   # 读取 Resolve LUT 目录下的 DCTL 源文件
serval jobs                         # 场景检测、转写、快速导出、渲染队列
```

先备份时间线，再一次完成剪辑和调色：

```bash
serval do --snapshot --stdin <<'EOF'
[
	{"op": "set_speed", "target": "V1:0", "percentage": 150.0, "pitchCorrection": true},
	{"op": "add_transition", "target": "V1:0", "type": "Cross Dissolve", "duration": 12},
	{"op": "set_fades", "target": "A1:0", "fadeIn": 6, "fadeOut": 12},
	{"op": "trim", "target": {"name": "Text+"}, "duration": 72},
	{"op": "set_cdl", "target": "V1:0", "node": 1, "cdl": {"Slope": "1.05 1.0 0.98", "Offset": "0 0 0", "Power": "1 1 1", "Saturation": 1.05}},
	{"op": "add_marker", "frame": 24, "color": "Green", "name": "Approved"}
]
EOF
```

先预览一次 conform，不写入任何东西，确认后再执行：

```bash
serval do --dry-run --stdin <<'EOF'
[
	{
		"op": "add_take_conform",
		"mappings": [
			{"target": "V1:0", "newMediaName": "A001_RAW.mov"},
			{"target": "V2:0", "newMediaName": "Title_v2.png"}
		],
		"colorAfter": "Teal"
	}
]
EOF
```

导出画面用于检查：

```bash
serval frame --out /tmp/preview.jpg --offset 24 --max-dim 1280 --quality 85
serval frame --out /tmp/crop.jpg --tc 01:00:05:00 --roi 0.25,0.25,0.5,0.5 --max-dim 800
serval frame --out /tmp/item.jpg --target V1:0 --tc 01:00:05:00     # 从单个片段导出，加 --source clip 导出未调色的素材帧
serval thumbs --out /tmp/sheet.jpg --frames 0,36,72,120 --max-dim 1920
serval thumbs --out /tmp/even.jpg --count 12 --start 01:00:00:00 --end 01:01:00:00
serval thumbs --out /tmp/clip.jpg --source clip --clip A001_RAW.mov --count 6
serval diff --a v01 --b v02 --frames 150,640,800
```

读取和编辑 Fusion 合成：

```bash
serval fusion --target '{"name": "Text+"}'
serval do --stdin <<'EOF'
[
	{"op": "fusion_set_inputs", "target": {"name": "Text+"}, "tool": "Template", "inputs": {"StyledText": "Hello", "Center": [0.5, 0.2]}},
	{"op": "fusion_add_tool", "target": {"name": "Text+"}, "id": "Blur", "name": "Soften", "inputs": {"XBlurSize": 3}},
	{"op": "fusion_connect", "target": {"name": "Text+"}, "from": "Template", "to": "Soften.Input"},
	{"op": "fusion_connect", "target": {"name": "Text+"}, "from": "Soften", "to": "MediaOut1.Input"}
]
EOF
```

在常驻解释器里运行 Python，`resolve` 和 `project` 已经定义好：

```bash
serval exec --code "result = {'project': project.GetName(), 'timelines': project.GetTimelineCount()}"
```

管理守护进程：

```bash
serval daemon status    # 也可以是 start、stop、restart、log
```

守护进程 10 分钟没有收到请求就会自行退出，下一条命令会启动新的守护进程，此前 `serval exec` 脚本留在 Python 模块里的内容也随之消失。用 `SERVAL_IDLE_TIMEOUT` 修改这个时间。

`stop` 和 `restart` 不会打断正在执行的命令，此时返回 `DAEMON_BUSY`，守护进程在命令结束后退出。加 `--force` 后，如果命令约 8 秒内没有结束，就强制结束守护进程；命令可能只执行了一半，之后请用 `serval inspect` 检查时间线。

## 环境变量

| 变量 | 用途 |
| :--- | :--- |
| `SERVAL_PYTHON` | 守护进程使用的 Python 解释器，需要 3.9 或更高版本，默认是 Resolve 自带的 `ResolvePython`。 |
| `SERVAL_DAEMON` | `daemon/serval_daemon.py` 的路径，文件必须存在。 |
| `SERVAL_API_DIR` | 存放 `DaVinciResolveScript.pyi`、`FusionTools.md`，以及 `api --doc` 和 `--changelog` 所读文件的目录。设置后会取代所有默认位置，包括已安装的 ResolveMCP。 |
| `SERVAL_RESOLVE_MCP` | ResolveMCP 二进制的路径，`serval api` 从中读取 `fusion_api.pyi` 和 `ui_api.pyi`。默认用 Resolve 安装目录里的那一份。 |
| `SERVAL_LUT_DIR` | Resolve 的 LUT 目录，供 `serval luts` 和 LUT 文件操作使用。 |
| `SERVAL_SOCKET`、`SERVAL_PID`、`SERVAL_LOG` | 守护进程的 socket（Windows 上是端点文件）、PID 文件和日志文件。只设置 `SERVAL_SOCKET` 时，PID 文件是 `<SERVAL_SOCKET>.pid`。 |
| `SERVAL_AUDIT_LOG` | JSONL 审计日志路径。默认是 `~/.local/state/serval/audit.jsonl`，Windows 上是 `%LOCALAPPDATA%\serval\audit.jsonl`。设为 `off` 可关闭日志。每次调用都会读取它，修改后不用重启守护进程。 |
| `SERVAL_IDLE_TIMEOUT` | 守护进程多少秒没有收到请求就退出。默认 600，设为 `0` 则一直运行。守护进程在启动时读取。 |
| `SERVAL_LUA` | 守护进程怎样一次读取多个值：在 Resolve 里运行一段 Lua 脚本（`1`），或者每个值调用一次 API（`0`）。默认只在 macOS 加 Resolve 21.2.x 上使用脚本，这个组合经过测试。守护进程在连接 Resolve 时读取。 |
| `RESOLVE_SCRIPT_LIB` | Resolve 的 `fusionscript.so` 或 `fusionscript.dll` 路径。 |

命令行参数、操作和脚本里的相对路径，都以运行 `serval` 时所在的目录为基准。

## 测试

测试不需要 Resolve。它们用编译好的二进制对接一个 mock Resolve，这个 mock 复现了护栏表里的各种行为。CI 在 macOS、Windows 和 Linux 上运行这些测试。

```bash
cargo build --release
cargo test --release
python3 tests/test_serval.py
```

## 许可证

[MIT](LICENSE)
