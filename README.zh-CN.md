# Serval

[English](README.md) | 简体中文

**专为 DaVinci Resolve Studio 21.2+ 打造的 6 ms 零依赖 Rust CLI、常驻守护进程与 Agent Skill。**

Serval 用一个 ~500 KB 的原生 Rust CLI 搭配单个常驻 `ResolvePython` 守护进程（macOS/Linux 走 Unix Socket，Windows 走本机 `127.0.0.1` TCP + 256-bit 鉴权 Token），替代笨重高延迟的 DaVinci Resolve MCP 服务器——从第一天起围绕 Resolve 21.2 / 21.2.1 原生剪辑、画面视觉反馈，以及真实影视后期套底/回批防呆护栏设计。

---

## 为什么选择「CLI + 常驻 Daemon + Skill」，而不是 300 个工具的 MCP？

目前大多数 DaVinci Resolve AI 接入方案要么暴露 100–400+ 个 MCP 工具，要么每次调用都重新冷启一个 `ResolvePython` 子进程。实战中会撞上三个硬伤：

1. **上下文税极重**：几百个 MCP 工具 Schema 还没干活就先吃掉 10k–40k Token。
2. **冷启 + 多轮往返极慢**：每次操作都要冷启 Python、重新握手 `DaVinciResolveScript.scriptapp("Resolve")`，再加上“一次 API = 一轮 LLM 往返”，10 步剪辑动辄拖到几十秒。
3. **静默毁时间线**：直接 1:1 裸封装 API 不会防着达芬奇的真实怪癖（例如 `DuplicateTimeline` 悄悄把当前时间线切到快照上、`AddTake` 截断静帧或冲掉关联音轨、`ReplaceExistingFilesInPlace` 让 `SetRenderSettings` 静默返回 `False`、中文界面 `GetClipProperty("Type")` 返回 `"静帧"`/`"复合"` 导致判断失效）。

Serval 的架构一次解决这三个问题：

```text
Agent / 终端
   │  ~2 ms 零依赖 Rust 二进制 (`serval`)
   ▼
Unix Socket (/tmp/serval-<uid>.sock)  |  Windows: 127.0.0.1 TCP + 256-bit Token
   │  单个常驻 `ResolvePython` 守护进程（首次自动拉起，超时自动回收重启）
   ▼
DaVinci Resolve Studio 21.2+  （长连接持有 `scriptapp("Resolve")` 句柄）
```

- **零 MCP Schema 上下文开销**：通过一份精炼的 [`SKILL.md`](SKILL.md)，天然适配 Claude Code、Cursor、Codex、Antigravity、Shell 脚本与人工终端。
- **2 轮闭环工作流**：1 次 `serval inspect` / `serval audit` 摸清全局 → `serval do --dry-run` 零写入预演 → 1 次 `serval do --snapshot` 批量落盘。
- **纯 Rust 本地 API 检索**：`serval api` 直接检索本机 `DaVinciResolveScript.pyi` 与 `FusionTools.md`，耗时 **4–5 ms**，不碰 Python 和 Resolve。

---

## 真机实测耗时（DaVinci Resolve Studio 21.2.1.7）

以下全部数据均在真实运行中的 **DaVinci Resolve Studio 21.2.1.7** 本地工程里端到端实测测得（同时覆盖 **macOS** 与 **Windows 11**）：

### macOS（Apple Silicon，Unix Domain Socket）

| 测试项 | `serval` CLI 端到端 | Daemon 内部耗时 | 冷启 `ResolvePython`（仅进程） | 纯执行提速 |
| :--- | ---: | ---: | ---: | ---: |
| `serval api ExportFrame`（纯 Rust 本地查 `.pyi`） | **4.7–7.3 ms** | N/A（不启守护进程） | — | 瞬时 |
| `serval status`（10 次热态中位数） | **6.5 ms**（最低 **5.8 ms**） | **2.8 ms** | 49.8 ms | **7.7×** |
| `serval exec` 零冷启 Python（5 次中位数） | **6.9 ms**（最低 **5.8 ms**） | **2.5 ms** | 49.8 ms | **7.2×** |
| `serval inspect` 完整时间线快照（5 次中位数） | **26.9 ms** | **22.3 ms** | 60.9 ms | **2.3×** |
| `serval audit` 只读套底体检报告 | **28.6 ms** | **23.8 ms** | — | 单次完成 |
| 10 步批量操作（1 次 `serval do` vs 10 次冷启） | **62.9 ms** | **55.7 ms** | 476.4 ms | **7.6×**（且省掉 9 轮 LLM 往返） |
| 10 步 Resolve 21.2 综合剪辑批（变速/裁剪/淡入淡出/转场/OFX/属性/标记/颜色/删空隙） | **283.2 ms** | **278.7 ms** | — | 1 次 IPC 完成 |
| 21.2.1 `trim` 直接改 `Text+` 时长（`SetEnd`，`duration=72`） | **21.5 ms** | **17.0 ms** | — | 21.2.1 原生 |
| 21.2.1 `decompose_compound` 复合片段原位分解 | **25.0 ms** | **20.6 ms** | — | 21.2.1 原生 |
| `serval frame` 1280×720 全帧 / `--roi` 800×450 裁切 | **271.1 / 21.5 ms** | **266.2 / 14.8 ms** | — | Edit 页直接导出 |
| `serval thumbs` 2×2 带时间码拼图（3927×2247） | **514.1 ms** | **509.1 ms** | — | 多模态视觉闭环 |

### Windows 11（x86_64 MSVC，`127.0.0.1` TCP + 256-bit HMAC Token）

| 测试项 | `serval.exe` CLI 端到端 | Daemon 内部耗时 | 冷启 `ResolvePython.exe` | 纯执行提速 |
| :--- | ---: | ---: | ---: | ---: |
| `serval api ExportFrame`（纯 Rust 本地查 `.pyi`） | **8.5–10.2 ms** | N/A（不启守护进程） | — | 瞬时 |
| `serval status`（10 次热态中位数） | **8.7–10.4 ms**（最低 **6.1 ms**） | **2.9–4.8 ms** | 47.5 ms | **4.6–5.5×** |
| `serval exec` 零冷启 Python（5 次中位数） | **12.0 ms**（最低 **9.1 ms**） | **5.4 ms** | 47.5 ms | **3.9×** |
| `serval inspect` 完整时间线快照（5 次中位数） | **13.4 ms**（最低 **13.0 ms**） | **7.3 ms** | 47.3 ms | **3.5×** |
| 10 步批量操作（1 次 `serval do` vs 10 次冷启） | **20.9 ms** | **14.9 ms** | 407.7 ms | **19.5×**（且省掉 9 轮 LLM 往返） |
| 10 步 Resolve 21.2 综合剪辑批（全原生操作 + 参数自修复） | **223.0 ms** | **216.0 ms** | — | 1 次 IPC 完成 |
| 21.2.1 `decompose_compound` 复合片段原位分解 | **34.6 ms** | **27.2 ms** | — | 21.2.1 原生 |
| `serval frame` 1280×720 全帧 / `--roi` 局部裁切 | **23.7 / 15.6 ms** | **16.3 / 7.7 ms** | — | Edit 页直接导出 |
| `serval thumbs` 2×2 带时间码拼图 | **39.9 ms** | **32.2 ms** | — | 多模态视觉闭环 |
| 21.2.1 OTIO 导出 + `import_timeline`（`setProjectSettings=False`） | **290.8 ms** | **256.6 ms** | — | 21.2.1 原生 |

---

## 影视后期实战护栏（Resolve 21.2+）

所有写入型工作流均支持 `--dry-run`（零写入预演）与 `--snapshot`（自动备份时间线），且 **永不自动调用 `SaveProject()`**（保护多人共享 PostgreSQL 项目库）。

| 护栏能力 | 裸调 Resolve API 的常见翻车点 | Serval 的内置防护 |
| :--- | :--- | :--- |
| **`--snapshot` 切回原时间线** | `DuplicateTimeline()` 会自动把激活时间线切到新快照，导致后续批次直接改在备份上。 | 复制快照后立即调用 `SetCurrentTimeline(原时间线)`，保证快照干净留存。 |
| **多语言 UI `Type` 兼容** | 中文等非英文界面下 `GetClipProperty("Type")` 返回 `"静帧"`、`"复合"`、`"时间线"`，只判断 `"Still"`/`"Compound"` 会全部漏判。 | 统一识别中/英/日/欧本地化类型名 + 图片扩展名兜底，并过滤静帧 `GetSpeed()==0.0` 的变速误报。 |
| **21.2.1 静帧套底长度还原** | Resolve 21.2.1 对 1 帧静帧执行 `AddTake`/`SelectTakeByIndex` 后会将片段长度钳回 1 帧（不传区间还会截断成 250 帧）。 | 显式传入 `(0, duration)`，若切 Take 后区间漂移则按先外扩后内收顺序调用 21.2.1 `SetStart`/`SetEnd` 自动还原原始 `[start, end]`。 |
| **完整音频链接组解链/还原** | 对带关联音轨的视频片段直接 `AddTake` 可能覆盖或错位关联音频。 | 套底前解链完整 `[clip] + GetLinkedItems()`，返回 `savedLinkGroups`，在 `finalize_takes` 阶段精确恢复链接。 |
| **转场保护与前后核对** | 把转场对象传给 `AddTake` 会报错或静默掉转场。 | 自动过滤转场对象，并在套底前后逐轨比对转场数量变化 `transitionsDelta`。 |
| **安全替换 `replace_clip_safe`** | 媒体池全局替换容易误伤倒放片段或帧率/总帧数不一致的素材。 | `--dry-run` 审计时间线引用、标记倒放片段并调用 `ffprobe` 比对帧率/帧数；实跑走 `ReplaceClipPreserveSubClip` 并在前后快照比对视频轨漂移。 |
| **防覆盖追加 `batch_append`** | `AppendToTimeline` 落到已占用的轨道区间会静默截断/覆盖原片段。 | 写入前检测目标轨碰撞直接拦截（或 `--dry-run` 报告冲突），并支持基于实际 `GetEnd()` 的 `chainFromEnd` 顺接。 |
| **分批搬运 `batch_move_clips`** | 大批量 `MoveClips` 偶尔静默漏移或嵌套路径定位失败。 | 逐级解析/创建目录、每批 `<= 60` 条分块提交，并独立回读目标目录 UUID 验证落盘。 |
| **交付与回批怪癖修正** | `SetRenderSettings` 带 `ReplaceExistingFilesInPlace` 会直接返回 `False`；`MarkOut` 为闭区间（`end - 1`）。 | 自动剥离毒参数并告警、正确处理 `MarkIn=0` 与 `MarkOut=endFrame-1`，完整接入 21.2.1 `RenderAtSourceResolution`、`DisableSizingAndBlankingOutput`、`FlatPass` 和 `setProjectSettings=False`。 |
| **`PageGuard` 与连接加固** | `ApplyAutoColor` 在 Edit 页调用易静默失败；macOS 上 Resolve 偶尔绑在局域网 IP；断连盲目重试会重复写入。 | 内置 `PageGuard` 自动切页并在执行后切回原页面；仅对只读/预演命令自动重连；自动支持 macOS LAN-IP/`pinghosts` 回退与假死活检。 |
| **JSONL 审计日志与诊断错误** | 裸 API 静默失败与大段 traceback 不利于 Agent 纠错与团队溯源。 | 每次实跑 `serval do` 自动写入 `0600` 权限 JSONL 审计日志（`serval audit --history` 查看）；错误返回 `{code, message, fix, retryable}`，未知 op 给拼写建议，常见参数别名自动修复。 |

---

## 环境要求与平台支持

- **DaVinci Resolve Studio 21.2+**（推荐 21.2.1+，完整支持 `SetStart`/`SetEnd`、`Folder.SetName`、`DecomposeInPlace` 及回批渲染参数）。
  > 外部脚本接口需要 **Studio 授权**：在 **偏好设置 → 系统 → 常规 → 外部脚本使用** 中选择 **本地（Local）**。
- **Rust 工具链**（`cargo`，Edition 2021）用于编译零依赖原生二进制。

| 平台 | 支持状态 | 通信方式 |
| :--- | :--- | :--- |
| **macOS**（Apple Silicon / Intel） | 已在 Resolve Studio 21.2.1.7 真机全量实测通过 | Unix Domain Socket（`/tmp/serval-<uid>.sock`） |
| **Linux**（`/opt/resolve`） | 已支持（自动探测 `/opt/resolve` 路径） | Unix Domain Socket（`/tmp/serval-<uid>.sock`） |
| **Windows 11**（`x86_64-pc-windows-msvc`） | 已在 Resolve Studio 21.2.1.7 真机全量实测通过 | 本机随机端口 `127.0.0.1` TCP + 256-bit 鉴权 Token（`%LOCALAPPDATA%\serval\serval.endpoint`） |

---

## 快速开始

### 1. 编译并安装 CLI

```bash
git clone https://github.com/<your-username>/serval.git
cd serval
cargo build --release

# macOS / Linux：软链到 PATH（保持仓库目录结构，便于自动定位 daemon/serval_daemon.py）
mkdir -p ~/.local/bin
ln -sf "$(pwd)/target/release/serval" ~/.local/bin/serval

# Windows（PowerShell）：将 target\release 加入用户 PATH，或通过 SERVAL_DAEMON 指定脚本路径
# $env:Path += ";$((Get-Location).Path)\target\release"
```

### 2. 安装 Agent Skill（可选）

仓库内置标准插件市场清单（`.claude-plugin/marketplace.json` 与 `.agents/plugins/marketplace.json`）及独立 [`SKILL.md`](SKILL.md)：

```bash
# 通过 Claude Code / Codex 插件市场一键安装
claude plugin marketplace add <your-username>/serval
claude plugin install serval@serval

codex plugin marketplace add <your-username>/serval
codex plugin add serval@serval

# 或直接从本地克隆软链
mkdir -p ~/.agents/skills/serval
ln -sf "$(pwd)/SKILL.md" ~/.agents/skills/serval/SKILL.md
```

### 3. 验证连通

```bash
serval doctor                     # 一键诊断 Resolve 路径、脚本开关、守护进程与实连延迟
serval status                     # 首次自动拉起常驻 ResolvePython 守护进程
serval api ExportFrame            # 纯 Rust 本地检索 21.2 API（~5 ms，不启守护进程）
serval inspect --window 30        # 一次读取当前工程、完整 trackDetails 及播放头前后 30 秒片段
serval inspect --all-clips --rich # 零截断读取整条大时间线 + 合成模式/媒体类型/链接数
serval audit                      # 只读套底健康体检
serval audit --history 20         # 查看本地 JSONL 写入审计日志
serval diff --a v01 --b v02 --frames 150,640,800  # 双时间线多帧 PSNR 像素级验收对比
```

---

## 常用示例

### 单次 IPC 批量剪辑与调色

```bash
serval do --snapshot --stdin <<'EOF'
[
  {"op": "set_speed", "target": "V1:0", "percentage": 150.0, "pitchCorrection": true},
  {"op": "add_transition", "target": "V1:0", "type": "Cross Dissolve", "duration": 12},
  {"op": "set_fades", "target": "A1:0", "fadeIn": 6, "fadeOut": 12},
  {"op": "trim", "target": {"name": "Text+"}, "duration": 72},
  {"op": "set_cdl", "target": "V1:0", "node": 1, "cdl": {"Slope": "1.05 1.0 0.98", "Saturation": "1.05"}},
  {"op": "add_marker", "frame": 24, "color": "Green", "name": "Approved"}
]
EOF
```

### 安全套底（先 `--dry-run` 预演，再 `--snapshot` 执行）

```bash
# 1. 零写入预演，核对将要套底的片段与静帧区间
serval do --dry-run --snapshot --stdin <<'EOF'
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

# 2. 带自动时间线快照、音频解链与 21.2.1 静帧区间还原正式执行
serval do --snapshot --stdin <<'EOF'
...
EOF
```

### 21.2 原生画面导出（任意页面可用）

```bash
# 单帧导出与 ROI 局部特写
serval frame --out /tmp/preview.jpg --offset 24 --max-dim 1280 --quality 85
serval frame --out /tmp/crop.jpg --tc 01:00:05:00 --roi 0.25,0.25,0.5,0.5 --max-dim 800

# 带时间码标签的缩略图拼图
serval thumbs --out /tmp/sheet.jpg --frames 0,36,72,120 --max-dim 1920
```

### 零冷启 Python 逃生舱、守护进程管理与环境变量

```bash
serval exec --code "result = {'project': project.GetName(), 'timelines': project.GetTimelineCount()}"
serval daemon status | start | stop | restart | log
```

| 环境变量 | 用途 |
| :--- | :--- |
| `SERVAL_PYTHON` | 覆盖守护进程使用的 Python 解释器（默认使用 Resolve 自带的 `ResolvePython`） |
| `SERVAL_DAEMON` | 覆盖 `daemon/serval_daemon.py` 脚本路径 |
| `SERVAL_API_DIR` | 覆盖存放 `DaVinciResolveScript.pyi` / `FusionTools.md` 的目录 |
| `SERVAL_SOCKET` / `SERVAL_PID` / `SERVAL_LOG` | 自定义守护进程 Socket（Windows 下为端点文件）、PID 与日志文件路径 |
| `SERVAL_AUDIT_LOG` | JSONL 写入审计日志路径（Unix 默认 `~/.local/state/serval/audit.jsonl`，Windows 默认 `%LOCALAPPDATA%\serval\audit.jsonl`；设为 `off` 关闭） |
| `RESOLVE_SCRIPT_LIB` | 覆盖 DaVinci Resolve `fusionscript.so` / `fusionscript.dll` 动态库路径 |

---

## 自动化测试（无需运行 Resolve 即可跑 CI）

内置跨平台（已在 macOS 与 Windows 11 双端验证）的完整端到端测试套件，基于真实编译二进制 + Unix Socket / 本机鉴权 TCP 守护进程 + Resolve 21.2.1 Mock（覆盖 21.2.1 新接口、中文 `"静帧"` 自动还原、`--snapshot` 切回、套底/碰撞护栏与超时自动回收）：

```bash
cargo build --release
python3 tests/test_serval.py
```

---

## 开源协议

[MIT](LICENSE)
