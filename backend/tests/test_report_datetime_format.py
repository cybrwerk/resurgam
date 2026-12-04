"""Datetimes in the Recovery Evidence PDF (0.3.3 function test: the cover
showed `2026-12-03 11:27:53.419450+00:00`)."""

from datetime import UTC, datetime, timedelta, timezone

from resurgam_api.reporting.pdf import format_report_datetime


def test_datetime_is_shown_to_the_minute_in_utc():
    assert format_report_datetime(datetime(2026, 12, 3, 11, 27, 53, 419450, tzinfo=UTC)) == "2026-12-03 11:27 UTC"


def test_other_time_zones_are_converted_to_utc():
    cet = timezone(timedelta(hours=1))
    assert format_report_datetime(datetime(2026, 12, 3, 12, 27, tzinfo=cet)) == "2026-12-03 11:27 UTC"


def test_none_and_strings_pass_through():
    assert format_report_datetime(None) == ""
    assert format_report_datetime("2026-12-03") == "2026-12-03"
