"""
contract.py — Shared data contract for the IACD London Bus pipeline (task T02).

Single source of truth for the vocabulary and data rules used by
collector.py, matcher.py and later PL2 code (arrivals, features, models).
The full contract, written for the team, is in docs/data_contract.md.

Standard library only, so every script can import it without extra installs.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# --------------------------------------------------------------------------
# Storage location
# --------------------------------------------------------------------------
# IACD_DATA_DIR lets a long collection run write outside the OneDrive-synced
# repository: the raw BODS archive grows by gigabytes per day, and OneDrive
# should not sync a SQLite file that is written every 25 s.
DATA_DIR = Path(os.getenv("IACD_DATA_DIR") or Path(__file__).resolve().parent / "data")
RAW_DIR = DATA_DIR / "raw"
DB_PATH = DATA_DIR / "bus_data.db"

# --------------------------------------------------------------------------
# Direction vocabulary
# --------------------------------------------------------------------------
# BODS SIRI-VM `DirectionRef` -> TfL Route Sequence direction.
# Verified 2026-12-06 on lines 38, 73 and 158 (1,137 observations in two
# databases): every "1" heads to the terminus of TfL's `outbound` sequence and
# every "2" to the terminus of `inbound` (or to a short-working point on it).
DIRECTION_REF_TO_TFL = {"1": "outbound", "2": "inbound"}
TFL_DIRECTIONS = ("outbound", "inbound")


def tfl_direction(value) -> Optional[str]:
    """Return 'outbound' / 'inbound' for a BODS DirectionRef or a TfL value.

    Accepts "1"/"2" (BODS) and "outbound"/"inbound" (already TfL vocabulary).
    Anything else, including None, returns None ("direction unknown").
    """
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in TFL_DIRECTIONS:
        return s
    return DIRECTION_REF_TO_TFL.get(s)


# --------------------------------------------------------------------------
# Time and freshness rules
# --------------------------------------------------------------------------
# Event time of an observation is `recorded_at` (when the bus reported its
# position), never `fetched_at` (when we polled BODS).
EVENT_TIME_FIELD = "recorded_at"

# Live views ("where is the bus now") drop positions older than this.
# Same default as the API's VEHICLE_MAX_STALENESS_S (Api_service/.env.example).
LIVE_MAX_STALENESS_S = 300.0

# Observed stop passages (T07) are interpolated between two consecutive reports
# of the same trip; a passage is dropped if those reports are further apart.
ARRIVAL_MAX_GAP_S = 180.0

# Observed departure from the origin stop: when the bus passes this far beyond it.
# Departure delay = that time − origin_aimed_departure (docs/data_contract.md §7).
DEPARTURE_OFFSET_M = 30.0

# Delay event, the label of the risk model (T13): the summed segment delay over
# the next DELAY_EVENT_HORIZON_MIN minutes exceeds DELAY_EVENT_THRESHOLD_S.
# Agreed by the group on 2026-12-06 (docs/data_contract.md §7, definition 5).
DELAY_EVENT_THRESHOLD_S = 120.0
DELAY_EVENT_HORIZON_MIN = 15

# BODS re-sends a bus's last report until a new one arrives, so the same
# report appears in several fetch cycles. Historical processing keeps one row
# per (vehicle_ref, recorded_at).
REPORT_KEY = ("vehicle_ref", "recorded_at")


def parse_utc(ts) -> Optional[datetime]:
    """Parse an ISO 8601 timestamp ('...Z' or '+00:00') into an aware UTC datetime."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def staleness_s(fetched_at, recorded_at) -> Optional[float]:
    """Seconds between our poll and the bus's own report (None if unknown)."""
    f, r = parse_utc(fetched_at), parse_utc(recorded_at)
    if f is None or r is None:
        return None
    return (f - r).total_seconds()


# --------------------------------------------------------------------------
# Runtime settings (NFR-02)
# --------------------------------------------------------------------------
def env_seconds(name: str, default: float, minimum: float) -> float:
    """A polling interval in seconds from the environment variable `name`.

    Unset or empty: `default`. Not a number, or below `minimum`: ValueError, so a
    wrong setting stops the process at start instead of polling an API too often.
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not a number of seconds") from None
    if not value >= minimum:            # also rejects NaN
        raise ValueError(f"{name}={raw} is below the minimum of {minimum:g} s")
    return value
