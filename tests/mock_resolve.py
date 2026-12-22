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
        self.tools = {}
        self.colors = {}
        self.cache = {}

    def GetNumNodes(self): return 2
    def GetToolsInNode(self, idx): return list(self.tools.get(idx, []))
    def GetNodeColor(self, idx): return self.colors.get(idx, "")
    def GetNodeCacheMode(self, idx): return self.cache.get(idx, -1.0)
    def SetLUT(self, idx, path): self.luts[idx] = path; return True
    def GetLUT(self, idx): return self.luts.get(idx, "")
    def SetNodeLabel(self, idx, label): self.labels[idx] = label; return True
    def GetNodeLabel(self, idx): return self.labels.get(idx, "")
    def SetNodeEnabled(self, idx, en): self.enabled[idx] = bool(en); return True
    def GetNodeEnabled(self, idx): return self.enabled.get(idx, True)
    def ApplyGradeFromDRX(self, path, mode): self.drx.append((path, mode)); return True
    def ResetAllGrades(self): self.reset_count += 1; return True

class MockMediaPoolItem:
    def __init__(self, uid, name, file_path, clip_type="Video + Audio", fps="24", res="1920x1080",
                 start_tc="01:00:00:00", frames="240", usage="1", online_status=None, transcription=None):
        self._uid = uid
        self._name = name
        self._props = {
            "File Path": file_path,
            "Type": clip_type,
            "FPS": fps,
            "Frames": frames,
            "Resolution": "" if clip_type == "Audio" else res,
            "Video Codec": "" if clip_type == "Audio" or clip_type in _COMPOUND_TYPES else "ProRes",
            "Audio Codec": "" if clip_type == "Video" or clip_type in _STILL_TYPES else "Linear PCM",
            "Audio Ch": "0" if clip_type == "Video" or clip_type in _STILL_TYPES else "2",
            "Start TC": start_tc,
            "Duration": "00:00:10:00",
            "Usage": usage,
            "Input Color Space": "Rec.709 (Scene)",
            "IDT": "",
        }
        if online_status is not None:
            self._props["Online Status"] = online_status
        self._transcription = transcription
        self.compound = None
        self.replace_calls = []
        self.transcribe_calls = []
        self.transcription_calls = []

    def GetUniqueId(self): return self._uid
    def TranscribeAudio(self, *args):
        self.transcribe_calls.append(("transcribe",) + args)
        _INSTANCE._proj._jobs["transcription"] = {"JobStatus": "Analyzing", "CompletionPercentage": 0}
        return True
    def ClearTranscription(self, *args):
        self.transcribe_calls.append(("clear",) + args)
        self._transcription = None
        return True
    def GetTranscription(self, useNestedClipTranscription=False):
        self.transcription_calls.append(bool(useNestedClipTranscription))
        return self._transcription
    def GetName(self): return self._name
    def GetCompoundClip(self): return self.compound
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
    def ExportFrame(self, offset, opts=None):
        with open(opts["filePath"], "wb") as fh:
            fh.write(f"FAKEJPG_MPI:{self._uid}:{offset}".encode())
        return {"success": True, "width": 1920, "height": 1080}
    def ExportThumbnails(self, frames, opts=None):
        with open(opts["filePath"], "wb") as fh:
            fh.write(f"FAKESHEET_MPI:{self._uid}:{frames}".encode())
        return {"success": True, "width": 1280, "height": 720, "columns": 2, "rows": 2, "cellWidth": 640, "cellHeight": 360}
    def ReplaceClipPreserveSubClip(self, path):
        self.replace_calls.append(("preserve", path))
        self._props["File Path"] = path
        return True

class MockFusionOutput:
    def __init__(self, tool, name):
        self.tool = tool
        self.name = name

class MockFusionTool:
    def __init__(self, comp, reg_id, name, pos, values=None, known=None):
        self._comp = comp
        self._id = reg_id
        self._name = name
        self._pos = pos
        self._values = dict(values or {})
        self._known = set(known or ()) | set(self._values)
        self._links = {}
        self._exprs = {}
        self._keyframes = None
        self.Output = MockFusionOutput(self, "Output")
        self.set_calls = []

    def GetAttrs(self): return {"TOOLS_Name": self._name, "TOOLS_RegID": self._id}
    def SetAttrs(self, attrs):
        new = attrs.get("TOOLS_Name")
        if new:
            self._comp._tools = {(new if k == self._name else k): v for k, v in self._comp._tools.items()}
            self._name = new
        return True
    def SetInput(self, in_id, value, time=None):
        self.set_calls.append((in_id, value, time))
        at = self._comp._attrs["COMPN_CurrentTime"] if time is None else time
        start, end = self._comp._attrs["COMPN_RenderStart"], self._comp._attrs["COMPN_RenderEnd"]
        if in_id not in self._known or not start <= at <= end:
            return None
        self._values[in_id] = value
        return None
    def GetInput(self, in_id, time=None):
        val = self._values.get(in_id)
        if isinstance(val, dict) and 1 in val and 2 in val:
            return {1: float(val[1]), 2: float(val[2]), 3: 0.0}
        return val
    def ConnectInput(self, in_id, target):
        if in_id not in self._known:
            return False
        src = target.tool if isinstance(target, MockFusionOutput) else target
        out = target.name if isinstance(target, MockFusionOutput) else "Output"
        self._links[in_id] = (src._name, out)
        self._values.pop(in_id, None)
        return True
    def Delete(self):
        self._comp._tools.pop(self._name, None)

    def _settings(self):
        inputs = {}
        for k, v in self._values.items():
            inputs[k] = {"__ctor": "Input", "__flags": 256, "Value": v}
        for k, expr in self._exprs.items():
            inputs[k] = {"__ctor": "Input", "Expression": expr}
        for k, (op, src) in self._links.items():
            inputs[k] = {"__ctor": "Input", "SourceOp": op, "Source": src}
        out = {"__ctor": self._id, "Inputs": inputs,
               "ViewInfo": {"__ctor": "OperatorInfo", "__flags": 256, "Pos": {"__flags": 256, 1: self._pos[0], 2: self._pos[1]}},
               "Version": 1}
        if self._keyframes is not None:
            out["KeyFrames"] = self._keyframes
            del out["ViewInfo"]
        return out

class MockFusionComp:
    def __init__(self):
        self._attrs = {"COMPN_RenderStart": 0.0, "COMPN_RenderEnd": 71.0, "COMPN_CurrentTime": 200.0}
        self._tools = {}
        self.events = []

    def _add(self, tool):
        self._tools[tool._name] = tool
        return tool

    @classmethod
    def text_plus(cls):
        comp = cls()
        tpl = comp._add(MockFusionTool(comp, "TextPlus", "Template", (220.0, 49.5),
            {"StyledText": "Custom Title", "Size": 0.09, "Center": {1: 0.5, 2: 0.5}, "Shading": {"__ctor": "FuID", 1: "Solid"}},
            known={"Size", "Font", "GlobalOut"}))
        tpl._exprs["Font"] = "Template2.Font"
        spline = comp._add(MockFusionTool(comp, "BezierSpline", "TemplateSize", (0.0, 0.0), {"SplineColor": {"Red": 225.0, "Green": 255.0, "Blue": 0.0}}))
        spline._keyframes = {0.0: {1: 0.05, "RH": {1: 23.6, 2: 0.06}, "Flags": {"__flags": 256, "Linear": True}}, 71.0: {1: 0.09}}
        tpl._links["CharacterSpacing"] = ("TemplateSize", "Value")
        out = comp._add(MockFusionTool(comp, "MediaOut", "MediaOut1", (440.0, 49.5), {"Index": "0"}, known={"Input"}))
        out._links["Input"] = ("Template", "Output")
        return comp

    def GetAttrs(self): return dict(self._attrs)
    def GetToolList(self, selected=False, regid=None):
        return {} if selected else {i + 1: t for i, t in enumerate(self._tools.values())}
    def CopySettings(self, what=None):
        if what is None:
            return {"Tools": {}}
        tools = list(what.values()) if isinstance(what, dict) else [what]
        return {"Tools": {t._name: t._settings() for t in tools}, "ActiveTool": tools[0]._name if tools else None}
    def FindTool(self, name): return self._tools.get(name)
    def AddTool(self, reg_id, x=-32768, y=-32768):
        if reg_id == "NoSuchTool":
            return None
        n = 1 + sum(1 for t in self._tools.values() if t._id == reg_id)
        return self._add(MockFusionTool(self, reg_id, f"{reg_id}{n}", (x, y), known={"Input", "XBlurSize", "Center"}))
    def Lock(self): self.events.append("Lock")
    def Unlock(self): self.events.append("Unlock")
    def StartUndo(self, name): self.events.append(("StartUndo", name))
    def EndUndo(self, keep): self.events.append(("EndUndo", keep))

class MockFusionHost:
    def __init__(self):
        self._comps = []
        self._loaded = 0

    def GetFusionCompCount(self): return len(self._comps)
    def GetFusionCompNameList(self): return [n for n, _ in self._comps]
    def GetFusionCompByIndex(self, idx):
        return self._comps[idx - 1][1] if 1 <= idx <= len(self._comps) else None
    def GetFusionCompByName(self, name): return next((c for n, c in self._comps if n == name), None)
    def AddFusionComp(self):
        comp = MockFusionComp()
        self._comps.append((f"Composition {len(self._comps) + 1}", comp))
        return comp
    def ImportFusionComp(self, path):
        if not os.path.isfile(path):
            return None
        comp = MockFusionComp.text_plus()
        if not self._comps:
            self._comps.append(("Composition 1", comp))
        else:
            self._comps[self._loaded] = (self._comps[self._loaded][0], comp)
        return comp
    def ExportFusionComp(self, path, idx):
        if not 1 <= idx <= len(self._comps):
            return False
        with open(path, "w") as fh:
            fh.write(f"COMP:{self._comps[idx - 1][0]}")
        return True
    def LoadFusionCompByName(self, name):
        names = [n for n, _ in self._comps]
        if name not in names:
            return None
        self._loaded = names.index(name)
        return self._comps[self._loaded][1]
    def RenameFusionCompByName(self, old, new):
        if self.GetFusionCompByName(old) is None:
            return False
        self._comps = [((new if n == old else n), c) for n, c in self._comps]
        return True
    def DeleteFusionCompByName(self, name):
        before = len(self._comps)
        self._comps = [(n, c) for n, c in self._comps if n != name]
        self._loaded = 0
        return len(self._comps) < before

class MockItem(MockFusionHost):
    def __init__(self, uid, name, start, end, track_type="video", track_index=1, mpi=None,
                 left_offset=10, src_start=10, src_end=130, speed=100.0):
        MockFusionHost.__init__(self)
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
        self._layer_graphs = {} if self._graph is None else {1: self._graph, 2: MockGraph()}
        self._transitions = []
        self._effects = []
        self._markers = {}
        self._flags = []
        self._cdl = {}
        self._auto_color = 0
        self._linked = []
        self._takes = []
        self._selected_take = 0
        self._invalidated = False
        self._decomposed = None
        self.position_calls = []
        self.silence_calls = []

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
    def GetCompoundClip(self):
        self._check_valid()
        return self._mpi.compound if self._mpi is not None else None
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
        self.position_calls.append((dict(pos), lk, sf))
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
        ttype = opts.get("type", "Cross Dissolve")
        if ttype not in ("Cross Dissolve", "Push", "Smooth Cut", "Cross Fade 0 dB"):
            return None
        tr = MockItem(f"tr-{len(self._transitions)+1}", ttype, self._end - 6, self._end + 6, "transition", self._ti, mpi=None)
        tr._props.update({"TransitionType": ttype, "TransitionCategory": opts.get("category", "simple")})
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
    def GetMarkers(self): return dict(self._markers)
    def GetFlagList(self): return list(self._flags)
    def GetNodeGraph(self, layer=None):
        if self._graph is None:
            return None
        if layer is None or layer == 1:
            return self._graph
        return self._layer_graphs.get(layer)
    def GetTrackTypeAndIndex(self): return ["video" if self._tt in ("transition", "generator") else self._tt, self._ti]
    def GetCDL(self, idx):
        if self._cdl.get("NodeIndex") == idx:
            return dict(self._cdl)
        return {"NodeIndex": idx, "Slope": "1.000000 1.000000 1.000000", "Offset": "0.000000 0.000000 0.000000", "Power": "1.000000 1.000000 1.000000", "Saturation": 1.0}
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
        self.silence_calls.append(opts)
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
            fh.write(f"FAKEJPG_CLIP:{offset}".encode())
        return {"success": True, "width": 640, "height": 360}
    def ExportThumbnails(self, frames, opts=None):
        with open(opts["filePath"], "wb") as fh:
            fh.write(f"FAKESHEET_ITEM:{self._uid}:{frames}".encode())
        return {"success": True, "width": 1280, "height": 720, "columns": 2, "rows": 2, "cellWidth": 640, "cellHeight": 360}

class MockTimeline:
    def __init__(self, name="Main Cut", mpis=None, proj=None, empty=False):
        self._name = name
        self._uid = f"tl-{name}"
        self._proj = proj
        self._tc = "01:00:02:00"
        self._start_tc = "01:00:00:00"
        self._markers = {48: {"color": "Green", "name": "Intro"}}
        mpis = mpis or {}
        if empty:
            self._tracks = {"video": {1: []}, "audio": {1: []}, "subtitle": {}}
        else:
            v1_0 = MockItem("v1-0", "A001_PROXY.mov", 86400, 86520, "video", 1, mpi=mpis.get("proxy"), left_offset=24, src_start=24, src_end=144)
            v1_tr = MockItem("tr-0", "交叉叠化", 86514, 86526, "transition", 1, mpi=None)
            v1_tr._props.update({"TransitionType": "Cross Dissolve", "TransitionCategory": "simple"})
            v1_1 = MockItem("v1-1", "A002_REV.mov", 86520, 86640, "video", 1, mpi=mpis.get("rev"), left_offset=0, src_start=200, src_end=80, speed=150.0)
            v1_2 = MockItem("v1-2", "VFX: Shot 01", 86640, 86760, "video", 1, mpi=mpis.get("vfx_seq"), left_offset=0, src_start=0, src_end=120, speed=100.0)
            v1_gen = MockItem("v1-gen", "Solid Color", 86760, 86800, "generator", 1, mpi=None)
            v2_still = MockItem("v2-0", "Title_Old.png", 86400, 86800, "video", 2, mpi=mpis.get("still_old"), left_offset=0, src_start=0, src_end=400, speed=0.0)
            v2_comp = MockItem("v2-comp", "Compound_01", 86800, 86900, "video", 2, mpi=mpis.get("compound"), left_offset=0, src_start=0, src_end=100)
            v2_freeze = MockItem("v2-frz", "Freeze_Clip.mov", 86900, 86950, "video", 2, mpi=mpis.get("raw"), left_offset=0, src_start=0, src_end=50, speed=0.0)
            v2_neg = MockItem("v2-neg", "NegSpeed_Clip.mov", 86950, 87000, "video", 2, mpi=mpis.get("raw"), left_offset=0, src_start=0, src_end=50, speed=-50.0)
            v3_50p = MockItem("v3-50p", "A003_50P_PROXY.mov", 86400, 86460, "video", 3, mpi=mpis.get("proxy_50p"), left_offset=12, src_start=24, src_end=144)
            v3_50p._comps.append(("Composition 1", MockFusionComp.text_plus()))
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
        self.ripple_deletes = []
        self.normalized = []
        self.graph = MockGraph()

    def GetUniqueId(self): return self._uid
    def GetName(self): return self._name
    def GetNodeGraph(self): return self.graph
    def GetStartFrame(self): return 86400
    def GetEndFrame(self):
        items = [item for tracks in self._tracks.values() for track in tracks.values() for item in track]
        return max((item.GetEnd() for item in items), default=self.GetStartFrame())
    def GetStartTimecode(self): return self._start_tc
    def GetCurrentTimecode(self): return self._tc
    def SetCurrentTimecode(self, tc): self._tc = tc; return True
    def GetSetting(self, k):
        return self.GetSettings().get(k)
    def GetSettings(self):
        return {"timelineFrameRate": "24", "timelineResolutionWidth": "1920", "timelineResolutionHeight": "1080"}
    def GetTrackCount(self, tt): return len(self._tracks.get(tt, {}))
    def GetTrackName(self, tt, idx): return self._track_names.get(tt, {}).get(idx, f"{tt.title()} {idx}")
    def _set_track_attr(self, table, tt, idx, val):
        if idx not in self._tracks.get(tt, {}):
            return False
        table.setdefault(tt, {})[idx] = val
        return True
    def SetTrackName(self, tt, idx, name): return self._set_track_attr(self._track_names, tt, idx, name)
    def GetIsTrackEnabled(self, tt, idx): return self._track_enabled.get(tt, {}).get(idx, True)
    def SetTrackEnable(self, tt, idx, en): return self._set_track_attr(self._track_enabled, tt, idx, bool(en))
    def GetIsTrackLocked(self, tt, idx): return self._track_locked.get(tt, {}).get(idx, False)
    def SetTrackLock(self, tt, idx, lk): return self._set_track_attr(self._track_locked, tt, idx, bool(lk))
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
    def _insert_fusion(self, name):
        track = self._tracks["video"].setdefault(1, [])
        it = MockItem(f"fu-{len(track)}", name, self.GetEndFrame(), self.GetEndFrame() + 72, "video", 1)
        it._comps.append(("Composition 1", MockFusionComp()))
        track.append(it)
        return it
    def InsertFusionCompositionIntoTimeline(self): return self._insert_fusion("Fusion Composition")
    def InsertFusionGeneratorIntoTimeline(self, name): return self._insert_fusion(name) if name == "Noise Gradient" else None
    def InsertFusionTitleIntoTimeline(self, name): return self._insert_fusion(name) if name == "Text+" else None
    def _insert_plain(self, name, known):
        if name != known:
            return None
        track = self._tracks["video"].setdefault(1, [])
        track.append(MockItem(f"gen-{len(track)}", name, self.GetEndFrame(), self.GetEndFrame() + 72, "generator", 1))
        return track[-1]
    def InsertTitleIntoTimeline(self, name): return self._insert_plain(name, "Text")
    def InsertGeneratorIntoTimeline(self, name): return self._insert_plain(name, "Solid Color")
    def NormalizeAudioLevel(self, items, opts=None):
        self.normalized.append(([it.GetUniqueId() for it in items], opts))
        return True
    def CreateFusionClip(self, items):
        if not items:
            return None
        start = min(it.GetStart() for it in items)
        end = max(it.GetEnd() for it in items) + getattr(self, "fusion_clip_overrun", 0)
        track = self._tracks["video"].setdefault(1, [])
        clip = MockItem(f"fu-{len(track)}", "Fusion Clip 1", start, end, "video", 1)
        clip._comps.append(("Composition 1", MockFusionComp()))
        track.append(clip)
        return clip
    def DeleteGaps(self): self.gaps_deleted += 1; return True
    def DeleteClips(self, items, ripple=False):
        self.deleted_clips.extend([it.GetUniqueId() for it in items])
        self.ripple_deletes.append(ripple)
        for track in self._tracks.values():
            for idx, clips in track.items():
                track[idx] = [c for c in clips if c not in items]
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
    def DeleteTrack(self, tt, idx):
        kept = [clips for i, clips in self._tracks[tt].items() if i != idx]
        found = len(kept) < len(self._tracks[tt])
        self._tracks[tt] = dict(enumerate(kept, 1))
        return found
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
    def DetectSceneCuts(self):
        self._proj._jobs["sceneCuts"] = {"JobStatus": "Analyzing", "CompletionPercentage": 5}
        self._proj._current = self
        return True
    def CreateSubtitlesFromAudio(self, opts=None):
        self._proj._jobs["subtitles"] = {"JobStatus": "Initializing"}
        self._proj._current = self
        return True
    def ExportThumbnails(self, frames, opts=None):
        fp = opts["filePath"]
        with open(fp, "wb") as fh:
            fh.write(f"FAKESHEET:{frames}".encode())
        return {"success": True, "width": 1280, "height": 720, "columns": 2, "rows": 2, "cellWidth": 640, "cellHeight": 360}

class MockCompoundClip(MockTimeline):
    """Resolve 21.2.2: track lock/enable, DeleteTrack, DeleteClips, DeleteGaps and SetCurrentTimecode
    return False unless the compound clip is open. The mock opens it as the current timeline and Edit page,
    so a test fails if an op forgets to open it or to switch back."""

    def __init__(self, proj, mpi, mpis):
        MockTimeline.__init__(self, mpi.GetName(), proj=proj, empty=True)
        self._uid = "cc-0007"
        self._mpi = mpi
        self._tc = "00:00:00:00"
        self._markers = {10: {"color": "Red", "name": "Inner", "note": "", "duration": 1, "customData": "cd-inner"}}
        self._tracks = {
            "video": {
                1: [
                    MockItem("cc-v1-0", "A001_RAW.MOV", 0, 60, "video", 1, mpi=mpis["raw"], left_offset=0, src_start=0, src_end=60),
                    MockItem("cc-v1-1", "A002_REV.mov", 60, 100, "video", 1, mpi=mpis["rev"], left_offset=0, src_start=0, src_end=40),
                ],
                2: [],
            },
            "audio": {1: [MockItem("cc-a1-0", "A001_RAW.MOV", 0, 60, "audio", 1, mpi=mpis["raw"], left_offset=0)]},
            "subtitle": {},
        }
        self._track_names = {"video": {1: "Inner V1", 2: "Inner V2"}, "audio": {1: "Inner A1"}, "subtitle": {}}
        self._track_enabled = {"video": {1: True, 2: True}, "audio": {1: True}, "subtitle": {}}
        self._track_locked = {"video": {1: False, 2: False}, "audio": {1: False}, "subtitle": {}}
        self.open_calls = 0

    def _is_open(self): return self._proj.GetCurrentTimeline() is self
    def GetStartFrame(self): return 0
    def GetEndFrame(self): return 100
    def GetMediaPoolItem(self): return self._mpi
    def SetName(self, name):
        self._name = self._mpi._name = name
        return True
    def OpenInTimeline(self):
        self.open_calls += 1
        self._proj._current = self
        _INSTANCE._page = "edit"
        return True
    def SetTrackEnable(self, tt, idx, en): return self._is_open() and MockTimeline.SetTrackEnable(self, tt, idx, en)
    def SetTrackLock(self, tt, idx, lk): return self._is_open() and MockTimeline.SetTrackLock(self, tt, idx, lk)
    def SetCurrentTimecode(self, tc): return self._is_open() and MockTimeline.SetCurrentTimecode(self, tc)
    def DeleteGaps(self): return self._is_open() and MockTimeline.DeleteGaps(self)
    def DeleteClips(self, items, ripple=False):
        return self._is_open() and MockTimeline.DeleteClips(self, items, ripple)
    def AddMarker(self, frame, color, name, note, dur, custom=None):
        if frame in self._markers:
            return False
        self._markers[frame] = {"color": color, "name": name, "note": note, "duration": dur, "customData": custom or ""}
        return True
    def DeleteMarkersByColor(self, color):
        hits = [f for f, m in self._markers.items() if color == "All" or m["color"] == color]
        for f in hits:
            del self._markers[f]
        return bool(hits)
    def DeleteMarkerByCustomData(self, data):
        hit = next((f for f, m in self._markers.items() if m.get("customData") == data), None)
        return hit is not None and self._markers.pop(hit) is not None

class MockPhoto:
    def __init__(self, uid="photo-1", name="Still_01.jpg"):
        self._uid = uid
        self._name = name
        self._graphs = {1: MockGraph(), 2: MockGraph()}
        self._cdl = {}

    def GetUniqueId(self): return self._uid
    def GetName(self): return self._name
    def GetNodeGraph(self, layer=None):
        return self._graphs.get(1 if layer is None else layer)
    def GetCDL(self, idx):
        if self._cdl.get("NodeIndex") == idx:
            return dict(self._cdl)
        return {"NodeIndex": idx, "Slope": "1.000000 1.000000 1.000000", "Offset": "0.000000 0.000000 0.000000", "Power": "1.000000 1.000000 1.000000", "Saturation": 1.0}
    def ExportFrame(self, opts=None):
        with open(opts["filePath"], "wb") as fh:
            fh.write(b"FAKEJPG_PHOTO")
        return {"success": True, "width": 4000, "height": 3000}

class MockPhotoAlbum:
    def __init__(self, name="Selects"):
        self._name = name
        self._photos = [
            MockPhoto("photo-1", "Still_01.jpg"),
            MockPhoto("photo-2", "Still_02.jpg"),
            MockPhoto("photo-3", "Still_03.jpg"),
        ]
        self._current = self._photos[0]

    def GetName(self): return self._name
    def GetCurrentItem(self): return self._current
    def GetPhotoList(self): return list(self._photos)
    def ExportThumbnails(self, frames, opts=None):
        with open(opts["filePath"], "wb") as fh:
            fh.write(f"FAKESHEET_PHOTO:{frames}".encode())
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
        for entry in items:
            if isinstance(entry, dict):
                # Real Resolve 21.2.1 returns [] for dict entries without StartIndex/EndIndex!
                if "StartIndex" not in entry or "EndIndex" not in entry:
                    continue
                fp = entry["FilePath"]
            else:
                fp = str(entry)
            mpi = MockMediaPoolItem(f"mpi-imp-{len(self._current_folder._clips)}", os.path.basename(fp), fp)
            self._current_folder._clips.append(mpi)
            imported.append(mpi)
        return imported
    def MoveClips(self, clips, target_folder):
        for c in clips[:60]:  # Real Resolve can drop items from larger batches!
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
            def _append(tt, prefix):
                track = tl._tracks[tt].setdefault(ti, [])
                it = MockItem(f"app-{prefix}-{len(track)}-{idx}", mpi.GetName(), rec, rec + dur, tt, ti, mpi=mpi)
                track.append(it)
                return it
            mtype = info.get("mediaType")
            if mtype == 2 or mpi.GetClipProperty("Resolution") == "":
                out.append(_append("audio", "a"))
            elif mtype == 1 or mpi.GetClipProperty("Audio Ch") == "0":
                out.append(_append("video", "v"))
            else:
                # Unset mediaType appends BOTH video and audio!
                out.append(_append("video", "v"))
                _append("audio", "a")
        return out
    def CreateEmptyTimeline(self, name, tc=None):
        if any(t.GetName() == name for t in self._proj._timelines):
            return None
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
        proxy_transcription = {
            "language": "en",
            "segments": [
                {
                    "start": "01:00:00:00",
                    "end": "01:00:03:00",
                    "text": "Before (...) Hello world (...)",
                    "speaker": "Speaker 1",
                    "words": [
                        {"start": "01:00:00:00", "end": "01:00:00:12", "text": "Before"},
                        {"start": "01:00:00:12", "end": "01:00:01:00", "text": "(...)"},
                        {"start": "01:00:01:12", "end": "01:00:02:00", "text": "Hello"},
                        {"start": "01:00:02:00", "end": "01:00:03:00", "text": "  world   (...) "},
                    ],
                },
                {
                    "start": "01:00:04:00",
                    "end": "01:00:05:00",
                    "text": "  Second   line  ",
                    "speaker": None,
                },
                {
                    "start": "01:00:05:00",
                    "end": "01:00:05:12",
                    "text": "(...)",
                    "speaker": "Speaker 2",
                },
                {
                    "start": "01:00:07:00",
                    "end": "01:00:08:00",
                    "text": "After cut",
                    "speaker": "Speaker 1",
                },
            ],
        }
        self._mpis = {
            "proxy": MockMediaPoolItem("mpi-proxy-0001", "A001_PROXY.mov", "/nonexistent/offline/A001_PROXY.mov", "Video + Audio", "24", "1280x720", "01:00:00:00", frames="240", transcription=proxy_transcription),
            "raw": MockMediaPoolItem("mpi-raw-0002", "A001_RAW.MOV", raw_file, "Video + Audio", "24", "3840x2160", "01:00:00:00", frames="240"),
            "rev": MockMediaPoolItem("mpi-rev-0003", "A002_REV.mov", rev_file, "Video + Audio", "24", "1920x1080", "01:00:00:00", frames="240", usage="3"),
            "still_old": MockMediaPoolItem("mpi-still-0004", "Title_Old.png", still_old_file, "Still", "24", "1920x1080", frames="1"),
            "still_new": MockMediaPoolItem("mpi-still-0005", "Title_v2.png", still_new_file, "静帧", "24", "1920x1080", frames="1"),
            "vfx_seq": MockMediaPoolItem("mpi-seq-0006", "VFX: Shot 01", seq_pattern, "Video + Audio", "24", "1920x1080", "01:00:00:00", frames="50"),
            "compound": MockMediaPoolItem("mpi-comp-0007", "Compound_01", "", "Compound", "24", "1920x1080", "01:00:00:00", frames="100"),
            "proxy_50p": MockMediaPoolItem("mpi-50p-p-0008", "A003_50P_PROXY.mov", proxy_50p_file, "Video + Audio", "48", "1920x1080", "01:00:00:00", frames="480"),
            "raw_50p": MockMediaPoolItem("mpi-50p-r-0009", "A003_50P_RAW.MOV", raw_50p_file, "Video + Audio", "48", "3840x2160", "01:00:00:00", frames="480"),
            "late_raw": MockMediaPoolItem("mpi-late-0010", "A004_LATE_RAW.MOV", late_raw_file, "Video + Audio", "24", "3840x2160", "02:00:00:00", frames="240"),
        }
        self._current = MockTimeline("Main Cut", self._mpis, proj=self)
        self._secondary = MockTimeline("Secondary Cut", self._mpis, proj=self, empty=True)
        self._timelines = [self._current, self._secondary]
        self._mpis["compound"].compound = MockCompoundClip(self, self._mpis["compound"], self._mpis)
        self._mp = MockMediaPool(self, self._mpis)
        self._rendering = False
        self._render_mode = 1
        self._render_settings = {}
        self.render_jobs = []
        self.loaded_presets = []
        self.start_render_calls = 0
        self.render_job_timelines = []
        self.start_render_timelines = []
        self.lut_refreshes = 0
        self.photo_album = MockPhotoAlbum()
        self.settings = {
            "colorScienceMode": "davinciYRGBColorManagedv2",
            "isAutoColorManage": "0",
            "rcmPresetMode": "Custom",
            "separateColorSpaceAndGamma": "0",
            "colorSpaceInput": "Rec.709 Gamma 2.4",
            "colorSpaceInputGamma": "",
            "colorSpaceTimeline": "DaVinci WG/Intermediate",
            "colorSpaceTimelineGamma": "",
            "colorSpaceOutput": "Rec.709 Gamma 2.4",
            "colorSpaceOutputGamma": "",
            "colorSpaceOutputToneMapping": "DaVinci",
            "inputDRT": "None",
            "outputDRT": "DaVinci",
            "colorAcesIDT": "No Input Transform",
            "colorAcesODT": "No Output Transform",
            "timelineFrameRate": "24",
            "nodeStackLayers": "2",
        }
        self._jobs = {}
        self.quick_exports = []
    def GetName(self): return self._name
    def GetSettings(self): return dict(self.settings)
    def RefreshLUTList(self): self.lut_refreshes += 1; return True
    def GetCurrentPhotoAlbum(self): return self.photo_album
    def _job(self, key): return dict(self._jobs.get(key, {"JobStatus": "Inactive"}))
    def GetDetectSceneCutsStatus(self): return self._job("sceneCuts")
    def GetCreateSubtitlesFromAudioStatus(self): return self._job("subtitles")
    def GetTranscribeAudioStatus(self): return self._job("transcription")
    def GetRenderWithQuickExportStatus(self): return self._job("quickExport")
    def GetSmartReframeStatus(self): return self._job("smartReframe")
    def GetAnalyzeForSlateStatus(self): return self._job("slateAnalysis")
    def GetRenderJobStatus(self, jid): return {"JobStatus": "Ready", "CompletionPercentage": 0} if any(j["JobId"] == jid for j in self.render_jobs) else {}
    def GetQuickExportRenderPresets(self): return ["H.264", "H.265", "YouTube 1080p"]
    def RenderWithQuickExport(self, preset, info):
        self.quick_exports.append((preset, dict(info)))
        self._jobs["quickExport"] = {"JobStatus": "Rendering", "CompletionPercentage": 0}
        return self._job("quickExport")
    def GetCurrentTimeline(self): return self._current
    def SetCurrentTimeline(self, tl): self._current = tl; return True
    def GetTimelineCount(self): return len(self._timelines)
    def GetTimelineByIndex(self, i): return self._timelines[i - 1]
    def GetMediaPool(self): return self._mp
    def IsRenderingInProgress(self): return self._rendering
    def GetRenderJobList(self): return list(self.render_jobs)
    def LoadRenderPreset(self, name):
        self.loaded_presets.append(name)
        self._render_settings = {}
        self._render_mode = 1
        return True
    def SetCurrentRenderMode(self, m): self._render_mode = m; return True
    def SetRenderSettings(self, s):
        if "ReplaceExistingFilesInPlace" in s:
            return False
        self._render_settings.update(s)
        return True
    def AddRenderJob(self):
        jid = f"job-{len(self.render_jobs)+1:03d}"
        self.render_job_timelines.append(self._current.GetName())
        self.render_jobs.append({"id": jid, "JobId": jid, "mode": self._render_mode, "settings": dict(self._render_settings)})
        return jid
    def StartRendering(self, ids=None):
        self.start_render_calls += 1
        self.started_job_ids = ids
        self.start_render_timelines.append(self._current.GetName())
        self._rendering = True
        return True
    def StopRendering(self): self._rendering = False

class MockPM:
    def __init__(self, proj):
        self._proj = proj
        self.save_calls = 0
        self.load_calls = []
    def GetCurrentProject(self): return self._proj
    def GetCurrentProjectLibrary(self): return {"ProjectLibraryType": "PostgreSQL", "ProjectLibraryName": "Studio_Shared_Lib", "IpAddress": "192.0.2.10"}
    def SaveProject(self): self.save_calls += 1; return True
    def LoadProject(self, name):
        self.load_calls.append(name)
        return self._proj if name == self._proj.GetName() else None

class MockMediaStorage:
    def GetCloneStatus(self): return {"JobStatus": "Complete", "CompletionPercentage": 100.0}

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
    CACHE_AUTO_ENABLED = -1.0
    CACHE_DISABLED = 0.0
    CACHE_ENABLED = 1.0

    def __init__(self):
        self._page = "edit"
        self._proj = MockProject()
        self._pm = MockPM(self._proj)
        self._valid_pages = {"media", "cut", "edit", "fusion", "color", "fairlight", "deliver"}
        self.extras = [
            {"name": "AI Slate ID", "description": "AI Slate ID", "status": "installed", "progress": 1.0, "downloadSize": 5643811969, "installedSize": 5643683348},
            {"name": "AI Voice Training", "description": "Training for Voice Conversion", "status": "notInstalled", "progress": 0.0, "downloadSize": 328000860, "installedSize": 700415745},
            {"name": "AI Depth Map", "description": "AI Depth Map", "status": "downloading", "progress": 0.25, "downloadSize": 900000000, "installedSize": 1200000000},
        ]
        self.installs = []
    def GetProductName(self): return "DaVinci Resolve Studio"
    def GetVersionString(self): return "21.2.1.0001"
    def GetCurrentPage(self): return self._page
    def OpenPage(self, p):
        if str(p).lower() not in self._valid_pages:
            return False
        self._page = str(p).lower()
        return True
    def GetProjectManager(self): return self._pm
    def GetMediaStorage(self): return MockMediaStorage()
    def Fusion(self): return None
    def GetExtrasPackages(self): return [dict(p) for p in self.extras]
    def InstallExtrasPackage(self, name):
        self.installs.append(name)
        return any(p["name"] == name for p in self.extras)
    def ValidateDCTL(self, src): return None if "DEFINE_DCTL" in src else "syntax error"

_INSTANCE = MockResolve()
def scriptapp(name):
    return _INSTANCE if name == "Resolve" else None
