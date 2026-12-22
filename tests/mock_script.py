"""mock_resolve of a version that finds clips by id and whose Fusion runs the script of daemon/bridge.py.

The tests have no Lua, so what the script does with its plan is written here in Python."""
import importlib.util
import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.environ["SERVAL_DAEMON"]))
_spec = importlib.util.spec_from_file_location("mock_resolve", os.path.join(_ROOT, "tests", "mock_resolve.py"))
mock = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mock)


def _json(val):
    """Lua has one number type, only strings as keys in this JSON, and no key for nil."""
    if isinstance(val, dict):
        return {str(key): _json(item) for key, item in val.items() if item is not None}
    if isinstance(val, (list, tuple)):
        return [_json(item) for item in val]
    return int(val) if isinstance(val, float) and val.is_integer() else val


class MockFusion:
    def __init__(self):
        self.runs = 0

    def DoAction(self, name, args):
        assert name == "Execute" and args["cmd"]
        self.runs += 1
        objs = {}

        def read(obj, tree, number=None):
            return None if obj is None else {step["k"]: run(obj, step, number) for step in args["trees"][tree - 1]}

        def run(obj, step, number):
            if "m" not in step:
                objs[len(objs) + 1] = obj
                return {"@": len(objs)}
            method, given = getattr(obj, step["m"], None), list(step.get("a", ()))
            if "at" in step:
                given[step["at"] - 1] = number
            try:
                got = {key: method(key) for key in step["each"]} if "each" in step else method(*given)
            except Exception:
                return None
            if "keep" in step and isinstance(got, dict):
                got = {key: got.get(key) for key in step["keep"]}
            if got is None or "sub" not in step:
                return _json(got)
            if not step["numbered"] and not isinstance(got, list):
                return read(got, step["sub"])
            count = got if step["numbered"] else len(got)
            places = step.get("only") or range(step.get("first", 1), min(step.get("last", count), count) + 1)
            return [read(obj, step["sub"], at) if step["numbered"] else read(got[at - 1], step["sub"]) for at in places if at <= count]

        return {"json": json.dumps([read(root, 1) for root in args["roots"]]), "objs": objs}


def _find_items(self, ids):
    items = {item.GetUniqueId(): item for tracks in self._tracks.values() for clips in tracks.values() for item in clips}
    return [items.get(uid) for uid in ids]


fusion = MockFusion()
mock.MockTimeline.GetItemsByUniqueIds = _find_items
mock.MockResolve.Fusion = lambda self: fusion
scriptapp = mock.scriptapp
