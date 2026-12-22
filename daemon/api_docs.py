import functools
import os
import re
import sys
import zipimport

from errors import ServalError
from serval_files import RESOLVE_FOLDER

_DOCS = {"readme": "Scripting/README.md", "dctl": "DaVinciCTL/README.txt", "fusion-ref": "Fusion/FusionToolReference.md"}
# The file of each stub, the developer folders it may be in, and whether ResolveMCP has a copy.
_STUBS = {
    "resolve": ("DaVinciResolveScript.pyi", ("Scripting",), False),
    "fusion-api": ("fusion_api.pyi", ("Fusion", "Scripting"), True),
    "ui": ("ui_api.pyi", ("Scripting", "Fusion"), True),
    "fusion": ("FusionTools.md", ("Fusion",), False),
}
_WINDOWS_APP = os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), "Blackmagic Design", "DaVinci Resolve")
_MCP_PROGRAMS = {
    "darwin": ["/Applications/DaVinci Resolve/DaVinci Resolve.app/Contents/Applications/ResolveMCP"],
    "win32": [os.path.join(_WINDOWS_APP, "ResolveMCP.exe"), os.path.join(_WINDOWS_APP, "ResolveMCP", "ResolveMCP.exe")],
}.get(sys.platform, ["/opt/resolve/bin/ResolveMCP"])
_NAME = re.compile(r"(?:class +(?=\w+ *(?:[(:]|$))|(?=\w+ *= *TypedDict\())([A-Za-z_]\w*)|\s*def ([^(]*)", re.A)
_TYPED_DICT = re.compile(r"(class +)?[A-Za-z_]\w* *(?(1)\(TypedDict|= *TypedDict\()", re.A)
_HEADING = re.compile(r"^[^\S\n]*```(?s:.*?)(?:^[^\S\n]*```|\Z)|^(?P<mark>#+) (?P<title>.*\S)", re.M)
_UNDERLINED = re.compile(r"^(?P<title>[^\S\n]*(?:(?P<mark>[IVX]+|[0-9]+)[).])?.*[^-=\s].*)\n[-=]{3,}[^\S\n]*$", re.M)


def api(s):
    return (_doc(s) if s.get("doc") else _changelog(s) if s.get("changelog") else _stubs(s)) + "\n"


def _fail(message):
    raise ServalError(message, "CLI_ERROR")


def _find(s, folders, file):
    folders = [s["apiDir"]] if s.get("apiDir") else [os.path.join(RESOLVE_FOLDER, "Developer", folder) for folder in folders]
    return next(filter(os.path.exists, (os.path.join(folder, file) for folder in folders)), None)


def _read(path, entry=None):
    try:
        if entry:
            getattr(zipimport, "_zip_directory_cache", {}).pop(path, None)  # The archive may be another one now.
            data = zipimport.zipimporter(path).get_data(entry)  # Importing zipfile would take longer than a search.
        else:
            with open(path, "rb") as fh:
                data = fh.read()
        return data.decode().replace("\r\n", "\n")
    except Exception as exc:
        return "" if entry and getattr(exc, "errno", None) == 0 else _fail(f"{path}: {exc}")


def _load(s, label):
    file, folders, is_packed = _STUBS[label]
    path, entry = _find(s, folders, file), None
    if not path and is_packed:
        programs = [s.get("mcp", "")] if s.get("mcp") or s.get("apiDir") else _MCP_PROGRAMS
        path, entry = next(filter(os.path.exists, programs), None), "resources/api/" + file
    if not path:
        return []
    stat = os.stat(path)
    return _units(path, entry, stat.st_size, stat.st_mtime_ns)


@functools.lru_cache(maxsize=len(_STUBS))
def _units(path, entry, _size, _mtime):
    """[line number, class or section, text] of each line of code with its docstrings, and of each other line of text."""
    is_code = not path.endswith(".md")
    units, owner, quote, has_code = [], "", None, False
    for number, line in enumerate(_read(path, entry).split("\n"), 1):
        bare = line.strip()
        in_doc = quote or is_code and bare[:3] in ('"""', "'''")
        if in_doc:
            mark = quote or bare[:3]
            quote = None if mark in bare[0 if quote else 3 :] else mark
        elif is_code and line[:1] not in ("", " ", "\t", "#", "@"):
            owner = (_NAME.match(line) or ("", ""))[1] or ""
        elif not is_code and line[:1] == "#":
            owner = line.lstrip("# ").strip()
        if bare and in_doc and has_code:
            units[-1][2] += "\n" + bare
        elif bare:
            units.append([number, owner, line])
            has_code = not in_doc
    return units


def _stubs(s):
    tokens, wanted, chosen = s.get("query", "").lower().split(), s.get("class"), s.get("stub", "all").replace("all", "")
    stubs, skipped = {}, []
    for label in _STUBS:
        if label.startswith(chosen) and (tokens or label != "fusion" or wanted is None and chosen == "fusion"):
            try:
                stubs[label] = _load(s, label)
            except ServalError as exc:
                skipped.append(f"{label}: {exc}")
    stubs = {label: units for label, units in stubs.items() if units}
    if not stubs:
        given = [f"{name} {s[key]}" for name, key in (("SERVAL_API_DIR", "apiDir"), ("SERVAL_RESOLVE_MCP", "mcp")) if s.get(key)]
        places = " and ".join(given) or "the folders of DaVinci Resolve"
        _fail("; ".join(skipped) or f"No DaVinci Resolve API stub files found (searched {places}).")
    note = f"(skipped unreadable stubs: {'; '.join(skipped)})" if skipped else ""
    lines = _search(s, tokens, stubs) if tokens else _names(s, stubs) if wanted is None else _outline(s, stubs)
    if not lines:
        _fail(f"Class not found: {wanted}{note and ' ' + note}")
    return "\n".join([*lines, note] if note else lines)


def _search(s, tokens, stubs):
    wanted, limit, hits = s.get("class", "").lower(), s.get("limit", 30), []
    is_class = wanted and any(owner.lower() == wanted for label in stubs if label != "fusion" for _, owner, _ in stubs[label])
    rarest = max(tokens, key=len)
    for label, units in stubs.items():
        for i in [i for i, (_, owner, text) in enumerate(units) if rarest in text.lower() or rarest in owner.lower()]:
            owner, lines = units[i][1].lower(), units[i][2].lower().split("\n")
            missing = [token for token in tokens if token not in lines[0] and token not in owner]
            matching = [n for n, line in enumerate(lines) if any(map(line.count, tokens)) and all(map(line.count, missing))]
            if matching and (owner == wanted if is_class and label != "fusion" else wanted in owner):
                found = _NAME.match(units[i][2])
                hits.append((found[found.lastindex].lower() not in tokens if found else 2, label, i, matching[0]))
    hits.sort(key=lambda hit: hit[0])
    shown = [_show(label, stubs[label], i, line) for _, label, i, line in hits[:limit]]
    if shown and len(hits) > len(shown):
        shown.append(f"... ({len(hits) - len(shown)} more matches; pass --limit or --class to narrow)")
    return shown or [f"... ({len(hits)} matches; pass --limit N to view)" if hits else f'No matches for "{s["query"]}".']


def _show(label, units, i, line):
    number, owner, text = units[i]
    code, *docs = map(str.strip, text.split("\n"))
    shown = [f"[{label}:{owner}:{number}] {code}"]
    shown += docs[max(line - 1, 0) :][:1]
    if _TYPED_DICT.match(text):
        shown.append("keys: " + ", ".join(member.split(":")[0].strip(" '\"") for member in _members(units, i)))
    return "\n  ".join(shown)


def _cut(items, limit, noun):
    more = [] if limit is None or len(items) <= limit else [f"... ({len(items) - limit} more {noun}; pass --limit to view more)"]
    return items[:limit], more


def _names(s, stubs):
    classes = list(dict.fromkeys(owner for label in stubs if label != "fusion" for _, owner, _ in stubs[label] if owner))
    sections = [owner for _, owner, line in stubs.get("fusion", ()) if line[0] == "#" and owner]
    lines = []
    for noun, names in (("classes", classes), ("sections", sections)):
        if names or noun == "classes" and not sections:
            shown, more = _cut(names, s.get("limit"), noun)
            lines += [f"{noun.capitalize()} ({len(names)}): {', '.join(shown)}", *more]
    return lines


def _outline(s, stubs):
    found = []
    for label, units in stubs.items():
        starts = [i for i, unit in enumerate(units) if unit[1] and unit[1].lower() == s["class"].lower()]
        found += [(f"[{label}] class outline:", units[i][2].split("\n")[0], _members(units, i)) for i in starts[:1]]
    if found:
        title, code, members = max(found, key=lambda outline: bool(outline[2]))
        shown, more = _cut(members, s.get("limit"), "members")
        return [title, code, *shown, *more]


def _members(units, start):
    members, decorator, is_plain = [], "", units[start][2].startswith("class ")
    for _, _, text in units[start + 1 :]:
        if text[0] not in " \t":
            break
        line, doc, *_ = map(str.strip, (text + "\n").split("\n"))
        if line[0] == "@" and is_plain:
            decorator = line + " "
        elif line[0] != "#":
            if is_plain and line.startswith("def "):
                members.append(f"  {decorator}{line}")
            elif ":" in line and is_plain != (line[0] in "'\""):
                doc = doc[3:].removesuffix(doc[:3]).strip()
                members.append(f"  {line}  # {doc}" if doc else f"  {line}")
            decorator = ""
    return members


def _sections(s, doc):
    """[level, title, title with that of its parent, text] of each heading of a doc."""
    folder, file = doc.split("/")
    path = _find(s, (folder,), file) or _fail(f"Developer doc not found: {doc}")
    text, is_markdown, sections = _read(path), doc.endswith(".md"), []
    for match in (_HEADING if is_markdown else _UNDERLINED).finditer(text):
        if match["title"]:
            title, mark = match["title"].strip(), match["mark"] or ""
            level = len(mark) if is_markdown else 3 if not mark else 2 if mark.isdigit() else 1
            parent = next((f"{above[1]} > " for above in reversed(sections) if above[0] < level), "")
            sections.append([level, title, parent + title, match.start()])
    for i, section in enumerate(sections):
        section[3] = text[section[3] : next((below[3] for below in sections[i + 1 :] if below[0] <= section[0]), None)].rstrip()
    return sections


def _doc(s):
    wanted, sections = s.get("section"), _sections(s, _DOCS[s["doc"]])
    if wanted is None:
        base = min((section[0] for section in sections), default=1)
        return "\n".join("  " * (level - base) + title for level, title, *_ in sections)
    found = [section for section in sections if wanted in section[1:3]]
    found = found or [section for section in sections if wanted.lower() in section[1].lower()]
    if len(found) == 1:
        return found[0][3]
    if not found:
        _fail(f"Section not found: {wanted}")
    listed = [section[2] for section in found[:10]] + [f"... ({len(found) - 10} more)"] * (len(found) > 10)
    advice = "Pass one of them in full; if it repeats, read its parent section."
    _fail(f'Section "{wanted}" matches {len(found)} headings: {" | ".join(listed)}. {advice}')


def _version(text):
    if re.fullmatch(r"\+?[0-9]+(\.\+?[0-9]+)*", text):
        return [int(number) for number in re.sub(r"(\.\+?0+)*$", "", text).split(".")]


def _changelog(s):
    since, sections = s.get("since", "0"), _sections(s, "Scripting/CHANGELOG.md")
    floor = _version(since) or _fail(f"Invalid --since version: {since}")
    versions = [(_version(title), text) for level, title, _, text in sections if level == 2 and (_version(title) or []) >= floor]
    if not versions:
        _fail(f"No changelog entries at or after {since}" if "since" in s else "No version sections found in CHANGELOG.md")
    return "\n\n".join(text for _, text in sorted(versions, key=lambda entry: entry[0], reverse=True))
