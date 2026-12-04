from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

PURCHASE_WEEK_TIMEZONE = ZoneInfo("Europe/Kyiv")
WEEKLY_PURCHASE_LIMIT = 20


def current_week_start(now: Optional[datetime] = None) -> str:
    """Return Monday 00:00 in Europe/Kyiv for the calendar week containing now."""
    local_now = (now or datetime.now(timezone.utc)).astimezone(PURCHASE_WEEK_TIMEZONE)
    return (local_now - timedelta(days=local_now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).date().isoformat()
