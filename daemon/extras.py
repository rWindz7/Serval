from errors import ServalError, bad
from resolve_core import call, values

_IN_PROGRESS = ("downloading", "installing")
_FIELDS = ("status", "description", "downloadSize", "installedSize")


def _packages(s):
    found = []
    for package in values(call(s.resolve, "GetExtrasPackages")):
        if isinstance(package, dict) and package.get("name"):
            useless = (None, "", package["name"])  # The description often repeats the name.
            fields = _FIELDS + ("progress",) * (package.get("status") in _IN_PROGRESS)
            found.append({"name": package["name"]} | {key: package[key] for key in fields if package.get(key) not in useless})
    return found


def extras(s):
    packages = _packages(s)
    installed = sum(package.get("status") == "installed" for package in packages)
    return {"count": len(packages), "installed": installed, "packages": packages}


def install_extras(s):
    if not s.dry and s.get("confirmDownload") is not True:
        raise bad(
            "install_extras downloads packages that can be several gigabytes; it needs confirmDownload: true",
            'Check downloadSize with `serval extras`, then pass "confirmDownload": true.',
        )
    name, packages = s["name"], _packages(s)
    package = next((package for package in packages if package["name"] == name), None)
    if package is None:
        fix = "Run `serval extras` for the exact names."
        names = [package["name"] for package in packages]
        raise ServalError(f"No Extras package named {name!r}", "TARGET_NOT_FOUND", fix, details={"names": names[:50]})
    status, size = package.get("status"), package.get("downloadSize")
    there = status in ("installed", *_IN_PROGRESS)
    if s.dry:
        return {"dryRun": True, "op": s["op"], "name": name, "status": status, "downloadSize": size, "wouldInstall": not there}
    if there:
        return {"ok": True, "name": name, "skipped": True, "status": status}
    queued = bool(call(s.resolve, "InstallExtrasPackage", name))
    return {"ok": queued, "name": name, "queued": queued, "downloadSize": size}
