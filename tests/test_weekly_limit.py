from datetime import datetime
from zoneinfo import ZoneInfo

from quota import current_week_start


def test_week_starts_monday_in_kyiv():
    assert current_week_start(datetime(2026, 12, 6, 23, 59, tzinfo=ZoneInfo("Europe/Kyiv"))) == "2026-11-30"
    assert current_week_start(datetime(2026, 12, 7, 0, 0, tzinfo=ZoneInfo("Europe/Kyiv"))) == "2026-12-07"


def test_utc_time_is_converted_before_week_calculation():
    assert current_week_start(datetime(2026, 12, 6, 22, 30, tzinfo=ZoneInfo("UTC"))) == "2026-12-07"
