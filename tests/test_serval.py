#!/usr/bin/env python3
from __future__ import annotations

import os
import sys

import test_cli_surface
import test_color
import test_dry_run
import test_fusion
import test_ops
import test_runtime
import test_wire
import test_workflows
from serval_harness import BIN


def main():
    assert os.path.isfile(BIN), f"Binary not built: {BIN}"
    tests = [
        f
        for module in (test_runtime, test_wire, test_workflows, test_cli_surface, test_fusion, test_color, test_dry_run, test_ops)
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
