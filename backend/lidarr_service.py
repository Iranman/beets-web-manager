"""Lidarr wanted-list status for Find Music (WB-01 T1.2).

The wanted-list client (``fetch_lidarr_wanted``) returns ``(rows, "")`` for
the whole list, or ``(rows read so far, reason)`` when it is not complete
(cancelled returns no rows). Neither the row count nor an empty list says on
its own whether the list is whole: "Lidarr has nothing wanted" and "Lidarr
timed out" can both have zero rows. This status keeps them apart, so a count
is only ever shown for a real, complete answer and never stands in for
"unknown".
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, Optional

LIDARR_NOT_CONFIGURED = "LIDARR_API_KEY not configured"
#: Same window as the Find Music snapshot (ACQ_QUEUE_MAX_AGE).
LIDARR_WANTED_MAX_AGE = 6 * 3600.0


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def _count(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def lidarr_wanted_status(*, error: str, wanted_count: Optional[int], fetched_at: Optional[float],
                         last_good_count: Optional[int] = None, last_good_at: Optional[float] = None,
                         now: Optional[float] = None,
                         max_age: float = LIDARR_WANTED_MAX_AGE) -> Dict[str, Any]:
    """The Lidarr side of the Find Music list as JSON.

    ``error``/``wanted_count``/``fetched_at``: the latest fetch (its fixed
    reason or "", ``len(rows)``, and when it ran). ``last_good_*``: the most
    recent successful fetch, when the caller kept one; an unavailable status
    carries it as ``last_good`` with its age so the UI can label old rows.

    ``state``:
      * ``available``      -- fetched, not older than ``max_age``; ``wanted_count`` is exact (0 is a real 0)
      * ``stale``          -- fetched successfully, but longer ago than ``max_age``
      * ``unavailable``    -- the fetch failed (timeout, down, auth, rate limit, bad data, cancelled);
                              ``wanted_count`` is None, ``error`` says why, ``retryable`` is True
      * ``not_configured`` -- no API key; ``wanted_count`` is None
    """
    now = time.time() if now is None else now
    error = str(error or "").strip()
    fetched_at = _epoch(fetched_at)
    age = int(max(0.0, now - fetched_at)) if fetched_at else None
    out: Dict[str, Any] = {"state": "available", "wanted_count": None, "error": None,
                           "fetched_at": fetched_at, "age_seconds": age, "retryable": False,
                           "last_good": None}
    if error == LIDARR_NOT_CONFIGURED:
        out.update(state="not_configured", error=error)
        return out
    if error or _count(wanted_count) is None:
        out.update(state="unavailable", error=error or "Lidarr returned an unexpected response", retryable=True)
        good_at, good_count = _epoch(last_good_at), _count(last_good_count)
        if good_at and good_count is not None:
            out["last_good"] = {"wanted_count": good_count, "fetched_at": good_at,
                                "age_seconds": int(max(0.0, now - good_at))}
        return out
    out["wanted_count"] = wanted_count
    if age is None or age > max_age:
        out["state"] = "stale"
    return out
