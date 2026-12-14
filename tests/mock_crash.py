import os
import time

_DEAD = False


class PM:
    def GetCurrentProjectLibrary(self): return {"ProjectLibraryName": "Lib"}
    def GetCurrentProject(self): return None


class CrashingResolve:
    def GetCurrentPage(self): return "edit"
    def GetProductName(self): return "DaVinci Resolve Studio"
    def GetVersionString(self): return None if _DEAD else "21.2.1.0001"
    def GetProjectManager(self): return None if _DEAD else PM()
    def Fusion(self): return None

    def crash_soon(self):
        """The dump is stamped while the call still runs; the call then returns and Resolve exits."""
        global _DEAD
        _DEAD = True
        stamp = time.strftime("%a %b %d %H:%M:%S %Y")
        with open(os.path.join(os.environ["SERVAL_RESOLVE_LOG_DIR"], "ResolveDebug.txt"), "w") as fh:
            fh.write(f"==========[CRASH DUMP]==========\n#TIME {stamp} - Uptime 00:00:09 (hh:mm:ss)\n")
        time.sleep(1.5)


_INSTANCE = CrashingResolve()


def scriptapp(name, *args):
    return None if _DEAD or name != "Resolve" else _INSTANCE
