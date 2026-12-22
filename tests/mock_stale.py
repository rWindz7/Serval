class GoodPM:
    def GetCurrentProjectLibrary(self): return {"ProjectLibraryName": "FreshLib"}
    def GetCurrentProject(self): return None

class StaleResolve:
    # Every attribute of a remote object is None once Resolve is gone.
    def __init__(self):
        self.stale = False
    def __getattribute__(self, name):
        get = lambda key: object.__getattribute__(self, key)
        return None if name[0].isupper() and get("stale") else get(name)
    def GetCurrentPage(self): return "edit"
    def GetProductName(self): return "DaVinci Resolve Studio"
    def GetVersionString(self): return "21.2.1.0001"
    def GetProjectManager(self): return GoodPM()
    def OpenPage(self, page): return True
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
