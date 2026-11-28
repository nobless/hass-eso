"""Convert Lithuanian meter wall-clock labels to Recorder timestamps."""

from collections.abc import Collection
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from .const import TIMEZONE

METER_TIMEZONE = ZoneInfo(TIMEZONE)


def day_start(day: date) -> datetime:
    """Return midnight at the start of a Lithuanian meter day."""
    return datetime.combine(day, datetime.min.time(), tzinfo=METER_TIMEZONE)


def hourly_timestamps(day: date) -> range:
    """Enumerate the real elapsed hours, including 23- and 25-hour DST days."""
    return range(
        int(day_start(day).timestamp()),
        int(day_start(day + timedelta(days=1)).timestamp()),
        3600,
    )


def meter_timestamp(wall_time: datetime, seen: Collection[float]) -> float | None:
    """Choose the next valid instant for an hourly label in provider order."""
    if wall_time.tzinfo is not None:
        # Prefer an explicit offset whenever the provider supplies one.
        timestamp = wall_time.timestamp()
    else:
        timestamp = wall_time.replace(tzinfo=METER_TIMEZONE, fold=0).timestamp()
        # A spring-forward label may look valid with tzinfo attached even though
        # no instant maps back to it. Drop it instead of overwriting a real hour.
        if datetime.fromtimestamp(timestamp, METER_TIMEZONE).replace(tzinfo=None) != wall_time:
            return None

        second = wall_time.replace(tzinfo=METER_TIMEZONE, fold=1).timestamp()
        if timestamp != second and timestamp in seen:
            # The provider does not identify the fold on naive duplicate labels.
            # Assign the earlier and later instant in the order they were returned.
            if second in seen:
                return None
            timestamp = second

    # Recorder rejects the whole batch if any row starts between UTC hours.
    # Discard malformed rows without rounding them onto a valid meter reading.
    return timestamp if timestamp % 3600 == 0 else None


def utc_hour(timestamp: float) -> datetime:
    """Represent a provider instant in UTC for Recorder."""
    return datetime.fromtimestamp(timestamp, UTC)
