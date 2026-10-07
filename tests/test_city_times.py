"""Schedule shapes sampled from Toronto's public feed on 2026-10-07.

Fixtures contain only public scheduling fields; dates are varied for DST tests.
Run: python -m unittest discover -s tests -p 'test_city_times.py'
"""
import copy
import datetime as dt
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from city_times import occurrence_end


def row(schedule, start="2026-10-06T19:00:00-04:00"):
    return {"calendar_date": start,
            "event_enddate": "2027-02-07T12:00:00-05:00",
            "event_expirydate": "2027-02-07T17:00:00-05:00",
            "event_locations": [{"location_name": "Hall", "location_address": "1 Main St",
                                 "location_dates": json.dumps([schedule])}]}


def single(**changes):
    value = {"event_frequency": "Single Date", "startdate": "2026-10-06", "starttime": "07:00 PM",
             "enddate": "2026-10-06", "endtime": "09:00 PM", "allday_chk": "", "midnight_chk": ""}
    value.update(changes)
    return value


class CityTimesTests(unittest.TestCase):
    def test_single_date(self):
        self.assertEqual(occurrence_end(row(single())), "2026-10-06T21:00:00-04:00")

    def test_missing_end_does_not_use_series_end(self):
        self.assertIsNone(occurrence_end(row(single(endtime=""))))

    def test_wrong_start_is_not_an_occurrence(self):
        self.assertIsNone(occurrence_end(row(single(), "2026-10-07T19:00:00-04:00")))

    def test_explicit_multiday_end(self):
        self.assertEqual(occurrence_end(row(single(enddate="2026-10-08", endtime="10:00 AM"))),
                         "2026-10-08T10:00:00-04:00")

    def test_overnight_single_date(self):
        value = single(startdate="2025-11-29", starttime="11:30 PM", enddate="2025-11-30",
                       endtime="01:55 AM", midnight_chk="Yes")  # Big Smoke Brass source shape.
        self.assertEqual(occurrence_end(row(value, "2025-11-29T23:30:00-05:00")),
                         "2025-11-30T01:55:00-05:00")
        # Upstream also generated a spurious row at 23:30 on the end date.
        self.assertIsNone(occurrence_end(row(value, "2025-11-30T23:30:00-05:00")))

    def test_midnight_flag_requires_known_end_time(self):
        self.assertEqual(occurrence_end(row(single(endtime="01:00 AM", midnight_chk="Yes"))),
                         "2026-10-07T01:00:00-04:00")
        self.assertIsNone(occurrence_end(row(single(endtime="01:00 AM"))))
        self.assertIsNone(occurrence_end(row(single(endtime="", midnight_chk="Yes"))))

    def test_multiple_dates_match_time_not_just_date(self):
        value = single(event_frequency="Multiple", multiple_dates=[
            {"sdate": "2026-10-07", "edate": "", "stime": "02:00 PM", "etime": "04:00 PM", "midnight": ""},
            {"sdate": "2026-10-07", "edate": "", "stime": "07:30 PM", "etime": "09:30 PM", "midnight": ""},
        ])  # Sleuth source shape.
        self.assertEqual(occurrence_end(row(value, "2026-10-07T19:30:00-04:00")),
                         "2026-10-07T21:30:00-04:00")
        self.assertEqual(occurrence_end(row(value)), "2026-10-06T21:00:00-04:00")

    def test_daily_recurrence_uses_occurrence_date(self):
        value = single(event_frequency="Daily", startdate="2026-09-09", enddate="2026-09-09",
                       starttime="11:00 AM", endtime="06:00 PM", repeat_enddate="2026-12-05")
        self.assertEqual(occurrence_end(row(value, "2026-11-26T11:00:00-05:00")),
                         "2026-11-26T18:00:00-05:00")
        self.assertIsNone(occurrence_end(row(value, "2026-12-06T11:00:00-05:00")))

    def test_daily_overnight_recurrence_across_dst(self):
        value = single(event_frequency="Daily", startdate="2026-10-01", enddate="2026-10-02",
                       starttime="11:00 PM", endtime="03:00 AM", repeat_enddate="2026-12-05")
        self.assertEqual(occurrence_end(row(value, "2026-10-31T23:00:00-04:00")),
                         "2026-11-01T03:00:00-05:00")

    def test_weekly_sunday_index_and_per_weekday_time(self):
        days = [{"checked": False, "stime": "", "etime": ""} for _ in range(7)]
        days[0] = {"checked": True, "stime": "12:00 PM", "etime": "05:00 PM"}
        days[4] = {"checked": True, "stime": "10:00 AM", "etime": "06:00 PM"}
        value = single(event_frequency="Weekly", startdate="2026-09-24", enddate="2026-09-24",
                       repeat_enddate="2027-02-07", repeat_weekdays=days)
        self.assertEqual(occurrence_end(row(value, "2026-11-01T12:00:00-05:00")),
                         "2026-11-01T17:00:00-05:00")
        self.assertEqual(occurrence_end(row(value, "2026-10-29T10:00:00-04:00")),
                         "2026-10-29T18:00:00-04:00")
        self.assertIsNone(occurrence_end(row(value, "2026-10-30T10:00:00-04:00")))

    def test_weekly_overnight_requires_explicit_midnight_flag(self):
        days = [{"checked": False, "stime": "", "etime": ""} for _ in range(7)]
        days[6] = {"checked": True, "stime": "11:00 PM", "etime": "03:00 AM"}
        value = single(event_frequency="Weekly", startdate="2026-10-01", enddate="2026-10-01",
                       repeat_enddate="2026-12-01", repeat_weekdays=days, midnight_chk="Yes")
        self.assertEqual(occurrence_end(row(value, "2026-10-31T23:00:00-04:00")),
                         "2026-11-01T03:00:00-05:00")
        value["midnight_chk"] = ""
        self.assertIsNone(occurrence_end(row(value, "2026-10-31T23:00:00-04:00")))

    def test_recurrence_exact_dates_if_provided(self):
        value = single(event_frequency="Daily", repeat_enddate="2026-11-01", dates=[0])
        self.assertIsNone(occurrence_end(row(value)))

    def test_dst_overnight_uses_local_calendar_date(self):
        value = single(startdate="2026-10-31", enddate="2026-11-01", starttime="11:00 PM", endtime="03:00 AM")
        self.assertEqual(occurrence_end(row(value, "2026-10-31T23:00:00-04:00")),
                         "2026-11-01T03:00:00-05:00")
        value = single(startdate="2026-03-07", enddate="2026-03-08", starttime="11:00 PM", endtime="03:00 AM")
        self.assertEqual(occurrence_end(row(value, "2026-03-07T23:00:00-05:00")),
                         "2026-03-08T03:00:00-04:00")

    def test_dst_ambiguous_and_nonexistent_end_rejected(self):
        value = single(startdate="2026-11-01", enddate="2026-11-01", starttime="12:30 AM", endtime="01:30 AM")
        self.assertIsNone(occurrence_end(row(value, "2026-11-01T00:30:00-04:00")))
        value = single(startdate="2026-03-08", enddate="2026-03-08", starttime="12:30 AM", endtime="02:30 AM")
        self.assertIsNone(occurrence_end(row(value, "2026-03-08T00:30:00-05:00")))

    def test_venue_matching_and_conflicting_ends(self):
        value = row(single())
        other = copy.deepcopy(value["event_locations"][0])
        other.update(location_name="Other", location_address="2 Main St", location_dates=json.dumps([single(endtime="10:00 PM")]))
        value["event_locations"].append(other)
        self.assertIsNone(occurrence_end(value))
        self.assertEqual(occurrence_end(value, location="Hall: 1 Main St"), "2026-10-06T21:00:00-04:00")
        self.assertIsNone(occurrence_end(value, location="Missing: 3 Main St"))

    def test_event_dates_selects_venue(self):
        value = row(single())
        value["event_locations"].append({"location_name": "Other", "location_dates": "[]"})
        value["event_dates"] = [{"date": int(dt.datetime.fromisoformat(value["calendar_date"]).timestamp() * 1000),
                                 "locations": ["Hall: 1 Main St"]}]
        self.assertEqual(occurrence_end(value), "2026-10-06T21:00:00-04:00")

    def test_all_day_missing_and_malformed_are_unknown(self):
        for value in [None, {}, row(single(allday_chk="Yes")), row(single(event_frequency="Monthly")),
                      row(single(enddate="broken")), row(single(), "2026-10-06T19:00:00")]:
            self.assertIsNone(occurrence_end(value))
        value = row(single())
        value["event_locations"][0]["location_dates"] = "broken"
        self.assertIsNone(occurrence_end(value))

    def test_conflicting_schedules_are_unknown(self):
        value = row(single())
        value["event_locations"][0]["location_dates"] = [single(), single(endtime="10:00 PM")]
        self.assertIsNone(occurrence_end(value))
        value["event_locations"][0]["location_dates"] = [single(), single(endtime="")]
        self.assertIsNone(occurrence_end(value))

    def test_unrelated_schedule_does_not_hide_matched_end(self):
        value = row(single())
        value["event_locations"][0]["location_dates"] = [single(), single(starttime="03:00 PM", endtime="")]
        self.assertEqual(occurrence_end(value), "2026-10-06T21:00:00-04:00")


if __name__ == "__main__":
    unittest.main()
