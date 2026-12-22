from __future__ import annotations

import contextlib
import itertools
import time
from typing import Any, Dict, List, Optional

from resolve_core import (
    UNKNOWN_TIMELINE,
    PreviewState,
    ServalError,
    StaleHandleError,
    get_project,
    get_timeline,
    live,
    obj_key,
    preview_state,
    require_object,
    safe,
    stopped_answering,
)
from audit_log import append_audit_log
from lut_files import lut_dir_context
from ops import run_op


_ABORT_CODES = ("TIMEOUT", "CONNECTION_LOST")
_SNAPSHOT_COUNTER = itertools.count(1)


def _next_snapshot_name(base_name: Optional[str]) -> str:
    safe_base = base_name if (isinstance(base_name, str) and base_name.strip()) else "timeline"
    return f"{safe_base}_serval_snap_{time.strftime('%Y%m%d_%H%M%S')}_{next(_SNAPSHOT_COUNTER)}"


def _created_timeline(spec: Dict[str, Any]) -> Any:
    op = spec.get("op")
    name = spec.get("name")
    if op == "import_timeline":
        opts = spec.get("options")
        name = spec.get("timelineName")
        if name is None and isinstance(opts, dict):
            name = opts.get("timelineName")
    elif op == "exec":
        name = None
    elif op not in ("create_timeline", "duplicate_timeline"):
        return None
    return name if isinstance(name, str) and name.strip() else UNKNOWN_TIMELINE


def _collect_snapshot_timelines(resolve: Any, ops_list: List[Any], proj: Any) -> List[Any]:
    explicit_names: List[str] = []
    may_be_missing = set()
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
                may_be_missing.add(tl_name)
        else:
            uses_current = True
        may_be_missing.add(_created_timeline(spec))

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
            if exc.code == "TIMELINE_NOT_FOUND" and may_be_missing & {name, UNKNOWN_TIMELINE}:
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
    # Resolve's DuplicateTimeline automatically switches the active timeline
    # to the newly created duplicate; restore `orig_cur` so the snapshot stays untouched.
    try:
        for tl in _collect_snapshot_timelines(resolve, ops, proj):
            snap_name = _next_snapshot_name(safe(tl.GetName))
            if not dry_run and live(lambda: tl.DuplicateTimeline(snap_name), "Timeline.DuplicateTimeline") is None:
                raise ServalError(f"Failed to create pre-batch snapshot {snap_name!r}", code="SNAPSHOT_FAILED")
            names.append(snap_name)
    except ServalError:
        if names and not dry_run:
            safe(lambda: proj.SetCurrentTimeline(orig_cur))
        raise
    if not dry_run and orig_cur is not None:
        if not live(lambda: proj.SetCurrentTimeline(orig_cur), "Project.SetCurrentTimeline"):
            raise ServalError(
                f"Created snapshot {names!r} but failed to restore active timeline {safe(orig_cur.GetName) or 'timeline'!r}",
                code="TIMELINE_SWITCH_FAILED",
            )


def _current_names(resolve: Any) -> Dict[str, Any]:
    pm = safe(resolve.GetProjectManager)
    proj = safe(pm.GetCurrentProject) if pm else None
    tl = safe(proj.GetCurrentTimeline) if proj else None
    return {"project": safe(proj.GetName) if proj else None, "timeline": safe(tl.GetName) if tl else None}


def is_dry_run(args: Dict[str, Any]) -> bool:
    return bool(args.get("dry_run", False))


def _next_preview_state(state: PreviewState, spec: Dict[str, Any]) -> PreviewState:
    op = spec["op"]
    state = state._replace(done=state.done + ((spec, state.here),))
    if op == "load_project":
        return state._replace(other_project=True, current=UNKNOWN_TIMELINE)
    created = _created_timeline(spec)
    if created is not None:
        return state._replace(current=created, created=state.created + (created,))
    if op == "set_timeline":
        return state._replace(current=spec["name"])
    if op in ("detect_scene_cuts", "create_subtitles"):
        return state._replace(current=spec.get("timeline") or state.current)
    if state.no_timeline and state.current is None:
        # With no timeline to switch back to, the one these ops open stays current.
        if op in ("append_clips", "batch_append", "batch_render_ranges"):
            return state._replace(current=spec["timeline"])
        if op in ("compound_delete_clips", "compound_set_track_enabled", "compound_set_track_locked"):
            return state._replace(current=UNKNOWN_TIMELINE)
    return state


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
    previewed: List[int] = []
    failed = 0

    names_at_start = _current_names(resolve)

    def _audit_batch(attempted: List[Any], aborted: Optional[str]) -> Optional[str]:
        if dry_run:
            return None
        entry: Dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "do",
            **(names_at_start if aborted else _current_names(resolve)),
            "snapshot": snapshot_names[0] if snapshot_names else None,
            "ops": attempted,
            "total": len(ops),
            "executed": len(results),
            "failed": failed,
            "ms": round((time.perf_counter() - t_batch0) * 1000, 2),
        }
        if snapshot_names:
            entry["snapshots"] = snapshot_names
        if previewed:
            entry["dryRun"] = previewed
        if aborted:
            entry["aborted"] = aborted
        return append_audit_log(entry)

    def _add_abort_details(exc: ServalError, attempted: List[Any], **details: Any) -> None:
        if snapshot_names and not dry_run:
            details["snapshots"] = snapshot_names
        audit_error = _audit_batch(attempted, exc.code)
        if audit_error:
            details["auditError"] = audit_error
        exc.details = {**(exc.details or {}), **details}

    if args.get("snapshot"):
        try:
            _create_snapshots(resolve, ops, dry_run, snapshot_names)
        except ServalError as exc:
            if snapshot_names:
                _add_abort_details(exc, [])
            raise

    state = PreviewState(no_timeline=names_at_start["timeline"] is None)
    for idx, spec in enumerate(ops):
        t0 = time.perf_counter()
        op = spec.get("op") if isinstance(spec, dict) else None
        try:
            obj_spec = require_object(spec, f"Operation #{idx}")
            only_previewed = obj_spec.get("dryRun", obj_spec.get("dry_run", False))
            if only_previewed:
                previewed.append(idx)
            state = state._replace(here=obj_spec.get("timeline") or state.current or names_at_start["timeline"])
            with preview_state(state):
                res = run_op(resolve, obj_spec, dry_run=dry_run)
            step_ok = not (isinstance(res, dict) and res.get("ok") is False)
            if step_ok and dry_run and not only_previewed:
                state = _next_preview_state(state, obj_spec)
            outcome: Dict[str, Any] = {"result": res}
        except Exception as exc:
            step_ok = False
            error = exc if isinstance(exc, ServalError) else ServalError(f"{type(exc).__name__}: {exc}")
            if error.code not in _ABORT_CODES and stopped_answering(resolve):
                error = StaleHandleError(f"DaVinci Resolve stopped answering during op #{idx}: {error}", details=error.details)
            if error.code in _ABORT_CODES:
                _add_abort_details(error, [r["op"] for r in results] + [op], failedOpIndex=idx, partialResults=results)
                raise error
            outcome = {"error": str(exc), "errorDetail": error.to_dict()}
        ms = round((time.perf_counter() - t0) * 1000, 2)
        results.append({"index": idx, "op": op, "ok": step_ok, "ms": ms, **outcome})
        if not step_ok:
            failed += 1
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

    audit_error = _audit_batch([r["op"] for r in results], None)
    if audit_error:
        out["auditError"] = audit_error
    return out
