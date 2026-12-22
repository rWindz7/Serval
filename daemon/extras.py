from __future__ import annotations

from typing import Any, Dict, List

from resolve_core import ServalError, SettledNotFound, iter_values, resolve_method

_IN_PROGRESS = ("downloading", "installing")
_SKIP_STATUSES = ("installed", *_IN_PROGRESS)
_FIELDS = ("name", "status", "description", "downloadSize", "installedSize")


def _packages(resolve: Any) -> List[Dict[str, Any]]:
    packages = []
    for raw in iter_values(resolve_method(resolve, "GetExtrasPackages")()):
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        pkg = {k: raw[k] for k in _FIELDS if raw.get(k) not in (None, "")}
        if pkg.get("description") == pkg["name"]:
            pkg.pop("description")
        if raw.get("status") in _IN_PROGRESS and raw.get("progress") is not None:
            pkg["progress"] = raw["progress"]
        packages.append(pkg)
    return packages


def cmd_extras(resolve: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    packages = _packages(resolve)
    return {
        "count": len(packages),
        "installed": sum(1 for p in packages if p.get("status") == "installed"),
        "packages": packages,
    }


def _find(resolve: Any, name: str) -> Dict[str, Any]:
    packages = _packages(resolve)
    match = next((p for p in packages if p["name"] == name), None)
    if match is None:
        raise SettledNotFound(
            f"No Extras package named {name!r}",
            code="TARGET_NOT_FOUND",
            fix="Run `serval extras` for the exact names.",
            details={"names": [p["name"] for p in packages][:50]},
        )
    return match


def preview_install_extras(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    pkg = _find(resolve, spec["name"])
    return {
        "dryRun": True,
        "op": spec["op"],
        "name": pkg["name"],
        "status": pkg.get("status"),
        "downloadSize": pkg.get("downloadSize"),
        "wouldInstall": pkg.get("status") not in _SKIP_STATUSES,
    }


def op_install_extras(resolve: Any, spec: Dict[str, Any]) -> Dict[str, Any]:
    if spec.get("confirmDownload") is not True:
        raise ServalError(
            "install_extras downloads packages that can be several gigabytes; it needs confirmDownload: true",
            code="INVALID_PARAMS",
            fix="Check downloadSize with `serval extras`, then pass \"confirmDownload\": true.",
        )
    pkg = _find(resolve, spec["name"])
    status = pkg.get("status")
    if status in _SKIP_STATUSES:
        return {"ok": True, "name": pkg["name"], "skipped": True, "status": status}
    queued = bool(resolve_method(resolve, "InstallExtrasPackage")(pkg["name"]))
    return {"ok": queued, "name": pkg["name"], "queued": queued, "downloadSize": pkg.get("downloadSize")}
