import itertools
import time

import resolve_core
from audit_log import append_audit_log
from batch_preview import SWITCHES_TIMELINE, drop_outdated
from bridge import SELF, read
from errors import ServalError, bad, lost
from ops import run_op
from resolve_core import UNKNOWN_TIMELINE, Preview, get_timeline, live, obj_key, safe, stopped_answering
from step import Open, Step

_ABORTING = ("TIMEOUT", "CONNECTION_LOST")
_OPEN = {"name": "GetName", "project": SELF, "timeline": ("GetCurrentTimeline", {"name": "GetName", "timeline": SELF})}
_snapshot_numbers = itertools.count(1)


def do(s):
    specs = [s["ops"]] if isinstance(s.get("ops"), dict) else s.get("ops")
    if not isinstance(specs, list) or not specs:
        raise bad("'ops' must be a non-empty JSON array of operation objects")
    try:
        return _Batch(s, specs).run()
    finally:
        resolve_core.preview = Preview()


class _Batch:
    def __init__(self, s, specs):
        self.s, self.specs = s, specs
        self.dry = bool(s.get("dry_run"))
        self.start = time.perf_counter()
        self.results = []
        self.snapshots = []
        self.names, self.open = self._look_up()

    def _look_up(self):
        """The names of the open project and timeline, and both themselves; without a connection None, and the next op reports it."""
        found = safe(lambda: read(self.s.resolve, {"manager": ("GetProjectManager", {"open": ("GetCurrentProject", _OPEN)})})) or {}
        project = (found.get("manager") or {}).get("open") or {}
        here = project.get("timeline") or {}
        names = {"project": project.get("name"), "timeline": here.get("name")}
        return names, Open(project.get("project"), here.get("timeline"), here.get("name"))

    def run(self):
        if self.s.get("snapshot"):
            self._take_snapshots()
        resolve_core.preview = Preview(no_timeline=self.names["timeline"] is None)
        for number, spec in enumerate(self.specs):
            self._run_op(number, spec)
            if not self.results[-1]["ok"] and self.s.get("stop_on_error", True):
                break
        out = {"dryRun": self.dry, **self._counts(), "results": self.results}
        if self.snapshots:
            shown = [f"(dry-run: would create {name})" for name in self.snapshots] if self.dry else self.snapshots
            out |= {"snapshot": shown[0]} | ({"snapshots": shown} if len(shown) > 1 else {})
        return out | self._log()

    def _counts(self):
        failed = sum(not result["ok"] for result in self.results)
        return {"total": len(self.specs), "executed": len(self.results), "failed": failed}

    def _run_op(self, number, spec):
        start = time.perf_counter()
        op = spec.get("op") if isinstance(spec, dict) else None
        try:
            if not isinstance(spec, dict):
                raise bad(f"Operation #{number} must be a JSON object")
            preview = resolve_core.preview
            preview.here = spec.get("timeline") or preview.current or self.names["timeline"]
            known, self.open = self.open, Open()
            params = spec | {key: self.s.get(key) for key in ("lutDir", "auditLog")}
            step = Step(self.s.resolve, params, self.dry, known)
            result = run_op(step)
            if not step.dry:
                drop_outdated(known, op, [str(result["op"]) for result in self.results])
            if step.dry or op not in ("exec", "load_project"):
                self.open = known
            ok = not isinstance(result, dict) or result.get("ok") is not False
            if ok and self.dry and not _only_previewed(spec):
                _record(preview, spec)
            outcome = {"result": result}
        except Exception as exc:
            ok = False
            error = exc if isinstance(exc, ServalError) else ServalError(f"{type(exc).__name__}: {exc}")
            if error.code not in _ABORTING and stopped_answering(self.s.resolve):
                error = lost(f"DaVinci Resolve stopped answering during op #{number}: {error}", error.details)
            if error.code in _ABORTING:
                raise self._aborted(error, op, failedOpIndex=number, partialResults=self.results) from exc
            outcome = {"error": str(exc), "errorDetail": error.to_dict()}
        ms = round((time.perf_counter() - start) * 1000, 2)
        self.results.append({"index": number, "op": op, "ok": ok, "ms": ms, **outcome})

    def _aborted(self, error, *op, **details):
        if self.snapshots and not self.dry:
            details["snapshots"] = self.snapshots
        error.details = {**(error.details or {}), **details, **self._log(*op, aborted=error.code)}
        return error

    def _log(self, *running, aborted=None):
        if self.dry:
            return {}
        ops = [result["op"] for result in self.results] + list(running)
        same = self.names["timeline"] and SWITCHES_TIMELINE.isdisjoint(map(str, ops))
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "do",
            **(self.names if aborted or same else self._look_up()[0]),
            "snapshot": self.snapshots[0] if self.snapshots else None,
            "ops": ops,
            **self._counts(),
            "ms": round((time.perf_counter() - self.start) * 1000, 2),
        }
        previewed = [number for number, spec in enumerate(self.specs[:len(ops)]) if _only_previewed(spec)]
        more = {"snapshots": self.snapshots, "dryRun": previewed, "aborted": aborted}
        error = append_audit_log(self.s, entry | {key: val for key, val in more.items() if val})
        return {"auditError": error} if error else {}

    def _take_snapshots(self):
        """DuplicateTimeline makes the copy current, so the timeline of before is set again afterwards."""
        s = Step(self.s.resolve, known=self.open)
        current = safe(s.project.GetCurrentTimeline)
        try:
            for tl in _timelines_to_change(s, self.specs):
                name = f"{safe(tl.GetName) or 'timeline'}_serval_snap_{time.strftime('%Y%m%d_%H%M%S')}_{next(_snapshot_numbers)}"
                if not self.dry and live(tl, "DuplicateTimeline", name) is None:
                    raise ServalError(f"Failed to create pre-batch snapshot {name!r}", "SNAPSHOT_FAILED")
                self.snapshots.append(name)
            if not self.dry and current is not None and not live(s.project, "SetCurrentTimeline", current):
                message = f"Created snapshot {self.snapshots!r} but failed to restore active timeline {safe(current.GetName)!r}"
                raise ServalError(message, "TIMELINE_SWITCH_FAILED")
        except ServalError as error:
            if not self.snapshots:
                raise
            if not self.dry:
                safe(lambda: s.project.SetCurrentTimeline(current))
            raise self._aborted(error)


def _only_previewed(spec):
    return isinstance(spec, dict) and spec.get("dryRun", spec.get("dry_run", False))


def _timelines_to_change(s, specs):
    names, may_lack = [], set()
    for spec in specs:
        if isinstance(spec, dict):
            switches = spec.get("op") == "set_timeline"
            name = spec.get("name" if switches else "timeline")
            name = name if isinstance(name, str) and name.strip() else None
            names.append(name)
            may_lack |= {_new_timeline(spec), name if switches else None}
    unique = {}
    for name in sorted(dict.fromkeys(names or [None]), key=lambda name: name is not None):
        try:
            tl = get_timeline(s, name)
        except ServalError as error:
            if error.code != "TIMELINE_NOT_FOUND" or not may_lack & {name, UNKNOWN_TIMELINE}:
                raise
        else:
            unique.setdefault(obj_key(tl), tl)
    return unique.values()


def _new_timeline(spec):
    """The name of the timeline that an op creates, UNKNOWN_TIMELINE when it may be any, or None."""
    op, name = spec.get("op"), spec.get("name")
    if op == "import_timeline":
        options = spec.get("options")
        name = spec.get("timelineName") or (options.get("timelineName") if isinstance(options, dict) else None)
    elif op == "exec":
        name = None
    elif op not in ("create_timeline", "duplicate_timeline"):
        return None
    return name if isinstance(name, str) and name.strip() else UNKNOWN_TIMELINE


def _record(preview, spec):
    op, new = spec["op"], _new_timeline(spec)
    preview.done.append((spec, preview.here))
    if op == "load_project":
        preview.other_project, preview.current = True, UNKNOWN_TIMELINE
    elif new is not None:
        preview.current = new
        preview.created.append(new)
    elif op == "set_timeline":
        preview.current = spec["name"]
    elif op in ("detect_scene_cuts", "create_subtitles"):
        preview.current = spec.get("timeline") or preview.current
    elif preview.no_timeline and preview.current is None:
        # With no timeline to switch back to, the one that these ops open stays current.
        if op in ("append_clips", "batch_append", "batch_render_ranges"):
            preview.current = spec.get("timeline") or UNKNOWN_TIMELINE
        elif op in ("compound_delete_clips", "compound_set_track_enabled", "compound_set_track_locked"):
            preview.current = UNKNOWN_TIMELINE
