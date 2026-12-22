"""Tests for scheduler.py — DB→scheduler reconciliation and reminder guards."""

from __future__ import annotations

import importlib
import sys
from unittest.mock import MagicMock, patch

from tests.support import patch_modules

# Earlier test modules leave MagicMock stubs in sys.modules (test_handlers stubs
# pytz, test_dashboard stubs slack_sdk). The scheduler needs the real pytz for
# CronTrigger timezones, so drop leaked stubs before importing it.
for _name in ("pytz", "slack_sdk"):
    if isinstance(sys.modules.get(_name), MagicMock):
        del sys.modules[_name]

# Stub session_store before importing state (state.py imports it at module level).
_prior_session_store = sys.modules.get("src.core.session_store")
_ss_mock = MagicMock()
_ss_mock.get_session.return_value = None
# Without this the bare MagicMock answers "yes" and every member looks like they
# already have a session open, which only shows up when this module runs alone.
_ss_mock.has_session.return_value = False
sys.modules["src.core.session_store"] = _ss_mock

_had_scheduler = "scheduler" in sys.modules
import src.core.scheduler as sched_mod  # noqa: E402

if _had_scheduler:
    # Re-import so module-level bindings (pytz, WebClient) point at the real deps.
    sched_mod = importlib.reload(sched_mod)

if _prior_session_store is not None:
    sys.modules["src.core.session_store"] = _prior_session_store
else:
    sys.modules.pop("src.core.session_store", None)

from apscheduler.schedulers.background import BackgroundScheduler  # noqa: E402


def _schedule_row(team_id="T1", schedule_id=1, **overrides):
    row = {
        "id": schedule_id,
        "team_id": team_id,
        "bot_token": "xoxb-test",
        "name": "Morning Standup",
        "channel_id": "C1",
        "schedule_time": "10:00",
        "schedule_tz": "Europe/Amsterdam",
        "schedule_days": "mon,tue,wed,thu,fri",
        "questions": [],
        "participants": ["U1", "U2"],
        "reminder_minutes": 30,
        "weekend_reminder": False,
        "report_time": None,
        "active": True,
    }
    row.update(overrides)
    return row


def _installation_row(team_id="T1"):
    return {"team_id": team_id, "bot_token": "xoxb-test", "team_name": "Test"}


def _make_db(schedules=None, installations=None, config=None):
    db = MagicMock()
    db.get_all_active_schedules.return_value = schedules or []
    db.get_all_installations.return_value = installations or []
    db.get_workspace_config.return_value = config if config is not None else {"active": True}
    return db


class _SyncTestBase:
    def setup_method(self):
        self.scheduler = BackgroundScheduler()
        sched_mod._scheduler = self.scheduler
        sched_mod._synced_schedule_fps.clear()
        sched_mod._synced_workspace_fps.clear()

    def teardown_method(self):
        sched_mod._scheduler = None
        sched_mod._synced_schedule_fps.clear()
        sched_mod._synced_workspace_fps.clear()

    def sync(self, db):
        with patch_modules({"src.core.db": db}):
            sched_mod._sync_jobs_from_db()


class TestSyncRegistersNewSchedules(_SyncTestBase):
    def test_new_schedule_gets_jobs(self):
        db = _make_db(schedules=[_schedule_row()], installations=[_installation_row()])
        self.sync(db)
        assert self.scheduler.get_job("schedule_T1_1") is not None
        assert self.scheduler.get_job("reminder_schedule_T1_1") is not None
        assert self.scheduler.get_job("report_schedule_T1_1") is not None

    def test_team_with_schedules_gets_digests_only(self):
        db = _make_db(schedules=[_schedule_row()], installations=[_installation_row()])
        self.sync(db)
        assert self.scheduler.get_job("digest_T1") is not None
        assert self.scheduler.get_job("standup_T1") is None

    def test_team_without_schedules_gets_no_jobs(self):
        # Before the first schedule there is nothing to send: the old default
        # standup DMed only the installer at 09:00 UTC.
        config = {"active": True, "channel_id": "C9", "schedule_time": "09:00", "schedule_tz": "UTC"}
        db = _make_db(installations=[_installation_row()], config=config)
        self.sync(db)
        assert self.scheduler.get_job("standup_T1") is None
        assert self.scheduler.get_job("reminder_T1") is None
        assert self.scheduler.get_job("digest_T1") is None

    def test_unchanged_schedule_not_reregistered(self):
        db = _make_db(schedules=[_schedule_row()], installations=[_installation_row()])
        self.sync(db)
        job_before = self.scheduler.get_job("schedule_T1_1")
        with patch.object(sched_mod, "register_schedule_job") as reg:
            self.sync(db)
            reg.assert_not_called()
        assert self.scheduler.get_job("schedule_T1_1") is job_before


class TestSyncPicksUpEdits(_SyncTestBase):
    def test_time_change_reregisters(self):
        db = _make_db(schedules=[_schedule_row(schedule_time="10:00")], installations=[_installation_row()])
        self.sync(db)
        db2 = _make_db(schedules=[_schedule_row(schedule_time="11:30")], installations=[_installation_row()])
        self.sync(db2)
        trigger = self.scheduler.get_job("schedule_T1_1").trigger
        assert "hour='11'" in str(trigger)
        assert "minute='30'" in str(trigger)

    def test_reminder_switched_off_removes_reminder_job(self):
        db = _make_db(schedules=[_schedule_row(reminder_minutes=30)], installations=[_installation_row()])
        self.sync(db)
        assert self.scheduler.get_job("reminder_schedule_T1_1") is not None
        db2 = _make_db(schedules=[_schedule_row(reminder_minutes=0)], installations=[_installation_row()])
        self.sync(db2)
        assert self.scheduler.get_job("reminder_schedule_T1_1") is None
        assert self.scheduler.get_job("schedule_T1_1") is not None


class TestSyncRemovesDeletedSchedules(_SyncTestBase):
    def test_deleted_schedule_jobs_removed(self):
        db = _make_db(schedules=[_schedule_row()], installations=[_installation_row()])
        self.sync(db)
        db2 = _make_db(schedules=[], installations=[_installation_row()])
        self.sync(db2)
        assert self.scheduler.get_job("schedule_T1_1") is None
        assert self.scheduler.get_job("reminder_schedule_T1_1") is None
        # No fallback to a workspace-level standup, and digests go too
        assert self.scheduler.get_job("standup_T1") is None
        assert self.scheduler.get_job("digest_T1") is None

    def test_uninstalled_workspace_jobs_removed(self):
        db = _make_db(schedules=[_schedule_row()], installations=[_installation_row()])
        self.sync(db)
        assert self.scheduler.get_job("digest_T1") is not None
        db2 = _make_db(installations=[])
        self.sync(db2)
        assert self.scheduler.get_job("digest_T1") is None
        assert self.scheduler.get_job("digest_T1") is None


class TestSyncResilience(_SyncTestBase):
    def test_db_error_leaves_jobs_untouched(self):
        db = _make_db(schedules=[_schedule_row()], installations=[_installation_row()])
        self.sync(db)
        bad_db = MagicMock()
        bad_db.get_all_active_schedules.side_effect = RuntimeError("db down")
        self.sync(bad_db)
        assert self.scheduler.get_job("schedule_T1_1") is not None

    def test_noop_without_scheduler(self):
        sched_mod._scheduler = None
        db = _make_db(schedules=[_schedule_row()])
        self.sync(db)  # must not raise


class TestBuildSchedulerRegistersSyncJob(_SyncTestBase):
    def test_sync_job_present(self):
        db = _make_db(schedules=[_schedule_row()])
        with patch_modules({"src.core.db": db}):
            scheduler = sched_mod.build_scheduler([])
        assert scheduler.get_job("schedule_sync") is not None
        # build seeds fingerprints so the first sync run doesn't re-register
        assert ("T1", 1) in sched_mod._synced_schedule_fps


class TestEndToEndStandupDelivery(_SyncTestBase):
    """Regression test for #51: a schedule created via the dashboard after boot
    must be picked up by the sync job and actually deliver the standup DM."""

    def test_dashboard_created_schedule_delivers_dm(self):
        # Master process booted before the schedule existed
        empty_db = _make_db(installations=[_installation_row()])
        self.sync(empty_db)
        assert self.scheduler.get_job("schedule_T1_1") is None

        # The dashboard (in the forked worker) inserts the schedule into the DB;
        # the next sync tick in this process must register it.
        db = _make_db(schedules=[_schedule_row()], installations=[_installation_row()])
        db.get_standup_schedule.return_value = _schedule_row()
        db.get_installation.return_value = {"bot_token": "xoxb-test"}
        db.get_active_members.return_value = [{"user_id": "U1", "real_name": "Davide"}]
        db.is_skipped_today.return_value = False
        db.is_on_vacation.return_value = False
        self.sync(db)
        job = self.scheduler.get_job("schedule_T1_1")
        assert job is not None

        # Fire the registered job and assert the standup DM goes out.
        client = MagicMock()
        client.conversations_open.return_value = {"channel": {"id": "D123"}}
        with (
            patch_modules({"src.core.db": db}),
            patch.object(sched_mod, "WebClient", return_value=client),
        ):
            job.func(*job.args)

        client.conversations_open.assert_called_once_with(users="U1")
        posted = [kwargs for _, kwargs in client.chat_postMessage.call_args_list]
        assert any(kw.get("channel") == "D123" for kw in posted)
        assert any("Time for " in (kw.get("text") or "") for kw in posted)


class TestReminderSkipsInactiveSchedule(_SyncTestBase):
    def _run_reminder(self, sched_row):
        db = MagicMock()
        db.get_active_members.return_value = [{"user_id": "U1"}]
        db.get_standup_schedule.return_value = sched_row
        db.get_installation.return_value = None
        with (
            patch_modules({"src.core.db": db}),
            patch.object(sched_mod, "WebClient") as web_client,
            patch.object(sched_mod, "evaluate_rules", create=True),
        ):
            sched_mod._send_reminder_to_workspace("T1", "xoxb-test", 30, schedule_id=1)
        return web_client

    def test_deleted_schedule_sends_nothing(self):
        web_client = self._run_reminder(None)
        web_client.return_value.conversations_open.assert_not_called()

    def test_inactive_schedule_sends_nothing(self):
        web_client = self._run_reminder(_schedule_row(active=False))
        web_client.return_value.conversations_open.assert_not_called()


class TestInvalidScheduleIsReportable(_SyncTestBase):
    """#67: an unusable timezone leaves an Active schedule with no job at all."""

    def test_invalid_timezone_registers_no_job(self):
        sched_mod.register_schedule_job(self.scheduler, _schedule_row(schedule_tz="Asia/Kolkatta"))
        assert self.scheduler.get_job("schedule_T1_1") is None

    def test_invalid_timezone_is_reported(self):
        rows = [_schedule_row(schedule_tz="Asia/Kolkatta")]
        problems = sched_mod.get_unregistered_schedules(self.scheduler, rows)
        assert len(problems) == 1
        assert problems[0]["id"] == 1
        assert problems[0]["team_id"] == "T1"
        assert "Asia/Kolkatta" in problems[0]["reason"]

    def test_invalid_time_is_reported(self):
        problems = sched_mod.get_unregistered_schedules(self.scheduler, [_schedule_row(schedule_time="9am")])
        assert len(problems) == 1
        assert "9am" in problems[0]["reason"]

    def test_registered_schedule_is_not_reported(self):
        rows = [_schedule_row()]
        sched_mod.register_schedule_job(self.scheduler, rows[0])
        assert sched_mod.get_unregistered_schedules(self.scheduler, rows) == []

    def test_active_schedule_with_no_job_is_reported(self):
        problems = sched_mod.get_unregistered_schedules(self.scheduler, [_schedule_row()])
        assert len(problems) == 1
        assert "No standup job" in problems[0]["reason"]

    def test_inactive_schedule_is_ignored(self):
        assert sched_mod.get_unregistered_schedules(self.scheduler, [_schedule_row(active=False)]) == []

    def test_config_problems_are_reported_without_a_running_scheduler(self):
        """The dashboard worker has no scheduler of its own, but can still tell."""
        problems = sched_mod.get_unregistered_schedules(None, [_schedule_row(schedule_tz="IST")])
        assert len(problems) == 1

    def test_schedules_are_read_from_the_db_when_not_supplied(self):
        db = _make_db(schedules=[_schedule_row(schedule_tz="Asia/Kolkatta")])
        with patch_modules({"src.core.db": db}):
            problems = sched_mod.get_unregistered_schedules(self.scheduler)
        assert len(problems) == 1

    def test_db_error_reports_nothing(self):
        db = MagicMock()
        db.get_all_active_schedules.side_effect = RuntimeError("db down")
        with patch_modules({"src.core.db": db}):
            assert sched_mod.get_unregistered_schedules(self.scheduler) == []


class TestReportTimeFallback(_SyncTestBase):
    """#118 — a schedule with no report_time must not fire its report in the
    same minute as the standup DMs, or the report always finds zero
    submissions and skips."""

    def _trigger_hm(self, job_id):
        trigger = str(self.scheduler.get_job(job_id).trigger)
        hour = trigger.split("hour='")[1].split("'")[0]
        minute = trigger.split("minute='")[1].split("'")[0]
        return hour, minute

    def test_report_defaults_an_hour_after_the_standup(self):
        db = _make_db(
            schedules=[_schedule_row(schedule_time="16:45", report_time=None)],
            installations=[_installation_row()],
        )
        self.sync(db)
        assert self._trigger_hm("schedule_T1_1") == ("16", "45")
        assert self._trigger_hm("report_schedule_T1_1") == ("17", "45")

    def test_report_default_wraps_past_midnight(self):
        db = _make_db(
            schedules=[_schedule_row(schedule_time="23:30", report_time=None)],
            installations=[_installation_row()],
        )
        self.sync(db)
        assert self._trigger_hm("report_schedule_T1_1") == ("0", "30")

    def test_explicit_report_time_is_respected(self):
        db = _make_db(
            schedules=[_schedule_row(schedule_time="09:00", report_time="18:15")],
            installations=[_installation_row()],
        )
        self.sync(db)
        assert self._trigger_hm("report_schedule_T1_1") == ("18", "15")


class TestNextRunAt:
    """#119 — the creator is told when a standup will next fire, so a saved
    schedule can be told apart from one that never registered."""

    def test_returns_the_next_matching_weekday_in_the_schedule_timezone(self):
        from datetime import datetime

        import pytz

        row = _schedule_row(schedule_time="16:45", schedule_tz="America/Chicago", schedule_days="mon,tue,wed,thu,fri")
        # A Wednesday morning, so the answer is that same afternoon.
        now = pytz.timezone("America/Chicago").localize(datetime(2026, 9, 2, 9, 0))
        moment = sched_mod.next_run_at(row, now=now)
        assert (moment.year, moment.month, moment.day) == (2026, 9, 2)
        assert (moment.hour, moment.minute) == (16, 45)
        assert moment.tzinfo is not None

    def test_skips_to_monday_when_the_week_is_over(self):
        from datetime import datetime

        import pytz

        row = _schedule_row(schedule_time="09:00", schedule_tz="UTC", schedule_days="mon,tue,wed,thu,fri")
        saturday = pytz.utc.localize(datetime(2026, 9, 5, 12, 0))
        moment = sched_mod.next_run_at(row, now=saturday)
        assert moment.strftime("%a") == "Mon"
        assert (moment.hour, moment.minute) == (9, 0)

    def test_unusable_schedule_returns_none(self):
        assert sched_mod.next_run_at(_schedule_row(schedule_time="9am")) is None
        assert sched_mod.next_run_at(_schedule_row(schedule_tz="Asia/Kolkatta")) is None


class TestSyncPicksUpNudgeToggle(_SyncTestBase):
    """Turning the missed-standup nudge on from the dashboard must take effect
    on the next sync, not on the next pod restart.

    The reconciler only re-registers a schedule whose trigger fingerprint has
    changed. `nudge_missing` was missing from that fingerprint, so switching it
    on saved to the DB, read back correctly through the API, and produced no
    job at all until the process was restarted.
    """

    def test_toggling_nudge_on_registers_the_job(self):
        off = _schedule_row()
        off["nudge_missing"] = False
        self.sync(_make_db(schedules=[off], installations=[_installation_row()]))
        assert self.scheduler.get_job("nudge_missing_T1_1") is None

        on = _schedule_row()
        on["nudge_missing"] = True
        on["nudge_minutes_before"] = 25
        self.sync(_make_db(schedules=[on], installations=[_installation_row()]))
        assert self.scheduler.get_job("nudge_missing_T1_1") is not None

    def test_changing_the_lead_time_moves_the_job(self):
        on = _schedule_row()
        on["nudge_missing"] = True
        on["nudge_minutes_before"] = 25
        self.sync(_make_db(schedules=[on], installations=[_installation_row()]))
        first = self.scheduler.get_job("nudge_missing_T1_1").trigger

        later = dict(on, nudge_minutes_before=5)
        self.sync(_make_db(schedules=[later], installations=[_installation_row()]))
        assert str(self.scheduler.get_job("nudge_missing_T1_1").trigger) != str(first)

    def test_deleting_the_schedule_removes_the_nudge_job(self):
        on = _schedule_row()
        on["nudge_missing"] = True
        self.sync(_make_db(schedules=[on], installations=[_installation_row()]))
        assert self.scheduler.get_job("nudge_missing_T1_1") is not None

        self.sync(_make_db(schedules=[], installations=[_installation_row()]))
        assert self.scheduler.get_job("nudge_missing_T1_1") is None


class TestDeliveryFailureIsPrivate:
    """Failed standup DMs are the installer's business, not the channel's."""

    def test_the_installer_is_told_not_the_channel(self):
        client = MagicMock()
        db = MagicMock()
        db.get_installation.return_value = {"installed_by_user_id": "UOWNER"}
        with patch_modules({"src.core.db": db}):
            sched_mod._notify_delivery_failure(client, "T1", "CSTANDUP", 2, 5, "Team Standup")
        kwargs = client.chat_postMessage.call_args.kwargs
        assert kwargs["channel"] == "UOWNER"
        assert "2 of 5 people" in kwargs["text"]
        assert "—" not in kwargs["text"]

    def test_nothing_is_posted_without_an_installer(self):
        client = MagicMock()
        db = MagicMock()
        db.get_installation.return_value = {}
        with patch_modules({"src.core.db": db}):
            sched_mod._notify_delivery_failure(client, "T1", "CSTANDUP", 1, 1)
        client.chat_postMessage.assert_not_called()


class TestLocalTimeMode(_SyncTestBase):
    """#333: a local time standup asks each person at their own time."""

    def _local_db(self, **overrides):
        row = _schedule_row(time_mode="local", schedule_tz="America/Los_Angeles", nudge_missing=True, **overrides)
        db = _make_db(schedules=[row], installations=[_installation_row()])
        db.get_standup_schedule.return_value = row
        db.get_active_members.return_value = [
            {"user_id": "U1", "real_name": "Aiko", "tz": "Asia/Tokyo"},
            {"user_id": "U2", "real_name": "Priya", "tz": "America/Los_Angeles"},
        ]
        db.is_skipped_today.return_value = False
        db.is_on_vacation.return_value = False
        db.get_today_standups.return_value = []
        return db

    def test_registers_ticks_on_the_same_job_ids(self):
        self.sync(self._local_db())
        job = self.scheduler.get_job("schedule_T1_1")
        assert job.func is sched_mod._local_time_tick
        assert job.args[-1] == "standup"
        assert self.scheduler.get_job("reminder_schedule_T1_1").args[-1] == "reminder"
        assert self.scheduler.get_job("nudge_local_T1_1").args[-1] == "nudge"
        assert self.scheduler.get_job("weekend_reminder_schedule_T1_1") is None
        # The report and the closing nudge stay single, in the reference zone.
        assert self.scheduler.get_job("report_schedule_T1_1").func is sched_mod._post_scheduled_report
        assert self.scheduler.get_job("nudge_missing_T1_1").func is sched_mod._nudge_missing

    def test_switching_mode_reregisters(self):
        db = self._local_db()
        db.get_all_active_schedules.return_value = [_schedule_row()]
        self.sync(db)
        assert self.scheduler.get_job("schedule_T1_1").func is sched_mod._send_standup_to_workspace
        self.sync(self._local_db())
        assert self.scheduler.get_job("schedule_T1_1").func is sched_mod._local_time_tick

    def test_tick_dms_only_the_zone_that_is_due(self):
        db = self._local_db()
        # 10:00 in Tokyo on Wednesday 2026-12-16.
        now = sched_mod.datetime(2026, 12, 16, 1, 0, tzinfo=sched_mod.timezone.utc)
        with (
            patch_modules({"src.core.db": db}),
            patch.object(sched_mod, "WebClient"),
            patch.object(sched_mod, "is_company_holiday", return_value=False),
            patch.object(sched_mod.state_store, "blocks_scheduled_dm", return_value=False),
            patch.object(sched_mod.state_store, "start"),
            patch.object(sched_mod, "_slack_dm_with_retry") as dm,
            patch.object(sched_mod, "datetime", wraps=sched_mod.datetime) as dt,
        ):
            dt.now.return_value = now
            sched_mod._local_time_tick("T1", "xoxb-test", 1, "standup")
        assert [c.args[1] for c in dm.call_args_list] == ["U1"]

    def test_tick_with_nothing_due_touches_no_slack(self):
        db = self._local_db()
        now = sched_mod.datetime(2026, 12, 16, 12, 0, tzinfo=sched_mod.timezone.utc)
        with (
            patch_modules({"src.core.db": db}),
            patch.object(sched_mod, "WebClient") as client_cls,
            patch.object(sched_mod, "datetime", wraps=sched_mod.datetime) as dt,
        ):
            dt.now.return_value = now
            sched_mod._local_time_tick("T1", "xoxb-test", 1, "standup")
        client_cls.assert_not_called()

    def test_answers_are_dated_in_the_members_zone(self):
        db = self._local_db()
        db.get_member_tz.return_value = "Asia/Tokyo"
        with (
            patch_modules({"src.core.db": db}),
            patch.object(sched_mod, "local_today", side_effect=lambda tz: tz) as today,
        ):
            assert sched_mod.standup_local_date("T1", 1, "U1") == "Asia/Tokyo"
            today.reset_mock()
            db.get_standup_schedule.return_value = _schedule_row()
            assert sched_mod.standup_local_date("T1", 1, "U1") == "Europe/Amsterdam"

    def test_next_run_is_the_earliest_member_zone(self):
        row = _schedule_row(time_mode="local", schedule_tz="America/Los_Angeles")
        # 09:30 in Tokyo, 16:30 the day before in Los Angeles.
        now = sched_mod.datetime(2026, 12, 16, 0, 30, tzinfo=sched_mod.timezone.utc)
        alone = sched_mod.next_run_at(row, now)
        with_tokyo = sched_mod.next_run_at(row, now, zones={"Asia/Tokyo"})
        assert with_tokyo < alone
        assert with_tokyo.astimezone(sched_mod.timezone.utc).hour == 1

    def test_closing_nudge_skips_people_nudged_after_their_own_dm(self):
        db = self._local_db()
        db.get_standups_for_schedule.return_value = []
        roster = MagicMock()
        roster.eligible_members.return_value = [MagicMock(user_id="U1"), MagicMock(user_id="U2")]
        client = MagicMock()
        with (
            patch_modules({"src.core.db": db, "src.core.roster": roster}),
            patch.object(sched_mod, "is_company_holiday", return_value=False),
            patch.object(sched_mod, "_fresh_bot_token", return_value="xoxb-test"),
            patch("slack_sdk.WebClient", return_value=client),
        ):
            sched_mod._nudge_missing("T1", "xoxb-test", 1)
            assert [c.kwargs["channel"] for c in client.chat_postMessage.call_args_list] == ["U2"]
            client.reset_mock()
            sched_mod._nudge_missing("T1", "xoxb-test", 1, due_zones={"Asia/Tokyo": sched_mod.date(2026, 12, 16)})
            assert [c.kwargs["channel"] for c in client.chat_postMessage.call_args_list] == ["U1"]

    def test_weekend_reminder_follows_each_persons_friday(self):
        db = self._local_db(weekend_reminder=True)
        self.sync(db)
        assert self.scheduler.get_job("weekend_reminder_schedule_T1_1").args[-1] == "weekend"
        # 10:00 Friday in Tokyo is 01:00 UTC Friday 2026-12-18; Thursday's is not a match.
        for when, expected in (((2026, 12, 18, 1, 0), ["U1"]), ((2026, 12, 17, 1, 0), [])):
            with (
                patch_modules({"src.core.db": db}),
                patch.object(sched_mod, "_send_reminder_to_workspace") as remind,
                patch.object(sched_mod, "datetime", wraps=sched_mod.datetime) as dt,
            ):
                dt.now.return_value = sched_mod.datetime(*when, tzinfo=sched_mod.timezone.utc)
                sched_mod._local_time_tick("T1", "xoxb-test", 1, "weekend")
            zones = list(remind.call_args.kwargs["due_zones"]) if remind.called else []
            assert (["U1"] if zones == ["Asia/Tokyo"] else []) == expected
