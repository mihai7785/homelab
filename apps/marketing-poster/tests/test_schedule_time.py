"""scheduled_at: strict ISO 8601 with explicit offset, always Europe/Bucharest."""
import unittest
from datetime import datetime, timedelta, timezone

from marketing_poster.schedule import (ScheduleError, bucharest_offset_minutes, format_local, parse_scheduled_at,
                                       rule_offset_minutes)

try:
    from zoneinfo import ZoneInfo
    BUCHAREST = ZoneInfo("Europe/Bucharest")
except Exception:  # noqa: BLE001 - host without IANA tzdata
    BUCHAREST = None


def utc(*args) -> float:
    return datetime(*args, tzinfo=timezone.utc).timestamp()


class ParseTest(unittest.TestCase):
    def code(self, value):
        with self.assertRaises(ScheduleError) as ctx:
            parse_scheduled_at(value)
        return ctx.exception.code

    def test_winter_and_summer_offsets(self):
        s = parse_scheduled_at("2026-12-05T10:00:00+02:00")
        self.assertEqual(s.utc, utc(2026, 12, 5, 8, 0))
        self.assertEqual((s.original, s.offset_minutes), ("2026-12-05T10:00:00+02:00", 120))
        s = parse_scheduled_at("2026-07-01T09:30+03:00")
        self.assertEqual(s.utc, utc(2026, 7, 1, 6, 30))
        self.assertEqual(s.offset_minutes, 180)

    def test_rejects_null_naive_z_and_garbage(self):
        self.assertEqual(self.code(None), "scheduled_at_null")
        self.assertEqual(self.code(1764921600), "scheduled_at_not_string")
        self.assertEqual(self.code("2026-12-05T10:00:00"), "scheduled_at_missing_offset")
        self.assertEqual(self.code("2026-12-05T10:00"), "scheduled_at_missing_offset")
        self.assertEqual(self.code("2026-12-05T08:00:00Z"), "scheduled_at_utc_designator")
        self.assertEqual(self.code("2026-12-05T08:00:00z"), "scheduled_at_utc_designator")
        for bad in ("", "2026-12-05", "2026-12-05 10:00:00+02:00", "2026-12-05T10:00:00.5+02:00",
                    "2026-12-05t10:00:00+02:00", "2026-12-05T10:00:00+0200", "2026-12-05T10:00:00+02",
                    "２０２６-12-05T10:00:00+02:00", " 2026-12-05T10:00:00+02:00", "2026-12-05T10:00:00+02:00\n",
                    "2026-12-05T10:00:00+02:00[Europe/Bucharest]", "x" * 200):
            self.assertEqual(self.code(bad), "scheduled_at_malformed", bad)

    def test_rejects_invalid_calendar_values(self):
        for bad in ("2026-02-29T10:00:00+02:00", "2026-13-01T10:00:00+02:00", "2026-12-05T24:00:00+02:00",
                    "2026-12-05T10:60:00+02:00", "2026-12-05T10:00:60+02:00"):
            self.assertEqual(self.code(bad), "scheduled_at_invalid_date", bad)

    def test_rejects_offset_not_matching_bucharest(self):
        self.assertEqual(self.code("2026-12-05T10:00:00+03:00"), "scheduled_at_offset_mismatch")  # winter
        self.assertEqual(self.code("2026-07-01T10:00:00+02:00"), "scheduled_at_offset_mismatch")  # summer
        self.assertEqual(self.code("2026-12-05T10:00:00+00:00"), "scheduled_at_offset_mismatch")
        self.assertEqual(self.code("2026-12-05T10:00:00-02:00"), "scheduled_at_offset_mismatch")
        self.assertEqual(self.code("2026-12-05T10:00:00+01:00"), "scheduled_at_offset_mismatch")

    def test_spring_gap_is_nonexistent_with_either_offset(self):
        # 2026-03-29: 03:00 EET jumps to 04:00 EEST.
        for value in ("2026-03-29T03:00:00+02:00", "2026-03-29T03:30:00+02:00", "2026-03-29T03:30:00+03:00",
                      "2026-03-29T03:59:59+03:00"):
            self.assertEqual(self.code(value), "scheduled_at_nonexistent_local_time", value)
        self.assertEqual(parse_scheduled_at("2026-03-29T02:59:59+02:00").utc, utc(2026, 3, 29, 0, 59, 59))
        self.assertEqual(parse_scheduled_at("2026-03-29T04:00:00+03:00").utc, utc(2026, 3, 29, 1, 0))

    def test_autumn_fold_offsets_select_two_instants(self):
        # 2026-10-25: 04:00 EEST falls back to 03:00 EET; 03:30 happens twice.
        first = parse_scheduled_at("2026-10-25T03:30:00+03:00")
        second = parse_scheduled_at("2026-10-25T03:30:00+02:00")
        self.assertEqual(first.utc, utc(2026, 10, 25, 0, 30))
        self.assertEqual(second.utc, utc(2026, 10, 25, 1, 30))
        self.assertEqual(second.utc - first.utc, 3600)
        self.assertNotEqual(format_local(first), format_local(second))
        self.assertIn("UTC+03:00", format_local(first))
        self.assertIn("UTC+02:00", format_local(second))
        # Outside the fold only the real offset is accepted.
        self.assertEqual(self.code("2026-10-25T04:00:00+03:00"), "scheduled_at_offset_mismatch")
        self.assertEqual(self.code("2026-10-25T02:59:00+02:00"), "scheduled_at_offset_mismatch")

    def test_out_of_range_years(self):
        self.assertEqual(self.code("1999-12-05T10:00:00+02:00"), "scheduled_at_out_of_range")
        self.assertEqual(self.code("2100-01-05T10:00:00+02:00"), "scheduled_at_out_of_range")


class DisplayTest(unittest.TestCase):
    def test_romanian_weekday_is_computed(self):
        self.assertEqual(format_local(parse_scheduled_at("2026-12-05T10:00:00+02:00")),
                         "sâmbătă 5 dec 2026, 10:00 (Europe/Bucharest, UTC+02:00)")
        self.assertEqual(format_local(parse_scheduled_at("2027-03-01T08:05:00+02:00")),
                         "luni 1 mar 2027, 08:05 (Europe/Bucharest, UTC+02:00)")
        self.assertEqual(format_local(parse_scheduled_at("2026-08-26T18:45:30+03:00")),
                         "miercuri 26 aug 2026, 18:45:30 (Europe/Bucharest, UTC+03:00)")

    def test_all_weekdays(self):
        names = [format_local(parse_scheduled_at(f"2026-12-{d:02d}T12:00:00+02:00")).split()[0]
                 for d in range(7, 14)]
        self.assertEqual(names, ["luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică"])


class RuleMatchesIanaTest(unittest.TestCase):
    def test_transition_instants(self):
        self.assertEqual(rule_offset_minutes(utc(2026, 3, 29, 0, 59, 59)), 120)
        self.assertEqual(rule_offset_minutes(utc(2026, 3, 29, 1, 0)), 180)
        self.assertEqual(rule_offset_minutes(utc(2026, 10, 25, 0, 59, 59)), 180)
        self.assertEqual(rule_offset_minutes(utc(2026, 10, 25, 1, 0)), 120)

    @unittest.skipIf(BUCHAREST is None, "IANA tzdata not installed")
    def test_embedded_rule_equals_system_tzdata(self):
        # Hourly 2020-2040 plus every second around each transition.
        start = datetime(2020, 1, 1, tzinfo=timezone.utc)
        t = start
        while t.year < 2041:
            iana = int(t.astimezone(BUCHAREST).utcoffset().total_seconds() // 60)
            self.assertEqual(rule_offset_minutes(t.timestamp()), iana, t.isoformat())
            t += timedelta(hours=1)
        for year in range(2020, 2041):
            for month in (3, 10):
                last = max(d for d in range(25, 32) if datetime(year, month, d).weekday() == 6)
                edge = datetime(year, month, last, 1, 0, tzinfo=timezone.utc)
                for delta in (-1, 0, 1):
                    x = edge + timedelta(seconds=delta)
                    iana = int(x.astimezone(BUCHAREST).utcoffset().total_seconds() // 60)
                    self.assertEqual(rule_offset_minutes(x.timestamp()), iana)

    def test_bucharest_offset_cross_checks(self):
        self.assertEqual(bucharest_offset_minutes(utc(2026, 12, 5, 8)), 120)


if __name__ == "__main__":
    unittest.main()
