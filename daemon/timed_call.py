from __future__ import annotations

import concurrent.futures
import threading
from typing import Any, Callable


def call_with_timeout(fn: Callable[[], Any], timeout: float) -> "concurrent.futures.Future[Any]":
    future: "concurrent.futures.Future[Any]" = concurrent.futures.Future()

    def run() -> None:
        try:
            future.set_result(fn())
        except BaseException as exc:
            future.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    concurrent.futures.wait([future], timeout=timeout)
    return future
