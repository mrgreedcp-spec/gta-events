"""Read occurrence end times from Toronto's public event location schedules.

Source: City of Toronto Festivals & Events OData ``events`` resource, verified
2026-10-07. ``event_enddate`` is commonly the final occurrence's *start*;
``event_expirydate`` is series-wide and is sometimes inconsistent. Neither is
safe as an individual occurrence's end. Actual times are in the JSON-encoded
``event_locations[].location_dates`` schedules.

Only explicit, unambiguous matches are returned. Unknown schedules, missing
ends, all-day dates and ambiguous/nonexistent DST wall times return None.
"""
import datetime as dt
import json
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Toronto")


def _list(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    return value if isinstance(value, list) else []


def _date(value):
    try:
        return dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _time(value):
    if not isinstance(value, str):
        return None
    for fmt in ("%I:%M %p", "%H:%M", "%H:%M:%S"):
        try:
            return dt.datetime.strptime(value.strip().upper(), fmt).time()
        except ValueError:
            pass
    return None


def _yes(value):
    return value is True or (isinstance(value, str) and value.strip().lower() in {"yes", "true"})


def _start(value):
    try:
        result = dt.datetime.fromisoformat(value) if isinstance(value, str) else value
        if not isinstance(result, dt.datetime) or result.tzinfo is None:
            return None
        return result.astimezone(TZ)
    except (TypeError, ValueError, OverflowError):
        return None


def _local_end(day, clock):
    """Reject spring gaps and fall repeated hours rather than guess a fold."""
    naive = dt.datetime.combine(day, clock)
    candidates = {}
    for fold in (0, 1):
        aware = naive.replace(tzinfo=TZ, fold=fold)
        if aware.astimezone(dt.timezone.utc).astimezone(TZ).replace(tzinfo=None) == naive:
            candidates[aware.timestamp()] = aware
    return next(iter(candidates.values())) if len(candidates) == 1 else None


def _end(start, start_clock, end_clock, end_day, midnight=False):
    if start_clock is None or end_clock is None or start.time() != start_clock:
        return None
    if end_day is None or end_day < start.date():
        return None
    if end_day == start.date() and end_clock <= start_clock:
        if not midnight:
            return None
        end_day += dt.timedelta(days=1)
    result = _local_end(end_day, end_clock)
    return result if result is not None and result.timestamp() > start.timestamp() else None


def _single(schedule, start, *, multiple=False):
    date_key, time_key = ("sdate", "stime") if multiple else ("startdate", "starttime")
    end_date_key, end_time_key = ("edate", "etime") if multiple else ("enddate", "endtime")
    midnight_key = "midnight" if multiple else "midnight_chk"
    day = _date(schedule.get(date_key))
    if day != start.date() or _yes(schedule.get("allday_chk")):
        return None
    raw_end_day = schedule.get(end_date_key)
    end_day = _date(raw_end_day) if raw_end_day else day
    return _end(start, _time(schedule.get(time_key)), _time(schedule.get(end_time_key)),
                end_day, _yes(schedule.get(midnight_key)))


def _single_matches(schedule, start, *, multiple=False):
    date_key, time_key = ("sdate", "stime") if multiple else ("startdate", "starttime")
    return (_date(schedule.get(date_key)) == start.date()
            and _time(schedule.get(time_key)) == start.time())


def _schedule_ends(schedule, start):
    if not isinstance(schedule, dict) or _yes(schedule.get("allday_chk")):
        return []
    frequency = schedule.get("event_frequency")
    if frequency in ("Single Date", "Multiple"):
        ends = [_single(schedule, start)] if _single_matches(schedule, start) else []
        if frequency == "Multiple":
            ends.extend(_single(item, start, multiple=True)
                        for item in _list(schedule.get("multiple_dates"))
                        if isinstance(item, dict) and _single_matches(item, start, multiple=True))
        return ends
    if frequency not in ("Daily", "Weekly"):
        return []
    first = _date(schedule.get("startdate"))
    last = _date(schedule.get("repeat_enddate"))
    if first is None or last is None or not first <= start.date() <= last:
        return []
    # Some older City schedules also provide exact epoch-millisecond starts.
    dates = _list(schedule.get("dates"))
    if dates and not any(isinstance(value, (int, float)) and abs(value / 1000 - start.timestamp()) < 0.001
                         for value in dates):
        return []
    if frequency == "Weekly":
        weekdays = _list(schedule.get("repeat_weekdays"))
        index = (start.weekday() + 1) % 7  # City uses Sunday=0; Python uses Monday=0.
        if len(weekdays) != 7 or not isinstance(weekdays[index], dict):
            return []
        weekday = weekdays[index]
        if not _yes(weekday.get("checked")):
            return []
        stime, etime = _time(weekday.get("stime")), _time(weekday.get("etime"))
        end_day = start.date()
    else:
        stime, etime = _time(schedule.get("starttime")), _time(schedule.get("endtime"))
        # Preserve an explicitly declared overnight daily interval, not the
        # whole recurring series span. Longer daily durations are ambiguous.
        raw_last = schedule.get("enddate")
        base_end = _date(raw_last) if raw_last else first
        if base_end is None or not 0 <= (base_end - first).days <= 1:
            return []
        end_day = start.date() + (base_end - first)
    if stime != start.time():
        return []
    return [_end(start, stime, etime, end_day, _yes(schedule.get("midnight_chk")))]


def _label(value):
    return " ".join(str(value or "").split()).casefold()


def occurrence_end(row, start=None, location=None):
    """Return a Toronto-offset ISO end string for one raw City occurrence.

    ``start`` defaults to row["calendar_date"] and accepts an aware datetime
    or ISO string. ``location`` is the location label from event_dates; pass it
    when splitting a row into several venues. Without it, event_dates is used
    to select matching venues, and conflicting end times remain unknown.
    """
    if not isinstance(row, dict):
        return None
    start = _start(row.get("calendar_date") if start is None else start)
    if start is None:
        return None
    labels = {_label(location)} if location else set()
    if not labels:
        for occurrence in _list(row.get("event_dates")):
            if not isinstance(occurrence, dict):
                continue
            timestamp = occurrence.get("date")
            if isinstance(timestamp, (int, float)) and abs(timestamp / 1000 - start.timestamp()) < 0.001:
                labels.update(_label(item) for item in _list(occurrence.get("locations")))
    locations = [item for item in _list(row.get("event_locations")) if isinstance(item, dict)]
    if labels:
        locations = [item for item in locations if labels.intersection({
            _label(f"{item.get('location_name') or ''}: {item.get('location_address') or ''}"),
            _label(item.get("location_address")),
            _label(item.get("location_name")),
        })]
    if not locations:
        return None
    ends = {}
    for venue in locations:
        venue_ends = {}
        for schedule in _list(venue.get("location_dates")):
            for end in _schedule_ends(schedule, start):
                if end is None:
                    # A matching but incomplete/conflicting schedule cannot
                    # borrow a duration from another matching schedule.
                    return None
                venue_ends[end.timestamp()] = end
        # An unresolved venue cannot inherit another venue's end.
        if len(venue_ends) != 1:
            return None
        ends.update(venue_ends)
    return next(iter(ends.values())).isoformat() if len(ends) == 1 else None
