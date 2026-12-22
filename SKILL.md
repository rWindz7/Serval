---
name: serval
description: Fast CLI & resident daemon (`serval`) for driving DaVinci Resolve Studio 21.2+ with minimal roundtrips. Use instead of slow MCP tools for inspecting projects/timelines, batch editing/grading/rendering, exporting frames, and searching Resolve 21.2 APIs.
---

# Serval — Fast DaVinci Resolve 21.2.1+ CLI

Binary: `serval` (installed on `PATH`; see `README.md` for build/install instructions).
Architecture: zero-dependency Rust CLI (~2 ms startup) → Unix Domain Socket (macOS/Linux) or authenticated `127.0.0.1` TCP (Windows) → single resident `ResolvePython` daemon holding a persistent `DaVinciResolveScript` handle. Daemon auto-starts on first command.

## Default 2-Turn Workflow (Fastest)

1. **Inspect & audit once**: grab current project/timeline/clips or run conform health check in ONE call:
   ```bash
   serval doctor                       # Resolve paths, both scripting prefs (+ `warnings` for Network / Allow all), daemon, live probe
   serval inspect --window 30          # ±30s around playhead (always includes per-track `trackDetails`)
   serval inspect --all-clips --rich   # full un-truncated timeline + compositeMode/mpiType/linkedCount
   serval inspect --media --markers    # also include media pool bins and timeline markers
   serval audit                        # conform health check: offline/retime/reverse/mismatch/takes
   serval audit --history 20           # newest write-audit entries, current log then rotated .1–.5 archives (no daemon wakeup)
   serval inspect --edit --tracks V1,A1 --range 01:00:00:00..01:00:10:00   # + src range, speed, fades, clip markers, flags (defaults omitted), compound clip contents (21.2.2+)
   serval inspect --include-transcript # + clip-mapped spoken words & speakers per clip (single GetClipProperty() per source)
   serval fusion                       # every Fusion comp: tools, pos, non-default inputs, links "Tool.Output", keyframes
   serval grade --target V1:0          # node graph (tools, label, LUT, CDL) + active color management (--source item|timeline|photo, --layer N, --tc TC, --track N)
   serval luts --read Film/look.dctl   # read a DCTL source file under Resolve's LUT root (or `serval luts [--kind lut|dctl]`)
   serval jobs                         # async status: scene cuts, subtitles, transcription, quick export, smart reframe, renders
   ```
2. **Dry-run first, then batch execute once**: always preview risky writes with `--dry-run` (zero mutations to Resolve), then run with `--snapshot` (duplicates timeline once before the batch; never auto-saves project):
   ```bash
   serval do --dry-run <<'EOF'
   [
     {"op": "add_take_conform", "mappings": [{"target": "V1:0", "newMediaName": "A001_RAW.MOV"}], "colorAfter": "Teal"}
   ]
   EOF
   serval do --snapshot <<'EOF'
   [
     {"op": "set_speed", "target": "V1:0", "percentage": 150.0, "ripple": true},
     {"op": "add_transition", "target": "V1:0", "type": "Cross Dissolve", "duration": 12},
     {"op": "set_fades", "target": "A1:0", "fadeIn": 6, "fadeOut": 12},
     {"op": "set_lut", "target": "V1:0", "node": 1, "path": "Film Looks/Rec709 Kodak 2383 D65.cube"},
     {"op": "add_marker", "frame": 24, "color": "Blue", "name": "Cut 1"}
   ]
   EOF
   ```

## Target Selectors (`target`)

- `"playhead"` (default if omitted) — video item at playhead
- `"selected"` — currently selected timeline clips
- `"all"` — all items on timeline
- `"V1:0"` / `"A1:-1"` — shorthand for track + 0-based clip index (negative indexes from end)
- `{"track": "V1"}` — all items on V1
- `{"id": "<uniqueId>"}` or `{"ids": [...]}` — exact unique ID(s)
- `{"name": "A001"}` — exact or case-insensitive substring match
- A blank name, `ids` that is not a list, or a non-integer `index` fails with `INVALID_PARAMS`
- CLI `--target` (`frame`, `thumbs`, `grade`, `fusion`) takes the same strings, or a JSON object: `--target '{"name": "Text+"}'` (in `serval do` JSON, a string starting with `{` matches a clip name literally; pass a JSON object for structured selectors)

## Built-in Batch Ops (`serval do`)

Flags must be JSON `true` or `false`; `null` means the default. Relative paths (also in `exec` scripts) resolve against the directory `serval` runs in.

- **Project / Nav**: `open_page` (`page`), `save_project`, `load_project` (`name`), `set_timeline` (`name`), `create_timeline` (`name`, `timecode?`), `duplicate_timeline` (`name`), `set_timecode` (`tc`), `import_timeline` (`path`, `timelineName?`, `importSourceClips?`, `sourceClipsPath?`, `sourceClipsFolders?: "Master/..." or a list`, `setProjectSettings?`, `options?`)
- **Media**: `import_media` (`paths`: file paths or `{FilePath, StartIndex, EndIndex}` for image sequences; returns `imported`, `alreadyInPool`, `failed`), `create_bin` (`name`, `under?`: `"current"` or a bin path, default the root; `select?` default true), `rename_bin` (`path`, `name` — 21.2.1 native `Folder.SetName`), `append_clips` (`clips: [{mediaName|name, mediaId|id, mediaPath, startFrame?, endFrame?, mediaType?, trackIndex?, recordFrame?}]`; a name matching several media pool items fails with `AMBIGUOUS_TARGET`, and so does a path shared by several items — use a `mediaId` from `details.ids`)
- **Edit (21.2.1 native)**: `add_track` (`trackType`, `subType?`), `delete_track`, `set_track_name` (`trackType`/`trackIndex`/`name` or batch `tracks: [...]`), `set_track_enabled` (`enabled` or `tracks`), `set_track_locked` (`locked` or `tracks`), `delete_clips` (`target`, `ripple?`), `delete_gaps`, `trim` (`target`, `start?`, `end?`, `duration?`, `leftOffset?`, `rightOffset?`, `linked?`, `subframe?` — use `start`/`end`/`duration` for Text+, Fusion comps, generators, adjustment clips), `decompose_compound` (`target`, `decomposeLinked?`), `move` (`target`, `trackIndex?`, `startFrame?`, `linked?`, `subframe?`), `move_items` (`target`, `trackIndex?`, `startFrame?`, `moveLinkedItems?`, `subframePrecision?` — group `Timeline.MoveItems` preserving cross-transitions, defaults `moveLinkedItems=false`), `set_speed` (`target`, `percentage`, `pitchCorrection?`, `ripple?`), `set_fades` (`target`, `fadeIn?`, `fadeOut?`), `add_transition` (`target`, `type?`, `category?`, `position?`, `alignment?`, `duration?`), `add_effect` (`target`, `category`, `id`), `set_properties` (`target`, `properties`), `set_enabled`, `set_clip_color` (`target`+`color` or batch `mapping: {clipId: color}`; automatically skips unsupported generators and reports `skippedGenerators`), `rename`, `add_marker` (`frame` from the timeline start, or from the clip start with `target`; `color?`, `name?`, `note?`, `duration?`, `customData?`), `delete_marker` (`frame`, `target?`), `ripple_silence`, `normalize_audio`, `insert_title`, `insert_fusion_title`, `insert_generator`
- **Compound clip contents (21.2.2+)**: `inspect --edit` gives a compound clip's timeline item a `compoundId` and adds `timeline.compounds[compoundId]` with its inner `trackDetails`, `clips` and `markers`. The ops below take `compound` (a target selector for the outer clip; linked video/audio parts of one compound count once) and edit the shared compound, so every copy of it changes: `compound_rename` (`name`), `compound_set_track_name` (`trackType`/`trackIndex`/`name` or `tracks`), `compound_set_track_enabled` (`enabled` or `tracks`), `compound_set_track_locked` (`locked` or `tracks`), `compound_add_marker` (`frame`, `color?`, `name?`, `note?`, `duration?`, `customData?`), `compound_delete_marker` (one of `frame`, `color`, `customData`), `compound_delete_clips` (`target` inside the compound, `ripple?`). Track enable/lock and clip deletes open the compound clip in the timeline first, then switch back to the original timeline and page and return `restored`. Errors: `NOT_COMPOUND_CLIP`, `AMBIGUOUS_TARGET` (several compounds), `COMPOUND_OPEN_FAILED`, `UNSUPPORTED_API` on 21.2.1.
- **Fusion**: `fusion_set_inputs` (`target`, `comp?`, `tool`, `inputs: {id: value}`, `time?`), `fusion_add_tool` (`target`, `comp?`, `id`, `name?`, `pos?: [x, y]`, `inputs?`), `fusion_delete_tool` (`target`, `comp?`, `tool`), `fusion_connect` (`target`, `comp?`, `from: "Tool"|"Tool.Output"`, `to: "Tool.Input"`), `add_fusion_comp` (`target`), `import_fusion_comp` (`target`, `path`), `export_fusion_comp` (`target` = one item, `path`, `comp?`), `load_fusion_comp` / `delete_fusion_comp` (`target`, `comp`), `rename_fusion_comp` (`target`, `comp`, `name`), `insert_fusion_composition`, `insert_fusion_generator` (`name`), `create_fusion_clip` (`target`). Integer `comp` selects by 1-based index; string `comp` matches exact name first (default 1), and write ops fail with `ambiguous_comp` when a numeric string collides with a different comp's index. Input values: `[x, y]` for points; every value is read back at `time` (default: the comp's render start). Graph edits are one undo step named `Serval`. Per-item `reason`: `no_fusion_comp`, `ambiguous_comp`, `tool_not_found`, `input_mismatch` (+ `mismatches`), `output_not_found`, `connect_failed`, `add_tool_failed`.
- **AI / async jobs** (return once started; poll `serval jobs`): `detect_scene_cuts`, `create_subtitles` (`options?`), `transcribe` (`target` or `media: [name | {mediaId|mediaName|mediaPath}]`, `speakerDetection?: bool`), `clear_transcription`, `get_transcription` (`target` or `media`, `useNestedClipTranscription?: bool` — returns raw `GetTranscription()` per clip), `quick_export` (`preset` checked against `GetQuickExportRenderPresets`, `targetDir?`, `customName?`, `videoQuality?`, `enableUpload?: bool` — renders the current timeline, so run `set_timeline` first to pick another), `install_extras` (`name`, `confirmDownload: true` required; packages can be several GB; `serval extras` lists them)
- **Color (21.2 native)**: `set_lut` (`target`, `node`, `path`), `set_cdl` (`target`, `node` = 1-based number or node label such as `"CDL"`, `cdl` with all of Slope/Offset/Power/Saturation, or `"fillMissing": true` to keep the node's current values for the missing ones), `apply_cdl_file` (`path` to an ASC `.cc`/`.ccc`/`.cdl`, `node`, `target` default all video clips; matches each ColorCorrection `id` to clip names with or without extension, ignoring case; `id` applies one correction to every target; a single-correction file with an explicit `target` applies to it; reports `unmatched` and `unusedIds`). Both write only video clips, plan every target first and write nothing if any target lacks the node; each result (dry-run included) lists per target `before`/`after` and an `undo` list of `set_cdl` ops that restores the previous values when passed back to `serval do`; transitions and generators are listed in `skipped`. `apply_drx` (`target`, `path`, `gradeMode?`), `apply_auto_color` (`target` — auto-protected by `PageGuard` switching to `color` and restoring original page; `pageGuard: false` turns that off), `set_node_enabled`, `set_node_label`, `reset_grades`, `validate_dctl` (`source`), `read_dctl` (`path` — relative `.dctl`/`.dctle` under `<LUT root>`), `write_lut_file` (`name`, `content` → `<LUT root>/Serval/<name>`; `.cube .3dl .lut .dat .olut .dctl`; `.dctl` must pass `ValidateDCTL`; returns `path` for `set_lut`), `delete_lut_file` (`name`), `refresh_luts`. `serval luts [--kind lut|dctl | --read PATH]` lists `set_lut` paths or reads a DCTL source file (`SERVAL_LUT_DIR` is forwarded per call). Any op also accepts optional `"requirePage"` for automatic page switching/restoration, and common aliases (`nodeIndex`, `effectId`, `fade_in`/`fade_out`, top-level CDL keys) are auto-repaired and reported in `repairedParams`.
- **Conform / Replace / Roundtrip (guarded, `--dry-run` safe)**:
  - `conform_audit` (`timeline?`) — offline, retimed, reversed, resolution/FPS mismatch, active takes, compounds
  - `add_take_conform` (`mappings: [{target|clipId|clipName, newMediaId|newMediaName|newMediaPath, startFrame?, endFrame?, useLeftOffset?}]`, `unlinkAudio?`, `selectNewTake?`, `skipIfMatched?`, `restoreStillRange?`, `allowTailFallback?`, `limit?`, `colorAfter?`) — skips transitions, unlinks full audio group `[clip]+GetLinkedItems()`, protects stills (localized `"Still"`/`"静帧"`) and auto-restores `[start, end]` via 21.2.1 `SetStart`/`SetEnd` if clamped, checks transition count delta. `endFrame` needs `startFrame`; the warning `no_tc_alignment` means the take starts at the first frame of the new media
  - `finalize_takes` (`target?`, `restoreLinkGroups?`, `colorAfter?`) — finalizes takes & restores saved audio link groups
  - `replace_clip_safe` (`replacements: [{mediaId|mediaName|oldPath, newPath, preserveSubClip?}]`, `checkFfprobe?`, `allowMismatch?`) — audits timeline usage, compares ffprobe fps/frames, flags reversed clips, diffs video track snapshot before/after. Any fps difference above 0.01 blocks (23.976 vs 24 included) unless `allowMismatch`; blocked rows carry `blocked` and make the dry run `ok: false`
  - `batch_append` (`clips`, `checkCollisions?`, `chainFromEnd?`, `skipExistingStarts?`, `chunkSize?`) — prevents silent truncation on occupied slots, chains from actual `GetEnd()`. Give stills both `startFrame` and `endFrame`; without them the length is unknown and any later clip on the track counts as a collision. Clips without `recordFrame` are assumed to go after everything else on the timeline; `chainFromEnd` places them explicitly, per track
  - `batch_move_clips` (`moves: [{clipIds?, clipNames?, targetFolder, createFolder?}]`, `chunkSize<=60`) — step-by-step folder path + independent UUID readback
  - `batch_render_ranges` (`preset?`, `renderMode?`, `targetDir`, `formatWidth?`, `formatHeight?`, `renderAtSourceResolution?`, `disableSizingAndBlanking?`, `flatPass?`, `jobs: [{name?, markIn?, markOut?|endFrame?}]`, `startRender?`, `exportTimeline?`) — strips `ReplaceExistingFilesInPlace`, handles `MarkIn=0`, computes inclusive `MarkOut=endFrame-1`, supports 21.2.1 roundtrip flags; without `preset`, a job may not omit a key that an earlier job set; queues jobs on the given timeline, switches back to the previously current timeline before rendering, and reports `timelineRestored`. A failure after queueing returns `ok: false` with `queuedJobIds`: do not run the op again, or the jobs are queued twice
  - `export_timeline` (`path`, `format: xml|fcpxml|aaf|otio|edl|drt|ale`)
  - `set_color_space_batch` (`property: "Input Color Space"|"IDT"`, `items: [{mediaId|mediaName|mediaPath, value}]`) — per-item readback verification
- **Deliver**: `load_render_preset`, `set_render_settings`, `add_render_job`, `start_render` (`jobIds?`, omitted = the whole queue), `stop_render`
- **Inline visual/escape**: `export_frame` (`out`, `source?`, `target?`, `clip?`, `timeline?`, `offset?` or `tc?`, `roi?: [x, y, w, h]`, `maxDim?`, `quality?`), `export_thumbnails` (`out`, `source?`, `target?`, `clip?`, `timeline?`, `frames?` or `count?` with `start?`/`end?`, `maxDim?`, `quality?`), `exec` (`code`, `timeout?`)

## Visual Inspection & Escape Hatch

```bash
# 21.2 native ExportFrame (works on ANY page, supports ROI & max-dim)
serval frame --out /tmp/preview.jpg --max-dim 1280 --quality 85
serval frame --out /tmp/crop.jpg --tc 01:00:05:00 --roi 0.25,0.25,0.5,0.5 --max-dim 1024
serval frame --out /tmp/item.jpg --target V1:0 --tc 01:00:05:00   # playhead/--tc converted to the item offset; --offset is item-relative
serval frame --out /tmp/src.jpg --source clip --clip A001_RAW.mov --offset 48   # ungraded media pool frame (--source photo: album item)

# Labelled thumbnail contact sheet: explicit frames, or N evenly spaced (max 48), across timeline/item/clip/photo
serval thumbs --out /tmp/sheet.jpg --frames 0,24,48,72 --max-dim 1920
serval thumbs --out /tmp/even.jpg --count 12 --start 01:00:00:00 --end 01:01:40:00   # timeline accepts frames or timecodes
serval thumbs --out /tmp/clip.jpg --source clip --clip A001_RAW.mov --count 6        # --target V1:0 for item; --source photo for album

# Frame-by-frame visual verification between two timelines (PSNR; restores active timeline).
# It compares JPEGs scaled to --max-dim (default 640), and bitExact means those files match: raise --max-dim for fine differences
serval diff --a "EP01_v01" --b "EP01_v02" --frames 150,640,800,2200,8481,9150

# Zero-cold-start persistent Python, --timeout 0.5-300 s, default 30 (custom logic; prefer `serval fusion` + Fusion ops for comps)
serval exec --stdin <<'EOF'
comp = timeline.GetCurrentVideoItem().GetFusionCompByIndex(1)
result = list(comp.GetToolList().keys()) if comp else None
EOF

# Local Resolve 21.2 API search (needs no running Resolve, does not start the daemon)
serval api AddTransition
serval api SetCDL Slope                                     # several words: class, member and docstring words that must all match
serval api --class TransitionOptions ""                    # every key of an option dict, with its meaning
serval api --stub fusion SetInput                           # stubs: resolve | fusion | ui | all (includes ResolveMCP fusion_api.pyi & ui_api.pyi)
serval api --doc readme --section "Network and Headless"   # Developer docs: readme | dctl | fusion-ref (no --section = outline; takes no query)
serval api --changelog --since 21.2                         # scripting API changes, newest first

# Start Resolve if it is not running and wait for the connection (never starts a second copy)
serval launch --timeout 60
```

## Resolve 21.2.1 Editorial Rules (Proven Live)

- **Prefer native ops over hand-rolled `exec`**: always use `serval do add_transition`, `serval frame`, and `serval diff` instead of raw `AddTransition`/`ExportFrame` in `exec` (avoids Resolve signature pitfalls).
- **Cross-track moves preserve transitions**: both `SetPosition` (single clip) and `move_items` / `Timeline.MoveItems` (adjacent clip group) carry edge dissolves and intra-group cross-transitions (including `Smooth Cut`) intact across tracks. Only cross-category splits need extending the clip + centered `add_transition`.
- **Stage into empty tracks when reorganizing**: add fresh tracks above existing tracks, move components into empty targets (zero collision), verify old tracks are empty, then delete old tracks bottom-to-top.
- **Protect Fairlight track FX & mono/stereo subtypes**: inspect `trackDetails` first — never move audio off tracks with Fairlight inserts (e.g. `Reverb`, BGM fader tracks) or across incompatible `subType`s.
- **Generators ignore `SetClipColor`**: Solid Color and Text generators do not persist custom clip colors in Resolve; `set_clip_color` skips them and reports `skippedGenerators`.
- **Fusion `Text+` extended past 125 frames (`SetEnd`)**: extending a `Text+` clip leaves `COMPN_CurrentTime=125.0`, causing `tool.SetInput(k, v)` without an explicit time argument to silently no-op. Always set `comp.CurrentTime = 0` and pass explicit time `0` (`tool.SetInput(k, v, 0)`); `fusion_set_inputs` does this and reads each value back. If `Text+` renders invisible despite a valid `DataWindow`, check whether `Bypass Color and Fusion Effects` (`Shift+D`) is enabled.
- **`ImportFusionComp` replaces, it does not add**: on 21.2.1 it overwrites the item's currently loaded comp and the comp count stays the same. To import into a new comp: `add_fusion_comp`, `load_fusion_comp` the new name, then `import_fusion_comp`.
- **Item markers on stills moved in 21.2.2**: from 21.2.2, `add_marker` with a `target` places `frame` relative to the clip on stills, single-frame clips and adjustment clips. On 21.2.1 the same `frame` can land outside the visible clip, so check `serval status` `version` before reusing marker frames across machines.
- **`CompoundClip.SetStartTimecode` detaches the compound (21.2.2)**: after it, the outer item's `GetMediaPoolItem()` and `GetCompoundClip()` return `None` for good, and `decompose_compound` reports it as `not_compound_clip`. Do not call it in `exec`. Inside a compound, `SetTrackLock`, `SetTrackEnable`, `DeleteTrack` and `SetCurrentTimecode` return `False` until `OpenInTimeline` is called.
- **`create_fusion_clip` swallows edge transitions**: a transition between the wrapped clip and its neighbour disappears. If Resolve returns a clip whose length differs from the source span, the op fails with `durationMismatch`; check the timeline before continuing.
- **Unknown method names return `None`**: Resolve objects return `None` for any attribute they lack (`hasattr` is always true), so a typo fails later as `'NoneType' object is not callable`. Serval ops raise `UNSUPPORTED_API` with `details.class` and `details.method`; in `exec`, check names with `serval api <Name>` first. A crashed Resolve fails the same way; when Resolve stops answering mid-script, `exec` reports `CONNECTION_LOST` instead.
- **Option dicts are TypedDicts: read every key before building one**: a search hit shows only the matching lines, so run `serval api --class <Name> ""` for `TransitionOptions`, `*Settings`, `*Info` and the like. `TransitionOptions` uses `position`, not `edge`.
- **Transition `type` is the English API name, not the UI label**: Resolve has no API that lists transitions, and a localized UI shows `交叉淡变 0dB` for `Cross Fade 0 dB` (category `audio`). Copy `transitionType` and `transitionCategory` from an existing transition in `serval inspect --all-clips`; `add_transition` fails with `ADD_TRANSITION_FAILED` when Resolve rejects one.
- **Do not render Fusion tools from a script to check pixels**: `tool.Output.GetValue(time)` / `FindMainOutput(1).GetValue(time)` makes Fusion render that node outside the timeline. On 21.2.1.7 (macOS, verified 2026-12-15) calling it directly on a Transform whose `Center` is moved, at a frame not rendered yet, crashes Resolve with SIGSEGV in `Fusion::TransformMatrix::DoMaskTransform`: the call returns `None`, the script and its `exec` still finish OK, and Resolve exits about 0.1 s later. It happens with video and stills alike and does not depend on the page, the source size, alpha or whether the offset is whole pixels; a Transform at the default `Center` or with only `Size` changed survives, and so does rendering it through a downstream tool such as `MediaOut1`. `GetToolList()` order varies between sessions, so a loop over every tool crashes only sometimes. Timeline renders are fine: check results with `serval frame` or `serval thumbs`, and read tool settings with `GetInput`. After such a crash the next `serval` command reports `RESOLVE_NOT_RUNNING` (or `CONNECTION_LOST` for the command in flight) with the crash time and `details.crashLog`, and names the earlier command that likely triggered it in `details.afterCommand`; restart with `serval launch` and `serval inspect` before retrying writes.
- **Prefer canonical getters in `exec`**: `GetSettings()`, `GetProperties()`, `GetClipProperty()` without a key, `GetCurrentProjectLibrary()`. Single-key getters and the Database APIs are deprecated (`serval api --changelog`).
- **AI jobs are async**: `detect_scene_cuts`, `create_subtitles`, `transcribe` and `quick_export` return when the job starts; poll `serval jobs`. `quick_export` returns with `Rendering` and finishes as `Render Complete`. A status read right after the start can still say `Inactive`, so rely on `started` and read again. Given a `timeline`, `detect_scene_cuts` and `create_subtitles` make it Resolve's current timeline, so later ops in the batch work on that timeline.
- **Render queue warning (unverified)**: Blackmagic's own MCP notes say `AddRenderJob()` can crash Resolve when called from a script. `add_render_job` and `batch_render_ranges` use it, so save your work in Resolve before queueing jobs.

## Results & Errors

- **Batch stop behavior (`--continue-on-error`)**: by default `serval do` stops on the first failed op — including ops returning structured `result.ok: false`, which every op does when Resolve refuses the call or any item fails — and records the failure in `failed` and the audit log. Pass `--continue-on-error` to keep running later ops after a failure.
- **Per-item failures**: in every op result, `failed` and `skipped` are lists of entries carrying `error` or `reason`; their full sizes are `failedCount` and `skippedCount` (per-clip ops list at most 50 failed entries). One exception: `install_extras` returns `skipped: true` for a package that is already installed. The `serval do` envelope's own `failed` is the number of failed ops in the batch.
- **Errors** are `{code, message, fix, retryable}`. `CONNECTION_LOST` means Resolve stopped answering mid-command, including while enumerating tracks, clips, the media pool, or switching pages: read-only commands retry once; writes report `failedOpIndex` and `partialResults` and must not be replayed blindly; `details.snapshots` names the copies made by `--snapshot`. After Resolve restarts, the first live `do` can return `CONNECTION_LOST` and the next one reconnects. `DAEMON_BUSY` and `DAEMON_STOPPING` are retryable: the request was not executed (the CLI has already retried `DAEMON_STOPPING` once). Only `daemon stop` and `daemon restart` still take effect after `DAEMON_BUSY`, once the running command ends. `DAEMON_CONNECTION_FAILED` on connect means this process may not use the daemon's socket, for example inside an agent sandbox. `UNSUPPORTED_API` means the Resolve object has no such method. `UNKNOWN_COMMAND` is returned without contacting Resolve; `INVALID_JSON` only for unparseable requests; `INTERNAL_ERROR` for an unexpected daemon failure.
- **Dry run**: use `dryRun` on an op (`dry_run` is an alias); giving both with different values fails with `INVALID_PARAMS`. A preview fails where the live op would: unknown timeline, clip, track or bin. Without `target` it lists the playhead clip under `targets`, so check there for a misspelt key.
- **Dry run of a batch**: later steps are previewed on the timeline an earlier step switches to. `timelineDependsOnEarlierOp`, `targetDependsOnEarlierOp`, `trackDependsOnEarlierOp`, `folderDependsOnEarlierOp`, `compDependsOnEarlierOp`, `nodeDependsOnEarlierOp` or `fileDependsOnEarlierOp: true` means the step needs something an earlier step may create or change, so it could not be checked. Everything else is previewed against the project as it is now: a preview does not see what earlier steps delete or place, or how that shifts clip and track indexes, so the clips under `targets` can differ from those the live batch changes. Select by `id` after a step that deletes, inserts or moves clips.

## Daemon Management

```bash
serval status            # Resolve connectivity & current state
serval daemon status     # daemon PID, uptime, request count
serval daemon restart    # recycle daemon if Resolve restarted
serval daemon stop       # stop background daemon
```

`stop` and `restart` return `DAEMON_BUSY` instead of killing a daemon that is running a command. That daemon exits when the command ends, and the next command starts a new one. `--force` kills it if the command has not ended after about 8 seconds, which can leave that command half done: run `serval inspect` afterwards. Restart the daemon after updating Serval.

The daemon exits after 10 minutes without a request (`SERVAL_IDLE_TIMEOUT` in seconds, `0` = never), and the next command starts a new one. What `exec` scripts kept in Python modules is gone then.
