from __future__ import annotations

import contextlib
import itertools
import threading
import time
from typing import Any, Dict, List, Optional, Set

from resolve_core import ServalError, get_project, get_timeline, obj_key, require_object, safe
from audit_log import append_audit_log
from jobs import UNKNOWN_TIMELINE
from lut_files import lut_dir_context
from ops import run_op


_SNAPSHOT_COUNTER = itertools.count(1)
_SNAPSHOT_LOCK = threading.Lock()


def _next_snapshot_name(base_name: Optional[str]) -> str:
    safe_base = base_name if (isinstance(base_name, str) and base_name.strip()) else "timeline"
    with _SNAPSHOT_LOCK:
        seq = next(_SNAPSHOT_COUNTER)
    return f"{safe_base}_serval_snap_{time.strftime('%Y%m%d_%H%M%S')}_{seq}"


def _collect_snapshot_timelines(resolve: Any, ops_list: List[Any], proj: Any) -> List[Any]:
    explicit_names: List[str] = []
    switch_names = set()
    uses_current = False
    for spec in ops_list:
        if not isinstance(spec, dict):
            continue
        is_switch = spec.get("op") == "set_timeline"
        tl_name = spec.get("name") if is_switch else spec.get("timeline")
        if isinstance(tl_name, str) and tl_name.strip():
            if tl_name not in explicit_names:
                explicit_names.append(tl_name)
            if is_switch:
                switch_names.add(tl_name)
        else:
            uses_current = True

    targets: List[Any] = []
    seen_keys = set()
    if uses_current or not explicit_names:
        cur = get_timeline(resolve, proj=proj)
        k = obj_key(cur)
        seen_keys.add(k)
        targets.append(cur)
    for name in explicit_names:
        try:
            tl = get_timeline(resolve, name, proj=proj)
        except ServalError as exc:
            if exc.code == "TIMELINE_NOT_FOUND" and name in switch_names:
                continue
            raise
        k = obj_key(tl)
        if k not in seen_keys:
            seen_keys.add(k)
            targets.append(tl)
    return targets


def _create_snapshots(resolve: Any, ops: List[Any], dry_run: bool, names: List[str]) -> None:
    proj = get_project(resolve)
    orig_cur = safe(proj.GetCurrentTimeline)
    for tl in _collect_snapshot_timelines(resolve, ops, proj):
        snap_name = _next_snapshot_name(safe(tl.GetName))
        if not dry_run and tl.DuplicateTimeline(snap_name) is None:
            raise ServalError(f"Failed to create pre-batch snapshot {snap_name!r}", code="SNAPSHOT_FAILED")
        names.append(snap_name)
    if not dry_run and orig_cur is not None:
        # Resolve's DuplicateTimeline automatically switches the active timeline
        # to the newly created duplicate; restore `orig_cur` so the snapshot stays untouched.
        if not proj.SetCurrentTimeline(orig_cur):
            raise ServalError(
                f"Created snapshot {names!r} but failed to restore active timeline {safe(orig_cur.GetName) or 'timeline'!r}",
                code="TIMELINE_SWITCH_FAILED",
            )


def is_dry_run(args: Dict[str, Any]) -> bool:
    return bool(args.get("dry_run", False))


def _next_preview_timeline(current: Any, spec: Dict[str, Any]) -> Any:
    if spec.get("dryRun", spec.get("dry_run", False)):
        return current
    op = spec.get("op")
    if op in ("set_timeline", "create_timeline", "duplicate_timeline"):
        name = spec.get("name")
        return name if isinstance(name, str) and name.strip() else UNKNOWN_TIMELINE
    if op == "import_timeline":
        opts = spec.get("options")
        name = spec.get("timelineName")
        if name is None and isinstance(opts, dict):
            name = opts.get("timelineName")
        return name if isinstance(name, str) and name.strip() else UNKNOWN_TIMELINE
    if op in ("detect_scene_cuts", "create_subtitles"):
        name = spec.get("timeline")
        return name if isinstance(name, str) and name.strip() else current
    if op in ("exec", "load_project"):
        return UNKNOWN_TIMELINE
    return current


_COMP_CHANGING_OPS = frozenset({
    "add_fusion_comp", "import_fusion_comp", "rename_fusion_comp", "delete_fusion_comp", "create_fusion_clip", "exec", "load_project",
})


def _changes_comps(spec: Dict[str, Any]) -> bool:
    return not spec.get("dryRun", spec.get("dry_run", False)) and spec.get("op") in _COMP_CHANGING_OPS


def cmd_do(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    with lut_dir_context(args["lutDir"]) if "lutDir" in args else contextlib.nullcontext():
        return _run_do(resolve, args)


def _run_do(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    ops = args.get("ops")
    if isinstance(ops, dict):
        ops = [ops]
    if not isinstance(ops, list) or not ops:
        raise ServalError("'ops' must be a non-empty JSON array of operation objects", code="INVALID_PARAMS")

    dry_run = is_dry_run(args)
    stop_on_error = bool(args.get("stop_on_error", True))
    snapshot_names: List[str] = []
    t_batch0 = time.perf_counter()
    results: List[Dict[str, Any]] = []
    failed = 0

    def _audit_batch(attempted: List[Any], aborted: Optional[str]) -> Optional[str]:
        if dry_run:
            return None
        pm = safe(resolve.GetProjectManager)
        proj = safe(pm.GetCurrentProject) if pm else None
        tl_now = safe(proj.GetCurrentTimeline) if proj else None
        entry: Dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "do",
            "project": safe(proj.GetName) if proj else None,
            "timeline": safe(tl_now.GetName) if tl_now else None,
            "snapshot": snapshot_names[0] if snapshot_names else None,
            "ops": attempted,
            "total": len(ops),
            "executed": len(results),
            "failed": failed,
            "ms": round((time.perf_counter() - t_batch0) * 1000, 2),
        }
        if aborted:
            entry["aborted"] = aborted
        return append_audit_log(entry)

    if args.get("snapshot"):
        try:
            _create_snapshots(resolve, ops, dry_run, snapshot_names)
        except ServalError as exc:
            audit_error = _audit_batch([], exc.code) if snapshot_names else None
            if audit_error:
                exc.details = {**(exc.details or {}), "auditError": audit_error}
            raise

    preview_tl: Any = None
    comps_unsettled = False
    earlier_ops: Set[str] = set()
    for idx, spec in enumerate(ops):
        t0 = time.perf_counter()
        try:
            obj_spec = require_object(spec, f"Operation #{idx}")
            context = {"preview_timeline": preview_tl, "comps_unsettled": comps_unsettled, "earlier_ops": earlier_ops} if dry_run else {}
            res = run_op(resolve, obj_spec, dry_run=dry_run, **context)
            step_ok = not (isinstance(res, dict) and res.get("ok") is False)
            if not step_ok:
                failed += 1
            elif dry_run:
                next_tl = _next_preview_timeline(preview_tl, obj_spec)
                comps_unsettled = comps_unsettled or next_tl is not preview_tl or _changes_comps(obj_spec)
                preview_tl = next_tl
                if not obj_spec.get("dryRun", obj_spec.get("dry_run", False)):
                    earlier_ops.add(obj_spec["op"])
            results.append({
                "index": idx,
                "op": spec.get("op"),
                "ok": step_ok,
                "ms": round((time.perf_counter() - t0) * 1000, 2),
                "result": res,
            })
            if not step_ok and stop_on_error:
                break
        except Exception as exc:
            code = exc.code if isinstance(exc, ServalError) else None
            if code in ("TIMEOUT", "CONNECTION_LOST"):
                exc.details = {**(exc.details or {}), "failedOpIndex": idx, "partialResults": results}
                audit_error = _audit_batch([r.get("op") for r in results] + [spec.get("op")], code)
                if audit_error:
                    exc.details["auditError"] = audit_error
                raise
            failed += 1
            err_entry: Dict[str, Any] = {
                "index": idx,
                "op": spec.get("op") if isinstance(spec, dict) else None,
                "ok": False,
                "ms": round((time.perf_counter() - t0) * 1000, 2),
                "error": str(exc),
                "errorDetail": exc.to_dict() if isinstance(exc, ServalError) else {
                    "code": "OP_ERROR",
                    "message": f"{type(exc).__name__}: {exc}",
                    "retryable": False,
                },
            }
            results.append(err_entry)
            if stop_on_error:
                break

    out: Dict[str, Any] = {
        "dryRun": dry_run,
        "total": len(ops),
        "executed": len(results),
        "failed": failed,
        "results": results,
    }
    if snapshot_names:
        out["snapshot"] = snapshot_names[0] if not dry_run else f"(dry-run: would create {snapshot_names[0]})"
        if len(snapshot_names) > 1:
            out["snapshots"] = snapshot_names if not dry_run else [f"(dry-run: would create {n})" for n in snapshot_names]

    audit_error = _audit_batch([r.get("op") for r in results], None)
    if audit_error:
        out["auditError"] = audit_error
    return out
