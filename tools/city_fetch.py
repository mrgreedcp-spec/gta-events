"""Validated, atomic refresh of Toronto's public OData calendar (standard library).

A failed/partial response never replaces the last valid snapshot. exported_at is
only written after every page and reference has passed validation.
"""
import datetime as dt
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from common import TZ
from city_times import occurrence_end

API = "https://secure.toronto.ca/c3api_data/v2/DataAccess.svc/festivals_events/events"
PAGE_SIZE = 500
MAX_ROWS = 100000
FIELDS = ("id,submission_id,calendar_date,calendar_time_of_day,event_name,short_description,"
          "event_category,event_status,free_event,event_price_low,event_price_high,event_price,"
          "reservations_required,accessible_event,event_website,ticket_website,event_startdate,"
          "event_enddate,event_expirydate,event_locations,event_dates")


def aware(value):
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp is missing its timezone")
    return parsed


def parsed(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def nullable(value):
    return None if value in (None, "", "null") else value


def validate_snapshot(payload):
    if not isinstance(payload, dict):
        raise ValueError("calendar export is not an object")
    aware(payload["exported_at"])
    events, occurrences = payload["events"], payload["occurrences"]
    if not isinstance(events, dict) or not isinstance(occurrences, list):
        raise ValueError("invalid events/occurrences")
    if not occurrences or payload["row_count"] != len(occurrences):
        raise ValueError("empty or incomplete calendar export")
    seen = set()
    for occurrence in occurrences:
        if occurrence["id"] in seen:
            raise ValueError("duplicate source row ID")
        seen.add(occurrence["id"])
        if occurrence["sid"] not in events:
            raise ValueError("orphaned occurrence")
        aware(occurrence["start"])
        if occurrence.get("end"):
            if aware(occurrence["end"]) <= aware(occurrence["start"]):
                raise ValueError("invalid occurrence end")
        event = events[occurrence["sid"]]
        if not isinstance(event.get("name"), str) or not event["name"].strip():
            raise ValueError("missing event name")
    return payload


def latest_snapshot(data_dir):
    """Select by actual fetch timestamp, never by a newly renamed old filename."""
    candidates = []
    for path in Path(data_dir, "city").glob("*.json"):
        try:
            payload = validate_snapshot(json.loads(path.read_text(encoding="utf-8")))
            candidates.append((aware(payload["exported_at"]), path.name, payload, path))
        except (ValueError, KeyError, TypeError, OSError) as exc:
            print(f"  ⚠ ignoring invalid city cache {path.name}: {exc}")
    if not candidates:
        raise ValueError("No valid Toronto calendar snapshot; refusing to publish an empty source")
    _, _, payload, path = max(candidates, key=lambda item: item[:2])
    return payload, path


def request_page(url):
    # No browser emulation, access-control bypass, cookies, or credentials.
    request = urllib.request.Request(url, headers={"User-Agent": "GTA-events-builder/2.0", "Accept": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            # Bounded, rate-appropriate backoff; honor a reasonable Retry-After.
            wait = exc.headers.get("Retry-After", "")
            time.sleep(min(60, max(2 ** (attempt + 1), int(wait) if wait.isdigit() else 0)))
        except (TimeoutError, urllib.error.URLError):
            if attempt == 2:
                raise
            time.sleep(2 ** (attempt + 1))


def fetch_rows(today, get_page=request_page):
    cutoff = dt.datetime.combine(today, dt.time.min, TZ).isoformat()
    # Retain the complete dates of ongoing series (stable exhibition URLs), plus
    # future rows even when a source-level end/expiry date is missing or wrong.
    # A one-day lookback also protects overnight occurrences whose City's
    # series expiry incorrectly falls before their actual per-location end.
    yesterday = dt.datetime.combine(today - dt.timedelta(days=1), dt.time.min, TZ).isoformat()
    condition = f"calendar_date ge {yesterday} or event_enddate ge {cutoff} or event_expirydate ge {cutoff}"
    rows, seen, total = [], set(), None
    while total is None or len(rows) < total:
        params = {"$format": "application/json;odata.metadata=none", "$count": "true", "$orderby": "id",
                  "$top": PAGE_SIZE, "$skip": len(rows), "$filter": condition, "$select": FIELDS}
        # This service requires %20, not '+' for spaces in OData expressions.
        url = API + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        page = get_page(url)
        if not isinstance(page, dict):
            raise ValueError("invalid OData response")
        count, values = page.get("@odata.count"), page.get("value")
        if type(count) is not int or not 0 < count <= MAX_ROWS or not isinstance(values, list):
            raise ValueError("missing/invalid OData count or rows")
        if total is not None and count != total:
            raise ValueError("calendar changed during pagination; retry on next build")
        total = count
        if not values or len(values) > PAGE_SIZE or len(rows) + len(values) > total:
            raise ValueError("incomplete/oversized calendar page")
        for row in values:
            if not row.get("id") or row["id"] in seen:
                raise ValueError("duplicate/missing row ID during pagination")
            seen.add(row["id"])
        rows.extend(values)
        print(f"  Toronto calendar: {len(rows):,} / {total:,} rows")
    if len(rows) != total:
        raise ValueError("calendar row-count mismatch")
    return rows, condition


def make_snapshot(rows, condition, now):
    events, occurrences = {}, []
    for row in rows:
        missing = set(FIELDS.split(",")) - row.keys()
        if missing:
            raise ValueError("source schema missing fields: " + ", ".join(sorted(missing)))
        for key in ("event_category", "event_dates", "event_locations"):
            collection = parsed(row[key])
            if collection is not None and not isinstance(collection, list):
                raise ValueError("invalid source collection: " + key)
        if any(not isinstance(item, dict) for item in (parsed(row["event_dates"]) or [])):
            raise ValueError("invalid event date entries")
        if any(not isinstance(item, dict) for item in (parsed(row["event_locations"]) or [])):
            raise ValueError("invalid event location entries")
        sid = row["submission_id"]
        if not sid:
            raise ValueError("missing submission ID")
        locations = parsed(row.get("event_locations")) or []
        if not isinstance(locations, list):
            raise ValueError("invalid event locations")
        if sid not in events:
            event = {"name": row["event_name"], "short_description": nullable(row.get("short_description")),
                     "categories": parsed(row.get("event_category")) or [], "status": row.get("event_status"),
                     "free": row.get("free_event"), "price_low": nullable(row.get("event_price_low")),
                     "price_high": nullable(row.get("event_price_high")), "price": nullable(row.get("event_price")),
                     "reservations_required": row.get("reservations_required"), "accessible": row.get("accessible_event"),
                     "website": nullable(row.get("event_website")), "ticket_website": nullable(row.get("ticket_website")),
                     "startdate": row.get("event_startdate"), "enddate": row.get("event_enddate"),
                     "expirydate": row.get("event_expirydate"), "locations": []}
            for location in locations:
                gps = parsed(location.get("location_gps")) or []
                point = gps[0] if isinstance(gps, list) and gps else {}
                if not isinstance(point, dict):
                    raise ValueError("invalid location coordinates")
                def coordinate(primary, secondary):
                    value = nullable(primary) if nullable(primary) is not None else nullable(secondary)
                    try:
                        return float(value) if value is not None else None
                    except (ValueError, TypeError):
                        return None
                event["locations"].append({"name": nullable(location.get("location_name")),
                    "address": nullable(location.get("location_address")),
                    "lat": coordinate(point.get("gps_lat"), location.get("geo_lat")),
                    "lng": coordinate(point.get("gps_lng"), location.get("geo_long")), "type": location.get("location_type")})
            events[sid] = event
        start = aware(row["calendar_date"])
        dates = parsed(row.get("event_dates")) or []
        match = next((date for date in dates if date.get("date") == round(start.timestamp() * 1000)), {})
        location = (match.get("locations") or [None])[0]
        occurrences.append({"id": row["id"], "sid": sid, "start": row["calendar_date"],
                            "end": occurrence_end(row, start=start, location=location),
                            "time_of_day": row.get("calendar_time_of_day"), "location": location})
    return validate_snapshot({"source": "City of Toronto Festivals & Events calendar (festivals-events)",
                              "api": API, "exported_at": now.astimezone(dt.timezone.utc).isoformat(),
                              "filter": condition + ", $orderby=id", "row_count": len(rows),
                              "events": events, "occurrences": occurrences})


def active_row_count(payload, today):
    # Same-date comparison prevents expected ageing of a cached export from
    # tripping the source-loss guard. This is a raw-data guard, not page expiry.
    return sum(aware(occ["start"]).astimezone(TZ).date() >= today for occ in payload["occurrences"])


def refresh(data_dir, today, now, get_page=request_page):
    try:
        previous, _ = latest_snapshot(data_dir)
    except ValueError:
        previous = None
    try:
        rows, condition = fetch_rows(today, get_page)
        payload = make_snapshot(rows, condition, now)
        old_count = active_row_count(previous, today) if previous else 0
        count = active_row_count(payload, today)
        if old_count >= 20 and count < old_count * 0.5:
            raise ValueError(f"Toronto row count dropped over 50% ({old_count} to {count})")
        destination = Path(data_dir, "city", "latest.json")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, destination)
        return payload, {"state": "fresh", "last_success": payload["exported_at"], "attempted_at": now.isoformat(),
                         "rows": payload["row_count"], "events": len(payload["events"])}
    except (ValueError, KeyError, TypeError, OSError) as exc:
        if previous is None:
            raise RuntimeError("Toronto refresh failed and no valid fallback exists") from exc
        reason = f"{type(exc).__name__}: {exc}"
        print(f"  ⚠ Toronto refresh failed; using explicitly stale data from {previous['exported_at']}: {reason}")
        return previous, {"state": "stale", "last_success": previous["exported_at"], "attempted_at": now.isoformat(),
                          "rows": previous["row_count"], "events": len(previous["events"]), "error": reason}
