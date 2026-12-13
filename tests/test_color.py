from __future__ import annotations

from serval_harness import Serval


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_frame_target_converts_timeline_position_to_item_offset():
    with Serval() as s:
        out = s.path("item.jpg")
        res = s.call("frame", "--out", out, "--target", "V1:2", "--tc", "01:00:06:00")
        assert res["ok"] and res["data"]["frameOffset"] == 24, res
        assert _read(out) == "FAKEJPG_CLIP:24"

        explicit = s.call("frame", "--out", out, "--target", "V1:2", "--offset", "5")
        assert explicit["data"]["frameOffset"] == 5 and _read(out) == "FAKEJPG_CLIP:5"

        outside = s.call("frame", "--out", out, "--target", "V1:2", "--tc", "01:00:01:00")
        assert outside["ok"] is False and outside["errorDetail"]["code"] == "INVALID_PARAMS", outside
        assert s.call("frame", "--out", out, "--target", "V1:2", "--offset", "120")["errorDetail"]["code"] == "INVALID_PARAMS"
