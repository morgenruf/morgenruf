"""Standups that reach each person at their own local time (#333).

A standup in `local` time mode DMs everyone at `schedule_time` in their own
`members.tz`. Its `schedule_tz` becomes the reference zone: the fallback for
anyone with no known timezone, and the clock the report, digest and closing
nudge run on.

Every timezone in use today is offset from UTC by a multiple of 15 minutes, so
a local HH:MM can only land on four UTC minutes of any hour. The scheduler
registers one job that fires on exactly those minutes, and at each firing this
module says which zones have reached the time. Nothing is registered per zone,
so a member changing timezone needs no re-registration.

Answers are filed under each person's own local date. Everyone asked on their
day D files under D, whatever the UTC instant, so the single report for D in
the reference zone gathers the whole team.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytz

from src.core.timezones import canonical_tz

# A member is nudged this long after their own DM when that comes before the
# closing nudge, so someone far east of the reference zone is not nudged in the
# middle of their night.
NUDGE_AFTER_OPEN_MINUTES = 120

# How far short of the intended window a member may fall before the dashboard
# warns. Covers a DST shift between zones.
_WARN_TOLERANCE_MINUTES = 45


def is_local(schedule: dict | None) -> bool:
    return (schedule or {}).get("time_mode") == "local"


def zone_or(tz_name: object, fallback: str) -> str:
    """`tz_name` canonicalised if the tz database knows it, else `fallback`."""
    name = canonical_tz(tz_name)
    if isinstance(name, str) and name:
        try:
            pytz.timezone(name)
            return name
        except Exception:  # noqa: BLE001 - unknown name
            pass
    return fallback


def anchor_zone(schedule: dict) -> str:
    return zone_or(schedule.get("schedule_tz"), "UTC")


def _hhmm(value: str) -> tuple[int, int]:
    hour, minute = (int(part) for part in value.split(":"))
    return hour, minute


def at_local(day: date, hhmm: str, tz_name: str) -> datetime:
    """The instant `hhmm` happens on `day` in `tz_name`."""
    hour, minute = _hhmm(hhmm)
    return pytz.timezone(tz_name).localize(datetime(day.year, day.month, day.day, hour, minute))  # noqa: DTZ001 - localized here


def report_time_of(schedule: dict) -> str:
    """The report time the scheduler registers: explicit, else an hour after the DMs."""
    if schedule.get("report_time"):
        return schedule["report_time"]
    hour, minute = _hhmm(schedule.get("schedule_time") or "09:00")
    total = (hour * 60 + minute + 60) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"


def tick_minutes(schedule_time: str, offset_minutes: int) -> str:
    """The UTC minutes of each hour on which `schedule_time + offset` can fall locally."""
    _, minute = _hhmm(schedule_time)
    first = (minute + offset_minutes) % 15
    return ",".join(str(first + 15 * k) for k in range(4))


def due_zones(zones: set[str], schedule: dict, offset_minutes: int, now: datetime) -> dict[str, date]:
    """Zones whose `schedule_time + offset` is the tick that fired at or just before `now`.

    Returns each due zone with the local standup day the event belongs to.
    Days the standup does not run on, in that zone, are left out. The tick is
    the latest UTC minute of the right class at or before `now`, so a job that
    starts a few minutes late still matches exactly once.
    """
    schedule_time = schedule.get("schedule_time") or "09:00"
    _, minute = _hhmm(schedule_time)
    now = now.astimezone(pytz.utc).replace(second=0, microsecond=0)
    tick = now - timedelta(minutes=(now.minute - (minute + offset_minutes)) % 15)
    days = {d.strip() for d in (schedule.get("schedule_days") or "mon,tue,wed,thu,fri").split(",")}
    due: dict[str, date] = {}
    for zone in zones:
        day = (tick - timedelta(minutes=offset_minutes)).astimezone(pytz.timezone(zone)).date()
        at = at_local(day, schedule_time, zone) + timedelta(minutes=offset_minutes)
        if at == tick and day.strftime("%a").lower() in days:
            due[zone] = day
    return due


def nudge_branch(schedule: dict, zone: str, day: date) -> str | None:
    """Which nudge reaches a member in `zone` for standup day `day`.

    "early" when two hours after their DM comes before the closing nudge: the
    member's own tick nudges them then. "close" when the closing nudge, in the
    reference zone, comes first. None when the closing nudge would come before
    they were even asked; the dashboard warns about that setup instead.
    """
    before = int(schedule.get("nudge_minutes_before") or 20)
    opened = at_local(day, schedule.get("schedule_time") or "09:00", zone)
    closing = at_local(day, report_time_of(schedule), anchor_zone(schedule)) - timedelta(minutes=before)
    if opened + timedelta(minutes=NUDGE_AFTER_OPEN_MINUTES) < closing:
        return "early"
    if opened <= closing:
        return "close"
    return None


def window_warning(schedule: dict, members: list[dict], day: date) -> tuple[str | None, int | None]:
    """A warning when the report leaves someone too little time, and the shortest window in hours.

    Computed on read, never stored, because the participants' zones change.
    Both values are None when every participant has the intended window.
    """
    anchor = anchor_zone(schedule)
    schedule_time = schedule.get("schedule_time") or "09:00"
    report_time = report_time_of(schedule)
    rh, rm = _hhmm(report_time)
    sh, sm = _hhmm(schedule_time)
    intended = ((rh * 60 + rm) - (sh * 60 + sm)) % (24 * 60)
    closing = at_local(day, report_time, anchor)

    by_id = {m.get("user_id"): m for m in members}
    participants = [p for p in (schedule.get("participants") or []) if p] or list(by_id)
    worst: tuple[float, dict, str] | None = None
    no_zone = 0
    for uid in participants:
        member = by_id.get(uid) or {}
        zone = zone_or(member.get("tz"), "")
        if not zone:
            no_zone += 1
            zone = anchor
        window = (closing - at_local(day, schedule_time, zone)).total_seconds() / 60
        if worst is None or window < worst[0]:
            worst = (window, member or {"user_id": uid}, zone)

    parts: list[str] = []
    min_hours = None
    if worst is not None:
        window, member, zone = worst
        min_hours = int(window // 60)
        if window < intended - _WARN_TOLERANCE_MINUTES:
            who = member.get("real_name") or member.get("display_name") or "someone"
            if window <= 0:
                lead = f"The report posts {_hours(-window)} before {who}'s {schedule_time} in {zone}."
            else:
                lead = f"{who} in {zone} gets only {_hours(window)} to answer before the report."
            parts.append(lead + " Move the reference timezone west, or the report later.")
    if no_zone:
        noun = "person has" if no_zone == 1 else "people have"
        parts.append(f"{no_zone} {noun} no timezone set and will be asked at {schedule_time} {anchor}.")
    return (" ".join(parts) or None), (min_hours if parts else None)


def _hours(minutes: float) -> str:
    whole = int(round(minutes / 60))
    if whole < 1:
        return f"{int(round(minutes))} minutes"
    return "1 hour" if whole == 1 else f"{whole} hours"
