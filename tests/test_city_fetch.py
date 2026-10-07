import copy
import datetime as dt
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import city_fetch as city
from common import TZ

NOW = dt.datetime(2026, 10, 6, 22, 0, tzinfo=TZ)


def snapshot(exported='2026-10-06T20:00:00Z'):
    return {'exported_at': exported, 'row_count': 1, 'events': {'e': {'name': 'Concert'}},
            'occurrences': [{'id': 'o', 'sid': 'e', 'start': '2026-10-07T18:00:00-04:00', 'location': None}]}


def row(row_id='o'):
    return dict.fromkeys(city.FIELDS.split(',')) | {'id': row_id, 'submission_id': 'e', 'event_name': 'Concert', 'calendar_date': '2026-10-07T18:00:00-04:00',
            'event_dates': [], 'event_locations': [], 'event_status': 'Approved'}


class FetchTests(unittest.TestCase):
    def test_pagination_and_encoding(self):
        urls = []
        def page(url):
            urls.append(url)
            return {'@odata.count': 2, 'value': [row(str(len(urls)))]}
        rows, condition = city.fetch_rows(NOW.date(), page)
        self.assertEqual(len(rows), 2)
        self.assertIn('%20ge%20', urls[0])
        self.assertNotIn('+', urls[0])
        self.assertIn('event_expirydate', condition)
        self.assertIn('calendar_date ge 2026-10-05T00:00:00-04:00', condition)
        self.assertIn('%24skip=1', urls[1])

    def test_empty_malformed_duplicate_and_changing_count(self):
        for pages in [
            [{'@odata.count': 0, 'value': []}],
            [{'value': [row()]}],
            [[]],
            [{'@odata.count': 2, 'value': [row()]}, {'@odata.count': 2, 'value': []}],
            [{'@odata.count': 2, 'value': [row()]}, {'@odata.count': 2, 'value': [row()]}],
            [{'@odata.count': 2, 'value': [row()]}, {'@odata.count': 3, 'value': [row('b')]}],
        ]:
            with self.subTest(pages=pages), self.assertRaises(ValueError):
                city.fetch_rows(NOW.date(), lambda url: pages.pop(0))

    def test_schema_loss_never_looks_like_a_fresh_export(self):
        for key in ('event_dates', 'event_category', 'event_locations', 'calendar_date'):
            data = row(); del data[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                city.make_snapshot([data], 'test', NOW)
        for key in ('event_dates', 'event_category', 'event_locations'):
            data = row(); data[key] = 'malformed-json'
            with self.subTest(key=key), self.assertRaises(ValueError):
                city.make_snapshot([data], 'test', NOW)

    def test_integrity(self):
        city.validate_snapshot(snapshot())
        for mutate in [lambda p: p.update(row_count=2), lambda p: p['events'].clear(),
                       lambda p: p.update(exported_at='2026-10-06'),
                       lambda p: p['occurrences'][0].update(end='2026-10-07T17:00:00-04:00')]:
            payload = snapshot()
            mutate(payload)
            with self.assertRaises((ValueError, KeyError)):
                city.validate_snapshot(payload)

    def test_selection_uses_real_fetch_time_and_ignores_corrupt_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp, 'city'); directory.mkdir()
            (directory / '2099-01-01.json').write_text(json.dumps(snapshot('2026-09-30T00:00:00Z')))
            (directory / '2026-10-06.json').write_text(json.dumps(snapshot()))
            (directory / 'latest.json').write_text('<html>Bad gateway</html>')
            payload, path = city.latest_snapshot(temp)
            self.assertEqual(path.name, '2026-10-06.json')
            self.assertEqual(payload['exported_at'], snapshot()['exported_at'])

    def test_failure_preserves_cache_and_timestamp_but_marks_stale(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp, 'city'); directory.mkdir()
            path = directory / 'latest.json'; path.write_text(json.dumps(snapshot()))
            before = path.read_bytes()
            def failed(url): raise urllib.error.HTTPError(url, 403, 'Forbidden', {}, None)
            payload, status = city.refresh(temp, NOW.date(), NOW, failed)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(status['state'], 'stale')
            self.assertEqual(status['last_success'], snapshot()['exported_at'])

    def test_failure_without_valid_cache_stops_build(self):
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(RuntimeError):
            city.refresh(temp, NOW.date(), NOW, lambda url: {})

    def test_success_replaces_cache_atomically(self):
        with tempfile.TemporaryDirectory() as temp:
            payload, status = city.refresh(temp, NOW.date(), NOW, lambda url: {'@odata.count': 1, 'value': [row()]})
            self.assertEqual(status['state'], 'fresh')
            self.assertEqual(city.latest_snapshot(temp)[0], payload)
            self.assertFalse(Path(temp, 'city', 'latest.json.tmp').exists())
            self.assertIsNone(payload['occurrences'][0]['end'])

    def test_major_drop_keeps_valid_previous_data(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp, 'city'); directory.mkdir()
            payload = snapshot(); payload['occurrences'] = [dict(payload['occurrences'][0], id=str(i)) for i in range(20)]
            payload['row_count'] = 20
            (directory / 'latest.json').write_text(json.dumps(payload))
            result, status = city.refresh(temp, NOW.date(), NOW, lambda url: {'@odata.count': 1, 'value': [row()]})
            self.assertEqual(result['row_count'], 20)
            self.assertEqual(status['state'], 'stale')


if __name__ == '__main__': unittest.main()
