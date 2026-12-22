"""The search behind "serval api", "serval audit --history", and what the client finds out without a daemon."""
import json
import os
import socket
import subprocess
import sys
import threading
import zipfile
import zlib

from serval_harness import BIN, Serval, run_cli

import api_docs
from errors import ServalError

RESOLVE = """# A comment: does not end a class
class CDL(TypedDict, total=False):
    # comment with: colon
    '''docstring with: colon'''
    NodeIndex: int
    \"\"\"
    more with: colon\"\"\"
    Slope: str
ClipProperties = TypedDict('ClipProperties', {
\t'Alpha mode': str,  # Alpha mode
\t'Bit Depth': str,
})
class TimelineItem:
    def GetStart(self) -> int:
        '''Returns start: frame'''
        ...
    def SetCDL(self, cdl: CDL) -> bool:
        '''Sets the CDL.
        Keys: NodeIndex, Slope.
        '''
    def ExportFrame(self, offset: int) -> dict: ...
class Fusion: ...
class Timeline:
\tdef GetStart(self) -> int: ...
"""
FUSION = "## Blur\n- **Glow**: adds glow\n## Color\n- **Color Corrector**: adjusts color\n"
FUSION_API = """class Fusion(Object):
\t@property
\tdef Build(self) -> float:
\t\t\"\"\"The build number.
\"\"\"
\t\t...
\t@Build.setter
\tdef Build(self, value: float) -> None: ...
\tdef GetCurrentComp(self) -> Composition: ...
"""
UI = "class UIManager:\n\tdef FindWindow(self, id: str = ...) -> UIWidget: ...\n"
SETUP = "## Setup\nBody.\n```sh\n# not a heading\n```\n### Paths\nPaths body."
STUBS = {"DaVinciResolveScript.pyi": RESOLVE, "FusionTools.md": FUSION, "fusion_api.pyi": FUSION_API, "ui_api.pyi": UI}
DOCS = {
    "README.md": f"# Guide\n{SETUP}\n## Usage\nUsage body.\n## Usage notes\nNotes.\n",
    "README.txt": "II) Types:\n---\nEncryption:\n---\nV) DCTL:\n===\n1. Adding a File:\n---\nBody.\n2. Used (a)\n---\ni) Part:\n---\n",
    "FusionToolReference.md": "".join(f"## Tool {n}\n### Tips\nTip {n}.\n" for n in range(1, 13)),
    "CHANGELOG.md": "# Fixture\n## 2.9\n- two nine\n## 3.10\n- ten\n## 3.0.2\n- three\n",
}


def ask(s, **args):
    try:
        return api_docs.api({"apiDir": s.path("stubs"), **args}).rstrip("\n")
    except ServalError as exc:
        assert exc.code == "CLI_ERROR", exc.code
        return f"error: {exc}"


def fixture(s, files):
    for name, text in files.items():
        s.write(os.path.join("stubs", name), text)
    return s.path("stubs")


def check(s, cases):
    """An expected text that ends with > is only the start."""
    for args, expected in cases:
        got = ask(s, **args)
        assert got == expected or expected[-1] == ">" and got.startswith(expected[:-1]), (args, got)


def check_new(files, cases):
    with Serval() as s:
        fixture(s, files)
        check(s, cases)


def test_api_searches_lists_and_outlines():
    fusion = "class Fusion(Object):\n  @property def Build(self) -> float:\n  @Build.setter def Build(self, value: float) -> None: ..."
    cut = "[resolve] class outline:\nClipProperties = TypedDict('ClipProperties', {\n... (2 more members; pass --limit to view more)"
    item = "[resolve:TimelineItem:14] def GetStart(self) -> int:\n  '''Returns start: frame'''"
    timeline = "[resolve:Timeline:24] def GetStart(self) -> int: ..."
    set_cdl = "[resolve:TimelineItem:17] def SetCDL(self, cdl: CDL) -> bool:\n  Keys: NodeIndex, Slope."
    properties = "[resolve:ClipProperties:9] ClipProperties = TypedDict('ClipProperties', {\n  keys: Alpha mode, Bit Depth"
    cases = (
        ({"query": "getstart"}, f"{item}\n{timeline}"),
        ({"query": "getstart", "class": "TIMELINE"}, timeline),
        ({"query": "getstart", "class": "line"}, f"{item}\n{timeline}"),
        ({"query": "getstart", "limit": 1}, f"{item}\n... (1 more matches; pass --limit or --class to narrow)"),
        ({"query": "getstart", "limit": 0}, "... (2 matches; pass --limit N to view)"),
        ({"query": "getstart", "stub": "ui"}, 'No matches for "getstart".'),
        ({"query": "timeline item"}, "[resolve:TimelineItem:13] class TimelineItem:"),
        ({"query": "timeline exportframe"}, "[resolve:TimelineItem:21] def ExportFrame(self, offset: int) -> dict: ..."),
        ({"query": "SetCDL slope"}, set_cdl),
        ({"query": "TimelineItem slope frame"}, 'No matches for "TimelineItem slope frame".'),
        ({"query": "cdl", "limit": 1}, "[resolve:CDL:2] class CDL(TypedDict, total=False):\n  keys: NodeIndex, Slope\n... (1 more>"),
        ({"query": "clipproperties"}, properties),
        ({"query": "blur adds", "class": "blu"}, "[fusion:Blur:2] - **Glow**: adds glow"),
        ({"query": "findwindow"}, "[ui:UIManager:2] def FindWindow(self, id: str = ...) -> UIWidget: ..."),
        ({"query": "getcurrentcomp", "stub": "fusion"}, "[fusion-api:Fusion:9] def GetCurrentComp(self) -> Composition: ..."),
        ({}, "Classes (6): CDL, ClipProperties, TimelineItem, Fusion, Timeline, UIManager"),
        ({"limit": 1, "stub": "resolve"}, "Classes (5): CDL\n... (4 more classes; pass --limit to view more)"),
        ({"stub": "fusion"}, "Classes (1): Fusion\nSections (2): Blur, Color"),
        ({"class": "cdl"}, "[resolve] class outline:\nclass CDL(TypedDict, total=False):\n  NodeIndex: int\n  Slope: str"),
        ({"class": "ClipProperties", "limit": 0}, cut),
        ({"class": "Fusion"}, f"[fusion-api] class outline:\n{fusion}\n  def GetCurrentComp(self) -> Composition: ..."),
        ({"class": "Fusion", "stub": "resolve"}, "[resolve] class outline:\nclass Fusion: ..."),
        ({"class": "line"}, "error: Class not found: line"),
    )
    check_new(STUBS, cases)


def packed(s, name, method, old=b"", new=b""):
    with zipfile.ZipFile(s.path(name), "w", method) as archive:
        archive.writestr("resources/api/fusion_api.pyi", FUSION_API)
        archive.writestr("resources/api/ui_api.pyi", UI)
    with open(s.path(name), "rb") as fh:
        return s.write(name, b"program " + (fh.read().replace(old, new) if old else fh.read()) + b" signature")


def test_api_reads_stubs_inside_resolve_mcp():
    with Serval() as s:
        folder, missing = fixture(s, {"DaVinciResolveScript.pyi": RESOLVE}), s.path("missing")
        for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            mcp = packed(s, "mcp", method)
            window, outline = "[ui:UIManager:2] def FindWindow>", "[fusion-api] class outline:\n>"
            check(s, [({"mcp": mcp, "query": "findwindow"}, window), ({"mcp": mcp, "class": "Fusion"}, outline)])
        data = zlib.compress(UI.encode())[2:-4]
        damaged = packed(s, "damaged", zipfile.ZIP_DEFLATED, data, bytes(len(data)))
        broken = packed(s, "broken", zipfile.ZIP_STORED, b"PK\5\6", b"PK\0\0")
        why = f"{broken}: not a Zip file: {broken!r}"
        note = f"(skipped unreadable stubs: fusion-api: {why}; ui: {why})"
        empty = packed(s, "empty", zipfile.ZIP_STORED, b"resources", b"elsewhere")
        export = "[resolve:TimelineItem:21] def ExportFrame(self, offset: int) -> dict: ..."
        place = f"error: No DaVinci Resolve API stub files found (searched SERVAL_API_DIR {folder}"
        cases = (
            ({"mcp": damaged, "stub": "ui"}, f"error: ui: {damaged}: Error -3 while decompressing data>"),
            ({"mcp": empty, "query": "exportframe"}, export),
            ({"mcp": broken, "query": "exportframe"}, f"{export}\n{note}"),
            ({"mcp": broken, "class": "UIManager"}, f"error: Class not found: UIManager {note}"),
            ({"mcp": broken, "query": "x", "stub": "ui"}, f"error: ui: {why}"),
            ({"mcp": broken, "query": "exportframe", "stub": "resolve"}, export),
            ({"mcp": missing, "stub": "ui"}, f"{place} and SERVAL_RESOLVE_MCP {missing})."),
            ({"stub": "ui"}, f"{place})."),
        )
        check(s, cases)


def test_api_docs_and_changelog():
    dctl = "II) Types:\n    Encryption:\nV) DCTL:\n  1. Adding a File:\n  2. Used (a)\n    i) Part:"
    tips = " | ".join(f"Tool {n} > Tips" for n in range(1, 11))
    cases = (
        ({"doc": "readme"}, "Guide\n  Setup\n    Paths\n  Usage\n  Usage notes"),
        ({"doc": "readme", "section": "Guide > Usage"}, "## Usage\nUsage body."),
        ({"doc": "readme", "section": "path"}, "### Paths\nPaths body."),
        ({"doc": "readme", "section": "Setup"}, SETUP),
        ({"doc": "readme", "section": "usa"}, 'error: Section "usa" matches 2 headings: Guide > Usage | Guide > Usage notes. >'),
        ({"doc": "readme", "section": "nope"}, "error: Section not found: nope"),
        ({"doc": "dctl"}, dctl),
        ({"doc": "dctl", "section": "adding"}, "1. Adding a File:\n---\nBody."),
        ({"doc": "fusion-ref", "section": "tips"}, f'error: Section "tips" matches 12 headings: {tips} | ... (2 more). Pass one>'),
        ({"doc": "fusion-ref", "section": "Tool 1"}, "## Tool 1\n### Tips\nTip 1."),
        ({"changelog": True}, "## 3.10\n- ten\n\n## 3.0.2\n- three\n\n## 2.9\n- two nine"),
        ({"changelog": True, "since": "3.0.2.0"}, "## 3.10\n- ten\n\n## 3.0.2\n- three"),
        ({"changelog": True, "since": "4"}, "error: No changelog entries at or after 4"),
        ({"changelog": True, "since": "x.y"}, "error: Invalid --since version: x.y"),
    )
    check_new(DOCS, cases)


def test_api_and_history_need_no_daemon():
    entries = [{"n": n} for n in range(9)]
    groups = (("", entries[6:]), (".rotating", entries[5:6]), (".1", entries[2:5]), (".3", entries[:2]), (".6", [{"n": -1}]))
    with Serval() as s:
        s.env["SERVAL_API_DIR"] = fixture(s, STUBS)
        for suffix, group in groups:
            s.write(f"audit.jsonl{suffix}", "not json\n" * (suffix == ".1") + "".join(json.dumps(entry) + "\n" for entry in group))
        for prepare in (lambda: None, lambda: s.data("status")):
            s.err("DAEMON_NOT_RUNNING", "daemon", "status")
            prepare()
            p, _ = run_cli(["-p", "api", "findwindow"], s.env)
            assert (p.returncode, p.stdout) == (0, "[ui:UIManager:2] def FindWindow(self, id: str = ...) -> UIWidget: ...\n"), p
            assert s.err("CLI_ERROR", "api", "--class", "Nope")["error"] == "Class not found: Nope"
            for limit, skipped in ((0, 0), (1, 0), (4, 0), (5, 1), (100, 1)):
                data = s.data("audit", "--history", str(limit))
                assert data["entries"] == entries[max(9 - limit, 0) :] and data.get("skippedMalformed", 0) == skipped, data


def test_api_does_not_rely_on_the_daemon_that_runs():
    if sys.platform == "win32":
        return
    unknown = b'{"ok":false,"error":"x","errorDetail":{"code":"UNKNOWN_COMMAND","message":"x","retryable":false}}\n'
    with Serval() as s, socket.socket(socket.AF_UNIX) as server:
        s.env["SERVAL_API_DIR"] = fixture(s, STUBS)
        server.bind(s.env["SERVAL_SOCKET"])
        server.listen()
        for reply in (unknown, b"garbage\n", b"", None):
            threading.Thread(target=lambda: reply is None or server.accept()[0].sendall(reply)).start()
            p, _ = run_cli(["api", "--stub", "ui"], s.env)
            assert p.stdout == "Classes (1): UIManager\n", (reply, p)
        for name in ("Changed", "Again"):
            s.write("stubs/ui_api.pyi", f"class {name}: ...\n")
            assert ask(s, stub="ui") == f"Classes (1): {name}"


def test_a_program_in_the_working_directory_is_not_taken_for_resolve():
    """The install path of another platform is a relative one here, such as C:\\Program Files on macOS."""
    assert all(map(os.path.isabs, api_docs._MCP_PROGRAMS))
    if sys.platform == "win32":
        return
    planted = r"C:\Program Files/Blackmagic Design/DaVinci Resolve/ResolvePython\ResolvePython.exe"
    with Serval() as s:
        del s.env["SERVAL_PYTHON"]
        os.chmod(s.write(planted, "#!/bin/sh\n"), 0o700)
        p = subprocess.run([BIN, "doctor", "--no-probe"], capture_output=True, env=s.env, cwd=s.tmp, encoding="utf-8")
        assert json.loads(p.stdout)["data"]["python"]["path"] != planted, p.stdout


def test_audit_log_path():
    with Serval() as s:
        s.env.update(HOME=s.tmp, XDG_STATE_HOME=s.path("state"), LOCALAPPDATA=s.path("state"))
        usual, relative = s.path(os.path.join("state", "serval", "audit.jsonl")), os.path.abspath("a.jsonl")
        for value, expected in (("~/a.jsonl", s.path("a.jsonl")), ("a.jsonl", relative), ("off", None), ("  ", None), (None, usual)):
            env = {name: text for name, text in {**s.env, "SERVAL_AUDIT_LOG": value}.items() if text is not None}
            found = json.loads(run_cli(["doctor", "--no-probe"], env)[0].stdout)["data"]["auditLog"]
            assert found == expected, (value, found)
