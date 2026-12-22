import functools
import json
import math
import re

import resolve_core
from bridge import NAMES, read
from errors import bad
from media_pool import MediaPoolIndex
from resolve_core import abs_path, safe, whole

_DECLARED = re.compile(r'(\w+)([:?])([\w/]+)(?:=("[^"]*"|[^\s|]+))?((?:\|\w+)*)')
_TYPES = {"int": (int,), "number": (int, float), "bool": (bool,), "str": (str,), "dict": (dict,), "list": (list,)}


class Open:
    """What was looked up in Resolve, for the next ops of a batch to use."""

    def __init__(self, project=None, current=None, name=None):
        self.project, self.current = project, current  # the current timeline, and its name
        self.timelines = {} if current is None else {name: current}  # by name
        self.clip_names = {}  # see resolve_core.select
        self.media_index = None


class Step(dict):
    """The parameters, without the null ones: null means omitted. `dry` asks for a preview that changes nothing."""

    def __init__(self, resolve, params=(), dry=False, known=None):
        super().__init__((key, val) for key, val in dict(params).items() if val is not None)
        self.nulls = dict(params).keys() - self.keys()
        self.resolve, self.dry, self.open = resolve, dry, known or Open()

    @property
    def project(self):
        if self.open.project is None:
            self.open.project = resolve_core.get_project(self.resolve)
        return self.open.project

    @functools.cached_property
    def pool(self):
        return self.project.GetMediaPool()

    @property
    def media_index(self):
        if self.open.media_index is None:
            self.open.media_index = MediaPoolIndex(self.pool)
        return self.open.media_index

    @functools.cached_property
    def timeline(self):
        return resolve_core.get_timeline(self, self.get("timeline"))

    @functools.cached_property
    def targets(self):
        return resolve_core.select(self.timeline, self.get("target"), self.open.clip_names)

    def planned(self, items=None):
        out = {"dryRun": True, "op": self["op"], "wouldExecute": True}
        if items is None:
            return out
        return out | {"wouldAffectCount": len(items), "targets": read(items[:25], NAMES)}


def read_params(op, params, declared):
    """Checks `params` against `declared`, fills in the defaults and returns the renames it made, as `alias->name`.

    `declared` lists `name:kind` for a required parameter and `name?kind` for an optional one, then maybe `=default` and any `|alias`.
    The kinds are text (not blank), path (text, made absolute), str, int, number, bool, dict and list (not empty), any, or a choice
    like `int/str`. An optional int or number may also be a numeric string, and is converted; an empty optional dict or list is omitted."""
    renames, checks = _declaration(declared)
    renamed = []
    for name, alias in renames:
        if name not in params and alias in params:
            params[name] = params.pop(alias)
            renamed.append(f"{alias}->{name}")
    for name, required, kinds, default in checks:
        val = params.get(name)
        if val is None or (not required and val in ({}, []) and kinds in (["dict"], ["list"])):
            if required:
                raise bad(f"Missing required parameter {name!r}", f"Provide parameter {name!r}.")
            params.pop(name, None)
            if default is not None:
                params[name] = default
        elif kinds != ["any"]:
            params[name] = _checked(op, name, val, required, kinds)
    return renamed


def read_entries(s, name, declared):
    """The objects in the list `name`, each checked like the parameters of an op."""
    for i, entry in enumerate(s[name]):
        if not isinstance(entry, dict):
            raise bad(f"{s['op']} {name}[{i}] must be a JSON object")
        read_params(s["op"], entry, declared)
    return s[name]


@functools.lru_cache(maxsize=None)
def _declaration(text):
    renames, checks = [], []
    for name, mark, kinds, default, aliases in _DECLARED.findall(text):
        renames += [(name, alias) for alias in aliases.split("|")[1:]]
        checks.append((name, mark == ":", kinds.split("/"), json.loads(default) if default else None))
    return renames, sorted(checks, key=lambda check: (not check[1], check[2] != ["bool"]))


def declared_names(declared):
    return [found[0] for found in _DECLARED.findall(declared)]


def _checked(op, name, val, required, kinds):
    if kinds in (["text"], ["path"]):
        if not isinstance(val, str) or not val.strip():
            raise bad(f"Parameter {name!r} must be a non-empty string", f"Provide a non-empty string for {name!r}.")
        return abs_path(val) if kinds == ["path"] else val
    numeric = "int" in kinds or "number" in kinds
    if numeric and not required and "str" not in kinds:
        number = safe(lambda: whole(val) if kinds == ["int"] else float(val))
        if safe(lambda: math.isfinite(number)):
            return number
        raise bad(f"Parameter {name!r} must be {'an integer' if kinds == ['int'] else 'a number'}, got {val!r}")
    if numeric and isinstance(val, bool):
        raise bad(f"Parameter {name!r} must be numeric, not bool")
    if not isinstance(val, tuple(t for kind in kinds for t in _TYPES[kind])):
        fix = f"Pass JSON true or false for {name!r}." if kinds == ["bool"] and not required else None
        raise bad(f"Parameter {name!r} has invalid type {type(val).__name__}", fix)
    if numeric and not isinstance(val, str) and not safe(lambda: math.isfinite(val)):
        raise bad(f"Parameter {name!r} must be a finite number, got {val!r}")
    if kinds in (["dict"], ["list"]) and not val:
        raise bad(f"{op} requires non-empty {name!r} {kinds[0]}")
    return val
