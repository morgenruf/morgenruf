"""Local time standups (#333): which zones are due, nudges, and the window warning."""

from __future__ import annotations

from datetime import date, datetime, timezone

from src.core import local_time


def _schedule(**overrides):
    row = {
        "time_mode": "local",
        "schedule_time": "09:00",
        "schedule_tz": "America/Los_Angeles",
        "schedule_days": "mon,tue,wed,thu,fri",
        "report_time": None,
        "participants": [],
        "nudge_minutes_before": 20,
    }
    row.update(overrides)
    return row


ZONES = {"America/Los_Angeles", "Europe/London", "Asia/Kolkata", "Asia/Kathmandu", "Asia/Tokyo"}


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


class TestDueZones:
    def test_each_zone_is_due_at_its_own_nine(self):
        # Wednesday 2026-12-16. London is UTC+0 in winter, Tokyo UTC+9.
        s = _schedule()
        assert local_time.due_zones(ZONES, s, 0, _utc(2026, 12, 16, 9, 0)) == {"Europe/London": date(2026, 12, 16)}
        assert local_time.due_zones(ZONES, s, 0, _utc(2026, 12, 16, 0, 0)) == {"Asia/Tokyo": date(2026, 12, 16)}
        assert local_time.due_zones(ZONES, s, 0, _utc(2026, 12, 16, 17, 0)) == {
            "America/Los_Angeles": date(2026, 12, 16)
        }

    def test_half_and_quarter_hour_offsets(self):
        s = _schedule()
        # Kolkata is UTC+5:30, Kathmandu UTC+5:45.
        assert local_time.due_zones(ZONES, s, 0, _utc(2026, 12, 16, 3, 30)) == {"Asia/Kolkata": date(2026, 12, 16)}
        assert local_time.due_zones(ZONES, s, 0, _utc(2026, 12, 16, 3, 15)) == {"Asia/Kathmandu": date(2026, 12, 16)}
        assert "45" in local_time.tick_minutes("09:00", 0).split(",")

    def test_late_start_still_matches_once(self):
        s = _schedule()
        # The 09:00 London tick runs four minutes late: still due.
        assert "Europe/London" in local_time.due_zones(ZONES, s, 0, _utc(2026, 12, 16, 9, 4))
        # The next tick of the same class, fifteen minutes on, is not.
        assert local_time.due_zones(ZONES, s, 0, _utc(2026, 12, 16, 9, 15)) == {}

    def test_days_are_the_members_own(self):
        s = _schedule()
        # Monday 09:00 in Tokyo is Sunday 00:00 UTC: Tokyo is due, on its Monday.
        assert local_time.due_zones(ZONES, s, 0, _utc(2026, 12, 14, 0, 0)) == {"Asia/Tokyo": date(2026, 12, 14)}
        # Saturday 09:00 in London is not a standup day.
        assert local_time.due_zones(ZONES, s, 0, _utc(2026, 12, 19, 9, 0)) == {}

    def test_dst_follows_the_zone(self):
        s = _schedule()
        # London is UTC+1 in summer, so its 09:00 is 08:00 UTC.
        assert local_time.due_zones(ZONES, s, 0, _utc(2026, 7, 15, 8, 0)) == {"Europe/London": date(2026, 7, 15)}

    def test_reminder_offset_crosses_midnight_onto_the_standup_day(self):
        s = _schedule(schedule_time="00:15")
        # A 30 minute reminder for Thursday 00:15 London fires Wednesday 23:45.
        due = local_time.due_zones({"Europe/London"}, s, -30, _utc(2026, 12, 16, 23, 45))
        assert due == {"Europe/London": date(2026, 12, 17)}


class TestNudgeBranch:
    def test_far_east_member_nudged_after_their_own_dm(self):
        s = _schedule()  # report 10:00 Los Angeles, closing nudge 09:40
        assert local_time.nudge_branch(s, "Asia/Tokyo", date(2026, 12, 16)) == "early"

    def test_reference_zone_member_gets_the_closing_nudge(self):
        assert local_time.nudge_branch(_schedule(), "America/Los_Angeles", date(2026, 12, 16)) == "close"

    def test_member_asked_after_the_close_gets_none(self):
        s = _schedule(schedule_tz="Asia/Tokyo")
        assert local_time.nudge_branch(s, "America/Los_Angeles", date(2026, 12, 16)) is None


class TestWindowWarning:
    def test_westernmost_reference_is_fine(self):
        members = [{"user_id": "U1", "tz": "Asia/Tokyo"}, {"user_id": "U2", "tz": "America/Los_Angeles"}]
        assert local_time.window_warning(_schedule(), members, date(2026, 12, 16)) == (None, None)

    def test_eastern_reference_names_the_worst_case(self):
        members = [
            {"user_id": "U1", "tz": "Asia/Tokyo", "real_name": "Aiko"},
            {"user_id": "U2", "tz": "America/Los_Angeles", "real_name": "Priya"},
        ]
        warning, hours = local_time.window_warning(_schedule(schedule_tz="Europe/London"), members, date(2026, 12, 16))
        assert "Priya" in warning and "before" in warning and "America/Los_Angeles" in warning
        assert hours < 0

    def test_counts_people_with_no_timezone(self):
        members = [{"user_id": "U1", "tz": None}, {"user_id": "U2", "tz": "Not/AZone"}]
        warning, _ = local_time.window_warning(_schedule(), members, date(2026, 12, 16))
        assert "2 people have no timezone" in warning
