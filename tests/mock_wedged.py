class WedgedPM:
    # Simulates PyRemoteObject where hasattr() is ALWAYS True without invoking RPC!
    def __getattr__(self, name):
        return lambda *a, **kw: None

class WedgedResolve:
    def GetCurrentPage(self): return None
    def GetProjectManager(self): return WedgedPM()
    def GetVersionString(self): return "21.2.1.0001"

def scriptapp(name):
    return WedgedResolve() if name == "Resolve" else None
