from __future__ import annotations

from typing import Any, Callable, Dict, Tuple

from item_ops import marker_args, optional
from resolve_core import ServalError, get_project, get_timeline, obj_key, resolve_method, resolve_target_items, safe
from timeline_ops import TrackApply, apply_tracks

CompoundFn = Callable[[Any, Dict[str, Any]], Dict[str, Any]]

_MARKER_DELETERS = (
    ("frame", "DeleteMarkerAtFrame"),
    ("color", "DeleteMarkersByColor"),
    ("customData", "DeleteMarkerByCustomData"),
)


def _compound_target(resolve: Any, spec: Dict[str, Any]) -> Tuple[Any, Any]:
    tl = get_timeline(resolve, spec.get("timeline"))
    found: Dict[Any, Tuple[Any, Any]] = {}
    for item in resolve_target_items(tl, spec["compound"]):
        getter = getattr(item, "GetCompoundClip", None)
        if getter is None:
            raise ServalError(
                "TimelineItem.GetCompoundClip is not available in this Resolve version",
                code="UNSUPPORTED_API",
                fix="Compound clip ops need DaVinci Resolve 21.2.2 or later.",
                details={"class": "TimelineItem", "method": "GetCompoundClip"},
            )
        cc = safe(getter)
        if cc is None:
            raise ServalError(
                f"{safe(item.GetName)!r} is not a compound clip",
                code="NOT_COMPOUND_CLIP",
                fix="Select the outer compound clip on the timeline. Resolve also unlinks it after CompoundClip.SetStartTimecode.",
            )
        found.setdefault(safe(cc.GetUniqueId), (item, cc))
    if len(found) != 1:
        raise ServalError(
            f"'compound' must select exactly one compound clip, got {len(found)}",
            code="AMBIGUOUS_TARGET",
            fix="Narrow 'compound' to one clip, e.g. {\"id\": \"...\"} or \"V2:0\".",
        )
    return next(iter(found.values()))


def _ref(item: Any, cc: Any) -> Dict[str, Any]:
    return {"id": safe(cc.GetUniqueId), "name": safe(cc.GetName), "itemId": safe(item.GetUniqueId)}


def _run_opened(resolve: Any, cc: Any, run: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    proj = get_project(resolve)
    prev_tl = safe(proj.GetCurrentTimeline)
    prev_page = safe(resolve.GetCurrentPage)
    if not safe(resolve_method(cc, "OpenInTimeline")):
        raise ServalError(
            "CompoundClip.OpenInTimeline returned False",
            code="COMPOUND_OPEN_FAILED",
            fix="Close modal dialogs in Resolve and retry.",
            retryable=True,
        )
    try:
        result = run()
    finally:
        tl_back = (
            prev_tl is None
            or bool(safe(lambda: proj.SetCurrentTimeline(prev_tl)))
            or obj_key(safe(proj.GetCurrentTimeline)) == obj_key(prev_tl)
        )
        page_back = not prev_page or safe(resolve.GetCurrentPage) == prev_page or bool(safe(lambda: resolve.OpenPage(prev_page)))
    return {**result, "ok": result["ok"] and tl_back, "restored": tl_back and page_back}


def compound_op(fn: CompoundFn, *, opens: bool) -> Callable[[Any, Dict[str, Any]], Dict[str, Any]]:
    def run(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        item, cc = _compound_target(resolve, spec)
        result = _run_opened(resolve, cc, lambda: fn(cc, spec)) if opens else fn(cc, spec)
        return {"compound": _ref(item, cc), **result}

    return run


def compound_preview(opens: bool) -> Callable[[Any, Dict[str, Any]], Dict[str, Any]]:
    def preview(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
        item, cc = _compound_target(resolve, spec)
        out: Dict[str, Any] = {"dryRun": True, "op": spec["op"], "wouldExecute": True, "compound": _ref(item, cc), "opensInTimeline": opens}
        if spec.get("target") is not None:
            items = resolve_target_items(cc, spec["target"])
            out["wouldAffectCount"] = len(items)
            out["targets"] = [{"id": safe(it.GetUniqueId), "name": safe(it.GetName)} for it in items[:25]]
        return out

    return preview


def tracks(apply: TrackApply) -> CompoundFn:
    return lambda cc, spec: apply_tracks(cc, spec, apply)


def rename(cc: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": bool(resolve_method(cc, "SetName")(str(spec["name"]))), "name": safe(cc.GetName)}


def add_marker(cc: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    return {"ok": bool(resolve_method(cc, "AddMarker")(*marker_args(spec)))}


def check_delete_marker(op: str, spec: Dict[str, Any]) -> None:
    given = [key for key, _ in _MARKER_DELETERS if spec.get(key) is not None]
    if len(given) != 1:
        raise ServalError(f"{op} needs exactly one of 'frame', 'color' or 'customData'", code="INVALID_PARAMS")


def delete_marker(cc: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    key, method = next((k, m) for k, m in _MARKER_DELETERS if spec.get(k) is not None)
    return {"ok": bool(resolve_method(cc, method)(spec[key]))}


def delete_clips(cc: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    items = resolve_target_items(cc, spec["target"])
    return {"ok": bool(resolve_method(cc, "DeleteClips")(items, optional(spec, "ripple", False))), "count": len(items)}
