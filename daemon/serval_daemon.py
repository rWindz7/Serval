#!/usr/bin/env python3
"""Runs serval_server.py. It is a module because Python compiles the script that it is started with anew every time."""
import os
import sys
from importlib.machinery import PathFinder
from types import SimpleNamespace

_DIR = os.path.dirname(os.path.abspath(__file__))


def _find_own(name, path=None, _target=None):
    return PathFinder.find_spec(name, [_DIR]) if path is None else None


# The daemon's files come before all others: a script may put a folder with a module of the same name on sys.path.
sys.meta_path.insert(0, SimpleNamespace(find_spec=_find_own))

if __name__ == "__main__":
    from serval_files import load
    load("serval_server").main()
