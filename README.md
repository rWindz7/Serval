# Serval

English | [简体中文](README.zh-CN.md)

Serval lets an AI agent, a shell script, or a person edit DaVinci Resolve Studio 21.2+ from the command line. It is a small Rust CLI that talks to one resident `ResolvePython` daemon, plus a [`SKILL.md`](SKILL.md) that teaches an agent how to use it.

```text
agent or terminal
    │   serval  (Rust, one 540 KB binary, no crate dependencies)
    ▼
Unix socket  /tmp/serval-<uid>.sock      Windows: 127.0.0.1 TCP + 256-bit token
    │
    ▼
resident ResolvePython daemon  (keeps one scriptapp("Resolve") handle open)
    │
    ▼
DaVinci Resolve Studio 21.2+
```

## What you get

- **One call reads the whole workspace.** `serval inspect` returns the project, the current timeline, per-track metadata, clips, and optional `--include-transcript` spoken text and speakers. `serval audit` returns a read-only conform health report: offline media, retimed and reversed clips, resolution and FPS mismatches, active takes, and compound clips. `serval fusion`, `serval grade` (timeline, clip, photo, node stack layers, or timecode/track lookup), `serval luts` (including `--read` for DCTL source files), and `serval jobs` read Fusion comps, node graphs with active color management, LUT/DCTL files, and the status of AI and render jobs.
- **One call runs a batch of edits.** `serval do` takes a JSON list of operations and runs them in one round trip. It knows 95 operations, from trims, speed changes, fades, and transitions to CDL grades (including ASC `.cc`/`.ccc`/`.cdl` files), markers, edits inside compound clips, render jobs, take-based conform, Fusion comp edits, LUT/DCTL files, transcriptions, and Resolve's AI jobs. By default a batch stops on the first failing operation (including structured `ok: false` results); pass `--continue-on-error` to keep going.
- **Every write can be previewed and backed up.** `--dry-run` reports what would change and writes nothing to Resolve. `--snapshot` duplicates the timeline first. Serval never calls `SaveProject()` on its own.
- **The agent can see the result.** `serval frame` and `serval thumbs` export a frame or a labelled contact sheet with Resolve's native `ExportFrame` and `ExportThumbnails`, across timelines (including timecode bounds), timeline items, media pool clips, and photo albums, on any page. `serval diff` compares two timelines frame by frame with PSNR, on JPEGs scaled to `--max-dim` (640 by default).
- **API lookup without Resolve.** `serval api` searches the local `DaVinciResolveScript.pyi`, `FusionTools.md`, and ResolveMCP's `fusion_api.pyi` and `ui_api.pyi` (`--stub resolve|fusion|ui|all`). It needs no running Resolve, and it does not start the daemon. `serval api --doc` and `--changelog` read the local Developer README, the DCTL and Fusion tool references, and the scripting changelog.
- **Errors an agent can act on.** Errors come back as `{code, message, fix, retryable}`. An unknown operation name returns the closest matches. Every live `serval do` writes an entry to a local JSONL audit log that `serval audit --history` reads back.

## Why a CLI instead of an MCP server

An agent that drives Resolve through an MCP server usually loads one tool schema per API call it might make, and spends one model turn per call. Serval takes a different route:

- The agent reads one `SKILL.md` (about 26 KB) and then calls a single binary. There are no tool schemas to load.
- A typical edit takes two agent turns: `serval inspect` to read the state, then `serval do --dry-run` and `serval do --snapshot` to preview and apply the whole batch.
- The daemon stays connected to Resolve. A command that needs Resolve does not start a Python process or repeat the `scriptapp("Resolve")` handshake.
- The daemon handles Resolve's scripting quirks, so the agent does not have to rediscover them. The [guardrails](#guardrails-for-real-resolve-behavior) section lists them.

Serval works with any agent that can run a shell command, such as Claude Code, Codex, Cursor, and Antigravity.

## Measured performance

### macOS

Apple M2 Ultra, macOS 27.3, DaVinci Resolve Studio 21.2.1.7, measured with Serval 0.0.1 on 2026-12-11. The project is in a network project library and the current timeline has 30 tracks and 677 clips. End-to-end times include starting the `serval` process. Commands were run 20 times (cold start 10 times) and the table shows the median.

![Bar chart of end-to-end time per call on macOS](assets/bench/macos-latency.en.svg)

| Command | End-to-end median | Notes |
| :--- | ---: | :--- |
| `serval daemon status` | 5.0 ms | Does not call Resolve. |
| `serval api ExportFrame` | 6.2 ms | A search in Rust at that time. Now a running daemon searches, or else a new Python process. |
| `serval status` | 14.5 ms | |
| `serval exec` (one-line script) | 13.5 ms | |
| A new `ResolvePython` process that connects and reads the same status | 65.5 ms | What each call costs without the daemon. |

Commands that read every clip spend their time in Resolve's API, so they grow with the size of the timeline. In 0.0.1 every value was an API call of its own, at about 0.2 ms each. Daemon-side medians on the same 677-clip timeline, 15 runs each:

![Bar chart of daemon-side time for commands that read every clip on macOS](assets/bench/macos-full-timeline.en.svg)

| Command | Daemon-side median |
| :--- | ---: |
| `serval inspect` | 287 ms |
| `serval audit` | 597 ms |
| `serval inspect --all-clips --rich` | 1,788 ms |

#### Fewer calls to Resolve

Later versions than 0.0.3 read many values with one Lua script inside Resolve, and the operations of a batch share what was looked up. On Resolve 21.2.2.9 a value takes about 0.12 ms as a call of its own and about 0.025 ms inside a script, both at best. The table counts the calls for a mock timeline with 677 clips on 30 tracks, in a project with 21 timelines and 1,000 clips in the media pool:

| Command | Calls before | Calls now |
| :--- | ---: | ---: |
| `serval status` | 11 | 1 script |
| `serval inspect` | 1,492 | 1 and 3 scripts |
| `serval audit` | 4,373 | 3 and 4 scripts |
| `serval inspect --all-clips --rich --edit` | 14,077 | 1 and 8 scripts |
| One operation on a clip by id | 747 | 8 |
| 50 operations on clips by id | 36,860 | 155 |
| 50 `append_clips` operations | 152,010 | 355 and 1 script |

A script still reads every value, but an operation that names a clip by id no longer searches the timeline for it. Both versions were also run in turns on a real timeline of this size (Resolve 21.2.2.9 on macOS, a local project library, 200 clips in the media pool, 2 to 12 runs each). The Mac was very busy with other work, so only the ratios of the best times are given:

| Command | Times faster |
| :--- | ---: |
| `serval inspect` | 4 |
| `serval inspect --all-clips --rich` | 9 |
| `serval audit` | 17 |
| One operation on a clip by id | 157 |
| 50 operations on clips by id | 137 |
| 50 operations on clips by name | 52 |
| 50 `append_clips` operations | 53 |

On a small timeline the gain is small: with 11 clips `serval inspect` is about 2 times faster, and `serval status` hardly changes, because most of its time goes into starting the `serval` process.

### Windows 11

Intel Core i9-14900K, DaVinci Resolve Studio 21.2.1.7 on a local project library, measured on 2026-12-09 with a small test project. The last column is the time to start a new `ResolvePython` process, before it connects to Resolve.

![Bar chart comparing serval with a new ResolvePython process on Windows 11](assets/bench/windows-latency.en.svg)

| Command | End-to-end median | New `ResolvePython` process |
| :--- | ---: | ---: |
| `serval status` | 8.7 to 10.4 ms | 47.5 ms |
| `serval exec` | 12.0 ms | 47.5 ms |
| A 10-operation `serval do` batch | 20.9 ms | 407.7 ms as 10 separate cold calls |
| `serval frame` at 1280 px | 23.7 ms | |
| `serval thumbs`, 2×2 sheet | 39.9 ms | |

## Guardrails for real Resolve behavior

Each row is a behavior of Resolve 21.2 that breaks naive scripts, and what Serval does about it. The test suite covers each one with a mock that reproduces the behavior.

| Resolve behavior | What Serval does |
| :--- | :--- |
| `DuplicateTimeline()` switches the active timeline to the copy, so later edits land on the backup. | `--snapshot` switches back to the original timeline right after the copy. |
| Localized Resolve UIs return a translated `ClipProperty("Type")`, such as `"静帧"` for a still. | Serval recognizes still types in English, Chinese, Japanese, German, French, and Spanish and falls back to the file extension. It recognizes compound types in English, Chinese, and Japanese, and in any language through `GetCompoundClip` on 21.2.2 or later. |
| `AddTake` and `SelectTakeByIndex` clamp a 1-frame still, and `AddTake` without a range truncates to 250 frames. | Serval passes an explicit range and restores the original start and end with `SetStart` and `SetEnd`, extending before shrinking. |
| `AddTake` on a linked video and audio clip can overwrite or desync the audio. | Serval unlinks the whole link group first, returns `savedLinkGroups`, and relinks in `finalize_takes`. |
| `AddTake` fails on transitions or corrupts them. | Serval skips transitions and compares per-track transition counts before and after. |
| `ReplaceClipPreserveSubClip` replaces media everywhere it is used, including reversed clips and clips with a different frame rate. | `replace_clip_safe --dry-run` counts the uses in the project and in the current timeline, flags reversed clips in the current timeline, and compares FPS and frame count with `ffprobe`. A live run compares video-track positions before and after. |
| `AppendToTimeline` overwrites clips that already occupy the target slot. | `batch_append` checks the target track first and blocks a collision, or reports it in `--dry-run`. Stills need an explicit frame range. |
| `MoveClips` can drop items in large batches. | `batch_move_clips` moves at most 60 clips per call and reads back every clip's new folder. |
| `SetRenderSettings` returns `False` when it receives `ReplaceExistingFilesInPlace`, `MarkOut` is inclusive, and settings of one job carry over to the next. | Serval removes that key with a warning, sets `MarkOut` to `endFrame - 1`, and rejects a job that omits a key an earlier job set, or reloads the `preset` before that job if one is given. |
| On a compound clip (21.2.2), `SetTrackLock`, `SetTrackEnable`, `DeleteClips` and `SetCurrentTimecode` only work after `OpenInTimeline` opens it in a timeline tab. | The `compound_*` ops that need it open the compound clip, then switch back to the original timeline and page and report `restored`. |
| Some operations, such as `ApplyAutoColor`, do nothing outside the Color page. | Serval switches to the page the operation needs and switches back afterwards. |
| Resolve's script objects return `None` for a method they do not have, so a typo surfaces later as `'NoneType' object is not callable`. | Operations fail with `UNSUPPORTED_API`, naming the class and method. `serval exec` adds a fix that points to `serval api`. |
| After a Text+ is extended, `SetInput` without a time does nothing, because the comp's current time is past its range. | `fusion_set_inputs` always passes the comp's render start, or the `time` you give, and reads every value back. |
| `ImportFusionComp` replaces the comp that is currently loaded instead of adding one, although the API stub says it adds. | `import_fusion_comp` returns the comp list after the import and `added: false`. Load the comp you want replaced first. |
| In a fresh process, `CopySettings` returns no tools until the Fusion bridge can build ordered Lua tables. | Serval prepares the bridge before every Fusion read. |
| Retrying a write after a lost connection can apply the write twice. | The daemon reconnects and retries once only for read-only and `--dry-run` commands. A failed write returns an error that tells the caller to run `serval inspect` before trying again. |

## Requirements and platforms

- DaVinci Resolve **Studio** 21.2 or later. 21.2.1 or later is needed for `SetStart`, `SetEnd`, `Folder.SetName`, `DecomposeInPlace`, and the 21.2.1 render flags. The `compound_*` ops and the compound clip contents in `inspect --edit` need 21.2.2; on 21.2.1, `inspect` leaves the contents out.
- External scripting turned on in Resolve: **Preferences > System > General > External scripting using > Local**.
- A Rust toolchain (`cargo`) to build the CLI.

| Platform | Status | Transport |
| :--- | :--- | :--- |
| macOS (Apple Silicon) | Tested against Resolve Studio 21.2.1.7; smoke-tested on 21.2.2.9 | Unix socket `/tmp/serval-<uid>.sock` |
| Windows 11 (`x86_64-pc-windows-msvc`) | Tested against Resolve Studio 21.2.1.7 | `127.0.0.1` TCP on a random port, with a 256-bit token stored in `%LOCALAPPDATA%\serval\serval.endpoint` |
| Linux | Not tested. Serval looks for Resolve under `/opt/resolve`. | Unix socket `/tmp/serval-<uid>.sock` |

## Quickstart

### 1. Build the CLI

```bash
git clone https://github.com/rWindz7/Serval.git
cd Serval
cargo build --release
```

On macOS or Linux, link the binary onto your `PATH`. The link keeps `daemon/serval_daemon.py` findable next to the checkout.

```bash
mkdir -p ~/.local/bin
ln -sf "$(pwd)/target/release/serval" ~/.local/bin/serval
```

On Windows, add `target\release` to your user `PATH`, or set `SERVAL_DAEMON` to the full path of `daemon\serval_daemon.py`.

### 2. Install the agent skill

To install from the plugin marketplace in Claude Code:

```bash
claude plugin marketplace add rWindz7/Serval
claude plugin install serval@serval
```

To install in Codex:

```bash
codex plugin marketplace add rWindz7/Serval
codex plugin add serval@serval
```

To use a local checkout with any agent that reads `~/.agents/skills`:

```bash
mkdir -p ~/.agents/skills/serval
ln -sf "$(pwd)/SKILL.md" ~/.agents/skills/serval/SKILL.md
```

### 3. Check the connection

```bash
serval doctor
serval status
```

`serval doctor` checks the Resolve paths, both scripting preferences (External scripting and Automatic scripted actions), the daemon, and a live connection. Settings that work but loosen security, Network scripting or Allow all, are listed under `warnings`. `serval status` starts the daemon if it is not running. `serval launch` starts Resolve if it is not running and waits until Serval connects.

After updating Serval, run `serval daemon restart` so that the new version takes over.

## Examples

Read the workspace:

```bash
serval inspect --window 30          # clips within 30 seconds of the playhead
serval inspect --all-clips --rich   # every clip, with composite mode and link count
serval audit                        # read-only conform health report
serval audit --history 20           # the newest 20 audit log entries
serval inspect --edit --tracks V1,A1 --range 01:00:00:00..01:00:10:00   # source range, speed, fades, clip markers, compound clip contents
serval inspect --include-transcript # clip-mapped transcription text and speakers
serval grade --target V1:0          # node graph and color management (--source item|timeline|photo, --layer N, --tc TC, --track N)
serval luts --read Film/look.dctl   # read a DCTL source file under Resolve's LUT folder
serval jobs                         # scene detection, transcription, quick export, render queue
```

Edit and grade in one call, with a timeline backup first:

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

Preview a conform without writing anything, then run it:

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

Export frames for visual review:

```bash
serval frame --out /tmp/preview.jpg --offset 24 --max-dim 1280 --quality 85
serval frame --out /tmp/crop.jpg --tc 01:00:05:00 --roi 0.25,0.25,0.5,0.5 --max-dim 800
serval frame --out /tmp/item.jpg --target V1:0 --tc 01:00:05:00     # from one clip, ungraded media with --source clip
serval thumbs --out /tmp/sheet.jpg --frames 0,36,72,120 --max-dim 1920
serval thumbs --out /tmp/even.jpg --count 12 --start 01:00:00:00 --end 01:01:00:00
serval thumbs --out /tmp/clip.jpg --source clip --clip A001_RAW.mov --count 6
serval diff --a v01 --b v02 --frames 150,640,800
```

Read and edit Fusion comps:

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

Run Python in the resident interpreter, where `resolve` and `project` are already defined:

```bash
serval exec --code "result = {'project': project.GetName(), 'timelines': project.GetTimelineCount()}"
```

Manage the daemon:

```bash
serval daemon status    # or: start, stop, restart, log
```

The daemon exits by itself after 10 minutes without a request, and the next command starts a new one. What `serval exec` scripts kept in Python modules is gone then. Set `SERVAL_IDLE_TIMEOUT` to change the time.

`stop` and `restart` do not interrupt a running command; they return `DAEMON_BUSY`, and the daemon exits when the command ends. Add `--force` to kill the daemon if the command has not ended after about 8 seconds, then check the timeline with `serval inspect`, because the command may be half done.

## Environment variables

| Variable | Purpose |
| :--- | :--- |
| `SERVAL_PYTHON` | Python interpreter for the daemon, 3.9 or later. Defaults to Resolve's bundled `ResolvePython`. |
| `SERVAL_DAEMON` | Path to `daemon/serval_daemon.py`. The file must exist. |
| `SERVAL_API_DIR` | Directory that contains `DaVinciResolveScript.pyi`, `FusionTools.md`, and the files `api --doc` and `--changelog` read. It replaces every default location, including the installed ResolveMCP. |
| `SERVAL_RESOLVE_MCP` | Path to the ResolveMCP binary that `serval api` reads `fusion_api.pyi` and `ui_api.pyi` from. Defaults to the one in the Resolve installation. |
| `SERVAL_LUT_DIR` | Resolve's LUT folder for `serval luts` and LUT file operations. |
| `SERVAL_SOCKET`, `SERVAL_PID`, `SERVAL_LOG` | Daemon socket (the endpoint file on Windows), PID file, and log file. With only `SERVAL_SOCKET` set, the PID file is `<SERVAL_SOCKET>.pid`. |
| `SERVAL_AUDIT_LOG` | JSONL audit log path. Defaults to `~/.local/state/serval/audit.jsonl`, or `%LOCALAPPDATA%\serval\audit.jsonl` on Windows. Set it to `off` to turn the log off. Each call reads it, so a change needs no daemon restart. |
| `SERVAL_IDLE_TIMEOUT` | Seconds without a request after which the daemon exits. Defaults to 600; `0` keeps it running. The daemon reads it when it starts. |
| `SERVAL_LUA` | How the daemon reads many values at once: with one Lua script inside Resolve (`1`) or with a call for each value (`0`). By default it uses the script on macOS with Resolve 21.2.x, where this was tested. The daemon reads it when it connects to Resolve. |
| `RESOLVE_SCRIPT_LIB` | Path to Resolve's `fusionscript.so` or `fusionscript.dll`. |

Relative paths in flags, operations, and scripts resolve against the directory you run `serval` in.

## Tests

The tests do not need Resolve. They run the compiled binary against a mock Resolve that reproduces the behaviors in the guardrails table. CI runs them on macOS, Windows, and Linux.

```bash
cargo build --release
cargo test --release
python3 tests/test_serval.py
```

## License

[MIT](LICENSE)
