from __future__ import annotations

from serval_harness import Serval

_V1 = "timeline.GetItemListInTrack('video', 1)[0]"


def test_edit_ops_reach_resolve_with_the_right_arguments():
    with Serval() as s:
        s.op({"op": "delete_clips", "target": {"ids": ["v1-1", "v1-2"]}, "ripple": True})
        assert s.exec("result = [[i.GetUniqueId() for i in timeline.GetItemListInTrack('video', 1)], timeline.ripple_deletes]") == [["v1-0", "tr-0", "v1-gen"], [True]]

        s.op({"op": "trim", "target": "V1:0", "duration": 24, "leftOffset": 7, "rightOffset": 9})
        assert s.exec(f"i = {_V1}\nresult = [i.GetStart(), i.GetEnd(), i.GetLeftOffset(), i.GetRightOffset()]") == [86400, 86424, 7, 9]
        s.op({"op": "trim", "target": "V1:0", "start": 86410, "duration": 24})
        assert s.exec(f"result = [{_V1}.GetStart(), {_V1}.GetEnd()]") == [86410, 86434]
        s.exec(f"calls = timeline.end_calls = []\n{_V1}.SetEnd = lambda *args, calls=calls: calls.append(args) or True")
        s.op({"op": "trim", "target": "V1:0", "end": 86440, "linked": False, "subframe": True})
        assert s.exec("result = timeline.end_calls") == [[86440, True, False]]

        s.op({"op": "move", "target": "V1:0", "startFrame": 90000, "trackIndex": 2, "linked": False, "subframe": True})
        assert s.exec(f"result = [list(c) for c in {_V1}.position_calls]") == [[{"trackIndex": 2, "startFrame": 90000}, False, True]]

        moved = s.op({"op": "move_items", "target": {"track": "V1"}, "trackIndex": 2, "moveLinkedItems": False, "linked": True, "subframePrecision": True})
        assert moved["count"] == 2 and moved["position"] == {"trackIndex": 2, "startFrame": 86760}, moved
        s.op({"op": "move", "target": {"ids": ["v1-0", "v1-gen"]}, "startFrame": 1, "linked": False, "subframe": True})
        groups = s.exec("result = [list(g) for g in timeline.moved_groups]")
        assert groups == [
            [["v1-0", "v1-gen"], {"trackIndex": 2, "startFrame": 86760}, False, True],
            [["v1-0", "v1-gen"], {"startFrame": 1}, False, True],
        ], groups
        s.fails({"op": "move_items", "target": {"ids": ["tr-0"]}, "trackIndex": 2}, "TARGET_NOT_FOUND")


def test_create_timeline_refuses_a_used_name():
    with Serval() as s:
        err = s.fails({"op": "create_timeline", "name": "Main Cut"}, "OP_ERROR")
        assert "already exist" in err["error"], err
