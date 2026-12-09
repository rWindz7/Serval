from __future__ import annotations

import itertools
import threading
import time
from typing import Any, Dict, List, Optional

from resolve_core import ServalError, _get_project, _get_timeline, _obj_key, _require_object, _safe
from audit_log import _append_audit_log
from ops import run_op


_SNAPSHOT_COUNTER = itertools.count(1)
_SNAPSHOT_LOCK = threading.Lock()


def _next_snapshot_name(base_name: Optional[str]) -> str:
    safe_base = base_name if (isinstance(base_name, str) and base_name.strip()) else "timeline"
    with _SNAPSHOT_LOCK:
        seq = next(_SNAPSHOT_COUNTER)
    return f"{safe_base}_serval_snap_{time.strftime('%Y%m%d_%H%M%S')}_{seq}"


def _collect_snapshot_timelines(resolve: Any, ops_list: List[Any]) -> List[Any]:
    explicit_names: List[str] = []
    switch_names = set()
    uses_current = False
    for spec in ops_list:
        if not isinstance(spec, dict):
            continue
        tl_name = spec.get("name") if spec.get("op") == "set_timeline" else spec.get("timeline")
        if isinstance(tl_name, str) and tl_name.strip():
            if tl_name not in explicit_names:
                explicit_names.append(tl_name)
            if spec.get("op") == "set_timeline":
                switch_names.add(tl_name)
        else:
            uses_current = True

    targets: List[Any] = []
    seen_keys = set()
    if uses_current or not explicit_names:
        cur = _get_timeline(resolve)
        k = _obj_key(cur)
        seen_keys.add(k)
        targets.append(cur)
    for name in explicit_names:
        try:
            tl = _get_timeline(resolve, name)
        except ServalError as exc:
            if exc.code == "TIMELINE_NOT_FOUND" and name in switch_names:
                continue
            raise
        k = _obj_key(tl)
        if k not in seen_keys:
            seen_keys.add(k)
            targets.append(tl)
    return targets


def cmd_do(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    ops = args.get("ops")
    if isinstance(ops, dict):
        ops = [ops]
    if not isinstance(ops, list) or not ops:
        raise ServalError("'ops' must be a non-empty JSON array of operation objects", code="INVALID_PARAMS")

    dry_run = bool(args.get("dry_run", False))
    stop_on_error = bool(args.get("stop_on_error", True))
    snapshot_names: List[str] = []
    t_batch0 = time.perf_counter()
    results: List[Dict[str, Any]] = []
    failed = 0

    def _audit_batch(attempted: List[Any], aborted: Optional[str]) -> Optional[str]:
        if dry_run:
            return None
        pm = _safe(resolve.GetProjectManager)
        proj = _safe(pm.GetCurrentProject) if pm else None
        tl_now = _safe(proj.GetCurrentTimeline) if proj else None
        entry: Dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "cmd": "do",
            "project": _safe(proj.GetName) if proj else None,
            "timeline": _safe(tl_now.GetName) if tl_now else None,
            "snapshot": snapshot_names[0] if snapshot_names else None,
            "ops": attempted,
            "total": len(ops),
            "executed": len(results),
            "failed": failed,
            "ms": round((time.perf_counter() - t_batch0) * 1000, 2),
        }
        if aborted:
            entry["aborted"] = aborted
        return _append_audit_log(entry)

    if args.get("snapshot"):
        proj = _get_project(resolve)
        orig_cur = _safe(proj.GetCurrentTimeline)
        snap_tls = _collect_snapshot_timelines(resolve, ops)
        created: List[str] = []
        try:
            for tl in snap_tls:
                base = _safe(tl.GetName) or "timeline"
                snap_name = _next_snapshot_name(base)
                if not dry_run:
                    dup = tl.DuplicateTimeline(snap_name)
                    if dup is None:
                        raise ServalError(f"Failed to create pre-batch snapshot {snap_name!r}", code="SNAPSHOT_FAILED")
                    created.append(snap_name)
                snapshot_names.append(snap_name)
            if not dry_run and orig_cur is not None:
                # Resolve's DuplicateTimeline automatically switches the active timeline
                # to the newly created duplicate; restore `orig_cur` so the snapshot stays untouched.
                if not proj.SetCurrentTimeline(orig_cur):
                    raise ServalError(
                        f"Created snapshot {snapshot_names!r} but failed to restore active timeline {_safe(orig_cur.GetName) or 'timeline'!r}",
                        code="TIMELINE_SWITCH_FAILED",
                    )
        except ServalError as exc:
            if created:
                audit_error = _audit_batch([], exc.code)
                if audit_error:
                    exc.details = {**(exc.details or {}), "auditError": audit_error}
            raise

    for idx, spec in enumerate(ops):
        t0 = time.perf_counter()
        try:
            res = run_op(resolve, _require_object(spec, f"Operation #{idx}"), dry_run=dry_run)
            results.append({
                "index": idx,
                "op": spec.get("op"),
                "ok": True,
                "ms": round((time.perf_counter() - t0) * 1000, 2),
                "result": res,
            })
        except Exception as exc:
            code = getattr(exc, "code", None)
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
                "errorDetail": exc.to_dict() if hasattr(exc, "to_dict") else {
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
