from __future__ import annotations

import os

from serval_harness import Serval

from fusion_ops import plain, tool_entry

_COMP_EVENTS = """
it = timeline.GetItemListInTrack('video', 3)[0]
comp = it.GetFusionCompByIndex(1)
result = {'events': [list(e) if isinstance(e, tuple) else e for e in comp.events], 'tools': list(comp._tools)}
"""


def test_fusion_normalizes_lua_tables():
    assert plain({"__flags": 256, 1: 220.0, 2: 49.5}) == [220, 49.5]
    assert plain({"1": "a", "2": "b"}) == ["a", "b"]
    assert plain({1.0: "a", 3.0: "c"}) == {"1": "a", "3": "c"}
    assert plain({"__ctor": "FuID", 1: "Solid"}) == "Solid"
    assert plain({1: 0.5, "RH": {1: 2.0, 2: 0.25}}) == {"1": 0.5, "RH": [2, 0.25]}
    entry = tool_entry("T", {
        "__ctor": "TextPlus",
        "Inputs": {
            "Size": {"__ctor": "Input", "__flags": 256, "Value": 0.09},
            "Input": {"__ctor": "Input", "SourceOp": "Bg", "Source": "Output"},
            "Font": {"__ctor": "Input", "Expression": "T2.Font"},
            "Gradient": {"__ctor": "Input", "Value": {"__ctor": "Gradient", "Colors": {0.0: {1: 0.0, 2: 1.0}}}},
        },
        "ViewInfo": {"__ctor": "OperatorInfo", "Pos": {1: 1.0, 2: 2.5}},
        "Version": 1,
    })
    assert entry == {
        "name": "T",
        "type": "TextPlus",
        "pos": [1, 2.5],
        "inputs": {"Size": 0.09, "Font": {"expression": "T2.Font"}, "Gradient": {"Colors": {"0": [0, 1]}}},
        "links": {"Input": "Bg.Output"},
    }


def test_fusion_read_command():
    with Serval() as s:
        data = s.data("fusion")
        assert data["timeline"] == "Main Cut" and data["count"] == 1, data
        item = data["items"][0]
        assert {k: item[k] for k in ("id", "track", "start", "end")} == {"id": "v3-50p", "track": "V3", "start": 86400, "end": 86460}
        comp = item["comps"][0]
        assert comp["index"] == 1 and comp["name"] == "Composition 1" and comp["range"] == [0, 71]
        tools = {t["name"]: t for t in comp["tools"]}
        assert list(tools) == ["Template", "TemplateSize", "MediaOut1"]
        tpl = tools["Template"]
        assert tpl["type"] == "TextPlus" and tpl["pos"] == [220, 49.5]
        assert tpl["inputs"] == {
            "StyledText": "Custom Title", "Size": 0.09, "Center": [0.5, 0.5], "Shading": "Solid",
            "Font": {"expression": "Template2.Font"},
        }, tpl
        assert tpl["links"] == {"CharacterSpacing": "TemplateSize.Value"}
        assert tools["TemplateSize"]["keyframes"] == {"0": {"1": 0.05, "RH": [23.6, 0.06], "Flags": {"Linear": True}}, "71": [0.09]}
        assert "pos" not in tools["TemplateSize"]
        assert tools["MediaOut1"]["links"] == {"Input": "Template.Output"} and tools["MediaOut1"]["inputs"] == {"Index": "0"}

        assert s.data("fusion", "--comp", "Composition 1")["items"][0]["comps"][0]["name"] == "Composition 1"
        assert s.data("fusion", "--comp", "2")["items"][0]["comps"] == []
        plain_item = s.data("fusion", "--target", "V1:0")
        assert plain_item["count"] == 1 and plain_item["items"][0]["comps"] == [] and plain_item["items"][0]["track"] == "V1"
        assert s.data("fusion", "--timeline", "Secondary Cut") == {"timeline": "Secondary Cut", "count": 0, "items": []}
        by_json = s.data("fusion", "--target", '{"ids": ["v1-0"]}')
        assert by_json["count"] == 1 and by_json["items"][0]["id"] == "v1-0", by_json
        s.err("INVALID_PARAMS", "fusion", "--target", '{"ids": [')
        s.err("TARGET_NOT_FOUND", "fusion", "--target", "V9:0")
        bad = s.err("CLI_ERROR", "fusion", "--bogus")
        assert "Unknown fusion flag" in bad["error"], bad


def test_fusion_comp_ops():
    with Serval() as s:
        add = s.op({"op": "add_fusion_comp", "target": {"ids": ["v3-50p", "v1-0"]}})
        assert add["ok"] and add["applied"] == 2, add
        assert {r["id"]: r["comp"] for r in add["results"]} == {"v3-50p": "Composition 2", "v1-0": "Composition 1"}

        s.fails({"op": "import_fusion_comp", "target": "V3:0", "path": s.path("missing.comp")}, "FILE_NOT_FOUND", "--dry-run")
        comp_file = s.write("in.comp", "{}")
        s.op({"op": "load_fusion_comp", "target": "V3:0", "comp": "Composition 2"})
        imp = s.op({"op": "import_fusion_comp", "target": "V3:0", "path": comp_file})
        assert imp["results"][0]["comps"] == ["Composition 1", "Composition 2"] and imp["results"][0]["added"] is False, imp
        replaced = s.data("fusion", "--target", "V3:0", "--comp", "Composition 2")["items"][0]["comps"][0]
        assert [t["name"] for t in replaced["tools"]] == ["Template", "TemplateSize", "MediaOut1"], replaced

        s.fails({"op": "export_fusion_comp", "target": {"track": "V1"}, "path": s.path("x.comp")}, "INVALID_PARAMS", "--dry-run")
        out = s.path("out.comp")
        exp = s.op({"op": "export_fusion_comp", "target": "V3:0", "path": out, "comp": "Composition 2"})
        assert exp["ok"] and exp["results"][0]["comp"] == "Composition 2", exp
        assert s.read(out) == "COMP:Composition 2"
        none = s.op({"op": "export_fusion_comp", "target": "V1:1", "path": s.path("none.comp")}, expect_ok=False)
        assert none["failedCount"] == 1 and none["failed"][0]["reason"] == "no_fusion_comp" and not os.path.exists(s.path("none.comp")), none

        assert s.op({"op": "load_fusion_comp", "target": "V3:0", "comp": 2})["results"][0]["comp"] == "Composition 2"
        ren = s.op({"op": "rename_fusion_comp", "target": "V3:0", "comp": "Composition 2", "name": "Lower Third"})
        assert ren["results"][0]["comps"] == ["Composition 1", "Lower Third"], ren
        dele = s.op({"op": "delete_fusion_comp", "target": {"ids": ["v3-50p", "v1-1"]}, "comp": "Lower Third"}, expect_ok=False)
        assert dele["applied"] == 1 and dele["failed"] == [{"id": "v1-1", "name": "A002_REV.mov", "reason": "no_fusion_comp", "comp": "Lower Third"}], dele
        assert s.exec("result = timeline.GetItemListInTrack('video', 3)[0].GetFusionCompNameList()") == ["Composition 1"]
        s.fails({"op": "rename_fusion_comp", "target": "V3:0", "comp": 1}, "INVALID_PARAMS", "--dry-run")
        s.fails({"op": "load_fusion_comp", "target": "V3:0"}, "INVALID_PARAMS", "--dry-run")


def test_fusion_timeline_inserts():
    with Serval() as s:
        dry = s.do([
            {"op": "insert_fusion_composition"},
            {"op": "insert_fusion_generator", "name": "Noise Gradient"},
            {"op": "create_fusion_clip", "target": {"ids": ["v1-0", "v1-1"]}},
        ], "--dry-run")
        assert dry["ok"] and dry["data"]["failed"] == 0, dry
        assert s.exec("result = len(timeline.GetItemListInTrack('video', 1))") == 5
        res = s.do([
            {"op": "insert_fusion_composition"},
            {"op": "insert_fusion_generator", "name": "Noise Gradient"},
            {"op": "insert_fusion_generator", "name": "Nope"},
            {"op": "create_fusion_clip", "target": {"ids": ["v1-0", "v1-1"]}},
        ], "--continue-on-error")
        assert res["ok"] and res["data"]["failed"] == 1 and res["data"]["results"][2]["ok"] is False, res
        rows = [r["result"] for r in res["data"]["results"]]
        assert rows[0] == {"ok": True, "id": "fu-5"} and rows[1]["ok"] is True and rows[2] == {"ok": False, "id": None}, rows
        assert rows[3] == {"ok": True, "count": 2, "id": "fu-7"}, rows
        assert s.data("fusion")["count"] == 4
        s.exec("timeline.fusion_clip_overrun = 368553598\nresult = True")
        blown = s.op({"op": "create_fusion_clip", "target": "V1:2"}, expect_ok=False)
        assert blown["ok"] is False and blown["durationMismatch"] == {"expected": 120, "got": 368553718}, blown


def test_fusion_graph_edits():
    with Serval() as s:
        dry = s.op({"op": "fusion_set_inputs", "target": "V3:0", "tool": "Template", "inputs": {"Size": 0.2}}, "--dry-run")
        assert dry["dryRun"] is True and dry["wouldAffectCount"] == 1
        assert s.exec(_COMP_EVENTS)["events"] == []

        si = s.op({"op": "fusion_set_inputs", "target": "V3:0", "tool": "Template", "inputs": {"Size": 0.2, "Center": [0.25, 0.75]}})
        assert si["ok"] and si["results"][0] == {"id": "v3-50p", "name": "A003_50P_PROXY.mov", "comp": "Composition 1", "tool": "Template", "time": 0, "set": ["Size", "Center"]}, si
        calls = s.exec("result = [list(c) for c in timeline.GetItemListInTrack('video', 3)[0].GetFusionCompByIndex(1).FindTool('Template').set_calls]")
        assert calls == [["Size", 0.2, 0.0], ["Center", {"1": 0.25, "2": 0.75}, 0.0]], calls
        assert s.exec(_COMP_EVENTS)["events"] == ["Lock", ["StartUndo", "Serval"], ["EndUndo", True], "Unlock"]

        mm = s.op({"op": "fusion_set_inputs", "target": "V3:0", "tool": "Template", "inputs": {"Bogus": 1}, "time": 10}, expect_ok=False)
        assert mm["ok"] is False and mm["failed"][0]["reason"] == "input_mismatch", mm
        assert mm["failed"][0]["mismatches"] == [{"input": "Bogus", "want": 1, "got": None}] and mm["failed"][0]["time"] == 10
        assert s.exec(_COMP_EVENTS)["events"][-2:] == [["EndUndo", True], "Unlock"]

        missing = s.op({"op": "fusion_set_inputs", "target": {"ids": ["v3-50p", "v1-0"]}, "tool": "Nope", "inputs": {"Size": 1}}, expect_ok=False)
        assert sorted(f["reason"] for f in missing["failed"]) == ["no_fusion_comp", "tool_not_found"], missing

        add = s.op({"op": "fusion_add_tool", "target": "V3:0", "id": "Blur", "name": "Soften", "inputs": {"XBlurSize": 2}})
        assert add["results"][0]["tool"] == "Soften" and add["results"][0]["set"] == ["XBlurSize"], add
        auto = s.op({"op": "fusion_add_tool", "target": "V3:0", "id": "Blur", "pos": [10, 20]})
        assert auto["results"][0]["tool"] == "Blur2", auto
        assert s.op({"op": "fusion_add_tool", "target": "V3:0", "id": "NoSuchTool"}, expect_ok=False)["failed"][0]["reason"] == "add_tool_failed"
        s.fails({"op": "fusion_add_tool", "target": "V3:0", "id": "Blur", "pos": [1]}, "INVALID_PARAMS", "--dry-run")

        con = s.op({"op": "fusion_connect", "target": "V3:0", "from": "Template", "to": "Soften.Input"})
        assert con["results"][0]["from"] == "Template.Output" and con["results"][0]["to"] == "Soften.Input", con
        con2 = s.op({"op": "fusion_connect", "target": "V3:0", "from": "Soften.Output", "to": "MediaOut1.Input"})
        assert con2["ok"], con2
        bad_out = s.op({"op": "fusion_connect", "target": "V3:0", "from": "Soften.Mask", "to": "MediaOut1.Input"}, expect_ok=False)
        assert bad_out["failed"][0]["reason"] == "output_not_found", bad_out
        bad_in = s.op({"op": "fusion_connect", "target": "V3:0", "from": "Soften", "to": "MediaOut1.Nope"}, expect_ok=False)
        assert bad_in["failed"][0]["reason"] == "connect_failed", bad_in
        s.fails({"op": "fusion_connect", "target": "V3:0", "from": "Soften", "to": "MediaOut1"}, "INVALID_PARAMS", "--dry-run")

        links = {t["name"]: t["links"] for t in s.data("fusion")["items"][0]["comps"][0]["tools"]}
        assert links["Soften"] == {"Input": "Template.Output"} and links["MediaOut1"] == {"Input": "Soften.Output"}, links

        gone = s.op({"op": "fusion_delete_tool", "target": "V3:0", "tool": "Blur2"})
        assert gone["results"][0]["deleted"] == "Blur2", gone
        assert s.op({"op": "fusion_delete_tool", "target": "V3:0", "tool": "Blur2"}, expect_ok=False)["failed"][0]["reason"] == "tool_not_found"
        assert "Blur2" not in s.exec(_COMP_EVENTS)["tools"]


def test_fusion_load_failure_stops_batch_before_import():
    with Serval() as s:
        s.op({"op": "fusion_set_inputs", "target": "V3:0", "tool": "Template", "inputs": {"StyledText": "Keep me"}})
        comp_file = s.write("test.comp", "{}")
        batch = [
            {"op": "load_fusion_comp", "target": "V3:0", "comp": "Typo"},
            {"op": "import_fusion_comp", "target": "V3:0", "path": comp_file},
        ]
        res = s.do(batch)
        assert res["ok"], res
        data = res["data"]
        assert data["failed"] == 1 and data["executed"] == 1 and data["total"] == 2, data
        r0 = data["results"][0]
        assert r0["ok"] is False and r0["result"]["ok"] is False and r0["result"]["failed"][0]["reason"] == "no_fusion_comp", r0
        title = s.data("fusion", "--target", "V3:0")["items"][0]["comps"][0]["tools"][0]["inputs"]["StyledText"]
        assert title == "Keep me", title
        audit = s.audited_batches()[-1]
        assert audit["failed"] == 1 and audit["executed"] == 1 and audit["ops"] == ["load_fusion_comp"], audit

        partial = s.do([
            {"op": "load_fusion_comp", "target": {"ids": ["v3-50p", "v1-0"]}, "comp": "Composition 1"},
            {"op": "import_fusion_comp", "target": "V3:0", "path": comp_file},
        ])
        assert partial["data"]["failed"] == 1 and partial["data"]["executed"] == 1, partial
        assert partial["data"]["results"][0]["result"]["applied"] == 1 and partial["data"]["results"][0]["result"]["failedCount"] == 1
        title_after = s.data("fusion", "--target", "V3:0")["items"][0]["comps"][0]["tools"][0]["inputs"]["StyledText"]
        assert title_after == "Keep me", title_after


def test_fusion_comp_numeric_name_ambiguity():
    with Serval() as s:
        s.op({"op": "add_fusion_comp", "target": "V3:0"})
        s.op({"op": "rename_fusion_comp", "target": "V3:0", "comp": 2, "name": "1"})
        names = lambda: [c["name"] for c in s.data("fusion", "--target", "V3:0")["items"][0]["comps"]]
        assert names() == ["Composition 1", "1"]

        for spec in (
            {"op": "delete_fusion_comp", "target": "V3:0", "comp": "1"},
            {"op": "load_fusion_comp", "target": "V3:0", "comp": "1"},
            {"op": "rename_fusion_comp", "target": "V3:0", "comp": "1", "name": "Other"},
            {"op": "fusion_set_inputs", "target": "V3:0", "comp": "1", "tool": "Template", "inputs": {"Size": 0.1}},
        ):
            res = s.op(spec, expect_ok=False)
            assert res["failed"][0]["reason"] == "ambiguous_comp", (spec, res)
            assert res["failed"][0]["byIndex"] == "Composition 1" and res["failed"][0]["byName"] == "1", res
        assert names() == ["Composition 1", "1"]

        read_exact = s.data("fusion", "--target", "V3:0", "--comp", "1")["items"][0]["comps"]
        assert len(read_exact) == 1 and read_exact[0]["index"] == 2 and read_exact[0]["name"] == "1", read_exact

        s.op({"op": "delete_fusion_comp", "target": "V3:0", "comp": 2})
        assert names() == ["Composition 1"]

        s.op({"op": "add_fusion_comp", "target": "V3:0"})
        read_idx = s.data("fusion", "--target", "V3:0", "--comp", "2")["items"][0]["comps"]
        assert len(read_idx) == 1 and read_idx[0]["index"] == 2 and read_idx[0]["name"] == "Composition 2", read_idx


def test_fusion_comp_preview_checks_comp_exists():
    with Serval() as s:
        comp_file = s.write("test.comp", "{}")
        dry = s.do([
            {"op": "load_fusion_comp", "target": "V3:0", "comp": "Typo"},
            {"op": "import_fusion_comp", "target": "V3:0", "path": comp_file},
        ], "--dry-run")["data"]
        assert dry["failed"] == 1 and dry["executed"] == 1, dry
        r0 = dry["results"][0]
        assert r0["ok"] is False and r0["result"]["failed"] == [{"id": "v3-50p", "name": "A003_50P_PROXY.mov", "reason": "no_fusion_comp", "comp": "Typo"}], r0

        assert s.op({"op": "load_fusion_comp", "target": "V3:0", "comp": "Composition 1"}, "--dry-run")["wouldAffectCount"] == 1
        part = s.op({"op": "load_fusion_comp", "target": {"ids": ["v3-50p", "v1-0"]}, "comp": 1}, "--dry-run", expect_ok=False)
        assert [f["id"] for f in part["failed"]] == ["v1-0"] and part["wouldAffectCount"] == 2, part
        for spec in (
            {"op": "export_fusion_comp", "target": "V1:1", "path": s.path("none.comp")},
            {"op": "fusion_set_inputs", "target": "V1:0", "tool": "Template", "inputs": {"Size": 0.1}},
            {"op": "delete_fusion_comp", "target": "V3:0", "comp": "Lower Third"},
        ):
            res = s.op(spec, "--dry-run", expect_ok=False)
            assert res["failed"][0]["reason"] == "no_fusion_comp", (spec, res)

        s.exec("track = timeline._tracks['video'][2]\ntrack.extend(type(track[0])(f'x-{i}', 'X', i, i + 1, 'video', 2) for i in range(60))")
        many = {"op": "delete_fusion_comp", "target": {"name": "X"}, "comp": 1}
        for extra in (["--dry-run"], []):
            res = s.op(many, *extra, expect_ok=False)
            assert res["failedCount"] == 60 and len(res["failed"]) == 50, res

        chained = s.do([
            {"op": "add_fusion_comp", "target": "V1:0"},
            {"op": "fusion_add_tool", "target": "V1:0", "id": "Blur"},
        ], "--dry-run")["data"]
        assert chained["failed"] == 0 and chained["results"][1]["result"]["compDependsOnEarlierOp"] is True, chained
        assert s.exec("result = timeline.GetItemListInTrack('video', 1)[0].GetFusionCompNameList()") == []
