"""Shared helpers every importer uses: time parsing, timestamp format and tags."""
import datetime as dt

from trace_capture.helpers import duration_ms, iso, parse_time, tag_values, to_nanos


def test_parse_time_accepts_z_long_fractions_and_naive_times():
    want = dt.datetime(2026, 11, 20, 14, 0, 0, 123456, tzinfo=dt.timezone.utc)
    assert parse_time("2026-11-20T14:00:00.123456789Z") == want
    assert parse_time("2026-11-20T14:00:00.123456") == want
    assert parse_time("2026-11-20T15:00:00.123456+01:00") == want


def test_iso_gives_one_format_for_datetimes_and_nanoseconds():
    t = parse_time("2026-11-20T14:00:00Z")
    assert iso(t) == "2026-11-20T14:00:00.000Z"
    assert iso(to_nanos("2026-11-20T14:00:00.5Z")) == "2026-11-20T14:00:00.500Z"


def test_duration_ms():
    assert duration_ms("2026-11-20T14:00:00Z", "2026-11-20T14:00:01.250Z") == 1250


def test_tag_values_reads_colon_and_equals_and_keeps_the_first():
    tags = ["app.tenant:harbor", "env=prod", "app.tenant:other", "plain-tag"]
    assert tag_values(tags) == {"app.tenant": "harbor", "env": "prod"}
    assert tag_values(None) == {}
