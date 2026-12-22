#!/usr/bin/env python3
from __future__ import annotations

import os
import sys
import traceback
from concurrent.futures import ProcessPoolExecutor

import test_api
import test_cli_surface
import test_color
import test_dry_run
import test_fusion
import test_idle
import test_lifecycle
import test_ops
import test_reads
import test_runtime
import test_wire
import test_workflows
from serval_harness import BIN


def failure(test):
    try:
        test()
    except BaseException:
        return traceback.format_exc()
    return None


def main():
    assert os.path.isfile(BIN), f"Binary not built: {BIN}"
    sys.stdout.reconfigure(errors="backslashreplace")
    wanted = sys.argv[1:]
    tests = [
        f
        for module in (
            test_runtime,
            test_wire,
            test_workflows,
            test_cli_surface,
            test_lifecycle,
            test_idle,
            test_fusion,
            test_color,
            test_dry_run,
            test_ops,
            test_api,
            test_reads,
        )
        for name, f in vars(module).items()
        if name.startswith("test_") and (not wanted or any(arg in name for arg in wanted))
    ]
    if not tests:
        sys.exit(f"No test matches {' '.join(wanted)}")
    failed = []
    with ProcessPoolExecutor(max_workers=min(8, os.cpu_count() or 1)) as pool:
        for test, error in zip(tests, pool.map(failure, tests)):
            print(f"[{'FAIL' if error else 'PASS'}] {test.__name__}", flush=True)
            if error:
                print(error, flush=True)
                failed.append(test.__name__)
    if failed:
        sys.exit(f"{len(failed)} of {len(tests)} tests failed: {', '.join(failed)}")
    print("\nALL SERVAL E2E + CONFORM GUARDRAIL TESTS PASSED.")


if __name__ == "__main__":
    main()
