"""Deterministic occurrence expiry, adapters, generated artifacts and browser regression tests.

Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import copy
import datetime as dt
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import build
import render
import validate
from adapters import ical, manual, tpl
from common import TZ, expiry_at, is_expired, local, make_event, normalize_times


def event(name="Test event", start="2026-10-07T10:00:00", end="2026-10-07T11:00:00", source="manual", **kw):
    parse = lambda value: dt.date.fromisoformat(value) if len(value) == 10 else local(value)
    start, end = parse(start), parse(end) if end else None
    values = dict(id=name, slug=name.lower().replace(" ", "-"), source=source, name=name,
                  start=start, end=end, all_day=type(start) is dt.date,
                  source_name="Organizer", source_url="https://example.org/event", credit="Official source",
                  place_name="Test Hall", city="Toronto", series_key="series-" + name,
                  address={"@type": "PostalAddress", "streetAddress": "123 Main St", "addressLocality": "Toronto",
                           "addressRegion": "ON", "postalCode": "M5V 1A1", "addressCountry": "CA"})
    values.update(kw)
    return make_event(**values)


class ExpiryTests(unittest.TestCase):
    def test_timed_end_is_exact_and_ongoing_start_is_retained(self):
        e = event(start="2026-10-06T22:00:00", end="2026-10-07T01:00:00")
        self.assertFalse(is_expired(e, local("2026-10-07T00:59:59")))
        self.assertTrue(is_expired(e, local("2026-10-07T01:00:00")))
        self.assertTrue(is_expired(e, dt.datetime.fromisoformat("2026-10-07T05:00:00+00:00")))

    def test_date_only_end_is_inclusive_in_toronto(self):
        e = event(start="2026-10-01", end="2026-10-07")
        self.assertFalse(is_expired(e, local("2026-10-07T23:59:59")))
        self.assertTrue(is_expired(e, local("2026-10-08T00:00:00")))
        self.assertEqual(expiry_at(e).isoformat(), "2026-10-08T00:00:00-04:00")

    def test_unknown_end_is_local_day_cutoff_not_an_invented_end(self):
        e = event(start="2026-10-07T10:00:00", end=None, page_url="https://example.org/test")
        self.assertFalse(is_expired(e, local("2026-10-07T23:59:59")))
        self.assertTrue(is_expired(e, local("2026-10-08T00:00:00")))
        self.assertIsNone(e["end"])
        self.assertNotIn("endDate", render.event_jsonld(e))

    def test_all_day_missing_end_is_one_inclusive_date(self):
        e = event(start="2026-10-07", end=None)
        self.assertEqual(expiry_at(e), local("2026-10-08T00:00:00"))

    def test_invalid_end_uses_unknown_end_policy(self):
        e = event(end="2026-10-07T09:00:00")
        self.assertEqual(expiry_at(e), local("2026-10-08T00:00:00"))
        start, end, _, notes = normalize_times(e["start"], e["end"])
        self.assertIsNone(end)
        self.assertTrue(notes)

    def test_dst_date_cutoffs_are_calendar_midnights(self):
        for date, next_day, hours in [("2026-03-08", "2026-03-09", 23), ("2026-11-01", "2026-11-02", 25)]:
            with self.subTest(date=date):
                e = event(start=date, end=None)
                cutoff = expiry_at(e)
                self.assertEqual(cutoff.date().isoformat(), next_day)
                self.assertEqual((cutoff.timestamp() - local(date + "T00:00:00").timestamp()) / 3600, hours)

    def test_dst_repeated_hour_compares_instants(self):
        e = event(start="2026-11-01T01:45:00-04:00", end="2026-11-01T01:15:00-05:00")
        _, end, _, _ = normalize_times(e["start"], e["end"])
        self.assertIsNotNone(end)
        self.assertFalse(is_expired(e, local("2026-11-01T01:59:00-04:00")))
        self.assertFalse(is_expired(e, local("2026-11-01T01:14:59-05:00")))
        self.assertTrue(is_expired(e, local("2026-11-01T01:15:00-05:00")))

    def test_explicit_offset_is_converted_not_replaced(self):
        self.assertEqual(local("2026-10-08T02:00:00+00:00").isoformat(), "2026-10-07T22:00:00-04:00")
        self.assertEqual(local("2026-10-07T22:00:00").tzinfo, TZ)

    def test_repeated_wall_clock_hour_keeps_real_end_in_schema(self):
        e = event(start="2026-11-01T01:30:00-04:00", end="2026-11-01T01:30:00-05:00", page_url="https://example.org/test")
        self.assertEqual(render.event_jsonld(e)["endDate"], "2026-11-01T01:30:00-05:00")


class AdapterOverlapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.today = dt.date(2026, 10, 7)

    def test_ical_ongoing_multiday_and_exclusive_date_end(self):
        (self.data / "ical").mkdir()
        (self.data / "ical/vm_2026-10.ics").write_text("""BEGIN:VCALENDAR
BEGIN:VEVENT
UID:overnight
DTSTART:20261006T220000
DTEND:20261007T010000
SUMMARY:Overnight event
END:VEVENT
BEGIN:VEVENT
UID:multi-day
DTSTART;VALUE=DATE:20261001
DTEND;VALUE=DATE:20261008
SUMMARY:Multiday event
END:VEVENT
END:VCALENDAR
""")
        events = ical.load(self.data, self.today)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[1]["end"], self.today)
        self.assertTrue(all(not is_expired(e, local("2026-10-07T00:30:00")) for e in events))

    def test_tpl_ongoing_multiday_is_not_dropped_by_start(self):
        (self.data / "tpl").mkdir()
        (self.data / "tpl/tpl-branches.csv").write_text("PhysicalBranch,BranchName,Address,PostalCode,Website,Lat,Long\n")
        (self.data / "tpl/tpl-events-feed.json").write_text(json.dumps([
            {"EventID": "overlap", "Title": "Ongoing", "StartTime": "2026-10-06T12:00:00", "EndTime": "2026-10-08T12:00:00"}
        ]))
        events = tpl.load(self.data, self.today)
        self.assertEqual(len(events), 1)
        self.assertFalse(is_expired(events[0], local("2026-10-07T12:00:00")))

    def test_manual_source_retains_raw_expired_counts_for_guard(self):
        (self.data / "manual").mkdir()
        (self.data / "manual/events.json").write_text(json.dumps([
            {"id": "old", "name": "Old", "start": "2026-10-01T12:00:00", "end": "2026-10-01T13:00:00",
             "source_url": "https://example.org", "verified": "2026-10-01"}
        ]))
        events = manual.load(self.data, self.today)
        self.assertEqual(len(events), 1)
        self.assertTrue(is_expired(events[0], local("2026-10-07T12:00:00")))

    def test_manual_date_only_end_is_inclusive(self):
        (self.data / "manual").mkdir()
        (self.data / "manual/events.json").write_text(json.dumps([
            {"id": "dates", "name": "Dates", "start": "2026-10-01", "end": "2026-10-07",
             "source_url": "https://example.org", "verified": "2026-10-01"}
        ]))
        e = manual.load(self.data, self.today)[0]
        self.assertTrue(e["all_day"])
        self.assertEqual(e["end"], self.today)
        self.assertFalse(is_expired(e, local("2026-10-07T23:59:59")))
        self.assertTrue(is_expired(e, local("2026-10-08T00:00:00")))


class GeneratedSiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.site = self.root / "site"
        self.patches = [patch.object(build, "ROOT", self.root), patch.object(build, "DATA", self.root / "data"),
                        patch.object(build, "SITE", self.site), patch.object(validate, "ROOT", self.root),
                        patch.object(validate, "SITE", self.site)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def run_build(self, events, now=None, today=None, city_payload=None, fetch_status=None):
        adapters = {}
        for source in build.SOURCES:
            key = source["key"]
            def load(data, day, key=key):
                records = copy.deepcopy([e for e in events if e["source"] == key])
                return (records, day) if key == "city" else records
            adapters[key] = SimpleNamespace(load=load)
        argv = ["build.py", "--base-url", "https://example.org/gta", "--now", now] if now else ["build.py", "--base-url", "https://example.org/gta", "--today", today]
        payload = city_payload if city_payload is not None else {
            "exported_at": "2026-10-07T08:00:00-04:00", "events": {}, "occurrences": [], "row_count": 0}
        if fetch_status is not None:
            argv.append("--fetch")
        with patch.object(build, "ADAPTERS", adapters), \
             patch.object(build.city_fetch, "latest_snapshot", return_value=(payload, None)) as cached, \
             patch.object(build.city_fetch, "refresh", return_value=(payload, fetch_status)) as refresh, \
             patch.object(build, "fetch") as fetch_other_sources, \
             patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()):
            build.main()
            if fetch_status is not None:
                refresh.assert_called_once_with(build.DATA, local(now).date(), local(now))
                fetch_other_sources.assert_called_once_with(local(now).date())
                cached.assert_not_called()
            else:
                cached.assert_called_once_with(build.DATA)
                refresh.assert_not_called()
                fetch_other_sources.assert_not_called()
        return json.loads((self.site / "build_meta.json").read_text())

    def run_validation(self, now=None):
        argv = ["validate.py"] + (["--now", now] if now else [])
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as caught:
            validate.main()
        return caught.exception.code

    def listing(self):
        return json.loads((self.site / "data/upcoming.js").read_text().removeprefix("window.GTA=").strip().removesuffix(";"))

    def test_expired_occurrences_removed_across_all_sources_and_outputs(self):
        records = []
        for source in build.SOURCES:
            key = source["key"]
            records += [event(name="Expired " + key, source=key, end="2026-10-07T11:00:00"),
                        event(name="Future " + key, source=key, start="2026-10-08T10:00:00", end="2026-10-08T11:00:00")]
        records += [event("Ongoing", start="2026-10-06T23:00:00", end="2026-10-08T01:00:00"),
                    event("Exhibition", start="2026-10-01", end="2026-10-07"),
                    event("Unknown end", end=None),
                    event("Series old", end="2026-10-07T11:00:00", series_key="repeat"),
                    event("Series future", start="2026-10-08T10:00:00", end=None, series_key="repeat")]
        meta = self.run_build(records, "2026-10-07T12:00:00-04:00")
        self.assertEqual(meta["pages"], {"events": 8, "series": 0})
        self.assertEqual(sum(meta["expired_counts"].values()), 5)
        self.assertEqual(meta["as_of"], "2026-10-07T12:00:00-04:00")
        for path in self.site.rglob("*.html"):
            self.assertNotIn("Expired", path.read_text())
            self.assertNotIn("Series old", path.read_text())
        self.assertNotIn("expired", (self.site / "sitemap.xml").read_text())
        self.assertEqual(len(self.listing()["events"]), 8)
        self.assertEqual(self.run_validation(), 0)

    def test_second_build_removes_old_detail_series_and_sitemap(self):
        records = [event("First", series_key="repeated"), event("Second", start="2026-10-08T10:00:00", end=None, series_key="repeated")]
        self.run_build(records, "2026-10-07T09:00:00-04:00")
        first_files = set(self.site.rglob("*.html"))
        self.assertEqual(len(list((self.site / "series").rglob("*.html"))), 1)
        meta = self.run_build(records, "2026-10-07T11:00:00-04:00")
        self.assertEqual(meta["pages"], {"events": 1, "series": 0})
        self.assertEqual(len(first_files - set(self.site.rglob("*.html"))), 2)
        self.assertEqual(self.run_validation(), 0)

    def test_natural_expiry_does_not_trigger_count_drop_guard(self):
        records = [event(f"Event {n}") for n in range(24)]
        self.run_build(records, "2026-10-07T09:00:00-04:00")
        meta = self.run_build(records, "2026-10-07T11:00:00-04:00")
        self.assertEqual(meta["counts"]["manual"], 24)
        self.assertEqual(meta["pages"]["events"], 0)
        self.assertEqual(self.run_validation(), 0)

    def test_today_is_deterministic_toronto_midnight(self):
        meta = self.run_build([event()], today="2026-10-07")
        self.assertEqual(meta["as_of"], "2026-10-07T00:00:00-04:00")
        self.assertEqual(meta["generated"], "2026-10-07 00:00 EDT")

    def test_offline_old_city_snapshot_is_stale_without_advancing_last_success(self):
        last_success = "2026-10-05T20:00:00-04:00"
        payload = {"exported_at": last_success, "events": {}, "occurrences": [], "row_count": 0}
        meta = self.run_build([event("City cached", source="city")], "2026-10-07T09:00:00-04:00", city_payload=payload)
        self.assertEqual(meta["source_status"]["city"]["state"], "stale")
        self.assertEqual(meta["source_status"]["city"]["last_success"], last_success)
        self.assertEqual(json.loads((self.site / "data/city.json").read_text()), payload)
        page = (self.site / "index.html").read_text()
        self.assertIn(f"市政府日历本次未能更新，正在使用最近一次有效数据（{last_success}）", page)
        self.assertIn("可能缺少新增或变更的场次", page)
        self.assertEqual(self.run_validation(), 0)

    def test_failed_city_fetch_publishes_honest_stale_status_and_prunes_expired(self):
        last_success = "2026-10-07T08:00:00-04:00"
        now = "2026-10-07T12:00:00-04:00"
        payload = {"exported_at": last_success, "events": {}, "occurrences": [], "row_count": 0}
        status = {"state": "stale", "last_success": last_success, "attempted_at": now,
                  "rows": 0, "events": 0, "error": "HTTPError: HTTP Error 403: Forbidden"}
        records = [event("Expired city", source="city"),
                   event("Future city", source="city", start="2026-10-08T10:00:00", end="2026-10-08T11:00:00")]
        meta = self.run_build(records, now, city_payload=payload, fetch_status=status)
        self.assertEqual(meta["source_status"]["city"], status)
        self.assertEqual(meta["expired_counts"]["city"], 1)
        self.assertEqual(meta["pages"]["events"], 1)
        self.assertEqual([row[1] for row in self.listing()["events"]], ["Future city"])
        self.assertEqual(json.loads((self.site / "data/city.json").read_text()), payload)
        page = (self.site / "index.html").read_text()
        self.assertIn(f"市政府日历本次未能更新，正在使用最近一次有效数据（{last_success}）", page)
        self.assertIn("可能缺少新增或变更的场次", page)
        for path in self.site.rglob("*.html"):
            self.assertNotIn("Expired city", path.read_text())
        self.assertNotIn("expired-city", (self.site / "sitemap.xml").read_text())
        self.assertEqual(self.run_validation(), 0)

    def test_validator_rejects_stale_output_including_unmarked_detail(self):
        self.run_build([event(errors=["Location missing"])], "2026-10-07T09:00:00-04:00")
        self.assertEqual(self.run_validation(), 0)
        self.assertEqual(self.run_validation("2026-10-07T11:00:00-04:00"), 1)
        report = (self.root / "校验明细.csv").read_text()
        self.assertIn("详情页包含已过期场次", report)

    def test_validator_rejects_disagreement_with_schema_expiry(self):
        self.run_build([event()], "2026-10-07T09:00:00-04:00")
        path = next((self.site / "events").rglob("*.html"))
        path.write_text(path.read_text().replace('gta-expires-at" content="2026-10-07T11:00:00-04:00', 'gta-expires-at" content="2026-10-09T11:00:00-04:00'))
        self.assertEqual(self.run_validation(), 1)


@unittest.skipUnless(shutil.which("node"), "Node.js is optional for client regression tests")
class BrowserExpiryTests(unittest.TestCase):
    def test_listing_refreshes_expiry_counts_and_ongoing_filters(self):
        records = [event("Expired"), event("Ongoing", start="2026-10-06T23:00:00", end="2026-10-08T01:00:00"),
                   event("Unknown", start="2026-10-07T10:00:00", end=None)]
        build.assign_paths(records, "https://example.org/gta")
        listing, _ = build.listing_rows(records, dt.date(2026, 10, 7), 60)
        data = {"sources": [{"dir": s["dir"], "label": s["label"]} for s in build.SOURCES], "topics": [], **listing}
        script = r'''
const assert = require('assert');
let clock = Date.parse('2026-10-07T11:00:00-04:00');
const RealDate = Date;
global.Date = class extends RealDate { constructor(...args) { super(...(args.length ? args : [clock])); } static now() { return clock; } };
const nodes = {};
function element(id) { return nodes[id] ||= {innerHTML:'', textContent:'', hidden:false, value:'', checked:false, addEventListener(){}, setAttribute(){}}; }
global.document = {hidden:false, getElementById:element, querySelectorAll:()=>[], addEventListener:(name, cb)=>{global.onVisible=cb;}};
global.location = {search:'', pathname:'/'};
global.history = {replaceState(){}};
global.window = {GTA:DATA};
global.setInterval = (fn, ms) => { assert.equal(ms, 30000); global.refresh = fn; };
APP
assert(!nodes.list.innerHTML.includes('>Expired<'));
assert(nodes.list.innerHTML.includes('>Ongoing<'));
assert(nodes.list.innerHTML.includes('>Unknown<'));
assert.equal(nodes.total.textContent, '2');
clock = RealDate.parse('2026-10-08T00:00:00-04:00');
refresh();
assert(!nodes.list.innerHTML.includes('>Unknown<'));
assert(nodes.list.innerHTML.includes('>Ongoing<'));
assert.equal(nodes.total.textContent, '1');
clock = RealDate.parse('2026-10-08T01:00:00-04:00');
onVisible();
assert.equal(nodes.total.textContent, '0');
assert(!nodes.list.innerHTML.includes('>Ongoing<'));
'''.replace("DATA", json.dumps(data)).replace("APP", render.APP_JS)
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
