#!/usr/bin/env python3
"""End-to-end tests for Serval: the real CLI binary talks to a real daemon driving the mock Resolve in tests/mock_resolve.py.

Run all scenarios with `python3 tests/test_serval.py`, or pass name fragments to run a subset.
"""

from __future__ import annotations

import os
import sys

import test_cli_surface
import test_runtime
import test_wire
import test_workflows
from serval_harness import BIN


def main():
    assert os.path.isfile(BIN), f"Binary not built: {BIN}"
    tests = [
        f
        for module in (test_runtime, test_wire, test_workflows, test_cli_surface)
        for name, f in vars(module).items()
        if name.startswith("test_")
    ]
    for test in tests:
        if not sys.argv[1:] or any(arg in test.__name__ for arg in sys.argv[1:]):
            test()
            print(f"[PASS] {test.__name__}")
    print("\nALL SERVAL E2E + CONFORM GUARDRAIL TESTS PASSED.")


if __name__ == "__main__":
    main()
