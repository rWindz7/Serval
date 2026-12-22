class ServalError(RuntimeError):
    """`need` says what the project lacks, for a dry run whose earlier ops may provide it: a key of batch_preview._NEEDS, or a tuple
    of it, the target and the name. `preview` is what a dry run reports when the op certainly depends on an earlier one."""

    def __init__(self, message, code="OP_ERROR", fix=None, retryable=False, details=None, need=None, preview=None):
        super().__init__(message)
        self.code, self.fix, self.retryable, self.details = code, fix, retryable, details
        self.need, self.preview = (need,) if isinstance(need, str) else need, preview

    def to_dict(self):
        out = {"code": self.code, "message": str(self), "retryable": self.retryable}
        return out | {key: val for key, val in (("fix", self.fix), ("details", self.details)) if val}


def bad(message, fix=None, **more):
    return ServalError(message, "INVALID_PARAMS", fix, **more)


def lost(message, details=None):
    fix = "Verify DaVinci Resolve is running and re-run `serval inspect`."
    return ServalError(message, "CONNECTION_LOST", fix, retryable=True, details=details)
