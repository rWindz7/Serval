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
   serval doctor                       # check Resolve paths, scripting prefs, daemon, and live probe
   serval inspect --window 30          # ±30s around playhead (always includes per-track `trackDetails`)
   serval inspect --all-clips --rich   # full un-truncated timeline + compositeMode/mpiType/linkedCount
   serval inspect --media --markers    # also include media pool bins and timeline markers
   serval audit                        # conform health check: offline/retime/reverse/mismatch/takes
   serval audit --history 20           # newest write-audit entries, current log then rotated .1–.5 archives (no daemon wakeup)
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
     {"op": "add_marker", "frame": 86400, "color": "Blue", "name": "Cut 1"}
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

## Built-in Batch Ops (`serval do`)

- **Project / Nav**: `open_page` (`page`), `save_project`, `load_project` (`name`), `set_timeline` (`name`), `create_timeline` (`name`, `timecode?`), `duplicate_timeline` (`name`), `set_timecode` (`tc`), `import_timeline` (`path`, `timelineName?`, `importSourceClips?`, `sourceClipsPath?`, `sourceClipsFolders?: ["Master/..."]`, `setProjectSettings?`, `options?`)
- **Media**: `import_media` (`paths`), `create_bin` (`name`, `under?`), `rename_bin` (`path`, `name` — 21.2.1 native `Folder.SetName`), `append_clips` (`clips: [{mediaName|name, mediaId|id, mediaPath, startFrame?, endFrame?, mediaType?, trackIndex?, recordFrame?}]`; a name matching several media pool items fails with `AMBIGUOUS_TARGET` — use `mediaId` or `mediaPath`)
- **Edit (21.2.1 native)**: `add_track` (`trackType`, `subType?`), `delete_track`, `set_track_name` (`trackType`/`trackIndex`/`name` or batch `tracks: [...]`), `set_track_enabled` (`enabled` or `tracks`), `set_track_locked` (`locked` or `tracks`), `delete_clips` (`target`, `ripple?`), `delete_gaps`, `trim` (`target`, `start?`, `end?`, `duration?`, `leftOffset?`, `rightOffset?` — use `start`/`end`/`duration` for Text+, Fusion comps, generators, adjustment clips), `decompose_compound` (`target`, `decomposeLinked?`), `move` (`target`, `trackIndex?`, `startFrame?`), `move_items` (`target`, `trackIndex?`, `startFrame?`, `moveLinkedItems?` — group `Timeline.MoveItems` preserving cross-transitions, defaults `moveLinkedItems=false`), `set_speed` (`target`, `percentage`, `pitchCorrection?`, `ripple?`), `set_fades` (`target`, `fadeIn?`, `fadeOut?`), `add_transition` (`target`, `type?`, `category?`, `position?`, `alignment?`, `duration?`), `add_effect` (`target`, `category`, `id`), `set_properties` (`target`, `properties`), `set_enabled`, `set_clip_color` (`target`+`color` or batch `mapping: {clipId: color}`; automatically skips unsupported generators and reports `skippedGenerators`), `rename`, `add_marker`, `delete_marker`, `ripple_silence`, `normalize_audio`, `insert_title`, `insert_fusion_title`, `insert_generator`, `detect_scene_cuts`, `create_subtitles`
- **Color (21.2 native)**: `set_lut` (`target`, `node`, `path`), `set_cdl` (`target`, `node`, `cdl`), `apply_drx` (`target`, `path`, `gradeMode?`), `apply_auto_color` (`target` — auto-protected by `PageGuard` switching to `color` and restoring original page), `set_node_enabled`, `set_node_label`, `reset_grades`, `validate_dctl` (`source`). Any op also accepts optional `"requirePage"` for automatic page switching/restoration, and common aliases (`nodeIndex`, `effectId`, `fade_in`/`fade_out`, top-level CDL keys) are auto-repaired and reported in `repairedParams`.
- **Conform / Replace / Roundtrip (guarded, `--dry-run` safe)**:
  - `conform_audit` (`timeline?`) — offline, retimed, reversed, resolution/FPS mismatch, active takes, compounds
  - `add_take_conform` (`mappings: [{target|clipId|clipName, newMediaId|newMediaName|newMediaPath, startFrame?, endFrame?}]`, `unlinkAudio?`, `selectNewTake?`, `skipIfMatched?`, `restoreStillRange?`, `limit?`, `colorAfter?`) — skips transitions, unlinks full audio group `[clip]+GetLinkedItems()`, protects stills (localized `"Still"`/`"静帧"`) and auto-restores `[start, end]` via 21.2.1 `SetStart`/`SetEnd` if clamped, checks transition count delta
  - `finalize_takes` (`target?`, `restoreLinkGroups?`, `colorAfter?`) — finalizes takes & restores saved audio link groups
  - `replace_clip_safe` (`replacements: [{mediaId|mediaName|oldPath, newPath, preserveSubClip?}]`, `checkFfprobe?`, `allowMismatch?`) — audits timeline usage, compares ffprobe fps/frames, flags reversed clips, diffs video track snapshot before/after
  - `batch_append` (`clips`, `checkCollisions?`, `chainFromEnd?`, `skipExistingStarts?`, `chunkSize?`) — prevents silent truncation on occupied slots, chains from actual `GetEnd()`
  - `batch_move_clips` (`moves: [{clipIds?, clipNames?, targetFolder, createFolder?}]`, `chunkSize<=60`) — step-by-step folder path + independent UUID readback
  - `batch_render_ranges` (`preset?`, `renderMode?`, `targetDir`, `formatWidth?`, `formatHeight?`, `renderAtSourceResolution?`, `disableSizingAndBlanking?`, `flatPass?`, `jobs: [{name?, markIn?, markOut?|endFrame?}]`, `startRender?`, `exportTimeline?`) — strips `ReplaceExistingFilesInPlace`, handles `MarkIn=0`, computes inclusive `MarkOut=endFrame-1`, supports 21.2.1 roundtrip flags; queues jobs on the given timeline, switches back to the previously current timeline before rendering, and reports `timelineRestored`
  - `export_timeline` (`path`, `format: xml|fcpxml|aaf|otio|edl|drt|ale`)
  - `set_color_space_batch` (`property: "Input Color Space"|"IDT"`, `items: [{mediaId|mediaName|mediaPath, value}]`) — per-item readback verification
- **Deliver**: `load_render_preset`, `set_render_settings`, `add_render_job`, `start_render`, `stop_render`
- **Inline visual/escape**: `export_frame`, `export_thumbnails`, `exec` (`code`)

## Visual Inspection & Escape Hatch

```bash
# 21.2 native ExportFrame (works on ANY page, supports ROI & max-dim)
serval frame --out /tmp/preview.jpg --max-dim 1280 --quality 85
serval frame --out /tmp/crop.jpg --tc 01:00:05:00 --roi 0.25,0.25,0.5,0.5 --max-dim 1024

# Labelled thumbnail contact sheet
serval thumbs --out /tmp/sheet.jpg --frames 0,24,48,72 --max-dim 1920

# Frame-by-frame visual verification between two timelines (PSNR / bit-exact; restores active timeline)
serval diff --a "EP01_v01" --b "EP01_v02" --frames 150,640,800,2200,8481,9150

# Zero-cold-start persistent Python (for Fusion graphs / custom logic)
serval exec --stdin <<'EOF'
comp = timeline.GetCurrentVideoItem().GetFusionCompByIndex(1)
result = list(comp.GetToolList().keys()) if comp else None
EOF

# Pure-Rust local Resolve 21.2 API search (~4–5 ms, no Python/Resolve)
serval api AddTransition
serval api --class TimelineItem
```

## Resolve 21.2.1 Editorial Rules (Proven Live)

- **Prefer native ops over hand-rolled `exec`**: always use `serval do add_transition`, `serval frame`, and `serval diff` instead of raw `AddTransition`/`ExportFrame` in `exec` (avoids Resolve signature pitfalls).
- **Cross-track moves preserve transitions**: both `SetPosition` (single clip) and `move_items` / `Timeline.MoveItems` (adjacent clip group) carry edge dissolves and intra-group cross-transitions (including `Smooth Cut`) intact across tracks. Only cross-category splits need extending the clip + centered `add_transition`.
- **Stage into empty tracks when reorganizing**: add fresh tracks above existing tracks, move components into empty targets (zero collision), verify old tracks are empty, then delete old tracks bottom-to-top.
- **Protect Fairlight track FX & mono/stereo subtypes**: inspect `trackDetails` first — never move audio off tracks with Fairlight inserts (e.g. `Reverb`, BGM fader tracks) or across incompatible `subType`s.
- **Generators ignore `SetClipColor`**: Solid Color and Text generators do not persist custom clip colors in Resolve; `set_clip_color` skips them and reports `skippedGenerators`.

## Results & Errors

- **Per-item failures**: in every op result, `failed` and `skipped` are lists of entries carrying `error` or `reason`; their full sizes are `failedCount` and `skippedCount` (per-clip ops list at most 50 failed entries). The `serval do` envelope's own `failed` is the number of failed ops in the batch.
- **Errors** are `{code, message, fix, retryable}`. `CONNECTION_LOST` means Resolve stopped answering mid-command, including while enumerating tracks, clips, the media pool, or switching pages: read-only commands retry once; writes report `failedOpIndex` and `partialResults` and must not be replayed blindly. `UNKNOWN_COMMAND` is returned without contacting Resolve; `INVALID_JSON` only for unparseable requests; `INTERNAL_ERROR` for an unexpected daemon failure.
- **Dry run**: use `dryRun` on an op (`dry_run` is an alias); giving both with different values fails with `INVALID_PARAMS`.

## Daemon Management

```bash
serval status            # Resolve connectivity & current state
serval daemon status     # daemon PID, uptime, request count
serval daemon restart    # recycle daemon if Resolve restarted
serval daemon stop       # stop background daemon
```
