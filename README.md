# Serval

English | [简体中文](README.zh-CN.md)

**A 6 ms, zero-dependency Rust CLI, resident daemon, and Agent Skill for DaVinci Resolve Studio 21.2+.**

Serval replaces bloated, high-latency DaVinci Resolve MCP servers with a tiny native CLI (~500 KB) backed by a single persistent `ResolvePython` daemon (Unix Domain Socket on macOS/Linux; `127.0.0.1` TCP + 256-bit auth token on Windows) — built from day one for Resolve 21.2/21.2.1 native editing, visual frame feedback, and real post-production conform/roundtrip guardrails.

---

## Why CLI + Resident Daemon + Skill (instead of a 300-tool MCP)?

Most AI integrations for DaVinci Resolve expose 100–400+ MCP tools or spawn a cold `ResolvePython` subprocess per call. In practice, that causes three bottlenecks:

1. **Context bloat**: Hundreds of MCP tool schemas eat 10k–40k tokens before the agent does any work.
2. **Cold-start & roundtrip tax**: Re-spawning Python and re-handshaking `DaVinciResolveScript.scriptapp("Resolve")` on every edit — plus one LLM turn per API call — turns a 10-step edit into tens of seconds.
3. **Silent timeline corruption**: Raw 1-to-1 API wrappers don't guard against real Resolve quirks (e.g. `DuplicateTimeline` hijacking the active timeline, `AddTake` truncating stills or overwriting linked audio, `ReplaceExistingFilesInPlace` silently failing `SetRenderSettings`, or localized UI `Type` strings like `"静帧"` / `"复合"`).

Serval solves all three:

```text
Agent / Terminal
   │  ~2 ms zero-dep Rust binary (`serval`)
   ▼
Unix Socket (/tmp/serval-<uid>.sock)  |  Windows: 127.0.0.1 TCP + 256-bit token
   │  Single persistent `ResolvePython` daemon (auto-starts, auto-recycles on timeout)
   ▼
DaVinci Resolve Studio 21.2+  (persistent `scriptapp("Resolve")` handle)
```

- **Zero MCP token overhead**: Works out of the box with Claude Code, Cursor, Codex, Antigravity, shell pipelines, and humans via a compact [`SKILL.md`](SKILL.md).
- **2-turn agent workflow**: `serval inspect` / `serval audit` in 1 call → `serval do --dry-run` preview → `serval do --snapshot` batch execution in 1 call.
- **Pure-Rust local API search**: `serval api` searches Resolve's local `DaVinciResolveScript.pyi` and `FusionTools.md` in **~4–5 ms** without touching Python or Resolve.

---

## Measured Benchmarks (DaVinci Resolve Studio 21.2.1.7)

All numbers below were measured end-to-end against live **DaVinci Resolve Studio 21.2.1.7** projects on both **macOS** and **Windows 11**:

### macOS (Apple Silicon, Unix Domain Socket)

| Operation | `serval` CLI (End-to-End) | Daemon Internal | Cold `ResolvePython` (Process Only) | Pure Speedup |
| :--- | ---: | ---: | ---: | ---: |
| `serval api ExportFrame` (Rust local `.pyi`) | **4.7–7.3 ms** | N/A (no daemon) | — | Instant |
| `serval status` (10x warm median) | **6.5 ms** (min **5.8 ms**) | **2.8 ms** | 49.8 ms | **7.7×** |
| `serval exec` zero-cold-start Python (5x median) | **6.9 ms** (min **5.8 ms**) | **2.5 ms** | 49.8 ms | **7.2×** |
| `serval inspect` full timeline snapshot (5x median) | **26.9 ms** | **22.3 ms** | 60.9 ms | **2.3×** |
| `serval audit` read-only conform health report | **28.6 ms** | **23.8 ms** | — | 1 call |
| 10-op batch (`serval do` vs 10x cold calls) | **62.9 ms** | **55.7 ms** | 476.4 ms | **7.6×** (+ eliminates 9 LLM turns) |
| 10-op Resolve 21.2 edit batch (speed/trim/fade/transition/OFX/props/markers/color/gaps) | **283.2 ms** | **278.7 ms** | — | 1 IPC call |
| 21.2.1 `trim` on `Text+` via `SetEnd` (`duration=72`) | **21.5 ms** | **17.0 ms** | — | Native 21.2.1 |
| 21.2.1 `decompose_compound` (`DecomposeInPlace`) | **25.0 ms** | **20.6 ms** | — | Native 21.2.1 |
| `serval frame` 1280×720 / `--roi` 800×450 (`ExportFrame`) | **271.1 / 21.5 ms** | **266.2 / 14.8 ms** | — | Works on Edit page |
| `serval thumbs` 2×2 labelled sheet (`ExportThumbnails`, 3927×2247) | **514.1 ms** | **509.1 ms** | — | Visual feedback |

### Windows 11 (x86_64 MSVC, `127.0.0.1` TCP + 256-bit HMAC Token)

| Operation | `serval.exe` CLI (End-to-End) | Daemon Internal | Cold `ResolvePython.exe` | Pure Speedup |
| :--- | ---: | ---: | ---: | ---: |
| `serval api ExportFrame` (Rust local `.pyi`) | **8.5–10.2 ms** | N/A (no daemon) | — | Instant |
| `serval status` (10x warm median) | **8.7–10.4 ms** (min **6.1 ms**) | **2.9–4.8 ms** | 47.5 ms | **4.6–5.5×** |
| `serval exec` zero-cold-start Python (5x median) | **12.0 ms** (min **9.1 ms**) | **5.4 ms** | 47.5 ms | **3.9×** |
| `serval inspect` full timeline snapshot (5x median) | **13.4 ms** (min **13.0 ms**) | **7.3 ms** | 47.3 ms | **3.5×** |
| 10-op batch (`serval do` vs 10x cold calls) | **20.9 ms** | **14.9 ms** | 407.7 ms | **19.5×** (+ eliminates 9 LLM turns) |
| 10-op Resolve 21.2 edit batch (all native ops + param repair) | **223.0 ms** | **216.0 ms** | — | 1 IPC call |
| 21.2.1 `decompose_compound` (`DecomposeInPlace`) | **34.6 ms** | **27.2 ms** | — | Native 21.2.1 |
| `serval frame` 1280×720 / `--roi` (`ExportFrame`) | **23.7 / 15.6 ms** | **16.3 / 7.7 ms** | — | Works on Edit page |
| `serval thumbs` 2×2 labelled sheet (`ExportThumbnails`) | **39.9 ms** | **32.2 ms** | — | Visual feedback |
| 21.2.1 OTIO export + `import_timeline` (`setProjectSettings=False`) | **290.8 ms** | **256.6 ms** | — | Native 21.2.1 |

---

## Battle-Tested Resolve 21.2+ Guardrails

Every mutating workflow supports `--dry-run` (zero writes to Resolve) and `--snapshot` (timeline backup). Serval never calls `SaveProject()` automatically.

| Guardrail | What Breaks in Raw Resolve Scripting | How Serval Handles It |
| :--- | :--- | :--- |
| **`--snapshot` timeline restore** | `DuplicateTimeline()` silently switches the active timeline to the duplicate, causing subsequent edits to mutate the backup. | Immediately calls `SetCurrentTimeline(original)` after duplicating so the snapshot stays untouched. |
| **Localized `ClipProperty("Type")`** | Non-English Resolve UIs return localized strings (e.g. `"静帧"`, `"复合"`, `"时间线"`), breaking `"Still"` / `"Compound"` checks. | Normalizes localized types (EN/ZH/JA/EU) + still file-extension fallback across conform & audit. |
| **1-frame still clamping in `AddTake`** | Resolve 21.2.1 clamps 1-frame stills after `AddTake`/`SelectTakeByIndex` (and truncates to 250f when range is omitted). | Passes explicit `(0, duration)` and auto-restores original `[start, end]` via 21.2.1 `SetStart`/`SetEnd` (expand-first order). |
| **Audio link-group protection** | Calling `AddTake` on linked video+audio clips can overwrite or desync linked audio. | Unlinks the full `[clip] + GetLinkedItems()` group before `AddTake`, returns `savedLinkGroups`, and restores links in `finalize_takes`. |
| **Transition safety** | Passing transitions to `AddTake` fails or drops adjacent transitions silently. | Filters out transitions before `AddTake` and verifies per-track transition counts before/after. |
| **Safe `ReplaceClipPreserveSubClip`** | Global MediaPool replacements silently break reversed clips or frame-count/FPS mismatches across timelines. | `--dry-run` audits timeline usage, flags reversed clips, runs `ffprobe` FPS/frame comparison, and live mode diffs video-track positions before/after. |
| **Collision-guarded `batch_append`** | `AppendToTimeline` silently truncates/overwrites clips on occupied track slots. | Pre-checks target-track occupancy, blocks collisions (or reports them in `--dry-run`), and supports `chainFromEnd` using actual `GetEnd()`. |
| **Verified `batch_move_clips`** | `MoveClips` can silently drop items in large batches or fail on nested paths. | Resolves folders step-by-step, chunks `<= 60` clips per call, and verifies every UUID landed via independent readback. |
| **Deliver & roundtrip quirks** | Passing `ReplaceExistingFilesInPlace` makes `SetRenderSettings` return `False`; `MarkOut` is inclusive (`end - 1`). | Strips `ReplaceExistingFilesInPlace` with a warning, handles `MarkIn == 0`, computes `MarkOut = endFrame - 1`, and exposes 21.2.1 `RenderAtSourceResolution`, `DisableSizingAndBlankingOutput`, `FlatPass`, and `setProjectSettings=False`. |
| **`PageGuard` & safe reconnect** | Ops like `ApplyAutoColor` fail silently on the Edit page; blind retries on dropped IPC can double-apply writes. | Automatically switches to `color` and restores the previous page (`PageGuard`), retries transport drops **only** on read-only/dry-run commands, and auto-falls back to macOS LAN-IP/`pinghosts`. |
| **JSONL audit log & diagnostic errors** | Silent `None` failures and opaque tracebacks make agent recovery and team post-mortems painful. | Every live `serval do` writes a `0600` JSONL audit entry (`serval audit --history`), errors return structured `{code, message, fix, retryable}`, unknown ops suggest closest matches, and near-miss param aliases auto-repair. |

---

## Requirements & Platform Support

- **DaVinci Resolve Studio 21.2+** (21.2.1+ recommended for `SetStart`/`SetEnd`, `Folder.SetName`, `DecomposeInPlace`, and roundtrip render flags).
  > External scripting requires the **Studio** license: **Preferences → System → General → External scripting using = Local**.
- **Rust toolchain** (`cargo`, Edition 2021) to build the zero-dependency CLI binary.

| Platform | Status | Transport |
| :--- | :--- | :--- |
| **macOS** (Apple Silicon & Intel) | Verified live on Resolve Studio 21.2.1.7 | Unix Domain Socket (`/tmp/serval-<uid>.sock`) |
| **Linux** (`/opt/resolve`) | Supported (auto-detects `/opt/resolve` paths) | Unix Domain Socket (`/tmp/serval-<uid>.sock`) |
| **Windows 11** (`x86_64-pc-windows-msvc`) | Verified live on Resolve Studio 21.2.1.7 | Ephemeral `127.0.0.1` TCP + 256-bit auth token (`%LOCALAPPDATA%\serval\serval.endpoint`) |

---

## Quickstart

### 1. Build & Install the CLI

```bash
git clone https://github.com/rWindz7/Serval.git
cd Serval
cargo build --release

# macOS / Linux: symlink onto PATH (keeps `daemon/serval_daemon.py` discoverable relative to the repo)
mkdir -p ~/.local/bin
ln -sf "$(pwd)/target/release/serval" ~/.local/bin/serval

# Windows (PowerShell): add target\release to your user PATH, or point SERVAL_DAEMON to daemon\serval_daemon.py
# $env:Path += ";$((Get-Location).Path)\target\release"
```

### 2. Install the Agent Skill (Optional)

Serval ships ready-to-use plugin marketplace manifests (`.claude-plugin/marketplace.json` and `.agents/plugins/marketplace.json`) as well as a standalone [`SKILL.md`](SKILL.md):

```bash
# Via Claude Code / Codex plugin marketplace
claude plugin marketplace add rWindz7/Serval
claude plugin install serval@serval

codex plugin marketplace add rWindz7/Serval
codex plugin add serval@serval

# Or symlink directly from a local checkout
mkdir -p ~/.agents/skills/serval
ln -sf "$(pwd)/SKILL.md" ~/.agents/skills/serval/SKILL.md
```

### 3. Verify Connection

```bash
serval doctor                     # Diagnose paths, scripting prefs, daemon, and live probe
serval status                     # Auto-starts the resident ResolvePython daemon
serval api ExportFrame            # Pure-Rust local API lookup (~5 ms, no daemon)
serval inspect --window 30        # Project + timeline + trackDetails + clips within ±30s of playhead
serval inspect --all-clips --rich # Full un-truncated timeline with compositeMode/mpiType/linkedCount
serval audit                      # Read-only conform health report
serval audit --history 20         # Newest JSONL write-audit entries, including rotated archives
serval diff --a v01 --b v02 --frames 150,640,800  # Frame-by-frame PSNR visual diff between two timelines
```

---

## Usage Examples

### Batch Edit & Grade in One IPC Turn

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

### Safe Conform with `--dry-run` Preview

```bash
# 1. Preview exact impact (zero mutations to Resolve)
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

# 2. Execute with automatic timeline snapshot, audio unlink, and 21.2.1 still-range restore
serval do --snapshot --stdin <<'EOF'
...
EOF
```

### Visual Frame Feedback (Resolve 21.2 Native, Works on Any Page)

```bash
# Single frame (full or ROI crop)
serval frame --out /tmp/preview.jpg --offset 24 --max-dim 1280 --quality 85
serval frame --out /tmp/crop.jpg --tc 01:00:05:00 --roi 0.25,0.25,0.5,0.5 --max-dim 800

# Labelled contact sheet
serval thumbs --out /tmp/sheet.jpg --frames 0,36,72,120 --max-dim 1920
```

### Zero-Cold-Start Python Escape Hatch

```bash
serval exec --code "result = {'project': project.GetName(), 'timelines': project.GetTimelineCount()}"
```

### Daemon Control & Environment Variables

```bash
serval daemon status | start | stop | restart | log
```

| Env Variable | Purpose |
| :--- | :--- |
| `SERVAL_PYTHON` | Override Python interpreter (defaults to Resolve's bundled `ResolvePython`) |
| `SERVAL_DAEMON` | Override path to `daemon/serval_daemon.py` |
| `SERVAL_API_DIR` | Override directory containing `DaVinciResolveScript.pyi` / `FusionTools.md` |
| `SERVAL_SOCKET` / `SERVAL_PID` / `SERVAL_LOG` | Custom daemon socket (or Windows endpoint file), PID, and log paths |
| `SERVAL_AUDIT_LOG` | Path to JSONL write audit log (default `~/.local/state/serval/audit.jsonl` on Unix, `%LOCALAPPDATA%\serval\audit.jsonl` on Windows; set `off` to disable) |
| `RESOLVE_SCRIPT_LIB` | Override path to DaVinci Resolve's `fusionscript.so` / `fusionscript.dll` library |

---

## Testing (No Live Resolve Required)

Serval ships with a cross-platform mock end-to-end test suite (verified on macOS and Windows 11) covering the real compiled Rust binary, Unix-socket / authenticated localhost-TCP daemon auto-spawn, all 21.2.1 operations, conform guardrails, localized `"静帧"` handling, `--snapshot` timeline restoration, and timeout daemon auto-recycling:

```bash
cargo build --release
python3 tests/test_serval.py
```

---

## License

[MIT](LICENSE)
