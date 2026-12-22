"""Many values from Resolve for the price of one call.

Every remote call waits for Resolve's main thread, and `obj.Method()` makes two. `read` takes all the calls as a tree and, where it
can, lets one Lua script inside Resolve make them. Elsewhere it makes the same calls one by one.

    read(tl, {"name": "GetName", "v1": ("GetItemListInTrack", "video", 1, {"id": "GetUniqueId", "clip": SELF})})
    -> {"name": "Cut 1", "v1": [{"id": "0a1b", "clip": <TimelineItem>}, ...]}

A step is a method name, or a tuple of it, its arguments and what to read from the result: a tree for an object or for each object of
a list, `Rows` for some of them, `Numbered` for things that have only a number, or a set of the keys to keep from a dict. A tree may
contain itself. A method that is missing or fails reads as None. The keys of a dict are strings. Lua has one number type, so from the
script 24.0 comes back as 24.
"""
import json
import os
import sys
from collections import namedtuple

from errors import lost

SELF = object()  # the step that keeps the object itself
INDEX = object()  # as an argument in the tree of `Numbered`: the number
ALL = range(sys.maxsize)
NAMES = {"id": "GetUniqueId", "name": "GetName"}
# `only` lists positions from 0, as a range or a list; those that do not exist are left out.
Rows = namedtuple("Rows", "tree only", defaults=[ALL])  # the tree for the objects at these positions of a list
Numbered = namedtuple("Numbered", "tree only", defaults=[ALL])  # the tree on the same object, for each number from 1 to the result

_FAIL_ONLY_WHEN_LOST = {
    "GetClipList", "GetCurrentProject", "GetCurrentTimeline", "GetItemListInTrack", "GetProjectManager", "GetRootFolder",
    "GetSubFolderList", "GetTimelineByIndex", "GetTimelineCount", "GetTrackCount",
}
_WORTH_IT = 10  # with fewer calls than this, single ones are as fast as a script, and faster on a busy machine

_LUA = r"""
local LIST = 4194304
local objs, read, enc = {}
local escapes = {['"'] = '\\"', ['\\'] = '\\\\'}
local function str(s)
  return '"' .. s:gsub('[%c"\\]', function(c) return escapes[c] or ("\\u%04x"):format(c:byte()) end) .. '"'
end
function enc(v)
  local kind, out = type(v), {}
  if kind == "string" then return str(v) end
  if kind == "boolean" then return tostring(v) end
  if kind == "number" and v == v and math.abs(v) ~= math.huge then return (v % 1 == 0 and "%.0f" or "%.17g"):format(v) end
  if kind ~= "table" then return "null" end
  if v.__flags == LIST then
    for i, x in ipairs(v) do out[i] = enc(x) end
    return "[" .. table.concat(out, ",") .. "]"
  end
  for k, x in pairs(v) do out[#out + 1] = str(tostring(k)) .. ":" .. enc(x) end
  return "{" .. table.concat(out, ",") .. "}"
end
local function step(o, s, number)
  if not s.m then objs[#objs + 1] = o return '{"@":' .. #objs .. '}' end
  if s.f == nil then local ok, f = pcall(function() return o[s.m] end) s.f = ok and f or false end
  if s.at then s.a[s.at] = number end
  local out = {}
  if s.each then
    for _, k in ipairs(s.each) do
      local ok, v = pcall(s.f, o, k)
      if ok then out[k] = v end
    end
    return enc(out)
  end
  local ok, v = pcall(s.f, o, unpack(s.a or {}))
  if not ok or v == nil then return "null" end
  if s.keep and type(v) == "table" then
    for _, k in ipairs(s.keep) do out[k] = v[k] end
    return enc(out)
  end
  if not s.sub then return enc(v) end
  if type(v) ~= "table" and not s.numbered then return read(v, s.sub) end
  local count = s.numbered and v or #v
  local function add(at)
    if at <= count then out[#out + 1] = s.numbered and read(o, s.sub, at) or read(v[at], s.sub) end
  end
  if s.only then
    for _, at in ipairs(s.only) do add(at) end
  else
    for at = s.first or 1, math.min(s.last or count, count) do add(at) end
  end
  return "[" .. table.concat(out, ",") .. "]"
end
function read(o, n, number)
  if o == nil then return "null" end
  local out = {}
  for i, s in ipairs(args.trees[n]) do out[i] = str(s.k) .. ":" .. step(o, s, number) end
  return "{" .. table.concat(out, ",") .. "}"
end
local out = {}
for i, o in ipairs(args.roots) do out[i] = read(o, 1) end
rets.json, rets.objs = "[" .. table.concat(out, ",") .. "]", objs
"""

_execute = None  # Fusion.DoAction of the connected Resolve, when it can run the script


def connect(resolve):
    """Allow the script only where it was tested; SERVAL_LUA=1 allows it anywhere and SERVAL_LUA=0 nowhere."""
    global _execute
    _execute = None
    allowed = os.environ.get("SERVAL_LUA")
    try:
        version = resolve.GetVersionString()
        if allowed == "1" or (allowed != "0" and sys.platform == "darwin" and version.startswith("21.2.")):
            _execute = resolve.Fusion().DoAction
            if _run_script([resolve], {"version": "GetVersionString"}) != [{"version": version}]:
                raise ValueError("it does not read what a call returns")
    except Exception as exc:
        _execute = None
        print(f"Cannot read with a script inside Resolve, so every value takes a call: {exc!r}", file=sys.stderr)


def read(obj, tree):
    """What `tree` names, as a dict; for a list of objects, a list of them."""
    if type(obj) not in (list, tuple):  # With an object of Resolve, isinstance makes a remote call per class.
        return read([obj], tree)[0]
    if _execute and len(obj) * _calls(tree) >= _WORTH_IT:
        try:
            return _run_script(list(obj), tree)
        except Exception as exc:  # The separate calls below find out whether Resolve is still there.
            print(f"A script inside Resolve failed: {exc!r}", file=sys.stderr)
    return [_walk(o, tree) for o in obj]


def _run_script(roots, tree):
    reply = _execute("Execute", {"cmd": _LUA, "roots": roots, "trees": _plan(tree)})
    objs = values(reply.get("objs"))
    return json.loads(reply["json"], object_hook=(lambda d: objs[d["@"] - 1] if "@" in d else d) if objs else None)


def _parts(step):
    """A step as its method, the arguments, the keys to keep, and the tree to go on with, for which positions, and if for numbers."""
    name, *args = (step,) if isinstance(step, str) else step
    want = args.pop() if args and isinstance(args[-1], (dict, set, Rows, Numbered)) else None
    if want is None or isinstance(want, set):
        return name, args, want, None, ALL, False
    return (name, args, None, *(want if isinstance(want, tuple) else (want, ALL)), isinstance(want, Numbered))


def _calls(tree):
    """How many calls the tree stands for. What a list holds is not known before, so it counts as enough for a script."""
    count = 0
    for step in tree.values():
        if step is not SELF:
            name, _, _, sub, only, numbered = _parts(step)
            is_list = numbered or "List" in name or "Clips" in name or "Items" in name
            if sub is not None and is_list and isinstance(only, range):
                return _WORTH_IT
            count += 1 if sub is None else 1 + _calls(sub) * (len(only) if is_list else 1)
    return count


def values(items):
    """Resolve returns some lists as a dict numbered from 1, and an empty one as None."""
    return list(items.values()) if isinstance(items, dict) else list(items or ())


def _plan(tree):
    """The tree as numbered lists of steps, which Lua can follow even when the tree contains itself."""
    plan, numbers = [], {}

    def add(node):
        if id(node) in numbers:
            return numbers[id(node)]
        steps = []
        plan.append(steps)
        numbers[id(node)] = len(plan)
        for key, step in node.items():
            entry = {"k": key}
            steps.append(entry)
            if step is SELF:
                continue
            entry["m"], args, keep, sub, only, entry["numbered"] = _parts(step)
            if INDEX in args:
                entry["at"] = args.index(INDEX) + 1
            if args:
                entry["a"] = [0 if arg is INDEX else arg for arg in args]
            if keep:
                # A single property takes 35 µs, all 263 of them 500.
                entry["each" if entry["m"] == "GetClipProperty" else "keep"] = list(keep)
            if not isinstance(only, range):
                entry["only"] = [at + 1 for at in only]
            elif only != ALL:
                entry["first"], entry["last"] = only.start + 1, only.stop
            if sub is not None:
                entry["sub"] = add(sub)
        return numbers[id(node)]

    add(tree)
    return plan


def _walk(obj, tree, number=None):
    if obj is None:
        return None
    row = {}
    for key, step in tree.items():
        if step is SELF:
            row[key] = obj
            continue
        name, args, keep, sub, only, numbered = _parts(step)
        try:
            val = getattr(obj, name)(*(number if arg is INDEX else arg for arg in args))
        except Exception as exc:
            if name in _FAIL_ONLY_WHEN_LOST:
                raise lost(f"{name} raised {type(exc).__name__}: {exc}") from exc
            val = None
        if keep:
            val = {k: val[k] for k in keep if val.get(k) is not None} if type(val) is dict else None
        elif sub is None and type(val) is dict:
            val = {str(int(k) if isinstance(k, float) and k.is_integer() else k): v for k, v in val.items()}
        elif sub is not None and (numbered and val is not None or type(val) in (list, tuple, dict)):
            items = range(1, int(val) + 1) if numbered else values(val)
            items = items[only.start:only.stop] if isinstance(only, range) else [items[at] for at in only if at < len(items)]
            val = [_walk(obj, sub, item) if numbered else _walk(item, sub) for item in items]
        elif sub is not None:
            val = _walk(val, sub)
        row[key] = val
    return row
