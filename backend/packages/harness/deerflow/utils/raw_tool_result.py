"""Metadata contract for exact tool results saved as files for scripts.

``RawToolResultMiddleware`` writes the record and the tool-result projection,
the artifact registry and blob recovery read it. This is a leaf module so that
all of them can share one validated reader without an import cycle.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

# Checkpointed record owned by the framework. The Gateway strips copies sent by
# clients, and ToolErrorHandlingMiddleware strips copies returned by tools.
RAW_TOOL_RESULT_KEY = "deerflow_raw_tool_result"
RAW_TOOL_RESULT_VERSION = 1

# One storage directory below outputs and one file name, neither of them a dot segment.
_PATH_RE = re.compile(r"/mnt/user-data/outputs/(?!\.{1,2}/)[^/]+/(?!\.{1,2}$)[^/]+")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_FORMATS = frozenset({"json", "text"})


def read_raw_tool_result(message: object) -> dict[str, Any] | None:
    """Return the validated record of *message*, or ``None``.

    Checkpoints are untrusted input, so a malformed record reads as absent.
    """
    kwargs = getattr(message, "additional_kwargs", None)
    record = kwargs.get(RAW_TOOL_RESULT_KEY) if isinstance(kwargs, Mapping) else None
    if not isinstance(record, Mapping) or record.get("version") != RAW_TOOL_RESULT_VERSION:
        return None
    if record.get("status") == "unavailable":
        reason = record.get("reason")
        return {"status": "unavailable", "reason": reason} if isinstance(reason, str) and reason else None
    path, result_format, size, sha256 = (record.get(key) for key in ("path", "format", "bytes", "sha256"))
    if record.get("status") != "available" or not isinstance(path, str) or not _PATH_RE.fullmatch(path) or not isinstance(result_format, str) or result_format not in _FORMATS:
        return None
    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
        return None
    return {"status": "available", "path": path, "format": result_format, "bytes": size, "sha256": sha256}


def raw_tool_result_reference(message: object) -> dict[str, Any] | None:
    """Return the model-visible reference to the saved result, or ``None``."""
    record = read_raw_tool_result(message)
    if record is None:
        return None
    if record["status"] == "unavailable":
        return {
            "status": "unavailable",
            "reason": record["reason"],
            "note": "No exact copy of this result exists. Do not retype the data into a file for a script; report the reason instead.",
        }
    return {**record, "note": "Exact tool result, independent of any shortening of the visible content. Pass this path to scripts instead of copying the data."}
