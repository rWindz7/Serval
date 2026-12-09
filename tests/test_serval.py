#!/usr/bin/env python3
"""End-to-end test suite for Serval (Rust CLI + resident Unix socket daemon).

Covers:
  1. Pure-Rust `serval api` search + SKILL.md sync + RPC frame-injection rejection.
  2. Auto-spawn of resident daemon via real `serval` binary using a high-fidelity Resolve 21.2.1 mock.
  3. Core ops: `status`, `inspect`, `do` (batch, snapshot, dry-run, validation, repair, page guard),
     `frame` (+ROI), `thumbs`, `exec` (thread-local stdout/stderr, sys.exit, timeout inside `do`).
  4. Production workflows + `--dry-run` guardrails:
     - `conform_audit` (offline, Online Status, image sequences, freeze 0%, reversed <0%, generators, compounds)
     - `add_take_conform` + `finalize_takes` (mixed-FPS Start-TC, DF `;` TC, negative-offset guard,
       `limit` idempotent resume, retimed AddTake failure link rollback, still startFrame-only + range restore,
       actual re-link & colorAfter readback)
     - `replace_clip_safe` (two-pass validation, global Usage warning, metadata mismatch block, sourceStart/End snapshot)
     - `batch_append` & `append_clips` (non-current timeline switching + restore, intra-batch collisions,
       omitted-range Frames scaling, unset mediaType V+A collision check, chainFromEnd, skipExistingStarts)
     - `batch_move_clips` & `set_color_space_batch` (two-pass validation, createFolder=false dry-run fail, UUID readback)
     - `batch_render_ranges` & `export_timeline` (explicit `jobs=[]` safe 0-job no-render, exportTimeline inherits timeline,
       MarkIn/MarkOut validation, per-job ReplaceExistingFilesInPlace strip, valid FCPXML constants)
     - `rename_bin` (Master & `/` rejection), `decompose_compound` (non-compound filter, pre-capture before handle
       invalidation, linked dedup)
  5. Multi-item eager ops + `GetNodeGraph() is None` guard on transitions, `trim` expand-first ordering,
     `delete_marker` clip target, `:` clip names, negative index with `name`.
  6. Socket hardening (client timeout, EOF, >8 MiB `PAYLOAD_TOO_LARGE`), wedged Resolve (`INSTANCE_STUCK`),
     stale-handle auto-reconnect (read-only) vs `CONNECTION_LOST` (mutating), and timeout daemon auto-recycling.
"""

from __future__ import annotations

import json
import os
import select
import socket
import statistics
import subprocess
import sys
import tempfile
import textwrap
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "target", "release", "serval.exe" if sys.platform == "win32" else "serval")
DAEMON = os.path.join(ROOT, "daemon", "serval_daemon.py")
sys.path.insert(0, os.path.join(ROOT, "daemon"))


MOCK_DVR_CODE = textwrap.dedent(
    """\
    import os

    _STILL_TYPES = {"Still", "静帧", "静止画", "Standbild", "Image fixe", "Imagen fija"}
    _COMPOUND_TYPES = {"Compound", "Compound Clip", "复合", "复合片段", "複合", "複合クリップ"}

    class MockGraph:
        def __init__(self):
            self.luts = {}
            self.labels = {}
            self.enabled = {1: True}
            self.drx = []
            self.reset_count = 0

        def GetNumNodes(self): return 2
        def SetLUT(self, idx, path): self.luts[idx] = path; return True
        def GetLUT(self, idx): return self.luts.get(idx, "")
        def SetNodeLabel(self, idx, label): self.labels[idx] = label; return True
        def GetNodeLabel(self, idx): return self.labels.get(idx, "")
        def SetNodeEnabled(self, idx, en): self.enabled[idx] = bool(en); return True
        def GetNodeEnabled(self, idx): return self.enabled.get(idx, True)
        def ApplyGradeFromDRX(self, path, mode): self.drx.append((path, mode)); return True
        def ResetAllGrades(self): self.reset_count += 1; return True

    class MockMediaPoolItem:
        def __init__(self, uid, name, file_path, clip_type="Video", fps="24", res="1920x1080",
                     start_tc="01:00:00:00", frames="240", usage="1", online_status=None):
            self._uid = uid
            self._name = name
            self._props = {
                "File Path": file_path,
                "Type": clip_type,
                "FPS": fps,
                "Frames": frames,
                "Resolution": res,
                "Start TC": start_tc,
                "Duration": "00:00:10:00",
                "Usage": usage,
                "Input Color Space": "Rec.709 (Scene)",
                "IDT": "",
            }
            if online_status is not None:
                self._props["Online Status"] = online_status
            self.replace_calls = []

        def GetUniqueId(self): return self._uid
        def GetName(self): return self._name
        def GetClipProperty(self, k=None):
            if k is None:
                return dict(self._props)
            return self._props.get(k, "")
        def SetClipProperty(self, k, v):
            if v == "DJI D-Gamut/DJI D-Log":
                return False
            self._props[k] = v
            return True
        def ReplaceClip(self, path):
            self.replace_calls.append(("replace", path))
            self._props["File Path"] = path
            return True
        def ReplaceClipPreserveSubClip(self, path):
            self.replace_calls.append(("preserve", path))
            self._props["File Path"] = path
            return True

    class MockItem:
        def __init__(self, uid, name, start, end, track_type="video", track_index=1, mpi=None,
                     left_offset=10, src_start=10, src_end=130, speed=100.0):
            self._uid = uid
            self._name = name
            self._start = start
            self._end = end
            self._tt = track_type
            self._ti = track_index
            self._mpi = mpi
            self._left = left_offset
            self._right = 0
            self._src_start = src_start
            self._src_end = src_end
            self._enabled = True
            self._color = "Blue"
            self._speed = {"Percentage": speed}
            self._fades = {"FadeIn": 0, "FadeOut": 0}
            self._props = {"ZoomX": 1.0, "ZoomY": 1.0, "Pan": 0.0, "Tilt": 0.0, "Opacity": 100.0}
            self._graph = None if (track_type == "transition" or mpi is None) else MockGraph()
            self._transitions = []
            self._effects = []
            self._markers = {}
            self._cdl = {}
            self._auto_color = 0
            self._linked = []
            self._takes = []
            self._selected_take = 0
            self._invalidated = False
            self._decomposed = None

        def _check_valid(self):
            if self._invalidated:
                raise RuntimeError(f"TimelineItem handle {self._uid} was invalidated by DecomposeInPlace")

        def GetUniqueId(self):
            self._check_valid()
            return self._uid
        def GetName(self):
            self._check_valid()
            return self._name
        def SetName(self, n):
            self._check_valid()
            if self._tt == "transition":
                return False
            self._name = n
            return True
        def GetType(self):
            self._check_valid()
            return self._tt
        def GetMediaPoolItem(self):
            self._check_valid()
            return self._mpi
        def GetStart(self): return self._start
        def GetEnd(self): return self._end
        def GetDuration(self): return self._end - self._start
        def GetLeftOffset(self): return self._left
        def GetRightOffset(self): return self._right
        def GetSourceStartFrame(self): return self._src_start
        def GetSourceEndFrame(self): return self._src_end
        def GetClipEnabled(self): return self._enabled
        def SetClipEnabled(self, v):
            if self._tt == "transition":
                return False
            self._enabled = bool(v)
            return True
        def GetClipColor(self): return self._color
        def SetClipColor(self, c):
            if self._tt == "transition":
                return False
            self._color = c
            return True
        def SetLeftOffset(self, o, sf=False, lk=True):
            # Target handle offset (matches Resolve 21.2.1 semantics, not relative delta)
            self._left = int(o)
            return True
        def SetRightOffset(self, o, sf=False, lk=True):
            self._right = int(o)
            return True
        def SetStart(self, s, sf=False, lk=True):
            ns = int(s)
            if ns >= self._end:
                return False
            self._start = ns
            return True
        def SetEnd(self, e, sf=False, lk=True):
            ne = int(e)
            if ne <= self._start:
                return False
            self._end = ne
            return True
        def DecomposeInPlace(self, linked=False):
            self._check_valid()
            if self._mpi is None or self._mpi.GetClipProperty("Type") not in _COMPOUND_TYPES:
                return False
            self._decomposed = (True, bool(linked))
            self._invalidated = True
            if linked:
                for lk in list(self._linked):
                    lk._decomposed = (True, True)
                    lk._invalidated = True
            return True
        def SetPosition(self, pos, lk=True, sf=False):
            if "startFrame" in pos:
                d = self._end - self._start
                self._start = int(pos["startFrame"])
                self._end = self._start + d
            if "trackIndex" in pos:
                self._ti = int(pos["trackIndex"])
            return True
        def SetSpeed(self, opts):
            if self._tt == "transition":
                return False
            self._speed = dict(opts)
            return True
        def GetSpeed(self): return self._speed
        def SetFades(self, f):
            if self._tt == "transition":
                return False
            self._fades.update(f)
            return True
        def GetFades(self): return self._fades
        def AddTransition(self, opts):
            tr = MockItem(f"tr-{len(self._transitions)+1}", opts.get("type", "Cross Dissolve"), self._end - 6, self._end + 6, "transition", self._ti, mpi=None)
            self._transitions.append((opts, tr))
            return tr
        def AddEffect(self, cat, eid):
            self._effects.append((cat, eid))
            return object()
        def SetProperties(self, p):
            if self._tt == "transition":
                return False
            self._props.update(p)
            return True
        def GetProperties(self): return dict(self._props)
        def AddMarker(self, frame, color, name, note, dur, custom=None):
            if self._tt == "transition":
                return False
            self._markers[frame] = {"color": color, "name": name, "note": note, "duration": dur}
            return True
        def DeleteMarkerAtFrame(self, frame):
            if self._tt == "transition":
                return False
            return self._markers.pop(frame, None) is not None
        def GetNodeGraph(self, layer=None): return self._graph
        def SetCDL(self, cdl):
            if self._tt == "transition":
                return False
            self._cdl = dict(cdl)
            return True
        def ApplyAutoColor(self):
            if self._tt == "transition":
                return False
            self._auto_color += 1
            self._auto_color_page = _INSTANCE.GetCurrentPage()
            return self._auto_color_page == "color"
        def RippleDeleteSilence(self, opts=None):
            return self._tt != "transition"
        def GetLinkedItems(self): return list(self._linked)
        def AddTake(self, mpi, start_frame=None, end_frame=None):
            if self._tt == "transition":
                return False
            is_still = mpi.GetClipProperty("Type") in _STILL_TYPES
            pct = float(self._speed.get("Percentage", 100.0))
            if not is_still and abs(pct - 100.0) > 1e-3:
                # Real Resolve refuses AddTake on retimed clips!
                return False
            if is_still and (start_frame is None or end_frame is None):
                self._end = self._start + 250
            if not self._takes:
                self._takes.append((self._mpi, self._left, self._left + self.GetDuration()))
            self._takes.append((mpi, start_frame, end_frame))
            return True
        def GetTakesCount(self): return len(self._takes)
        def GetSelectedTakeIndex(self): return self._selected_take
        def SelectTakeByIndex(self, idx):
            if idx < 1 or idx > len(self._takes):
                return False
            self._selected_take = idx
            mpi, sf, _ef = self._takes[idx - 1]
            self._mpi = mpi
            self._name = mpi.GetName()
            self._color = ""
            if mpi.GetClipProperty("Type") in _STILL_TYPES:
                self._start += 1
                self._end = self._start + 1
            return True
        def FinalizeTake(self):
            if not self._takes:
                return False
            self._takes = []
            self._selected_take = 0
            return True
        def ExportFrame(self, offset, opts=None):
            fp = opts["filePath"]
            with open(fp, "wb") as fh:
                fh.write(b"FAKEJPG_CLIP")
            return {"success": True, "width": 640, "height": 360}

    class MockTimeline:
        def __init__(self, name="Main Cut", mpis=None, proj=None, empty=False):
            self._name = name
            self._uid = f"tl-{name}"
            self._proj = proj
            self._tc = "01:00:02:00"
            self._markers = {48: {"color": "Green", "name": "Intro"}}
            mpis = mpis or {}
            if empty:
                self._tracks = {"video": {1: []}, "audio": {1: []}, "subtitle": {}}
            else:
                v1_0 = MockItem("v1-0", "A001_PROXY.mov", 86400, 86520, "video", 1, mpi=mpis.get("proxy"), left_offset=24, src_start=24, src_end=144)
                v1_tr = MockItem("tr-0", "Cross Dissolve", 86514, 86526, "transition", 1, mpi=None)
                v1_1 = MockItem("v1-1", "A002_REV.mov", 86520, 86640, "video", 1, mpi=mpis.get("rev"), left_offset=0, src_start=200, src_end=80, speed=150.0)
                v1_2 = MockItem("v1-2", "VFX: Shot 01", 86640, 86760, "video", 1, mpi=mpis.get("vfx_seq"), left_offset=0, src_start=0, src_end=120, speed=100.0)
                v1_gen = MockItem("v1-gen", "Solid Color", 86760, 86800, "generator", 1, mpi=None)
                v2_still = MockItem("v2-0", "Title_Old.png", 86400, 86800, "video", 2, mpi=mpis.get("still_old"), left_offset=0, src_start=0, src_end=400, speed=0.0)
                v2_comp = MockItem("v2-comp", "Compound_01", 86800, 86900, "video", 2, mpi=mpis.get("compound"), left_offset=0, src_start=0, src_end=100)
                v2_freeze = MockItem("v2-frz", "Freeze_Clip.mov", 86900, 86950, "video", 2, mpi=mpis.get("raw"), left_offset=0, src_start=0, src_end=50, speed=0.0)
                v2_neg = MockItem("v2-neg", "NegSpeed_Clip.mov", 86950, 87000, "video", 2, mpi=mpis.get("raw"), left_offset=0, src_start=0, src_end=50, speed=-50.0)
                v3_50p = MockItem("v3-50p", "A003_50P_PROXY.mov", 86400, 86460, "video", 3, mpi=mpis.get("proxy_50p"), left_offset=12, src_start=24, src_end=144)
                a1_0 = MockItem("a1-0", "A001_PROXY.mov", 86400, 86520, "audio", 1, mpi=mpis.get("proxy"), left_offset=24)
                a1_comp = MockItem("a1-comp", "Compound_01", 86800, 86900, "audio", 1, mpi=mpis.get("compound"), left_offset=0)
                v1_0._linked = [a1_0]
                a1_0._linked = [v1_0]
                v2_comp._linked = [a1_comp]
                a1_comp._linked = [v2_comp]
                self._tracks = {
                    "video": {
                        1: [v1_0, v1_tr, v1_1, v1_2, v1_gen],
                        2: [v2_still, v2_comp, v2_freeze, v2_neg],
                        3: [v3_50p],
                    },
                    "audio": {1: [a1_0, a1_comp]},
                    "subtitle": {},
                }
            self._track_names = {
                "video": {1: "Video 1", 2: "Video 2", 3: "Video 3"},
                "audio": {1: "Audio 1"},
                "subtitle": {},
            }
            self._track_enabled = {"video": {1: True, 2: True, 3: True}, "audio": {1: True}, "subtitle": {}}
            self._track_locked = {"video": {1: False, 2: False, 3: False}, "audio": {1: False}, "subtitle": {}}
            self._track_subtypes = {1: "mono"}
            self.moved_groups = []
            self.duplicates = []
            self.gaps_deleted = 0
            self.link_calls = []
            self.exports = []
            self.deleted_clips = []

        def GetUniqueId(self): return self._uid
        def GetName(self): return self._name
        def GetStartFrame(self): return 86400
        def GetEndFrame(self): return 87000
        def GetCurrentTimecode(self): return self._tc
        def SetCurrentTimecode(self, tc): self._tc = tc; return True
        def GetSetting(self, k):
            return {"timelineFrameRate": "24", "timelineResolutionWidth": "1920", "timelineResolutionHeight": "1080"}.get(k)
        def GetSettings(self):
            return {"timelineFrameRate": "24", "timelineResolutionWidth": "1920", "timelineResolutionHeight": "1080"}
        def GetTrackCount(self, tt): return len(self._tracks.get(tt, {}))
        def GetTrackName(self, tt, idx): return self._track_names.get(tt, {}).get(idx, f"{tt.title()} {idx}")
        def SetTrackName(self, tt, idx, name):
            if idx not in self._tracks.get(tt, {}):
                return False
            self._track_names.setdefault(tt, {})[idx] = name
            return True
        def GetIsTrackEnabled(self, tt, idx): return self._track_enabled.get(tt, {}).get(idx, True)
        def SetTrackEnable(self, tt, idx, en):
            if idx not in self._tracks.get(tt, {}):
                return False
            self._track_enabled.setdefault(tt, {})[idx] = bool(en)
            return True
        def GetIsTrackLocked(self, tt, idx): return self._track_locked.get(tt, {}).get(idx, False)
        def SetTrackLock(self, tt, idx, lk):
            if idx not in self._tracks.get(tt, {}):
                return False
            self._track_locked.setdefault(tt, {})[idx] = bool(lk)
            return True
        def GetTrackSubType(self, tt, idx): return self._track_subtypes.get(idx, "stereo") if tt == "audio" else ""
        def GetItemListInTrack(self, tt, idx): return list(self._tracks.get(tt, {}).get(idx, []))
        def GetCurrentVideoItem(self): return self._tracks["video"][1][0] if self._tracks["video"].get(1) else None
        def GetSelectedClips(self): return [self._tracks["video"][1][2]] if len(self._tracks["video"].get(1, [])) > 2 else []
        def GetMarkers(self): return dict(self._markers)
        def AddMarker(self, frame, color, name, note, dur, custom=None):
            self._markers[frame] = {"color": color, "name": name, "note": note, "duration": dur}
            return True
        def DeleteMarkerAtFrame(self, frame):
            return self._markers.pop(frame, None) is not None
        def DeleteGaps(self): self.gaps_deleted += 1; return True
        def DeleteClips(self, items, ripple=False):
            self.deleted_clips.extend([it.GetUniqueId() for it in items])
            return True
        def MoveItems(self, items, pos, lk=True, sf=False):
            self.moved_groups.append(([it.GetUniqueId() for it in items], dict(pos), bool(lk), bool(sf)))
            return True
        def SetClipsLinked(self, items, linked):
            self.link_calls.append(([it.GetUniqueId() for it in items], bool(linked)))
            if not linked:
                for it in items:
                    it._linked = []
            else:
                for it in items:
                    it._linked = [x for x in items if x is not it]
            return True
        def AddTrack(self, tt, sub=None):
            d = self._tracks.setdefault(tt, {})
            new_idx = len(d) + 1
            d[new_idx] = []
            self._track_names.setdefault(tt, {})[new_idx] = f"{tt.title()} {new_idx}"
            self._track_enabled.setdefault(tt, {})[new_idx] = True
            self._track_locked.setdefault(tt, {})[new_idx] = False
            if tt == "audio":
                self._track_subtypes[new_idx] = sub or "stereo"
            return True
        def DuplicateTimeline(self, name):
            if self._proj is not None and any(t.GetName() == name for t in self._proj._timelines):
                return None  # Real Resolve rejects duplicate timeline names!
            dup = MockTimeline(name, proj=self._proj, empty=True)
            self.duplicates.append(dup)
            if self._proj is not None:
                self._proj._timelines.append(dup)
                self._proj._current = dup
            return dup
        def Export(self, path, etype, esub):
            with open(path, "w") as fh:
                fh.write(f"EXPORT:{self._name}:{etype}:{esub}")
            self.exports.append((path, etype, esub))
            return True
        def ExportFrame(self, offset, opts=None):
            fp = opts["filePath"]
            with open(fp, "wb") as fh:
                fh.write(f"FAKEJPG:{offset}:{opts.get('maxDimension')}:{opts.get('roiX')}".encode())
            return {"success": True, "width": opts.get("maxDimension") or 1920, "height": 720}
        def ExportThumbnails(self, frames, opts=None):
            fp = opts["filePath"]
            with open(fp, "wb") as fh:
                fh.write(f"FAKESHEET:{frames}".encode())
            return {"success": True, "width": 1280, "height": 720, "columns": 2, "rows": 2, "cellWidth": 640, "cellHeight": 360}

    class MockFolder:
        def __init__(self, name="Master", clips=None, subs=None):
            self._name = name
            self._clips = list(clips or [])
            self._subs = list(subs or [])
        def GetName(self): return self._name
        def SetName(self, name): self._name = name; return True
        def GetClipList(self): return list(self._clips)
        def GetSubFolderList(self): return list(self._subs)

    class MockMediaPool:
        def __init__(self, proj, mpis):
            self._proj = proj
            self._all_folders = []
            self._root = MockFolder("Master", clips=list(mpis.values()))
            self._all_folders.append(self._root)
            self._current_folder = self._root
            self.last_import = None
            self.last_import_media = None
        def GetRootFolder(self): return self._root
        def GetCurrentFolder(self): return self._current_folder
        def SetCurrentFolder(self, f): self._current_folder = f; return True
        def AddSubFolder(self, parent, name):
            sub = MockFolder(name)
            parent._subs.append(sub)
            self._all_folders.append(sub)
            return sub
        def ImportMedia(self, items):
            self.last_import_media = list(items)
            imported = []
            for idx, entry in enumerate(items):
                if isinstance(entry, dict):
                    # Real Resolve 21.2.1 returns [] for dict entries without StartIndex/EndIndex!
                    if "StartIndex" not in entry or "EndIndex" not in entry:
                        continue
                    fp = entry["FilePath"]
                else:
                    fp = str(entry)
                mpi = MockMediaPoolItem(f"mpi-imp-{idx}", os.path.basename(fp), fp)
                self._current_folder._clips.append(mpi)
                imported.append(mpi)
            return imported
        def MoveClips(self, clips, target_folder):
            for c in clips:
                for f in self._all_folders:
                    if c in f._clips:
                        f._clips.remove(c)
                if c not in target_folder._clips:
                    target_folder._clips.append(c)
            return True
        def AppendToTimeline(self, infos):
            tl = self._proj.GetCurrentTimeline()
            out = []
            for idx, info in enumerate(infos):
                mpi = info["mediaPoolItem"]
                ti = int(info.get("trackIndex", 1))
                rec = int(info.get("recordFrame", tl.GetEndFrame()))
                dur = int(info.get("endFrame", 48) - info.get("startFrame", 0))
                mtype = info.get("mediaType")
                if mtype == 2:
                    it = MockItem(f"app-a-{len(tl._tracks['audio'].get(ti, []))}-{idx}", mpi.GetName(), rec, rec + dur, "audio", ti, mpi=mpi)
                    tl._tracks["audio"].setdefault(ti, []).append(it)
                    out.append(it)
                elif mtype == 1:
                    it = MockItem(f"app-v-{len(tl._tracks['video'].get(ti, []))}-{idx}", mpi.GetName(), rec, rec + dur, "video", ti, mpi=mpi)
                    tl._tracks["video"].setdefault(ti, []).append(it)
                    out.append(it)
                else:
                    # Unset mediaType appends BOTH video and audio!
                    itv = MockItem(f"app-v-{len(tl._tracks['video'].get(ti, []))}-{idx}", mpi.GetName(), rec, rec + dur, "video", ti, mpi=mpi)
                    tl._tracks["video"].setdefault(ti, []).append(itv)
                    ita = MockItem(f"app-a-{len(tl._tracks['audio'].get(ti, []))}-{idx}", mpi.GetName(), rec, rec + dur, "audio", ti, mpi=mpi)
                    tl._tracks["audio"].setdefault(ti, []).append(ita)
                    out.append(itv)
            return out
        def CreateEmptyTimeline(self, name, tc=None):
            tl = MockTimeline(name, proj=self._proj, empty=True)
            self._proj._timelines.append(tl)
            self._proj._current = tl
            return tl
        def ImportTimelineFromFile(self, path, opts=None):
            self.last_import = (path, dict(opts or {}))
            tl = MockTimeline((opts or {}).get("timelineName", "Imported"), proj=self._proj, empty=True)
            self._proj._timelines.append(tl)
            return tl

    class MockProject:
        def __init__(self):
            self._name = "Conform_Test_Project"
            tmp_dir = os.environ.get("SERVAL_TEST_TMP", "/tmp")
            raw_file = os.path.join(tmp_dir, "A001_RAW.MOV")
            still_old_file = os.path.join(tmp_dir, "Title_Old.png")
            still_new_file = os.path.join(tmp_dir, "Title_v2.png")
            rev_file = os.path.join(tmp_dir, "A002_REV.mov")
            seq_first = os.path.join(tmp_dir, "VFX_Plate.0001.exr")
            seq_pattern = os.path.join(tmp_dir, "VFX_Plate.[0001-0050].exr")
            proxy_50p_file = os.path.join(tmp_dir, "A003_50P_PROXY.mov")
            raw_50p_file = os.path.join(tmp_dir, "A003_50P_RAW.MOV")
            late_raw_file = os.path.join(tmp_dir, "A004_LATE_RAW.MOV")
            for fp in (raw_file, still_old_file, still_new_file, rev_file, seq_first, proxy_50p_file, raw_50p_file, late_raw_file):
                if not os.path.exists(fp):
                    with open(fp, "wb") as fh: fh.write(b"media")
            self._mpis = {
                "proxy": MockMediaPoolItem("mpi-proxy-0001", "A001_PROXY.mov", "/nonexistent/offline/A001_PROXY.mov", "Video", "24", "1280x720", "01:00:00:00", frames="240"),
                "raw": MockMediaPoolItem("mpi-raw-0002", "A001_RAW.MOV", raw_file, "Video", "24", "3840x2160", "01:00:00:00", frames="240"),
                "rev": MockMediaPoolItem("mpi-rev-0003", "A002_REV.mov", rev_file, "Video", "24", "1920x1080", "01:00:00:00", frames="240", usage="3"),
                "still_old": MockMediaPoolItem("mpi-still-0004", "Title_Old.png", still_old_file, "Still", "24", "1920x1080", frames="1"),
                "still_new": MockMediaPoolItem("mpi-still-0005", "Title_v2.png", still_new_file, "静帧", "24", "1920x1080", frames="1"),
                "vfx_seq": MockMediaPoolItem("mpi-seq-0006", "VFX: Shot 01", seq_pattern, "Video", "24", "1920x1080", "01:00:00:00", frames="50"),
                "compound": MockMediaPoolItem("mpi-comp-0007", "Compound_01", "", "Compound", "24", "1920x1080", "01:00:00:00", frames="100"),
                "proxy_50p": MockMediaPoolItem("mpi-50p-p-0008", "A003_50P_PROXY.mov", proxy_50p_file, "Video", "48", "1920x1080", "01:00:00:00", frames="480"),
                "raw_50p": MockMediaPoolItem("mpi-50p-r-0009", "A003_50P_RAW.MOV", raw_50p_file, "Video", "48", "3840x2160", "01:00:00:00", frames="480"),
                "late_raw": MockMediaPoolItem("mpi-late-0010", "A004_LATE_RAW.MOV", late_raw_file, "Video", "24", "3840x2160", "02:00:00:00", frames="240"),
            }
            self._current = MockTimeline("Main Cut", self._mpis, proj=self)
            self._secondary = MockTimeline("Secondary Cut", self._mpis, proj=self, empty=True)
            self._timelines = [self._current, self._secondary]
            self._mp = MockMediaPool(self, self._mpis)
            self._rendering = False
            self._render_mode = 1
            self._last_render_settings = None
            self.render_jobs = []
            self.loaded_presets = []
            self.start_render_calls = 0
        def GetName(self): return self._name
        def GetCurrentTimeline(self): return self._current
        def SetCurrentTimeline(self, tl): self._current = tl; return True
        def GetTimelineCount(self): return len(self._timelines)
        def GetTimelineByIndex(self, i): return self._timelines[i - 1]
        def GetMediaPool(self): return self._mp
        def IsRenderingInProgress(self): return self._rendering
        def GetRenderJobList(self): return list(self.render_jobs)
        def LoadRenderPreset(self, name): self.loaded_presets.append(name); return True
        def SetCurrentRenderMode(self, m): self._render_mode = m; return True
        def SetRenderSettings(self, s):
            if "ReplaceExistingFilesInPlace" in s:
                return False
            self._last_render_settings = dict(s)
            return True
        def AddRenderJob(self):
            jid = f"job-{len(self.render_jobs)+1:03d}"
            self.render_jobs.append({"id": jid, "mode": self._render_mode, "settings": dict(self._last_render_settings or {})})
            return jid
        def StartRendering(self, ids=None):
            self.start_render_calls += 1
            self._rendering = True
            return True
        def StopRendering(self): self._rendering = False

    class MockPM:
        def __init__(self, proj):
            self._proj = proj
            self.save_calls = 0
        def GetCurrentProject(self): return self._proj
        def GetCurrentProjectLibrary(self): return {"ProjectLibraryType": "PostgreSQL", "ProjectLibraryName": "Studio_Shared_Lib", "IpAddress": "192.0.2.10"}
        def SaveProject(self): self.save_calls += 1; return True

    class MockResolve:
        # Match real Resolve 21.2.1 constants (NO EXPORT_FCPXML_1_11!)
        EXPORT_FCP_7_XML = 1
        EXPORT_FCPXML_1_8 = 20
        EXPORT_FCPXML_1_9 = 21
        EXPORT_FCPXML_1_10 = 2
        EXPORT_AAF = 4
        EXPORT_OTIO = 5
        EXPORT_EDL = 6
        EXPORT_DRT = 7
        EXPORT_ALE = 8
        EXPORT_NONE = 0
        EXPORT_AAF_NEW = 1

        def __init__(self):
            self._page = "edit"
            self._proj = MockProject()
            self._pm = MockPM(self._proj)
            self._valid_pages = {"media", "cut", "edit", "fusion", "color", "fairlight", "deliver"}
        def GetProductName(self): return "DaVinci Resolve Studio"
        def GetVersionString(self): return "21.2.1.0001"
        def GetCurrentPage(self): return self._page
        def OpenPage(self, p):
            if str(p).lower() not in self._valid_pages:
                return False
            self._page = str(p).lower()
            return True
        def GetProjectManager(self): return self._pm
        def Fusion(self): return None
        def ValidateDCTL(self, src): return None if "DEFINE_DCTL" in src else "syntax error"

    _INSTANCE = MockResolve()
    def scriptapp(name):
        return _INSTANCE if name == "Resolve" else None
    """
)


WEDGED_MOCK_CODE = textwrap.dedent(
    """\
    class WedgedPM:
        # Simulates PyRemoteObject where hasattr() is ALWAYS True without invoking RPC!
        def __getattr__(self, name):
            return lambda *a, **kw: None

    class WedgedResolve:
        def GetCurrentPage(self): return None
        def GetProjectManager(self): return WedgedPM()
        def GetVersionString(self): return "21.2.1.0001"

    def scriptapp(name):
        return WedgedResolve() if name == "Resolve" else None
    """
)


STALE_RECONNECT_MOCK_CODE = textwrap.dedent(
    """\
    class GoodPM:
        def GetCurrentProjectLibrary(self): return {"ProjectLibraryName": "FreshLib"}
        def GetCurrentProject(self): return None

    class StaleResolve:
        def __init__(self):
            self.stale = False
        def GetCurrentPage(self): return "edit"
        def GetProductName(self): return "DaVinci Resolve Studio"
        def GetVersionString(self): return None if self.stale else "21.2.1.0001"
        def GetProjectManager(self): return None if self.stale else GoodPM()
        def Fusion(self): return None

    _CALLS = 0
    _FIRST = StaleResolve()
    _SECOND = StaleResolve()

    def scriptapp(name):
        global _CALLS
        if name != "Resolve":
            return None
        _CALLS += 1
        if _CALLS == 1:
            return _FIRST
        return _SECOND
    """
)


def run_cli(args, env, stdin_text=None):
    t0 = time.perf_counter()
    p = subprocess.run(
        [BIN, *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    dt_ms = (time.perf_counter() - t0) * 1000.0
    return p, dt_ms


def _open_raw_conn(sock_path: str, timeout: float = 5.0) -> socket.socket:
    if sys.platform == "win32":
        with open(sock_path, "r", encoding="utf-8") as fh:
            info = json.load(fh)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(("127.0.0.1", int(info["port"])))
        return s
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(sock_path)
    return s


def raw_socket_send(sock_path: str, payload: bytes, *, expect_reply: bool = True, timeout: float = 5.0) -> bytes:
    s = _open_raw_conn(sock_path, timeout=timeout)
    try:
        if payload:
            s.sendall(payload)
        if not expect_reply:
            return b""
        chunks = []
        while True:
            c = s.recv(65536)
            if not c:
                break
            chunks.append(c)
            if b"\n" in c:
                break
        return b"".join(chunks)
    finally:
        s.close()


def test_op_dispatch_table():
    import ops

    workflow_ops = set(ops._WORKFLOW_HANDLERS)
    standard_ops = set(ops._STANDARD_HANDLERS)
    assert not workflow_ops & standard_ops, f"ops dispatched twice: {sorted(workflow_ops & standard_ops)}"
    known = set(ops.KNOWN_OPS)
    assert len(known) == len(ops.KNOWN_OPS), "KNOWN_OPS has duplicates"
    dispatched = workflow_ops | standard_ops
    assert known - dispatched == set(), f"KNOWN_OPS without handler: {sorted(known - dispatched)}"
    assert dispatched - known == set(), f"handlers missing from KNOWN_OPS: {sorted(dispatched - known)}"
    print(f"[PASS] op dispatch table covers KNOWN_OPS ({len(workflow_ops)} workflow + {len(standard_ops)} standard)")


def test_skill_sync_and_tc_math():
    root_skill = os.path.join(ROOT, "SKILL.md")
    pkg_skill = os.path.join(ROOT, "skills", "serval", "SKILL.md")
    assert os.path.isfile(root_skill) and os.path.isfile(pkg_skill)
    assert not os.path.islink(pkg_skill), "skills/serval/SKILL.md must be a regular file, not a symlink (Codex plugin cache validation rejects symlinks)"
    with open(root_skill, "rb") as f1, open(pkg_skill, "rb") as f2:
        assert f1.read() == f2.read(), "SKILL.md and skills/serval/SKILL.md must be byte-identical"

    # Drop-frame `;` TC math in both ops.py and workflows.py
    import ops as ops_mod
    import workflows as wf_mod

    assert ops_mod._tc_to_frames("01:00:00;00", 29.97) == 107892
    assert wf_mod._tc_to_frames("01:00:00;00", 29.97) == 107892
    assert ops_mod._tc_to_frames("00:01:00;02", 29.97) == 1800
    assert wf_mod._tc_to_frames("00:10:00;00", 29.97) == 17982
    assert wf_mod._tc_to_frames("01:00:00;00", 59.94) == 215784
    assert ops_mod._tc_to_frames("01:00:00:00", 29.97) == 108000
    print("[PASS] SKILL.md byte-equality + regular file + drop-frame TC math")


def test_daemon_stdlib_only():
    import ast

    stdlib = getattr(sys, "stdlib_module_names", None)
    if stdlib is None:
        print("[SKIP] daemon stdlib-only check needs Python 3.10+")
        return
    daemon_dir = os.path.join(ROOT, "daemon")
    local = {n[:-3] for n in os.listdir(daemon_dir) if n.endswith(".py")}
    allowed = set(stdlib) | local | {"DaVinciResolveScript"}
    bad = []
    for name in sorted(local):
        path = os.path.join(daemon_dir, name + ".py")
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                mods = [node.module or ""]
            else:
                continue
            bad += [f"daemon/{name}.py:{node.lineno} imports {m}" for m in mods if m.split(".")[0] not in allowed]
    assert not bad, (
        "The daemon runs inside Resolve's bundled ResolvePython, which has no third-party packages. "
        "Use the standard library only: " + "; ".join(bad)
    )
    print("[PASS] daemon imports are stdlib-only")


def test_wedged_and_stale_handles():
    with tempfile.TemporaryDirectory(prefix="serval-wedge-") as tmp:
        # 1. Wedged Resolve: hasattr() is always True on PyRemoteObject, all RPCs return None -> INSTANCE_STUCK!
        wedged_path = os.path.join(tmp, "wedged_dvr.py")
        with open(wedged_path, "w") as fh:
            fh.write(WEDGED_MOCK_CODE)
        env = dict(os.environ)
        env["SERVAL_SOCKET"] = os.path.join(tmp, "w.sock")
        env["SERVAL_PID"] = os.path.join(tmp, "w.pid")
        env["SERVAL_LOG"] = os.path.join(tmp, "w.log")
        env["SERVAL_AUDIT_LOG"] = "off"
        env["SERVAL_PYTHON"] = sys.executable
        env["SERVAL_DAEMON"] = DAEMON
        env["SERVAL_MOCK_DVR"] = wedged_path

        p, _ = run_cli(["status"], env)
        res = json.loads(p.stdout)
        assert p.returncode != 0 and res["ok"] is False
        assert res["errorDetail"]["code"] == "INSTANCE_STUCK", res
        run_cli(["daemon", "stop"], env)

        # 2. Stale handle auto-reconnect (read-only) vs CONNECTION_LOST (mutating)
        stale_path = os.path.join(tmp, "stale_dvr.py")
        with open(stale_path, "w") as fh:
            fh.write(STALE_RECONNECT_MOCK_CODE)
        env2 = dict(env)
        env2["SERVAL_SOCKET"] = os.path.join(tmp, "s.sock")
        env2["SERVAL_PID"] = os.path.join(tmp, "s.pid")
        env2["SERVAL_LOG"] = os.path.join(tmp, "s.log")
        env2["SERVAL_MOCK_DVR"] = stale_path

        # Warm connection first
        p1, _ = run_cli(["status"], env2)
        assert p1.returncode == 0 and json.loads(p1.stdout)["ok"] is True
        # Flip first handle stale inside daemon via exec
        p_flip, _ = run_cli(["exec", "--code", "resolve.stale = True; result = True"], env2)
        assert p_flip.returncode == 0
        # Read-only `status` must detect stale handle, invalidate, reconnect to _SECOND, and succeed!
        p2, _ = run_cli(["status"], env2)
        st2 = json.loads(p2.stdout)
        assert p2.returncode == 0 and st2["ok"] is True and st2["data"]["library"]["ProjectLibraryName"] == "FreshLib", st2
        # Now flip _SECOND stale too and run mutating `do` -> must return CONNECTION_LOST without blind retry!
        run_cli(["exec", "--code", "resolve.stale = True; result = True"], env2)
        p3, _ = run_cli(["do", "--stdin"], env2, stdin_text=json.dumps([{"op": "save_project"}]))
        st3 = json.loads(p3.stdout)
        assert p3.returncode != 0 and st3["ok"] is False
        assert st3["errorDetail"]["code"] == "CONNECTION_LOST", st3
        run_cli(["daemon", "stop"], env2)
    print("[PASS] wedged Resolve INSTANCE_STUCK + stale-handle auto-reconnect (RO) & CONNECTION_LOST (mutating)")



BASEEXC_SCRIPTAPP_MOCK_CODE = textwrap.dedent(
    """\
    def scriptapp(name, *args):
        raise KeyboardInterrupt("handshake interrupted")
    """
)


PM_DROP_MOCK_CODE = MOCK_DVR_CODE + textwrap.dedent(
    """\

    _orig_gpm = MockResolve.GetProjectManager
    def _gpm(self):
        if getattr(self, "_pm_dead", 0) > 0:
            self._pm_dead -= 1
            return None
        return _orig_gpm(self)
    MockResolve.GetProjectManager = _gpm
    """
)


def _mock_env(tmp, tag, mock_code, **extra):
    mock_path = os.path.join(tmp, f"{tag}_dvr.py")
    with open(mock_path, "w") as fh:
        fh.write(mock_code)
    env = dict(os.environ)
    env["SERVAL_SOCKET"] = os.path.join(tmp, f"{tag}.sock")
    env["SERVAL_PID"] = os.path.join(tmp, f"{tag}.pid")
    env["SERVAL_LOG"] = os.path.join(tmp, f"{tag}.log")
    env["SERVAL_AUDIT_LOG"] = os.path.join(tmp, f"{tag}_audit.jsonl")
    env["SERVAL_PYTHON"] = sys.executable
    env["SERVAL_DAEMON"] = DAEMON
    env["SERVAL_MOCK_DVR"] = mock_path
    env["SERVAL_TEST_TMP"] = tmp
    env.update(extra)
    return env


def _jrun(args, env, stdin_text=None):
    p, dt = run_cli(args, env, stdin_text)
    return p.returncode, json.loads(p.stdout), dt


def _audit_entries(env):
    with open(env["SERVAL_AUDIT_LOG"], encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def test_exec_base_exceptions_and_streams():
    with tempfile.TemporaryDirectory(prefix="serval-bx-") as tmp:
        env = _mock_env(tmp, "bx", MOCK_DVR_CODE)
        rc, res, dt = _jrun(["exec", "--timeout", "3", "--code", "raise KeyboardInterrupt('stop')"], env)
        assert rc != 0 and res["errorDetail"]["code"] == "EXEC_ERROR", res
        assert "KeyboardInterrupt" in res["error"] and dt < 2500, (dt, res)

        rc, res, _ = _jrun(["do", "--continue-on-error", "--ops", json.dumps([
            {"op": "exec", "code": "raise KeyboardInterrupt('stop')", "timeout": 2},
            {"op": "set_clip_color", "target": "V1:0", "color": "Orange"},
        ])], env)
        assert res["ok"] and res["data"]["failed"] == 1, res
        assert res["data"]["results"][0]["errorDetail"]["code"] == "EXEC_ERROR", res
        assert res["data"]["results"][1]["ok"] is True, res
        rc, res, _ = _jrun(["exec", "--code", "result = timeline.GetItemListInTrack('video', 1)[0].GetClipColor()"], env)
        assert res["data"]["result"] == "Orange", res

        rc, res, _ = _jrun(["exec", "--code", "import sys\nresult = [sys.stdout.tell(), sys.stdout.readable()]"], env)
        assert res["ok"] and res["data"]["result"] == [0, True], res
        rc, res, _ = _jrun(["exec", "--code", "import sys\nprint('before')\nsys.stdout.close()\nprint('after')\nresult = 1"], env)
        assert rc == 0 and res["ok"] and res["data"]["output"] == "before\nafter\n", res
        rc, res, _ = _jrun(["exec", "--code", "import sys\nresult = sys.stdout.closed"], env)
        assert res["ok"] and res["data"]["result"] is False, res
        run_cli(["daemon", "stop"], env)

        env_hs = _mock_env(tmp, "hs", BASEEXC_SCRIPTAPP_MOCK_CODE, SERVAL_HANDSHAKE_TIMEOUT="2")
        rc, res, dt = _jrun(["status"], env_hs)
        assert rc != 0 and res["errorDetail"]["code"] == "RESOLVE_NOT_RUNNING", res
        assert res["errorDetail"]["details"]["lastError"].startswith("KeyboardInterrupt"), res
        assert dt < 1500, dt
        run_cli(["daemon", "stop"], env_hs)
    print("[PASS] exec/handshake BaseException -> EXEC_ERROR / RESOLVE_NOT_RUNNING + stdout proxy tell/readable/close")


def test_snapshot_and_audit_integrity():
    with tempfile.TemporaryDirectory(prefix="serval-sa-") as tmp:
        env = _mock_env(tmp, "sa", PM_DROP_MOCK_CODE)
        rc, res, _ = _jrun(["do", "--snapshot", "--ops", json.dumps([
            {"op": "set_timeline", "name": "Secondary Cut"},
            {"op": "add_marker", "frame": 10, "name": "after switch"},
        ])], env)
        assert res["ok"] and res["data"]["failed"] == 0, res
        snaps = res["data"].get("snapshots") or [res["data"]["snapshot"]]
        assert any(s.startswith("Secondary Cut_serval_snap_") for s in snaps), snaps
        assert any(s.startswith("Main Cut_serval_snap_") for s in snaps), snaps

        rc, res, _ = _jrun(["do", "--ops", json.dumps([
            {"op": "set_timeline", "name": "Main Cut"},
            {"op": "set_clip_color", "target": "V1:0", "color": "Orange"},
            {"op": "exec", "code": "resolve._pm_dead = 1\nresult = 'drop'"},
            {"op": "set_clip_color", "target": "V1:2", "color": "Red"},
        ])], env)
        assert rc != 0 and res["errorDetail"]["code"] == "CONNECTION_LOST", res
        det = res["errorDetail"].get("details", {})
        assert det.get("failedOpIndex") == 3 and len(det.get("partialResults", [])) == 3, det
        last = [e for e in _audit_entries(env) if e["cmd"] == "do"][-1]
        assert last["aborted"] == "CONNECTION_LOST" and last["executed"] == 3, last
        assert last["ops"][:3] == ["set_timeline", "set_clip_color", "exec"], last

        rc, res, _ = _jrun(["do", "--ops", json.dumps([
            {"op": "set_timecode", "tc": "03:00:00:00"},
            {"op": "exec", "timeout": 0.5, "code": "import time; time.sleep(3)"},
        ])], env)
        assert rc != 0 and res["errorDetail"]["code"] == "TIMEOUT", res
        assert res["errorDetail"]["retryable"] is False and "inspect" in res["errorDetail"]["fix"], res
        assert res["errorDetail"]["details"]["failedOpIndex"] == 1, res
        last = [e for e in _audit_entries(env) if e["cmd"] == "do"][-1]
        assert last["aborted"] == "TIMEOUT" and last["executed"] == 1, last

        rc, res, _ = _jrun(["exec", "--timeout", "1", "--code", "import time; time.sleep(3)"], env)
        assert rc != 0 and res["errorDetail"]["code"] == "TIMEOUT" and res["errorDetail"]["retryable"] is False, res
        run_cli(["daemon", "stop"], env)

        blocker = os.path.join(tmp, "not_a_dir")
        with open(blocker, "w") as fh:
            fh.write("x")
        env_bad = _mock_env(tmp, "ab", MOCK_DVR_CODE, SERVAL_AUDIT_LOG=os.path.join(blocker, "audit.jsonl"))
        rc, res, _ = _jrun(["do", "--ops", json.dumps([{"op": "set_clip_color", "target": "V1:0", "color": "Blue"}])], env_bad)
        assert res["ok"] and res["data"].get("auditError"), res
        rc, res, _ = _jrun(["exec", "--code", "result = 1"], env_bad)
        assert res["ok"] and res["data"].get("auditError"), res
        run_cli(["daemon", "stop"], env_bad)

        env_rot = _mock_env(tmp, "rot", MOCK_DVR_CODE)
        import ops as ops_mod
        audit_path = env_rot["SERVAL_AUDIT_LOG"]
        for tag in ("FIRST", "SECOND"):
            with open(audit_path, "w") as fh:
                fh.write(tag + "\n" + "x" * ops_mod.AUDIT_ROTATE_BYTES + "\n")
            rc, res, _ = _jrun(["do", "--ops", json.dumps([{"op": "set_clip_color", "target": "V1:0", "color": "Blue"}])], env_rot)
            assert res["ok"], res
        with open(audit_path + ".1") as fh:
            assert fh.read(6) == "SECOND"
        with open(audit_path + ".2") as fh:
            assert fh.read(5) == "FIRST"
        run_cli(["daemon", "stop"], env_rot)

        env_ns = _mock_env(tmp, "ns", MOCK_DVR_CODE)
        rc, res, _ = _jrun(["do", "--snapshot", "--ops", json.dumps([
            {"op": "create_timeline", "name": "Brand New"},
            {"op": "set_timeline", "name": "Brand New"},
        ])], env_ns)
        assert rc == 0 and res["ok"] and res["data"]["failed"] == 0, res
        assert res["data"]["snapshot"].startswith("Main Cut_serval_snap_"), res
        rc, res, _ = _jrun(["do", "--snapshot", "--continue-on-error", "--ops", json.dumps([
            {"op": "set_timeline", "name": "Nope"},
            {"op": "set_timeline", "name": "Main Cut"},
            {"op": "set_clip_color", "target": "V1:0", "color": "Green"},
        ])], env_ns)
        assert res["ok"] and res["data"]["failed"] == 1, res
        assert res["data"]["results"][0]["errorDetail"]["code"] == "TIMELINE_NOT_FOUND", res
        assert res["data"]["results"][1]["ok"] is True and res["data"]["results"][2]["ok"] is True, res
        run_cli(["daemon", "stop"], env_ns)

        env_sw = _mock_env(tmp, "sw", MOCK_DVR_CODE + "\nMockProject.SetCurrentTimeline = lambda self, tl: False\n")
        rc, res, _ = _jrun(["do", "--snapshot", "--ops", json.dumps([{"op": "set_clip_color", "target": "V1:0", "color": "Blue"}])], env_sw)
        assert rc != 0 and res["errorDetail"]["code"] == "TIMELINE_SWITCH_FAILED", res
        dos = [e for e in _audit_entries(env_sw) if e["cmd"] == "do"] if os.path.exists(env_sw["SERVAL_AUDIT_LOG"]) else []
        assert dos and dos[-1]["aborted"] == "TIMELINE_SWITCH_FAILED" and dos[-1]["executed"] == 0, dos
        assert dos[-1]["snapshot"].startswith("Main Cut_serval_snap_"), dos
        run_cli(["daemon", "stop"], env_sw)

        rot_path = os.path.join(tmp, "flaky_audit.jsonl")
        archives = {n: f"ARCHIVE{n}" for n in range(1, ops_mod.AUDIT_KEEP_ARCHIVES + 1)}
        for n, body in archives.items():
            with open(f"{rot_path}.{n}", "w") as fh:
                fh.write(body + "\n")
        with open(rot_path, "w") as fh:
            fh.write("LIVE" + "x" * ops_mod.AUDIT_ROTATE_BYTES + "\n")
        real_replace = os.replace
        fail = {"src": rot_path}

        def flaky_replace(src, dst):
            if src == fail["src"]:
                raise PermissionError(13, "in use")
            return real_replace(src, dst)

        def archive_state():
            out = {}
            for n in range(1, ops_mod.AUDIT_KEEP_ARCHIVES + 1):
                with open(f"{rot_path}.{n}") as fh:
                    out[n] = fh.readline().strip()
            return out

        old_env = os.environ.get("SERVAL_AUDIT_LOG")
        os.environ["SERVAL_AUDIT_LOG"] = rot_path
        os.replace = flaky_replace
        try:
            for i in range(3):
                err = ops_mod._append_audit_log({"cmd": "do", "i": i})
                assert err and "in use" in err, err
                assert archive_state() == archives, archive_state()
            with open(rot_path) as fh:
                assert [json.loads(l)["i"] for l in fh.read().splitlines()[1:]] == [0, 1, 2]
            fail["src"] = f"{rot_path}.2"
            err = ops_mod._append_audit_log({"cmd": "do", "i": 3})
            assert err and "in use" in err, err
            fail["src"] = None
            assert ops_mod._append_audit_log({"cmd": "do", "i": 4}) is None
            st = archive_state()
            assert st[1].startswith("LIVE") and [st[n] for n in range(2, 6)] == ["ARCHIVE1", "ARCHIVE2", "ARCHIVE3", "ARCHIVE4"], st
        finally:
            os.replace = real_replace
            if old_env is None:
                os.environ.pop("SERVAL_AUDIT_LOG", None)
            else:
                os.environ["SERVAL_AUDIT_LOG"] = old_env
    print("[PASS] snapshot covers set_timeline target + aborted-batch audit/details + non-retryable write TIMEOUT + auditError + rotation keeps archives")


def test_param_and_wire_validation():
    with tempfile.TemporaryDirectory(prefix="serval-pv-") as tmp:
        env = _mock_env(tmp, "pv", MOCK_DVR_CODE, SERVAL_CONN_TIMEOUT="0.25")
        for spec in (
            {"op": "set_fades", "target": "V1:0", "fadeIn": "abc"},
            {"op": "trim", "target": "V1:0", "start": "abc"},
            {"op": "add_marker", "frame": 10, "duration": "two"},
        ):
            for extra in (["--dry-run"], []):
                rc, res, _ = _jrun(["do", *extra, "--ops", json.dumps([spec])], env)
                r0 = res["data"]["results"][0]
                assert r0["ok"] is False and r0["errorDetail"]["code"] == "INVALID_PARAMS", (spec, extra, r0)

        rc, res, _ = _jrun(["do", "--ops", json.dumps([{"op": "set_clip_color", "target": {"ids": 5}, "color": "Blue"}])], env)
        r0 = res["data"]["results"][0]
        assert r0["ok"] is False and r0["errorDetail"]["code"], r0

        rc, res, _ = _jrun(["do", "--ops", json.dumps([{"op": "set_clip_color", "target": {"ids": ["v1-1", "v1-typo"]}, "color": "Pink"}])], env)
        r0 = res["data"]["results"][0]
        assert r0["errorDetail"]["code"] == "TARGET_NOT_FOUND" and "v1-typo" in r0["error"], r0
        rc, res, _ = _jrun(["exec", "--code", "result = timeline.GetItemListInTrack('video', 1)[2].GetClipColor()"], env)
        assert res["data"]["result"] == "Blue", res

        rc, res, _ = _jrun(["do", "--ops", json.dumps([{"op": "set_clip_color", "target": {"ids": []}, "color": "Blue"}])], env)
        r0 = res["data"]["results"][0]
        assert r0["ok"] is False and r0["errorDetail"]["code"] == "TARGET_NOT_FOUND", r0

        for ops_text in (
            '[{"op":"set_speed","target":"V1:0","percentage":1e999}]',
            '[{"op":"trim","target":"V1:0","start":"NaN"}]',
            '[{"op":"add_marker","frame":1e999}]',
        ):
            for extra in (["--dry-run"], []):
                rc, res, _ = _jrun(["do", *extra, "--ops", ops_text], env)
                r0 = res["data"]["results"][0]
                assert r0["ok"] is False and r0["errorDetail"]["code"] == "INVALID_PARAMS", (ops_text, extra, r0)

        for raw in (b'{"id":1,"cmd":"ping","args":{"x":NaN}}\n', b'{"id":2,"cmd":"ping","args":{"x":Infinity}}\n'):
            resp = json.loads(raw_socket_send(env["SERVAL_SOCKET"], raw).decode("utf-8"))
            assert resp["ok"] is False and resp["errorDetail"]["code"] == "INVALID_JSON", resp

        s = _open_raw_conn(env["SERVAL_SOCKET"])
        try:
            t0 = time.perf_counter()
            for b in b'{"id":3,"cmd":"ping","args":{"pad":"xxxxxxxxxxxxxxxxxxxx"}}':
                if select.select([s], [], [], 0)[0]:
                    break
                try:
                    s.sendall(bytes([b]))
                except OSError:
                    break
                time.sleep(0.05)
            data = s.recv(65536)
            elapsed = time.perf_counter() - t0
        finally:
            s.close()
        resp = json.loads(data.decode("utf-8"))
        assert resp["ok"] is False and resp["errorDetail"]["code"] == "REQUEST_TIMEOUT", resp
        assert resp["errorDetail"]["retryable"] is True and elapsed < 3.0, (elapsed, resp)
        run_cli(["daemon", "stop"], env)
    print("[PASS] numeric param validation (dry-run == live) + generic errorDetail + ids TARGET_NOT_FOUND + NaN rejected + request deadline")


def test_cli_ipc_error_detail():
    with tempfile.TemporaryDirectory(prefix="serval-ipc-") as tmp:
        env = _mock_env(tmp, "ipc", MOCK_DVR_CODE)

        def expect(args, code, retryable, fix_has=None, stdin_text=None):
            p, _ = run_cli(args, env, stdin_text)
            res = json.loads(p.stdout)
            ed = res.get("errorDetail") or {}
            assert p.returncode != 0 and res["ok"] is False, (args[:2], res)
            assert ed.get("code") == code and ed.get("retryable") is retryable, (args[:2], res)
            assert ed.get("message") == res["error"], (args[:2], res)
            if fix_has:
                assert fix_has in (ed.get("fix") or ""), (args[:2], res)

        expect(["daemon", "status"], "DAEMON_NOT_RUNNING", True)
        expect(["bogus"], "CLI_ERROR", False)
        run_cli(["status"], env)
        big = os.path.join(tmp, "big.json")
        with open(big, "w") as fh:
            json.dump([{"op": "add_marker", "frame": 10, "note": "x" * (9 * 1024 * 1024)}], fh)
        expect(["do", "--dry-run", "--file", big], "PAYLOAD_TOO_LARGE", False)
        expect(["exec", "--stdin"], "PAYLOAD_TOO_LARGE", False, stdin_text="result = 1\n#" + "x" * (9 * 1024 * 1024))
        rc, res, _ = _jrun(["daemon", "status"], env)
        assert res["ok"], res

        busy = subprocess.Popen(
            [BIN, "exec", "--timeout", "20", "--code", "import time\ntime.sleep(8)\nresult = 'done'"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        time.sleep(0.5)
        expect(["daemon", "status"], "DAEMON_TIMEOUT", False, "serval inspect")
        busy.communicate()
        expect(["exec", "--code", "import os\nos._exit(0)"], "DAEMON_DISCONNECTED", False, "serval inspect")
        run_cli(["daemon", "stop"], env)

        env = _mock_env(tmp, "nospawn", MOCK_DVR_CODE, SERVAL_PYTHON=os.path.join(tmp, "missing", "python3"))
        expect(["status"], "DAEMON_SPAWN_FAILED", False)
    print("[PASS] CLI-side IPC errors carry errorDetail (not running, usage, >8 MiB, busy timeout, disconnect, spawn failure)")


def main():
    assert os.path.isfile(BIN), f"Binary not built: {BIN}"
    test_op_dispatch_table()
    test_skill_sync_and_tc_math()
    test_daemon_stdlib_only()
    test_wedged_and_stale_handles()
    test_exec_base_exceptions_and_streams()
    test_snapshot_and_audit_integrity()
    test_param_and_wire_validation()
    test_cli_ipc_error_detail()

    with tempfile.TemporaryDirectory(prefix="serval-test-") as tmp:
        mock_path = os.path.join(tmp, "mock_dvr.py")
        with open(mock_path, "w") as fh:
            fh.write(MOCK_DVR_CODE)

        env = dict(os.environ)
        env["SERVAL_SOCKET"] = os.path.join(tmp, "serval.sock")
        env["SERVAL_PID"] = os.path.join(tmp, "serval.pid")
        env["SERVAL_LOG"] = os.path.join(tmp, "serval.log")
        env["SERVAL_AUDIT_LOG"] = os.path.join(tmp, "audit.jsonl")
        env["SERVAL_PYTHON"] = sys.executable
        env["SERVAL_DAEMON"] = DAEMON
        env["SERVAL_MOCK_DVR"] = mock_path
        env["SERVAL_TEST_TMP"] = tmp
        env["SERVAL_CONN_TIMEOUT"] = "0.25"

        # 1. Pure-Rust local `serval api` search (no daemon spawned!)
        p, dt = run_cli(["api", "ExportFrame"], env)
        assert p.returncode == 0 and "def ExportFrame" in p.stdout, p.stdout
        p2121, _ = run_cli(["api", "SetStart"], env)
        assert p2121.returncode == 0 and "def SetStart" in p2121.stdout, p2121.stdout
        assert not os.path.exists(env["SERVAL_SOCKET"]), "api should NOT spawn daemon"
        print(f"[PASS] serval api ExportFrame + 21.2.1 SetStart ({dt:.2f} ms, no daemon)")

        # 1b. CLI RPC frame-injection rejection on `serval do`
        inj_payload = '[]},"cmd":"exec","args":{"code":"result=999"},"_":{"a":0'
        p_inj, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=inj_payload)
        assert p_inj.returncode != 0, f"Frame injection must be rejected: {p_inj.stdout}"
        assert not os.path.exists(env["SERVAL_SOCKET"]), "Invalid JSON must be rejected before spawning daemon"
        print("[PASS] serval do RPC frame-injection rejected client-side")

        # 2. Auto-spawn & `status`
        p, dt_cold = run_cli(["status"], env)
        st = json.loads(p.stdout)
        assert p.returncode == 0 and st["ok"] and st["data"]["version"] == "21.2.1.0001"
        assert st["data"]["library"]["ProjectLibraryName"] == "Studio_Shared_Lib"
        print(f"[PASS] serval status cold auto-spawn + ProjectLibrary ({dt_cold:.2f} ms)")

        # 3. `serval audit`: image sequences online, freeze 0% + reversed -50% retimed, generators not transitions, compounds detected
        p, dt_au = run_cli(["audit"], env)
        au = json.loads(p.stdout)
        assert p.returncode == 0 and au["ok"]
        s = au["data"]["summary"]
        # V1:0 + A1:0 proxy offline; VFX_Plate.[0001-0050].exr is ONLINE (not false-flagged!); Compound is virtual!
        assert s["offline"] == 2, f"Expected 2 offline, got {au['data']['offline']}"
        # V1:1 (150%), V2:2 freeze (0%), V2:3 neg (-50%) = 3 retimed! Still Title_Old.png (0%) NOT false-flagged!
        assert s["retimed"] == 3, f"Expected 3 retimed (150%, 0%, -50%), got {au['data']['retimed']}"
        assert s["reversed"] == 1  # V1:1 src 200 -> 80
        assert s["compounds"] == 2  # V2:comp + A1:comp
        assert au["data"]["transitions"] == 1, f"Generator must not be counted as transition: {au['data']['transitions']}"
        print(f"[PASS] serval audit image-seq + 0% freeze + -50% rev + generator filter + compounds ({dt_au:.2f} ms)")

        # 4. `--dry-run` guardrails: zero mutations, unknown-op rejection, missing-param rejection, per-op snake_case `dry_run`
        conform_ops = [
            {
                "op": "add_take_conform",
                "mappings": [
                    {"target": {"track": "V1"}, "newMediaName": "A001_RAW.MOV"},
                    {"target": "V2:0", "newMediaName": "Title_v2.png", "startFrame": 0},  # startFrame-only still!
                    {"target": "V3:0", "newMediaName": "A003_50P_RAW.MOV"},  # mixed-FPS 48fps on 24fps timeline!
                ],
                "colorAfter": "Teal",
            },
            {"op": "save_project"},
        ]
        p, _ = run_cli(["do", "--dry-run", "--snapshot", "--stdin"], env, stdin_text=json.dumps(conform_ops))
        dr = json.loads(p.stdout)
        assert p.returncode == 0 and dr["ok"] and dr["data"]["dryRun"] is True
        assert "(dry-run:" in dr["data"]["snapshot"]
        c_plan = dr["data"]["results"][0]["result"]
        assert c_plan["dryRun"] is True
        # Still startFrame=0 without endFrame still gets explicit endFrame=400!
        still_row = next(r for r in c_plan["plan"] if r["id"] == "v2-0")
        assert still_row["isStill"] is True and still_row["startFrame"] == 0 and still_row["endFrame"] == 400
        # Mixed-FPS 48fps clip on 24fps timeline with left_offset=12 -> 12 * (48/24) = 24 source frames!
        fps_row = next(r for r in c_plan["plan"] if r["id"] == "v3-50p")
        assert fps_row["startFrame"] == 24 and fps_row["endFrame"] == 144, f"Mixed-FPS math wrong: {fps_row}"
        # Audit log must NOT exist yet after dry-run!
        assert not os.path.exists(env["SERVAL_AUDIT_LOG"]), "dry-run must not write audit log"

        # Unknown op under --dry-run must fail with UNKNOWN_OP (NOT wouldExecute: True)
        p_unk, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps([{"op": "set_clip_colr", "target": "V1:0", "color": "Blue"}]))
        unk = json.loads(p_unk.stdout)
        assert unk["data"]["failed"] == 1
        assert unk["data"]["results"][0]["errorDetail"]["code"] == "UNKNOWN_OP"
        assert "set_clip_color" in unk["data"]["results"][0]["errorDetail"]["details"]["suggestions"]

        # Missing required param under --dry-run must fail with INVALID_PARAMS
        p_mp, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps([{"op": "set_clip_color", "target": "V1:0"}]))
        mp_err = json.loads(p_mp.stdout)
        assert mp_err["data"]["failed"] == 1
        assert mp_err["data"]["results"][0]["errorDetail"]["code"] == "INVALID_PARAMS"

        # Per-op snake_case `dry_run: true` must NOT execute destructively!
        p_pd, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{"op": "delete_clips", "target": "all", "dry_run": True}]))
        pd_res = json.loads(p_pd.stdout)
        assert pd_res["ok"] and pd_res["data"]["results"][0]["result"]["dryRun"] is True

        # Verify zero mutations occurred in Resolve!
        p_chk, _ = run_cli(["exec", "--code", """
st = timeline.GetItemListInTrack('video', 2)[0]
result = {
    'dups': len(timeline.duplicates),
    'saves': pm.save_calls,
    'takes': timeline.GetItemListInTrack('video',1)[0].GetTakesCount(),
    'stillRange': [st.GetStart(), st.GetEnd()],
    'links': len(timeline.link_calls),
    'deleted': len(timeline.deleted_clips),
}
"""], env)
        chk = json.loads(p_chk.stdout)["data"]["result"]
        assert chk == {"dups": 0, "saves": 0, "takes": 0, "stillRange": [86400, 86800], "links": 0, "deleted": 0}, f"dry-run mutated Resolve: {chk}"
        print("[PASS] dry-run guardrails (zero writes, mixed-FPS TC, unknown-op/missing-param reject, per-op dry_run)")

        # 5. Live `add_take_conform`: limit=1 idempotent resume, retimed failure link rollback, negative offset guard, finalize_takes
        # 5a. Negative Start-TC offset (A004_LATE_RAW starts at 02:00:00:00 > proxy 01:00:00:00 + 24f) must fail cleanly
        p_neg, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{
            "op": "add_take_conform",
            "mappings": [{"target": "V1:0", "newMediaName": "A004_LATE_RAW.MOV"}],
        }]))
        neg_res = json.loads(p_neg.stdout)["data"]["results"][0]["result"]
        assert neg_res["failedCount"] == 1 and "negative" in neg_res["failed"][0]["error"].lower(), neg_res

        # 5b. Limit=1 resume across 2 clips: call 1 conforms V1:0, call 2 skips V1:0 and conforms V2:0!
        two_clip_mappings = [
            {"target": "V1:0", "newMediaName": "A001_RAW.MOV"},
            {"target": "V2:0", "newMediaName": "Title_v2.png"},
        ]
        # Two rapid --snapshot calls in the same second must NOT collide!
        p_cf1, _ = run_cli(["do", "--snapshot", "--stdin"], env, stdin_text=json.dumps([{
            "op": "add_take_conform", "mappings": two_clip_mappings, "limit": 1, "colorAfter": "Teal",
        }]))
        cf1 = json.loads(p_cf1.stdout)
        assert p_cf1.returncode == 0 and cf1["ok"]
        c_res1 = cf1["data"]["results"][0]["result"]
        assert c_res1["succeededCount"] == 1 and c_res1["skippedCount"] == 0
        assert c_res1["savedLinkGroups"] == [["v1-0", "a1-0"]]

        p_cf2, dt_cf = run_cli(["do", "--snapshot", "--stdin"], env, stdin_text=json.dumps([{
            "op": "add_take_conform", "mappings": two_clip_mappings, "limit": 1, "colorAfter": "Teal",
        }]))
        cf2 = json.loads(p_cf2.stdout)
        assert p_cf2.returncode == 0 and cf2["ok"]
        assert cf2["data"]["snapshot"] != cf1["data"]["snapshot"], "Same-second snapshots must have unique names!"
        c_res2 = cf2["data"]["results"][0]["result"]
        assert c_res2["succeededCount"] == 1 and c_res2["skippedCount"] == 1, f"limit resume broken: {c_res2}"
        still_after = c_res2["succeeded"][0]
        assert still_after["start"] == 86400 and still_after["end"] == 86800 and still_after.get("stillRangeRestored") is True

        # 5c. Retimed clip (V1:1 @ 150%) fails AddTake cleanly without leaking savedLinkGroups
        p_rt, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{
            "op": "add_take_conform",
            "mappings": [{"target": "V1:2", "newMediaName": "A001_RAW.MOV"}],
        }]))
        rt_res = json.loads(p_rt.stdout)["data"]["results"][0]["result"]
        assert rt_res["failedCount"] == 1 and rt_res["savedLinkGroups"] == []

        # 5d. Finalize takes & verify ACTUAL re-linked items and colorAfter in Resolve!
        fin_ops = [{"op": "finalize_takes", "restoreLinkGroups": c_res1["savedLinkGroups"], "colorAfter": "Green"}]
        p_fin, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps(fin_ops))
        fin = json.loads(p_fin.stdout)["data"]["results"][0]["result"]
        assert fin["finalized"] == 2 and fin["restoredLinkGroups"] == 1
        p_vlink, _ = run_cli(["exec", "--code", """
v10 = timeline.GetItemListInTrack('video', 1)[0]
result = {'linked': [x.GetUniqueId() for x in v10.GetLinkedItems()], 'color': v10.GetClipColor(), 'tl': project.GetCurrentTimeline().GetName()}
"""], env)
        vl = json.loads(p_vlink.stdout)["data"]["result"]
        assert vl == {"linked": ["a1-0"], "color": "Green", "tl": "Main Cut"}, vl
        print(f"[PASS] add_take_conform (limit resume, neg-TC guard, retimed rollback, same-sec snapshots) + finalize verify ({dt_cf:.2f} ms)")

        # 6. `replace_clip_safe`: two-pass validation, global Usage warning, metadata mismatch check, sourceStart/End snapshot
        new_rev = os.path.join(tmp, "A002_REV_UPSCALED.mov")
        with open(new_rev, "wb") as fh:
            fh.write(b"upscaled")
        # Two-pass check: entry #1 valid, entry #2 nonexistent file -> entry #1 MUST NOT be mutated!
        p_tp, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{
            "op": "replace_clip_safe",
            "checkFfprobe": False,
            "replacements": [
                {"mediaName": "A002_REV.mov", "newPath": new_rev},
                {"mediaName": "A001_RAW.MOV", "newPath": os.path.join(tmp, "does_not_exist.mov")},
            ],
        }]))
        assert json.loads(p_tp.stdout)["data"]["failed"] == 1
        p_untouched, _ = run_cli(["exec", "--code", """
mpi = [c for c in mp.GetRootFolder().GetClipList() if c.GetName() == 'A002_REV.mov'][0]
result = len(mpi.replace_calls)
"""], env)
        assert json.loads(p_untouched.stdout)["data"]["result"] == 0, "replace_clip_safe mutated entry #0 before validating entry #1!"

        # Dry-run checks globalUsage (3 > 1) and reversed warning, then live succeeds
        rep_ops = [{"op": "replace_clip_safe", "replacements": [{"mediaName": "A002_REV.mov", "newPath": new_rev}], "checkFfprobe": False}]
        p_rd, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps(rep_ops))
        rd = json.loads(p_rd.stdout)["data"]["results"][0]["result"]
        assert rd["plan"][0]["currentTimelineUsage"] == 1 and rd["plan"][0]["globalUsage"] == 3
        assert any("used_in_other_timelines" in w for w in rd["plan"][0]["warnings"])
        assert any("reversed" in w for w in rd["plan"][0]["warnings"])

        # Metadata/ffprobe mismatch blocking (unit-test Resolve metadata fallback + fps/frame mismatch block)
        import workflows as wf_mod
        orig_probe = wf_mod._ffprobe_info
        try:
            wf_mod._ffprobe_info = lambda p: {"fps": 60.0, "nbFrames": 999, "duration": 16.65} if p == new_rev else None
            # Build minimal mock resolve for mismatch check: old clip has Resolve metadata FPS=24, Frames=240
            p_probe_blk, _ = run_cli(["exec", "--code", f"""
import workflows
orig = workflows._ffprobe_info
try:
    workflows._ffprobe_info = lambda p: {{'fps': 60.0, 'nbFrames': 999, 'duration': 16.65}} if p == {new_rev!r} else None
    try:
        workflows.op_replace_clip_safe(resolve, {{'replacements': [{{'mediaName': 'A002_REV.mov', 'newPath': {new_rev!r}}}], 'checkFfprobe': True}}, dry_run=False)
        result = 'UNBLOCKED'
    except workflows.WorkflowError as e:
        result = e.code
finally:
    workflows._ffprobe_info = orig
"""], env)
            assert json.loads(p_probe_blk.stdout)["data"]["result"] == "REPLACE_MISMATCH_BLOCKED", p_probe_blk.stdout
        finally:
            wf_mod._ffprobe_info = orig_probe

        p_rl, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps(rep_ops))
        rl = json.loads(p_rl.stdout)["data"]["results"][0]["result"]
        assert rl["replaced"] == 1 and rl["videoTrackDrifts"] == []
        print("[PASS] replace_clip_safe two-pass + global Usage + ffprobe/Resolve-metadata mismatch block + reversed/snapshot check")

        # 7. `batch_append` & `append_clips`: non-current timeline switching, intra-batch collision, omitted range, V+A collision, skipExistingStarts
        # 7a. Non-current timeline ("Secondary Cut") must write to Secondary Cut and restore Main Cut!
        p_nc, _ = run_cli(["do", "--snapshot", "--stdin"], env, stdin_text=json.dumps([{
            "op": "batch_append",
            "timeline": "Secondary Cut",
            "clips": [{"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86400, "startFrame": 0, "endFrame": 48, "mediaType": 1}],
        }]))
        nc = json.loads(p_nc.stdout)
        assert nc["ok"] and nc["data"]["snapshot"].startswith("Secondary Cut_serval_snap_"), nc
        assert nc["data"]["results"][0]["result"]["timeline"] == "Secondary Cut"
        p_nc_chk, _ = run_cli(["exec", "--code", """
sec = [project.GetTimelineByIndex(i) for i in range(1, project.GetTimelineCount()+1) if project.GetTimelineByIndex(i).GetName() == 'Secondary Cut'][0]
result = {'cur': project.GetCurrentTimeline().GetName(), 'secV1': len(sec.GetItemListInTrack('video', 1))}
"""], env)
        assert json.loads(p_nc_chk.stdout)["data"]["result"] == {"cur": "Main Cut", "secV1": 1}

        # 7b. `append_clips` with non-current timeline also switches and restores
        p_ac, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{
            "op": "append_clips",
            "timeline": "Secondary Cut",
            "clips": [{"name": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86500, "startFrame": 0, "endFrame": 24, "mediaType": 1}],
        }]))
        assert json.loads(p_ac.stdout)["ok"]
        p_ac_chk, _ = run_cli(["exec", "--code", """
sec = [project.GetTimelineByIndex(i) for i in range(1, project.GetTimelineCount()+1) if project.GetTimelineByIndex(i).GetName() == 'Secondary Cut'][0]
result = {'cur': project.GetCurrentTimeline().GetName(), 'secV1': len(sec.GetItemListInTrack('video', 1))}
"""], env)
        assert json.loads(p_ac_chk.stdout)["data"]["result"] == {"cur": "Main Cut", "secV1": 2}

        # 7c. Intra-batch collision (two clips in same batch overlapping) must be blocked!
        p_ib, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{
            "op": "batch_append",
            "clips": [
                {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 88000, "startFrame": 0, "endFrame": 60, "mediaType": 1},
                {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 88030, "startFrame": 0, "endFrame": 60, "mediaType": 1},
            ],
        }]))
        assert json.loads(p_ib.stdout)["data"]["failed"] == 1

        # 7d. Omitted startFrame/endFrame uses Frames=240 to catch collision with clip starting 100f later!
        p_om, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{
            "op": "batch_append",
            "clips": [{"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86300, "mediaType": 1}],
        }]))
        assert json.loads(p_om.stdout)["data"]["failed"] == 1, "Omitted-range collision with V1@86400 must be caught via Frames=240"

        # 7e. Unset mediaType catches audio collision on A1 (even if V1 is empty at 86810 -> A1 has a1-comp [86800, 86900]!)
        p_va, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{
            "op": "batch_append",
            "clips": [{"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86810, "startFrame": 0, "endFrame": 40}],
        }]))
        va_err = json.loads(p_va.stdout)
        assert va_err["data"]["failed"] == 1 and "A1" in va_err["data"]["results"][0]["error"], va_err

        # 7f. chainFromEnd + skipExistingStarts
        good_append = [{"op": "batch_append", "chainFromEnd": True, "skipExistingStarts": True, "clips": [
            {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 86400, "startFrame": 0, "endFrame": 48, "mediaType": 1},  # skipped!
            {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "recordFrame": 87100, "startFrame": 0, "endFrame": 48, "mediaType": 1},
            {"mediaName": "A001_RAW.MOV", "trackIndex": 1, "startFrame": 48, "endFrame": 96, "mediaType": 1},
        ]}]
        p_ga, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps(good_append))
        ga = json.loads(p_ga.stdout)["data"]["results"][0]["result"]
        assert ga["skipped"] == 1 and ga["appended"] == 2 and ga["items"][1]["start"] == ga["items"][0]["end"] == 87148
        print("[PASS] batch_append + append_clips (non-current TL switch, intra-batch/omitted/V+A collisions, chainFromEnd, skipExistingStarts)")

        # 8. `batch_move_clips` & `rename_bin`: two-pass, createFolder=false dry-run fail, Master & `/` rejection
        p_mv_fail, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps([{
            "op": "batch_move_clips",
            "moves": [{"clipNames": ["A001_RAW.MOV"], "targetFolder": "Master/NoSuchBin", "createFolder": False}],
        }]))
        assert json.loads(p_mv_fail.stdout)["data"]["failed"] == 1

        mv_ops = [{"op": "batch_move_clips", "moves": [{"clipNames": ["A001_RAW.MOV", "Title_v2.png"], "targetFolder": "Master/RAW/Day1", "createFolder": True}]}]
        p_mv, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps(mv_ops))
        mv = json.loads(p_mv.stdout)["data"]["results"][0]["result"]["moves"][0]
        assert mv["verified"] is True and mv["verifiedLanded"] == 2

        # rename_bin rejects Master and "/" in both dry-run and live mode
        p_rm_master, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps([{"op": "rename_bin", "path": "Master", "name": "NewRoot"}]))
        assert json.loads(p_rm_master.stdout)["data"]["failed"] == 1
        p_rm_slash, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps([{"op": "rename_bin", "path": "Master/RAW/Day1", "name": "Bad/Name"}]))
        assert json.loads(p_rm_slash.stdout)["data"]["failed"] == 1
        print("[PASS] batch_move_clips + rename_bin guards (createFolder=false, Master, '/')")

        # 9. `batch_render_ranges` & `export_timeline`: explicit `jobs=[]`, inherited timeline, validation, valid FCPXML
        # 9a. Explicit `jobs: []` with `startRender: true` must queue 0 jobs and NOT render!
        p_empty_jobs, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{
            "op": "batch_render_ranges",
            "targetDir": os.path.join(tmp, "renders_empty"),
            "jobs": [],
            "startRender": True,
        }]))
        ej = json.loads(p_empty_jobs.stdout)["data"]["results"][0]["result"]
        assert ej["queuedJobIds"] == [] and ej["started"] is False
        p_sr_chk, _ = run_cli(["exec", "--code", "result = {'calls': project.start_render_calls, 'jobs': len(project.render_jobs)}"], env)
        assert json.loads(p_sr_chk.stdout)["data"]["result"] == {"calls": 0, "jobs": 0}

        # 9b. Invalid markIn > markOut and endFrame <= 0 rejected
        p_bad_rng, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps([{
            "op": "batch_render_ranges", "targetDir": tmp, "jobs": [{"markIn": 100, "markOut": 50}],
        }]))
        assert json.loads(p_bad_rng.stdout)["data"]["failed"] == 1
        p_bad_ef, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps([{
            "op": "batch_render_ranges", "targetDir": tmp, "jobs": [{"endFrame": 0}],
        }]))
        assert json.loads(p_bad_ef.stdout)["data"]["failed"] == 1

        # 9c. Non-existent fcpxml11 rejected; fcpxml -> EXPORT_FCPXML_1_10 works; exportTimeline inherits timeline!
        p_fcp11, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps([{
            "op": "export_timeline", "path": os.path.join(tmp, "bad.fcpxml"), "format": "fcpxml11",
        }]))
        assert json.loads(p_fcp11.stdout)["data"]["failed"] == 1

        otio_out = os.path.join(tmp, "roundtrip.otio")
        ren_ops = [{
            "op": "batch_render_ranges",
            "timeline": "Main Cut",
            "preset": "Premiere XML",
            "renderMode": 0,
            "targetDir": os.path.join(tmp, "renders"),
            "formatWidth": 3840,
            "formatHeight": 2160,
            "renderAtSourceResolution": True,
            "disableSizingAndBlanking": True,
            "flatPass": 1,
            "settings": {"ReplaceExistingFilesInPlace": True},
            "jobs": [{"name": "EP01", "markIn": 0, "endFrame": 120, "settings": {"ReplaceExistingFilesInPlace": True}}],
            "exportTimeline": {"path": otio_out, "format": "otio"},
        }]
        p_rn_dr, _ = run_cli(["do", "--dry-run", "--stdin"], env, stdin_text=json.dumps(ren_ops))
        rn_dr = json.loads(p_rn_dr.stdout)["data"]["results"][0]["result"]
        assert rn_dr["exportTimeline"]["timeline"] == "Main Cut"
        assert any("job_0" in w for w in rn_dr["warnings"])

        p_rn, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps(ren_ops))
        rn = json.loads(p_rn.stdout)["data"]["results"][0]["result"]
        assert len(rn["queuedJobIds"]) == 1 and os.path.isfile(otio_out)
        p_rj, _ = run_cli(["exec", "--code", "result = project.GetRenderJobList()[0]['settings']"], env)
        rj = json.loads(p_rj.stdout)["data"]["result"]
        assert rj["MarkIn"] == 0 and rj["MarkOut"] == 119 and rj["FormatWidth"] == 3840
        assert rj["RenderAtSourceResolution"] is True and rj["DisableSizingAndBlankingOutput"] is True and rj["FlatPass"] == 1
        print("[PASS] batch_render_ranges (jobs=[], MarkIn/Out guards, per-job warning, timeline inherit, OTIO/FCPXML)")

        # 9d. Resolve 21.2.1 ops: trim expand-first, rename_bin, decompose_compound (real compound + pre-capture + non-compound skip),
        #     import_timeline (verify setProjectSettings & MockFolder), import_media (dict form), delete_marker on clip, `:` clip name
        imp_file = os.path.join(tmp, "extra_clip.mov")
        with open(imp_file, "wb") as fh:
            fh.write(b"clip")
        ops_2121 = [
            # Expand-first trim: move [86400, 86800] -> [86850, 86950] (new_start > old_end!)
            {"op": "trim", "target": "V2:0", "start": 86850, "end": 86950},
            {"op": "rename_bin", "folderPath": "Master/RAW/Day1", "name": "Day1_Renamed"},
            # Decompose V2:1 (real compound) AND V1:0 (non-compound skipped!) AND A1:1 (linked partner already decomposed!)
            {"op": "decompose_compound", "target": {"ids": ["v2-comp", "a1-comp", "v1-0"]}, "decomposeLinked": True},
            {"op": "import_timeline", "path": otio_out, "timelineName": "Reimported", "setProjectSettings": False, "sourceClipsFolders": ["Master/RAW/Day1_Renamed"]},
            {"op": "import_media", "paths": [imp_file]},
            # Clip name with ":" (`VFX: Shot 01`) + clip-level add_marker & delete_marker!
            {"op": "add_marker", "target": "VFX: Shot 01", "frameId": 12, "color": "Red", "name": "Note"},
            {"op": "delete_marker", "target": "VFX: Shot 01", "frameId": 12},
        ]
        p_21, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps(ops_2121))
        r21 = json.loads(p_21.stdout)
        assert p_21.returncode == 0 and r21["ok"] and r21["data"]["failed"] == 0, p_21.stdout
        tr_r = r21["data"]["results"][0]["result"]["results"][0]
        assert tr_r["start"] is True and tr_r["end"] is True and tr_r["startAfter"] == 86850 and tr_r["endAfter"] == 86950
        assert r21["data"]["results"][1]["result"]["verified"] is True
        dec_r = r21["data"]["results"][2]["result"]
        assert dec_r["decomposed"] == 1 and dec_r["failed"] == 0
        assert dec_r["results"][0] == {"id": "v2-comp", "name": "Compound_01", "ok": True}
        assert len(dec_r["skippedNonCompounds"]) == 1 and dec_r["skippedNonCompounds"][0]["id"] == "v1-0"
        assert r21["data"]["results"][3]["result"]["timeline"] == "Reimported"
        assert r21["data"]["results"][6]["result"]["ok"] is True and r21["data"]["results"][6]["result"]["applied"] == 1

        # Verify import_timeline received setProjectSettings=False and real MockFolder, and import_media used string paths!
        p_imp_chk, _ = run_cli(["exec", "--code", """
path, opts = mp.last_import
result = {
    'setProj': opts.get('setProjectSettings'),
    'folderNames': [f.GetName() for f in opts.get('sourceClipsFolders', [])],
    'importMediaIsStr': isinstance(mp.last_import_media[0], str),
}
"""], env)
        imp_chk = json.loads(p_imp_chk.stdout)["data"]["result"]
        assert imp_chk == {"setProj": False, "folderNames": ["Day1_Renamed"], "importMediaIsStr": True}, imp_chk

        # Reject trim with both end and duration
        p_tr_both, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([{"op": "trim", "target": "V2:0", "end": 86900, "duration": 50}]))
        assert json.loads(p_tr_both.stdout)["data"]["failed"] == 1
        print("[PASS] 21.2.1 ops: expand-first trim, decompose_compound pre-capture/dedup, import_timeline/media, clip delete_marker, ':' names")

        # 10. Multi-item eager ops + GetNodeGraph None guard on track V1 (which contains transition + generator!)
        p_eager, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([
            {"op": "set_clip_color", "target": {"track": "V1"}, "color": "Orange"},
            {"op": "set_lut", "target": {"track": "V1"}, "nodeIndex": 1, "lutPath": "/tmp/test.cube"},
        ]))
        eag = json.loads(p_eager.stdout)
        assert eag["ok"] and eag["data"]["failed"] == 0, eag
        col_r = eag["data"]["results"][0]["result"]
        # V1 has 7 items [v1-0, tr-0 (transition->False), v1-1, v1-2, v1-gen (generator->skipped), +2 appended] -> must NOT stop at tr-0!
        assert col_r["ok"] is False and col_r["count"] == 6 and col_r["applied"] == 5 and col_r["failed"] == 1 and col_r["skippedGenerators"] == 1, col_r
        lut_r = eag["data"]["results"][1]["result"]
        # tr-0 and v1-gen both have GetNodeGraph() == None -> must NOT crash with AttributeError!
        assert lut_r["ok"] is False and lut_r["count"] == 7 and lut_r["applied"] == 5 and lut_r["failed"] == 2, lut_r
        assert all(f["reason"] == "no_node_graph" for f in lut_r["failedItems"])
        print("[PASS] multi-item eager iteration + GetNodeGraph() is None guard on transitions/generators")

        # 11. `set_color_space_batch` + `doctor` + `PageGuard` (success + PAGE_SWITCH_FAILED) + `_repair_op_spec` value verify
        cs_ops = [{
            "op": "set_color_space_batch",
            "property": "Input Color Space",
            "items": [
                {"mediaId": "mpi-raw-", "value": "DJI D-Gamut/D-Log"},
                {"mediaId": "mpi-rev-", "value": "DJI D-Gamut/DJI D-Log"},
            ],
        }]
        p_cs, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps(cs_ops))
        cs = json.loads(p_cs.stdout)["data"]["results"][0]["result"]
        assert cs["updated"] == 1 and cs["mismatches"] == 1

        p_doc, _ = run_cli(["doctor"], env)
        doc = json.loads(p_doc.stdout)
        assert p_doc.returncode == 0 and doc["ok"] and doc["data"]["liveProbe"]["ok"] is True
        if sys.platform == "win32":
            assert doc["data"]["socket"]["mode"] == "tcp-token"
        else:
            assert doc["data"]["socket"]["mode"] == "0600"

        p_pg, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([
            {"op": "open_page", "page": "edit"},
            {"op": "apply_auto_color", "target": "V1:0"},
            {"op": "set_cdl", "target": "V1:0", "NodeIndex": 2, "cdl": {"slope": "1.02 1.0 1.0", "saturation": "1.05"}},
            {"op": "set_fades", "target": "V1:0", "fade_in": 6, "fade_out": 8},
        ], indent=2))
        pg = json.loads(p_pg.stdout)
        assert p_pg.returncode == 0 and pg["ok"] and pg["data"]["failed"] == 0, p_pg.stdout
        assert pg["data"]["results"][1]["result"]["pageGuarded"] == "color"
        assert "NodeIndex->node" in pg["data"]["results"][2]["result"]["repairedParams"]
        assert "cdl.slope->cdl.Slope" in pg["data"]["results"][2]["result"]["repairedParams"]
        assert "cdl.Saturation->float" in pg["data"]["results"][2]["result"]["repairedParams"]
        # Verify actual CDL & fades written to mock AND page restored to edit!
        p_val_chk, _ = run_cli(["exec", "--code", """
v10 = timeline.GetItemListInTrack('video', 1)[0]
result = {'cdl': v10._cdl, 'fades': v10.GetFades(), 'page': resolve.GetCurrentPage()}
"""], env)
        vc = json.loads(p_val_chk.stdout)["data"]["result"]
        assert vc["page"] == "edit"
        assert vc["cdl"]["NodeIndex"] == 2 and vc["cdl"]["Slope"] == "1.02 1.0 1.0" and vc["cdl"]["Saturation"] == 1.05
        assert vc["fades"] == {"FadeIn": 6, "FadeOut": 8}

        # PageGuard failure on invalid page must raise PAGE_SWITCH_FAILED (not silently proceed!)
        p_pg_fail, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([
            {"op": "set_clip_color", "target": "V1:0", "color": "Lime", "requirePage": "invalid_page"},
        ]))
        pgf = json.loads(p_pg_fail.stdout)
        assert pgf["data"]["failed"] == 1 and pgf["data"]["results"][0]["errorDetail"]["code"] == "PAGE_SWITCH_FAILED"

        # Audit log exists with 0600 mode and includes both `do` and `exec` entries
        assert os.path.isfile(env["SERVAL_AUDIT_LOG"])
        if sys.platform != "win32":
            assert (os.stat(env["SERVAL_AUDIT_LOG"]).st_mode & 0o777) == 0o600
        p_hist, _ = run_cli(["audit", "--history", "5"], env)
        hist = json.loads(p_hist.stdout)
        assert p_hist.returncode == 0 and hist["ok"] and 1 <= hist["data"]["count"] <= 5
        print("[PASS] set_color_space_batch + doctor + PageGuard (ok + PAGE_SWITCH_FAILED) + CDL/fade repair verify + audit log")

        # 12. `exec`: stderr capture, sys.exit() does not kill daemon, thread-local stdout safety
        pid_before_exit = json.loads(run_cli(["daemon", "status"], env)[0].stdout)["data"]["pid"]
        p_ex, _ = run_cli(["exec", "--code", "import sys; print('out_ok'); print('err_ok', file=sys.stderr); result = 42"], env)
        ex = json.loads(p_ex.stdout)
        assert ex["ok"] and ex["data"]["output"].strip() == "out_ok" and ex["data"]["stderr"].strip() == "err_ok" and ex["data"]["result"] == 42
        p_se, _ = run_cli(["exec", "--code", "import sys; sys.exit(1)"], env)
        assert p_se.returncode != 0 and json.loads(p_se.stdout)["errorDetail"]["code"] == "EXEC_ERROR"
        pid_after_exit = json.loads(run_cli(["daemon", "status"], env)[0].stdout)["data"]["pid"]
        assert pid_after_exit == pid_before_exit, "sys.exit() inside exec must NOT kill the daemon!"
        print("[PASS] exec stderr capture + sys.exit() isolation")

        # 13. Socket hardening: client timeout, immediate EOF, oversize >8 MiB PAYLOAD_TOO_LARGE — daemon survives!
        pid_sock_before = json.loads(run_cli(["daemon", "status"], env)[0].stdout)["data"]["pid"]
        # 13a. Immediate EOF
        raw_socket_send(env["SERVAL_SOCKET"], b"", expect_reply=False)
        # 13b. Stalled client triggers socket.timeout (SERVAL_CONN_TIMEOUT=0.25)
        s_stall = _open_raw_conn(env["SERVAL_SOCKET"])
        s_stall.sendall(b'{"id":1,"cmd":"ping"')  # no newline -> daemon times out waiting
        time.sleep(0.35)
        s_stall.close()
        # 13b2. On Windows TCP loopback, missing/wrong token MUST be rejected with UNAUTHORIZED
        if sys.platform == "win32":
            unauth_resp = json.loads(raw_socket_send(env["SERVAL_SOCKET"], b'{"id":1,"cmd":"ping","args":{}}\n').decode("utf-8"))
            assert unauth_resp["ok"] is False and unauth_resp["errorDetail"]["code"] == "UNAUTHORIZED", unauth_resp
        big_env = _mock_env(tmp, "big", MOCK_DVR_CODE)
        run_cli(["status"], big_env)
        big_payload = b'{"id":1,"cmd":"ping","args":{"pad":"' + (b"x" * (8 * 1024 * 1024 + 128)) + b'"}}\n'
        big_resp = json.loads(raw_socket_send(big_env["SERVAL_SOCKET"], big_payload).decode("utf-8"))
        assert big_resp["ok"] is False and big_resp["errorDetail"]["code"] == "PAYLOAD_TOO_LARGE", big_resp
        assert json.loads(run_cli(["daemon", "status"], big_env)[0].stdout)["ok"], "oversize must NOT crash the daemon"
        run_cli(["daemon", "stop"], big_env)
        # Verify same daemon PID is still healthy!
        pid_sock_after = json.loads(run_cli(["daemon", "status"], env)[0].stdout)["data"]["pid"]
        assert pid_sock_after == pid_sock_before, "Socket EOF/timeout/oversize must NOT crash the daemon!"
        print("[PASS] socket hardening (EOF + timeout + >8 MiB PAYLOAD_TOO_LARGE, daemon survived)")

        # 14. `inspect --all-clips --rich` + track ops (`set_track_name`/`enabled`/`locked`, `move_items`, batch `set_clip_color` mapping) + `serval diff`
        p_ir, _ = run_cli(["inspect", "--all-clips", "--rich"], env)
        ir = json.loads(p_ir.stdout)
        assert p_ir.returncode == 0 and ir["ok"], p_ir.stdout
        tl_ir = ir["data"]["timeline"]
        assert tl_ir["clipsTruncated"] is False and len(tl_ir["clips"]) == tl_ir["totalClips"]
        assert "trackDetails" in tl_ir and tl_ir["trackDetails"]["audio"][0]["subType"] == "mono"
        first_non_tr = next(c for c in tl_ir["clips"] if c["type"] != "transition")
        assert "mpiType" in first_non_tr and "linkedCount" in first_non_tr

        p_tr_ops, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([
            {"op": "set_track_name", "tracks": [
                {"trackType": "video", "trackIndex": 1, "name": "V01_Main"},
                {"trackType": "audio", "trackIndex": 1, "name": "A01_DX"},
            ]},
            {"op": "set_track_enabled", "trackType": "video", "trackIndex": 3, "enabled": False},
            {"op": "set_track_locked", "trackType": "video", "trackIndex": 2, "locked": True},
            {"op": "move_items", "target": {"ids": ["v1-0", "v1-1"]}, "trackIndex": 2},
            {"op": "set_clip_color", "mapping": {"v1-0": "Blue", "v1-gen": "Beige"}},
        ]))
        tr_ops = json.loads(p_tr_ops.stdout)
        assert p_tr_ops.returncode == 0 and tr_ops["ok"] and tr_ops["data"]["failed"] == 0, p_tr_ops.stdout
        assert tr_ops["data"]["results"][0]["result"]["updated"] == 2
        assert tr_ops["data"]["results"][3]["result"]["moveLinkedItems"] is False
        assert tr_ops["data"]["results"][4]["result"]["updated"] == 1
        assert tr_ops["data"]["results"][4]["result"]["skippedGenerators"] == 1

        # Verify trackDetails reflect updated names/enabled/locked
        p_ir2, _ = run_cli(["inspect"], env)
        td2 = json.loads(p_ir2.stdout)["data"]["timeline"]["trackDetails"]
        assert td2["video"][0]["name"] == "V01_Main"
        assert td2["video"][2]["enabled"] is False
        assert td2["video"][1]["locked"] is True
        assert td2["audio"][0]["name"] == "A01_DX"

        # `serval diff` compares two timelines and restores the original active timeline
        p_diff_setup, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([
            {"op": "duplicate_timeline", "name": "Diff_Target_v2"},
            {"op": "set_timeline", "name": "Main Cut"},
        ]))
        assert p_diff_setup.returncode == 0
        p_diff, _ = run_cli(["diff", "--a", "Main Cut", "--b", "Diff_Target_v2", "--frames", "0,24", "--max-dim", "640"], env)
        diff_res = json.loads(p_diff.stdout)
        assert p_diff.returncode == 0 and diff_res["ok"], p_diff.stdout
        assert diff_res["data"]["allBitExact"] is True and diff_res["data"]["allIdentical"] is True
        assert diff_res["data"]["restoredTimeline"] == "Main Cut"
        assert len(diff_res["data"]["frames"]) == 2
        print("[PASS] inspect --all-clips --rich + trackDetails + track/move_items/batch-color ops + serval diff")

        # 15. `frame`, `thumbs`, 20x warm latency, `exec` timeout inside `do` (aborts batch + recycles daemon), clean stop
        frame_out = os.path.join(tmp, "preview.jpg")
        p_fr, _ = run_cli(["frame", "--out", frame_out, "--offset", "24", "--max-dim", "1280", "--roi", "0.1,0.2,0.5,0.5"], env)
        assert p_fr.returncode == 0 and os.path.isfile(frame_out)
        thumbs_out = os.path.join(tmp, "sheet.jpg")
        p_th, _ = run_cli(["thumbs", "--out", thumbs_out, "--frames", "0,24,48,72"], env)
        assert p_th.returncode == 0 and os.path.isfile(thumbs_out)

        latencies = []
        for _ in range(20):
            p_w, dt_w = run_cli(["status"], env)
            assert p_w.returncode == 0
            latencies.append(dt_w)
        print(f"[BENCH] 20x warm `serval status`: median={statistics.median(latencies):.2f} ms (min={min(latencies):.2f})")

        # Exec timeout INSIDE `do`: must abort batch (op #1 save_project must NOT run!) and recycle daemon!
        pid1 = json.loads(run_cli(["daemon", "status"], env)[0].stdout)["data"]["pid"]
        p_do_to, _ = run_cli(["do", "--stdin"], env, stdin_text=json.dumps([
            {"op": "exec", "timeout": 0.5, "code": "import time; time.sleep(4)"},
            {"op": "save_project"},
        ]))
        do_to = json.loads(p_do_to.stdout)
        assert p_do_to.returncode != 0 and do_to["ok"] is False
        assert do_to["errorDetail"]["code"] == "TIMEOUT", do_to
        # Immediately issue next request (no sleep mask!) — ownership-safe cleanup & flock spawn handle recycle cleanly
        p_next, _ = run_cli(["status"], env)
        assert p_next.returncode == 0
        pid2 = json.loads(run_cli(["daemon", "status"], env)[0].stdout)["data"]["pid"]
        assert pid2 != pid1, f"Daemon must recycle after exec timeout inside do ({pid1} == {pid2})"
        # Verify op #1 (save_project) did NOT run after timed-out exec
        p_sv, _ = run_cli(["exec", "--code", "result = pm.save_calls"], env)
        assert json.loads(p_sv.stdout)["data"]["result"] == 0

        assert run_cli(["daemon", "stop"], env)[0].returncode == 0
        print(f"[PASS] frame/thumbs + exec-timeout-inside-do recycle ({pid1} -> {pid2}) + clean stop")

    print("\nALL SERVAL E2E + CONFORM GUARDRAIL TESTS PASSED.")


if __name__ == "__main__":
    main()
