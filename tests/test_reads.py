"""Reading many values at once, and what a batch may go on using of what it read."""
import ctypes
import ctypes.util
import json
import os

from serval_harness import Serval

import bridge
from bridge import INDEX, SELF, Numbered, Rows

CC = '<ColorCorrection id="A001_PROXY"><SatNode><Saturation>0.9</Saturation></SatNode></ColorCorrection>'
COLORS = "result = [clip.GetClipColor() for clip in timeline.GetItemListInTrack('video', 1) + timeline.GetItemListInTrack('audio', 1)]"


def test_one_script_reads_the_same_as_single_calls():
    everything = ["inspect", "--all", "--all-clips", "--rich", "--edit", "--include-transcript"]
    requests = [["status"], everything, ["inspect", "--timeline", "Secondary Cut"], ["audit"], ["fusion"], ["jobs"]]
    requests += [["grade", "--target", "V1:0"], ["grade", "--source", "timeline"], ["grade", "--tc", "01:00:01:00"]]
    ids = {"op": "set_clip_color", "target": {"ids": ["v2-0", "v1-0", "a1-0"]}, "color": "Blue"}
    append = {"op": "batch_append", "clips": [{"mediaName": "A001_RAW.MOV", "recordFrame": 86450}]}
    takes = {"op": "add_take_conform", "mappings": [{"target": "all", "newMediaName": "A001_RAW.MOV"}]}
    with Serval() as single, Serval("mock_script.py", SERVAL_LUA="1") as script:
        for request in requests:
            assert script.data(*request) == single.data(*request), request
        for op in (ids, append, takes, {"op": "apply_cdl_file", "path": single.write("a.cc", CC)}):
            replies = [s.do([op], "--dry-run")["data"]["results"][0] for s in (single, script)]
            assert all(reply.pop("ms") for reply in replies) and replies[0] == replies[1], op
        assert script.exec("result = resolve.Fusion().runs") > len(requests)


def test_a_batch_does_not_use_outdated_names():
    def color(target, name):
        return {"op": "set_clip_color", "target": target, "color": name}

    for mock, env in (("mock_resolve.py", {}), ("mock_script.py", {"SERVAL_LUA": "1"})):
        with Serval(mock, **env) as s:
            before = s.exec(COLORS)
            batch = [
                color("A001_PROXY.mov", "Blue"),  # V1:0 and A1:0
                {"op": "rename", "target": "V1:0", "name": "Renamed"},
                color("Renamed", "Pink"),
                color("A001_PROXY.mov", "Orange"),
                {"op": "append_clips", "clips": ["A001_RAW.MOV"]},
                color("A001_RAW.MOV", "Lime"),
            ]
            data = s.do(batch)["data"]
            assert data["failed"] == 0 and [r["result"].get("count") for r in data["results"]] == [2, 1, 1, 1, None, 2], data
            after = s.exec(COLORS)
            assert after[0] == "Pink" and after[len(before) - 2] != "Pink" and "Orange" in after, (before, after)


def test_a_batch_finds_media_that_it_imported():
    with Serval() as s:
        new = s.write("New_Take.mov", "")
        batch = [{"op": "append_clips", "clips": ["A001_RAW.MOV"]}, {"op": "import_media", "paths": [new]}]
        data = s.do([*batch, {"op": "append_clips", "clips": ["New_Take.mov"]}])["data"]
        assert data["failed"] == 0 and data["results"][2]["result"]["appended"] == 1, data


def test_a_batch_follows_timeline_switches():
    def marker(frame):
        return {"op": "add_marker", "frame": frame}

    back = {"op": "exec", "code": "project.SetCurrentTimeline(project.GetTimelineByIndex(1))"}
    frames = "result = {t.GetName(): sorted(t.GetMarkers()) for t in map(project.GetTimelineByIndex, range(1, project.GetTimelineCount() + 1))}"
    with Serval() as s:
        before = s.exec(frames)
        batch = [marker(1), {"op": "set_timeline", "name": "Secondary Cut"}, marker(2), marker(3), back, marker(4)]
        assert s.do(batch)["data"]["failed"] == 0
        after = s.exec(frames)
        added = {name: [frame for frame in after[name] if frame not in before[name]] for name in before}
        assert added["Main Cut"] == [1, 4] and added["Secondary Cut"] == [2, 3], added
        for op, timeline in (({"op": "set_timeline", "name": "Secondary Cut"}, "Secondary Cut"), (marker(5), "Secondary Cut"), (back, "Main Cut")):
            s.do([op])
            assert s.data("audit", "--history", "1")["entries"][-1]["timeline"] == timeline, op


def test_a_batch_stays_on_its_timeline_when_a_person_opens_another():
    switch = "clip = timeline.GetItemListInTrack('video', 1)[0]\nother = project.GetTimelineByIndex(2)\n"
    switch += "clip.SetClipEnabled = lambda flag: project.SetCurrentTimeline(other)"
    with Serval() as s:
        s.exec(switch)
        marks = [{"op": "add_marker", "frame": frame} for frame in (7, 8)]
        batch = [marks[0], {"op": "set_enabled", "target": "V1:0", "enabled": True}, marks[1], {"op": "append_clips", "clips": ["A001_RAW.MOV"]}]
        results = s.do([*batch, {"op": "add_render_job"}, {"op": "quick_export", "preset": "H.264"}])["data"]["results"]
        assert all(result["ok"] for result in results) and [results[i]["result"]["timeline"] for i in (3, 5)] == ["Main Cut"] * 2, results
        after = s.exec("result = [project.GetCurrentTimeline().GetName(), project.render_job_timelines, sorted(project.GetTimelineByIndex(1).GetMarkers())]")
        assert after[:2] == ["Secondary Cut", ["Main Cut"]] and {7, 8} <= set(after[2]), after


def test_a_batch_sees_clips_that_its_background_job_adds():
    cut = """
import copy
clip = timeline.GetItemListInTrack('video', 1)[0]
track, enable = timeline._tracks['video'][1], clip.SetClipEnabled
def cut(flag):
    piece = copy.copy(clip)
    piece._uid = 'piece'
    track.append(piece)
    return enable(flag)
clip.SetClipEnabled = cut
"""
    name = "A001_PROXY.mov"  # V1:0 and A1:0
    with Serval() as s:
        s.exec(cut)
        batch = [{"op": "set_enabled", "target": name, "enabled": False}, {"op": "set_clip_color", "target": name, "color": "Pink"}]
        results = s.do([{"op": "detect_scene_cuts"}, *batch])["data"]["results"]
        assert [result["result"].get("count") for result in results] == [None, 2, 3], results


def test_tracks_count_from_one():
    for mock, env in (("mock_resolve.py", {}), ("mock_script.py", {"SERVAL_LUA": "1"})):
        with Serval(mock, **env) as s:
            for tracks, missing in (("V0", "V0"), ("V1,A0", "A0"), ("V9", "V9")):
                assert missing in s.err("TARGET_NOT_FOUND", "inspect", "--tracks", tracks)["error"]


def test_a_saturation_from_the_script_goes_back_as_a_float():
    prepare = """
import copy
track = timeline._tracks['video'][1]
for i in range(9):
    clone = copy.copy(track[0])
    clone._uid = f'clone-{i}'
    track.append(clone)
kind = type(track[0])
kind.SetCDL = lambda self, cdl: type(cdl['Saturation']) is float
"""
    with Serval("mock_script.py", SERVAL_LUA="1") as s:
        s.exec(prepare)
        res = s.op({"op": "set_cdl", "target": {"track": "V1"}, "cdl": {"Slope": "1.1 1 1"}, "fillMissing": True})
        assert res["applied"] >= 10, res


def test_a_failing_script_is_logged_and_replaced_by_single_calls():
    with Serval("mock_script.py", SERVAL_LUA="1") as s:
        expected = s.data("inspect")
        s.exec("import bridge\nbridge._LUA = ''")
        assert s.data("inspect") == expected and "A script inside Resolve failed" in s.read(s.env["SERVAL_LOG"])


class Fake:
    """An object as Resolve gives it: `results` has per method what it returns, by its arguments if these matter."""

    def __init__(self, **results):
        self.results = results

    def __getattr__(self, name):
        if name not in self.results:
            return None
        return lambda *args: self.result(name, args)

    def result(self, name, args):
        result = self.results[name]
        result = result.get(args) if isinstance(result, dict) and all(isinstance(key, tuple) for key in result) else result
        if result == "raises":
            raise RuntimeError(name)
        return result


def in_lua(val):
    if val is None:
        return "nil"
    if isinstance(val, bool):
        return str(val).lower()
    if isinstance(val, (int, float)):
        return repr(val)
    if isinstance(val, str):
        return '"' + "".join(f"\\{byte:03d}" for byte in val.encode()) + '"'
    if isinstance(val, (list, tuple)):
        return "{__flags = 4194304, " + ", ".join(map(in_lua, val)) + "}"
    if isinstance(val, dict):
        return "{" + ", ".join(f"[{in_lua(key)}] = {in_lua(item)}" for key, item in val.items()) + "}"
    methods = []
    for name, result in val.results.items():
        by_args = result if isinstance(result, dict) and all(isinstance(key, tuple) for key in result) else {None: result}
        known = ", ".join(f"[{in_lua('any' if args is None else ' '.join(map(str, args)))}] = {in_lua(got)}" for args, got in by_args.items())
        methods.append(f"{name} = {{{known}}}")
    return "object{" + ", ".join(methods) + "}"


# In Resolve an object is a userdata, and all objects of a class share their methods.
OBJECT = """
local shared, all = {}, {}
local function object(results)
  for name in pairs(results) do
    shared[name] = shared[name] or function(self, ...)
      local known = all[self][name] or {}
      local got = known[table.concat({...}, " ")]
      if got == nil then got = known.any end
      if got == "raises" then error(name) end
      return got
    end
  end
  local self = newproxy(true)
  getmetatable(self).__index, all[self] = shared, results
  return self
end
"""


def run_lua(lib, code):
    lib.luaL_newstate.restype = ctypes.c_void_p
    lib.lua_tolstring.restype = ctypes.c_char_p
    state = ctypes.c_void_p(lib.luaL_newstate())
    lib.luaL_openlibs(state)
    failed = lib.luaL_loadstring(state, code.encode()) or lib.lua_pcall(state, 0, 1, 0)
    text = lib.lua_tolstring(state, -1, None).decode()
    lib.lua_close(state)
    assert not failed, text
    return text


def test_single_calls_ask_an_object_only_for_methods():
    """isinstance asks a remote object for its __class__ once per class, and each time that is a call to Resolve."""
    asked = []

    class Remote:
        def __init__(self, **results):
            self.results = results

        def __getattribute__(self, name):
            asked.append(name)
            return lambda *_: object.__getattribute__(self, "results").get(name)

    clip = Remote(GetName="a", GetSpeed={"Percentage": 100.0, "Other": 1})
    timeline = Remote(GetItems=[clip, clip], GetClip=clip, GetCount=1)
    tree = {"name": "GetName", "speed": ("GetSpeed", {"Percentage"})}
    asked.clear()
    bridge.read(timeline, {"items": ("GetItems", tree), "clip": ("GetClip", tree), "count": ("GetCount", Numbered({"clip": ("GetClip", tree)}))})
    bridge.read([clip], tree)
    assert set(asked) == {"GetItems", "GetClip", "GetCount", "GetName", "GetSpeed"}, asked


def test_the_lua_script_reads_what_single_calls_read():
    """With the LuaJIT that comes with Resolve or the system; Resolve itself is not needed."""
    bundled = "/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Libraries/Fusion/libluajit-5.1.2.dylib"
    path = bundled if os.path.exists(bundled) else ctypes.util.find_library("luajit-5.1")
    if not path:
        return
    texts = ["", 'a "b" \\c/\n\t\x01\x7f é 静帧 😀', "V1"]
    clips = [Fake(GetName=text, GetStart=86400 + i / 4, GetProps={"Zoom": 1.5, "Pan": 0.0, "On": True}) for i, text in enumerate(texts * 3)]
    clips[4].results.update(GetName="raises", GetProps=None, GetClip=Fake(GetName="inner"))
    inner = Fake(GetBins=[], GetName="b")
    pool = Fake(GetBins=[inner, Fake(GetBins=[inner], GetName="c")], GetName="a", GetClipProperty={(): {"FPS": "24", "Codec": "x"}, ("FPS",): "24", ("Type",): "raises"})
    timeline = Fake(
        GetTrackCount={("video",): 3, ("audio",): 0},
        GetItems={("video", 1): clips, ("video", 2): [], ("video", 3): clips[:2]},
        GetTrackName={("video", 1): "V1", ("video", 3): "x"},
        GetMarkers={24.0: {"color": "Blue", "duration": 1.0}, 36.5: {"note": ""}},
        GetPool=pool, GetFlags=["Red", "Blue"], GetNumbers=[1, 2.5, -3, 1e20], GetNone=[], GetEmpty={}, Fails="raises",
    )
    clip = {"name": "GetName", "start": "GetStart", "props": ("GetProps", {"Zoom", "On", "Nope"}), "clip": SELF}
    clip["in"] = ("GetClip", {"n": "GetName"})
    bins = {"name": "GetName"}
    bins["bins"] = ("GetBins", bins)
    track = {"name": ("GetTrackName", "video", INDEX), "clips": ("GetItems", "video", INDEX, Rows(clip, [0, 4, 9]))}
    trees = [
        {"all": ("GetItems", "video", 1, clip), "none": ("GetItems", "video", 2, clip), "missing": ("GetItems", "video", 9, clip)},
        {"range": ("GetItems", "video", 1, Rows(clip, range(2, 5))), "past": ("GetItems", "video", 1, Rows(clip, range(8, 20)))},
        {"tracks": ("GetTrackCount", "video", Numbered(track)), "some": ("GetTrackCount", "video", Numbered(track, [2, 7]))},
        {"zero": ("GetTrackCount", "audio", Numbered(track)), "first": ("GetTrackCount", "video", Numbered(track, range(1)))},
        {"pool": ("GetPool", bins), "props": ("GetPool", {"p": ("GetClipProperty", {"FPS", "Type"})}), "self": SELF, "lacks": "Nope"},
        {"markers": "GetMarkers", "flags": "GetFlags", "numbers": "GetNumbers", "none": "GetNone", "empty": "GetEmpty", "fails": "Fails"},
    ]
    lib = ctypes.CDLL(path)
    for tree in trees:
        kept = []

        def plain(val):
            if isinstance(val, Fake):
                kept.append(val)
                return {"@": len(kept)}
            if isinstance(val, dict):
                return {key: plain(item) for key, item in val.items()}
            return [plain(item) for item in val] if isinstance(val, list) else val

        expected = plain([bridge._walk(timeline, tree), None])
        given = f"args = {{roots = {{{in_lua(timeline)}}}, trees = {in_lua(bridge._plan(tree))}}} rets = {{}}"
        text = run_lua(lib, f"{OBJECT}\n{given}\n{bridge._LUA}\nreturn rets.json .. '|' .. #rets.objs")
        got, count = text.rsplit("|", 1)
        assert [*json.loads(got), None] == expected and int(count) == len(kept), (tree.keys(), got, expected)
