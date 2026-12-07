"""Conservative, process-local thread resolution for compression jobs."""
from __future__ import annotations

import os


def resolve_threads(requested=0, cpu_count=None) -> dict:
    """Resolve one job without persisting hardware-derived values."""
    try:
        requested = int(requested or 0)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("线程数必须是整数") from exc
    if requested < 0:
        raise ValueError("线程数不能为负数")
    if requested > 0:
        return {"requestedThreads": requested, "resolvedThreads": requested,
                "threadPolicy": "manual-v1"}
    try:
        cores = int((cpu_count or os.cpu_count)())
    except Exception:  # hardware discovery must never select unlimited threads
        cores = 0
    if cores < 1:
        return {"requestedThreads": 0, "resolvedThreads": 2,
                "threadPolicy": "auto-fallback-v1"}
    reserve = 1 if cores <= 4 else 2
    resolved = max(1, min(cores - reserve, 8))
    return {"requestedThreads": 0, "resolvedThreads": resolved,
            "threadPolicy": "auto-v1"}
