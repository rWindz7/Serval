class GoodPM:
    def GetCurrentProjectLibrary(self): return {"ProjectLibraryName": "FreshLib"}
    def GetCurrentProject(self): return None

class StaleResolve:
    def __init__(self):
        self.stale = False
    def GetCurrentPage(self): return "edit"
    def GetProductName(self): return "DaVinci Resolve Studio"
    def GetVersionString(self): return None if self.stale else "21.2.1.0001"
    def GetProjectManager(self): return None if self.stale else GoodPM()
    def Fusion(self): return None

_CALLS = 0
_FIRST = StaleResolve()
_SECOND = StaleResolve()

def scriptapp(name):
    global _CALLS
    if name != "Resolve":
        return None
    _CALLS += 1
    if _CALLS == 1:
        return _FIRST
    return _SECOND
