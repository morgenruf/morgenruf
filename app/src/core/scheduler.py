"""Scheduler — per-workspace standup cron jobs backed by PostgreSQL config."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import pytz
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED
from apscheduler.executors.base import run_job
from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from slack_sdk import WebClient

try:
    from opentelemetry import trace as _otel_trace
    from opentelemetry.trace import Status, StatusCode
except ImportError:  # tracing is optional
    _otel_trace = None

from src.core import local_time, metrics
from src.core.schedule_validation import schedule_config_error
from src.core.slack_users import (
    fetch_human_users,
    fetch_workspace_directory,
    is_dead_install,
    member_profile,
)
from src.core.state import state_store
from src.core.timezones import canonical_tz, local_today
from src.core.workspace_calendar import is_company_holiday

# Refresh bot tokens this many seconds before their stated expiry.
_TOKEN_REFRESH_LEEWAY_SECS = 15 * 60

# Error substrings Slack returns when a bot token is no longer usable.
_AUTH_ERROR_MARKERS = ("token_expired", "invalid_auth", "token_revoked", "not_authed")

# Slack errors that no retry can fix: the workspace uninstalled the app, revoked
# the token, or no longer exists. A standup that hits one of these (after the
# token refresh has already been tried) is skipped until the next scheduled run.
_PERMANENT_AUTH_ERRORS = ("token_revoked", "invalid_auth", "account_inactive", "team_disabled", "not_authed")

# Delays before each retry of a standup that failed for any other reason
# (network, rate limit, a Slack outage). Three tries, then wait for the next
# scheduled run. Unbounded retries once re-queued a revoked workspace every
# minute for as long as the pod stayed up.
_STANDUP_RETRY_DELAYS = (60, 300, 900)

logger = logging.getLogger(__name__)

# Module-level scheduler reference so oauth.py can access it after startup
_scheduler: Optional[BackgroundScheduler] = None


def get_scheduler() -> Optional[BackgroundScheduler]:
    return _scheduler


def _refresh_bot_token_if_needed(team_id: str, inst: dict) -> str | None:
    """Proactively refresh an expiring/expired bot token via oauth.v2.access.

    Returns the new bot_token on success, None if refresh wasn't possible/needed.
    """
    refresh_token = inst.get("bot_refresh_token")
    expires_at = inst.get("bot_token_expires_at")
    if not refresh_token or not expires_at:
        return None
    try:
        if isinstance(expires_at, datetime):
            expiry_epoch = expires_at.timestamp()
        else:
            expiry_epoch = float(expires_at)
    except Exception:
        return None
    if expiry_epoch - time.time() > _TOKEN_REFRESH_LEEWAY_SECS:
        return None

    client_id = os.environ.get("SLACK_CLIENT_ID", "")
    client_secret = os.environ.get("SLACK_CLIENT_SECRET", "")
    if not client_id or not client_secret:
        logger.warning("Cannot refresh bot token for %s: SLACK_CLIENT_ID/SECRET missing", team_id)
        return None

    try:
        resp = WebClient().oauth_v2_access(
            client_id=client_id,
            client_secret=client_secret,
            grant_type="refresh_token",
            refresh_token=refresh_token,
        )
    except Exception as exc:
        logger.warning("Token refresh failed for team %s: %s", team_id, exc)
        return None

    new_token = resp.get("access_token")
    new_refresh = resp.get("refresh_token") or refresh_token
    expires_in = int(resp.get("expires_in") or 0)
    if not new_token:
        return None

    new_expires_at = (
        datetime.fromtimestamp(time.time() + expires_in, tz=timezone.utc).isoformat() if expires_in > 0 else None
    )
    try:
        import src.core.db as db  # noqa: PLC0415

        db.save_installation(
            team_id=team_id,
            team_name=inst.get("team_name") or "",
            bot_token=new_token,
            bot_user_id=inst.get("bot_user_id") or "",
            app_id=inst.get("app_id") or "",
            installed_by_user_id=inst.get("installed_by_user_id"),
            bot_refresh_token=new_refresh,
            bot_token_expires_at=new_expires_at,
        )
        logger.info("Refreshed bot token for team %s (expires in %ss)", team_id, expires_in)
    except Exception as exc:
        logger.warning("Refreshed bot token but failed to persist for %s: %s", team_id, exc)
    return new_token


def _fresh_bot_token(team_id: str, fallback_token: str) -> str:
    """Return the latest bot_token from the DB, refreshing via OAuth if near/past expiry."""
    try:
        import src.core.db as db  # noqa: PLC0415

        inst = db.get_installation(team_id)
        if inst:
            refreshed = _refresh_bot_token_if_needed(team_id, inst)
            if refreshed:
                return refreshed
            if inst.get("bot_token"):
                return inst["bot_token"]
    except Exception:
        pass
    return fallback_token


def _is_auth_error(exc: Exception) -> bool:
    """True if a Slack API exception looks like an auth/token failure."""
    msg = str(exc).lower()
    return any(marker in msg for marker in _AUTH_ERROR_MARKERS)


def _force_refresh_bot_token(team_id: str) -> str | None:
    """Force a refresh regardless of stored expiry. Returns new bot_token or None."""
    try:
        import src.core.db as db  # noqa: PLC0415

        inst = db.get_installation(team_id)
        if not inst:
            return None
        inst = dict(inst)
        # Lie about the expiry so _refresh_bot_token_if_needed always fires.
        inst["bot_token_expires_at"] = datetime.now(tz=timezone.utc)
        return _refresh_bot_token_if_needed(team_id, inst)
    except Exception as exc:
        logger.warning("Force refresh failed for %s: %s", team_id, exc)
        return None


def _alert_token_refresh_failure(team_id: str, reason: str) -> None:
    """Loud alert when a refresh attempt fails — workspace likely needs to reinstall."""
    logger.error(
        "TOKEN_REFRESH_FAILURE team=%s reason=%s — workspace may need to reinstall Morgenruf",
        team_id,
        reason,
    )
    ops_email = os.environ.get("MORGENRUF_OPS_EMAIL", "").strip()
    if not ops_email:
        return
    try:
        import resend  # type: ignore[import]  # noqa: PLC0415
    except ImportError:
        return
    api_key = os.environ.get("RESEND_API_KEY", "")
    if not api_key:
        return
    try:
        resend.api_key = api_key
        resend.Emails.send(
            {
                "from": "alerts@morgenruf.dev",
                "to": ops_email,
                "subject": f"[Morgenruf] Token refresh failed for team {team_id}",
                "html": (
                    f"<p>Bot-token refresh failed for team <code>{team_id}</code>.</p>"
                    f"<p><b>Reason:</b> {reason}</p>"
                    "<p>Scheduled standups for this workspace will fail until the workspace reinstalls Morgenruf.</p>"
                ),
            }
        )
    except Exception as exc:
        logger.warning("Failed to send ops alert email for %s: %s", team_id, exc)


def _slack_error_code(exc: Exception) -> str:
    """The Slack error code behind an exception, such as "token_revoked", or "" if none."""
    response = getattr(exc, "response", None)
    try:
        code = response.get("error") if response is not None else None
    except Exception:
        code = None
    if code:
        return str(code)
    msg = str(exc).lower()
    return next((marker for marker in _PERMANENT_AUTH_ERRORS if marker in msg), "")


def _call_with_auth_retry(team_id: str, client: WebClient, func):
    """Invoke func(client); on auth error, refresh the token and retry once with the same client.

    The retry mutates `client.token` in place so follow-on calls from the caller also benefit.
    """
    try:
        return func(client)
    except Exception as exc:
        if not _is_auth_error(exc):
            raise
        new_token = _force_refresh_bot_token(team_id)
        if not new_token:
            _alert_token_refresh_failure(team_id, str(exc))
            raise
        client.token = new_token
        return func(client)


def _schedule_standup_retry(
    team_id: str,
    bot_token: str,
    channel_id: str,
    schedule_id: int | None,
    delay_seconds: int = 60,
    attempt: int = 1,
    due_zones: dict | None = None,
) -> None:
    """Enqueue a one-shot retry of a failed standup run after the token has been refreshed."""
    if _scheduler is None:
        return
    retry_id = f"standup_retry_{team_id}_{schedule_id or 'workspace'}_{int(time.time())}"
    try:
        _scheduler.add_job(
            _send_standup_to_workspace,
            trigger=DateTrigger(run_date=datetime.now(tz=timezone.utc) + timedelta(seconds=delay_seconds)),
            args=[team_id, bot_token, channel_id, schedule_id],
            kwargs={"retry_attempt": attempt, "due_zones": due_zones},
            id=retry_id,
            name=f"Retry standup {attempt} for {team_id}/{schedule_id or 'workspace'}",
            replace_existing=False,
        )
        logger.info("Queued retry %s for standup %s/%s in %ss", attempt, team_id, schedule_id, delay_seconds)
    except Exception as exc:
        logger.warning("Could not queue standup retry for %s/%s: %s", team_id, schedule_id, exc)


def _refresh_all_tokens_job() -> None:
    """Background job: refresh any bot tokens nearing expiry across all installations."""
    try:
        import src.core.db as db  # noqa: PLC0415

        installations = db.get_all_installations()
    except Exception as exc:
        logger.warning("Background token refresh: could not load installations: %s", exc)
        return
    refreshed = 0
    for inst in installations:
        team_id = inst.get("team_id")
        if not team_id:
            continue
        try:
            if _refresh_bot_token_if_needed(team_id, inst):
                refreshed += 1
        except Exception as exc:
            logger.warning("Background token refresh for %s failed: %s", team_id, exc)
    if refreshed:
        logger.info("Background token refresh: refreshed %d token(s)", refreshed)


def _slack_dm_with_retry(
    client: WebClient,
    user_id: str,
    max_retries: int = 2,
    team_id: str | None = None,
    **msg_kwargs,
) -> bool:
    """Open a DM and send a message, retrying on transient failures. Returns True on success.

    If `team_id` is provided, a Slack auth error (expired/invalid token) triggers a single
    force-refresh of the bot token and an immediate retry with the new token.
    """
    auth_refresh_tried = False
    for attempt in range(max_retries + 1):
        try:
            dm = client.conversations_open(users=user_id)
            dm_channel = dm["channel"]["id"]
            client.chat_postMessage(channel=dm_channel, **msg_kwargs)
            return True
        except Exception as exc:
            # Reactive token refresh on auth error — try once, then retry the same attempt.
            if team_id and not auth_refresh_tried and _is_auth_error(exc):
                auth_refresh_tried = True
                new_token = _force_refresh_bot_token(team_id)
                if new_token:
                    client.token = new_token
                    continue  # retry without burning an attempt
                _alert_token_refresh_failure(team_id, str(exc))
                raise
            if attempt == max_retries:
                raise
            time.sleep(1.5**attempt)  # 1s, 1.5s
    return False


def _minutes(n) -> str:  # noqa: ANN001
    return f"{n} minute{'' if n == 1 else 's'}"


def _notify_delivery_failure(
    client: WebClient,
    team_id: str,
    channel_id: str,
    failed_count: int,
    total_count: int,
    standup_name: str = "",
) -> None:
    """Tell whoever installed Morgenruf, privately, that some standup DMs failed.

    This used to be posted in the standup channel, in front of the whole team,
    about something only an admin can look into.
    """
    if failed_count == 0:
        return
    try:
        import src.core.db as db  # noqa: PLC0415

        owner = (db.get_installation(team_id) or {}).get("installed_by_user_id")
    except Exception as exc:
        logger.warning("Could not find who to tell about failed standup DMs in %s: %s", team_id, exc)
        return
    if not owner:
        return
    name = standup_name or "the standup"
    where = f" in <#{channel_id}>" if channel_id else ""
    try:
        client.chat_postMessage(
            channel=owner,
            text=(
                f"⚠️ I couldn't send {name}{where} to {failed_count} of {total_count} "
                f"{'person' if total_count == 1 else 'people'} today. "
                "This is usually a short Slack problem and they will get the next one as normal. "
                "If it keeps happening, check that those people are still active in Slack."
            ),
        )
    except Exception as exc:
        logger.warning("Could not tell %s about failed standup DMs: %s", owner, exc)


def standup_local_date(team_id: str, schedule_id: int | None = None, user_id: str | None = None) -> date:
    """Today's date in the timezone the relevant standup runs in.

    Answers, skips and reports are all keyed on this date, so every path that
    writes or reads them has to agree on it. The schedule's own timezone wins.
    Without a schedule, the schedule `user_id` is most likely doing now is
    used (the same pick an ad hoc standup session makes), then the workspace
    default, then UTC.

    A standup in local time mode asks each person at their own time, so its
    answers are filed under the person's own local date (#333).
    """
    import src.core.db as db  # noqa: PLC0415

    tz_name = None
    try:
        if schedule_id:
            schedule = db.get_standup_schedule(team_id, schedule_id) or {}
        elif user_id:
            schedule = db.get_schedule_for_user(team_id, user_id) or {}
        else:
            schedule = {}
        tz_name = schedule.get("schedule_tz")
        if user_id and local_time.is_local(schedule):
            tz_name = local_time.zone_or(db.get_member_tz(team_id, user_id), local_time.anchor_zone(schedule))
        if not tz_name:
            tz_name = (db.get_workspace_config(team_id) or {}).get("schedule_tz")
    except Exception as exc:
        logger.warning("Could not resolve standup timezone for %s/%s: %s", team_id, schedule_id or user_id, exc)
    return local_today(tz_name or "UTC")


def _schedule_today(team_id: str, schedule: dict | None) -> date:
    """Local today for a schedule row already in hand, else the workspace default."""
    tz_name = (schedule or {}).get("schedule_tz")
    if not tz_name:
        try:
            import src.core.db as db  # noqa: PLC0415

            tz_name = (db.get_workspace_config(team_id) or {}).get("schedule_tz")
        except Exception:
            tz_name = None
    return local_today(tz_name or "UTC")


def _send_standup_to_workspace(
    team_id: str,
    bot_token: str,
    channel_id: str,
    schedule_id: int | None = None,
    retry_attempt: int = 0,
    skip_answered: bool = False,
    due_zones: dict | None = None,
) -> None:
    """DM participants of a standup schedule (or all active members if no schedule).

    `skip_answered` leaves out anyone who already answered this standup on its
    local today. Scheduled runs do not need it; an on-demand run ("Send it
    now") does, or it would ask people a second time.

    `due_zones` is set by a local time standup's tick: only members whose own
    timezone is a key are asked, each for the local day it maps to.
    """
    bot_token = _fresh_bot_token(team_id, bot_token)
    try:
        import src.core.db as db  # noqa: PLC0415

        if schedule_id:
            schedule = db.get_standup_schedule(team_id, schedule_id)
            if not schedule or not schedule.get("active"):
                logger.info("Schedule %s inactive, skipping", schedule_id)
                return
            questions_raw = schedule.get("questions") or []
            if isinstance(questions_raw, str):
                import json as _json

                try:
                    questions_raw = _json.loads(questions_raw)
                except Exception:
                    questions_raw = []
            questions = questions_raw if questions_raw else None
            participants_filter = schedule.get("participants") or []
            channel_id = schedule.get("channel_id") or channel_id
            standup_name = schedule.get("name", "Team Standup")
            local_day = local_today(schedule.get("schedule_tz") or "UTC")
            local_mode = local_time.is_local(schedule)
            anchor = local_time.anchor_zone(schedule)
        else:
            local_mode = False
            anchor = "UTC"
            config = db.get_workspace_config(team_id) or {}
            qs = config.get("questions") or []
            if isinstance(qs, str):
                import json as _json

                try:
                    qs = _json.loads(qs)
                except Exception:
                    qs = []
            questions = qs if qs else None
            participants_filter = []
            standup_name = config.get("standup_name", "Team Standup")
            local_day = local_today(config.get("schedule_tz") or "UTC")

        # A local time standup checks each person's own day further down.
        if not local_mode and is_company_holiday(team_id, local_day):
            logger.info("Standup %s/%s not sent: %s is a company holiday", team_id, schedule_id, local_day)
            return

        members = db.get_active_members(team_id)
        if participants_filter:
            # Register anyone selected who has never interacted with the bot,
            # rather than silently dropping them from the delivery.
            members = resolve_participants(WebClient(token=bot_token), team_id, participants_filter, members)
    except Exception as exc:
        logger.error("Could not load data for standup %s/%s: %s", team_id, schedule_id, exc)
        return

    logger.info("Triggering standup for team %s (%d members)", team_id, len(members))

    # Verify bot token is still valid before DMing members. If the token is stale,
    # force-refresh once and retry with the new token before giving up.
    client = WebClient(token=bot_token)
    try:
        _call_with_auth_retry(team_id, client, lambda c: c.auth_test())
    except Exception as exc:
        code = _slack_error_code(exc)
        if code in _PERMANENT_AUTH_ERRORS:
            logger.warning(
                "Skipping standup %s/%s: Slack says %s, so the workspace must reinstall Morgenruf",
                team_id,
                schedule_id,
                code,
            )
            return
        if retry_attempt >= len(_STANDUP_RETRY_DELAYS):
            logger.error("Giving up on standup %s/%s after %s retries: %s", team_id, schedule_id, retry_attempt, exc)
            return
        logger.error("Bot token check failed for team %s, will retry: %s", team_id, exc)
        _schedule_standup_retry(
            team_id,
            bot_token,
            channel_id,
            schedule_id,
            delay_seconds=_STANDUP_RETRY_DELAYS[retry_attempt],
            attempt=retry_attempt + 1,
            due_zones=due_zones,
        )
        return
    bot_token = client.token  # pick up any refreshed token

    # Channel member sync: auto-add/remove participants based on Slack channel membership.
    # A synced standup asks the channel's people. When the channel cannot be
    # read or holds nobody, the run is skipped rather than falling back to
    # every member of the workspace.
    if schedule_id and channel_id:
        syncing = False
        try:
            schedule = db.get_standup_schedule(team_id, schedule_id)
            if schedule and schedule.get("sync_with_channel"):
                syncing = True
                channel_members = set()
                cursor = None
                while True:
                    resp = client.conversations_members(channel=channel_id, limit=500, cursor=cursor or "")
                    channel_members.update(resp.get("members", []))
                    cursor = resp.get("response_metadata", {}).get("next_cursor")
                    if not cursor:
                        break
                # Drop bots, apps and deactivated accounts. DMing them always
                # fails and shows up as a standup delivery error every run.
                # The same bulk users.list carries each person's profile, so a
                # synced member gets a name, email and timezone at no extra
                # API cost instead of showing up as a raw Slack id (#68).
                human_users = fetch_human_users(client, channel_members)
                channel_members = set(human_users)
                if not channel_members:
                    logger.warning(
                        "Standup %s/%s not sent: channel %s has nobody to ask", team_id, schedule_id, channel_id
                    )
                    return
                for uid, user in human_users.items():
                    try:
                        db.upsert_member(team_id, uid, **member_profile(user))
                    except Exception:
                        pass
                # Update participants list to match channel
                if channel_members:
                    db.update_standup_schedule(
                        team_id,
                        schedule_id,
                        participants=list(channel_members),
                    )
                    members = db.get_active_members(team_id)
                    members = [m for m in members if m["user_id"] in channel_members]
                logger.info("Synced %d channel members for schedule %s", len(channel_members), schedule_id)
        except Exception as exc:
            if syncing:
                logger.warning(
                    "Standup %s/%s not sent: could not read channel %s: %s", team_id, schedule_id, channel_id, exc
                )
                return
            logger.warning("Channel member sync failed for %s/%s: %s", team_id, schedule_id, exc)

    # Each person's standup day. One day for everyone, except in local time
    # mode, where it is the person's own date in their own timezone.
    member_day: dict[str, date] = {m["user_id"]: local_day for m in members}
    if local_mode:
        picked = []
        for member in members:
            zone = local_time.zone_or(member.get("tz"), anchor)
            if due_zones is not None:
                if zone not in due_zones:
                    continue
                day = due_zones[zone]
            else:
                day = local_today(zone)
            if is_company_holiday(team_id, day):
                continue
            member_day[member["user_id"]] = day
            picked.append(member)
        members = picked
        if not members:
            return

    answered: set[str] = set()
    if skip_answered:
        try:
            import src.core.db as db  # noqa: PLC0415

            for day in {member_day[m["user_id"]] for m in members}:
                answered |= {
                    row.get("user_id")
                    for row in db.get_today_standups(team_id, for_date=day)
                    if (not schedule_id or row.get("schedule_id") in (schedule_id, None))
                    and member_day.get(row.get("user_id")) == day
                }
        except Exception as exc:
            logger.warning("could not read today's answers for %s: %s", team_id, exc)

    failed_count = 0
    dm_count = 0
    for member in members:
        user_id = member["user_id"]
        cache_key = f"{team_id}:{user_id}"
        if user_id in answered:
            logger.debug("Skipping %s: already answered today", user_id)
            continue
        try:
            if state_store.blocks_scheduled_dm(cache_key, schedule_id):
                logger.debug("Skipping %s — already has active session", user_id)
                continue

            # Check if user skipped today
            try:
                import src.core.db as db  # noqa: PLC0415

                if db.is_skipped_today(team_id, user_id, for_date=member_day.get(user_id, local_day)):
                    logger.debug("Skipping %s — user opted out today", user_id)
                    continue
            except Exception as e:
                logger.warning(
                    "Unexpected error in _send_standup_to_workspace checking skip status for %s: %s", user_id, e
                )

            try:
                import src.core.db as db  # noqa: PLC0415

                if db.is_on_vacation(team_id, user_id):
                    logger.debug("Skipping %s — on vacation", user_id)
                    continue
            except Exception as e:
                logger.warning(
                    "Unexpected error in _send_standup_to_workspace checking vacation for %s: %s", user_id, e
                )

            dm_count += 1

            # Send DM first — only start session if delivery succeeds
            from src.core.schedule_validation import DEFAULT_QUESTIONS  # noqa: PLC0415
            from src.modules.standup.blocks import standup_dm_message  # noqa: PLC0415

            default_questions = questions or list(DEFAULT_QUESTIONS)
            dm_msg = standup_dm_message(default_questions, standup_name)
            _slack_dm_with_retry(client, user_id, team_id=team_id, text=f"🌅 Time for {standup_name}", **dm_msg)

            state_store.start(
                cache_key,
                channel_id,
                team_id=team_id,
                questions=questions,
                standup_name=standup_name,
                schedule_id=schedule_id,
            )
            logger.info("Sent standup DM to %s / %s", team_id, user_id)
        except Exception as exc:
            failed_count += 1
            logger.error("Failed to DM %s / %s: %s", team_id, user_id, exc)

    if failed_count > 0:
        _notify_delivery_failure(client, team_id, channel_id, failed_count, dm_count, standup_name)


def participation_pct(stats: list[dict] | None) -> int:
    """Percentage of enrolled members who responded, for the low_participation rule.

    Only people who are actually in a standup can respond. Dividing by the whole
    workspace meant a rule set to fire below 50 percent fired every day no matter
    how the enrolled team was doing, which trains people to ignore it (#82).

    Rows that predate the `enrolled` flag count as enrolled, so a stale cache or
    an older code path never makes the number worse than it was before.
    Returns 100 when nobody was asked, so an empty team never trips the rule.
    """
    enrolled = [s for s in (stats or []) if s.get("enrolled", True)]
    if not enrolled:
        return 100
    responded = sum(1 for s in enrolled if (s.get("responses") or 0) > 0)
    return int(responded / len(enrolled) * 100)


def resolve_participants(client, team_id: str, participants, members: list[dict]) -> list[dict]:
    """Return the member rows for `participants`, registering anyone unknown.

    Delivery used to start from `get_active_members` and intersect with the
    schedule's participant list, so a person picked in the dashboard who had
    never interacted with the bot was silently dropped: listed on the standup,
    never DMed, and counted in the total. On the live workspace one schedule
    listed 15 participants and could reach exactly 1 of them.

    Anyone already known keeps their stored `active` flag, so an opt-out is
    still honoured. Anyone unknown is looked up once, filtered for bots, stored,
    and included. A Slack lookup failure leaves them out of this run rather than
    guessing, and the next run retries.
    """
    import src.core.db as db  # noqa: PLC0415

    wanted = [p for p in (participants or []) if p]
    if not wanted:
        return members

    known = {m["user_id"]: m for m in members}
    resolved = [known[uid] for uid in wanted if uid in known]

    unknown = [uid for uid in wanted if uid not in known]
    if not unknown:
        return resolved

    # Someone in the list who is stored but inactive opted out; do not re-add.
    try:
        opted_out = {m["user_id"] for m in db.get_all_members(team_id) if not m.get("active")}
    except Exception:
        opted_out = set()
    unknown = [uid for uid in unknown if uid not in opted_out]
    if not unknown:
        return resolved

    try:
        found = fetch_human_users(client, unknown)
    except Exception as exc:
        logger.warning("Could not resolve %d unknown participants for %s: %s", len(unknown), team_id, exc)
        return resolved

    for uid, user in found.items():
        profile = member_profile(user)
        # fetch_human_users returns an empty object for someone it kept only
        # because Slack could not be reached. Deliver to them anyway, but do not
        # write a member row with no name; that is what left raw Slack ids in the
        # dashboard (#68). The next run retries the lookup.
        if user:
            try:
                db.upsert_member(team_id, uid, **profile)
                logger.info("Registered participant %s for %s on first delivery", uid, team_id)
            except Exception as exc:
                logger.warning("Could not register participant %s for %s: %s", uid, team_id, exc)
        resolved.append({"user_id": uid, "real_name": profile.get("real_name") or uid})

    dropped = len(wanted) - len(resolved)
    if dropped:
        logger.warning("Standup for %s lists %d participants but can reach %d", team_id, len(wanted), len(resolved))
    return resolved


def _send_reminder_to_workspace(
    team_id: str,
    bot_token: str,
    reminder_minutes: int,
    schedule_id: int | None = None,
    due_zones: dict | None = None,
) -> None:
    """DM active members a heads-up before standup time.

    `due_zones` is set by a local time standup's tick, as for the DM itself.
    """
    bot_token = _fresh_bot_token(team_id, bot_token)
    try:
        import src.core.db as db  # noqa: PLC0415

        members = db.get_active_members(team_id)
        standup_label: str | None = None

        # Filter to schedule participants if this is a schedule-specific reminder
        if schedule_id is not None:
            sched = db.get_standup_schedule(team_id, schedule_id)
            if not sched or not sched.get("active"):
                logger.info("Schedule %s inactive, skipping reminder", schedule_id)
                return
            # Prefer the schedule's display name; fall back to channel + time
            # so the reminder is always identifiable when a user belongs to
            # multiple schedules.
            name = (sched.get("name") or "").strip()
            if name:
                standup_label = name
            else:
                chan = sched.get("channel_id") or ""
                when = sched.get("schedule_time") or ""
                parts = []
                if chan:
                    parts.append(f"<#{chan}>")
                if when:
                    parts.append(f"at {when}")
                if parts:
                    standup_label = " ".join(parts)
            participants = sched.get("participants") or []
            if participants:
                members = resolve_participants(WebClient(token=bot_token), team_id, participants, members)
        # The skip check has to use the standup's own day, the same one the
        # skip was written under.
        local_day = _schedule_today(team_id, sched if schedule_id is not None else None)
        member_day = {m["user_id"]: local_day for m in members}
        if due_zones is not None:
            anchor = local_time.anchor_zone(sched)
            picked = []
            for member in members:
                zone = local_time.zone_or(member.get("tz"), anchor)
                if zone in due_zones and not is_company_holiday(team_id, due_zones[zone]):
                    member_day[member["user_id"]] = due_zones[zone]
                    picked.append(member)
            members = picked
    except Exception as exc:
        logger.error("Could not load members for reminder %s: %s", team_id, exc)
        return
    if due_zones is None and is_company_holiday(team_id, local_day):
        logger.info("Reminder %s/%s not sent: %s is a company holiday", team_id, schedule_id, local_day)
        return
    client = WebClient(token=bot_token)
    for member in members:
        user_id = member["user_id"]
        try:
            import src.core.db as db  # noqa: PLC0415

            if db.is_skipped_today(team_id, user_id, for_date=member_day[user_id]):
                continue
            label = f" for *{standup_label}*" if standup_label else ""
            _slack_dm_with_retry(
                client,
                user_id,
                team_id=team_id,
                text=f"⏰ Standup{label} starts in *{_minutes(reminder_minutes)}*. Get ready! 🚀",
            )
        except Exception as exc:
            logger.warning("Failed reminder DM to %s / %s: %s", team_id, user_id, exc)

    # low_participation rules are evaluated when the report is posted, not
    # here. Before the standup nobody has answered yet, so a check at this
    # point always saw 0 percent and fired every day.


def _send_weekly_digest(team_id: str, bot_token: str) -> None:
    """Send a weekly summary email to whoever opted in to setup emails.

    The address is the installer's, from Slack, so it needs their explicit
    opt-in (src/core/email_consent.py). Without one nothing is sent.
    """
    try:
        import src.core.db as db  # noqa: PLC0415
        from src.modules.standup.mailer import send_weekly_digest  # noqa: PLC0415

        inst = db.get_installation(team_id)
        if not inst:
            return
        consent = db.setup_email_consent(team_id)
        if not consent:
            logger.info("Weekly digest for %s skipped: nobody opted in to email", team_id)
            return
        email = db.get_member_email(team_id, consent.get("user_id", "")) or ""
        if not email or db.email_is_suppressed(email):
            return
        stats = db.get_dashboard_stats(team_id)
        participation = db.get_participation_stats(team_id, days=7)
        send_weekly_digest(
            to_email=email,
            team_name=inst.get("team_name", team_id),
            stats=stats,
            participation=participation,
        )
    except Exception as exc:
        logger.warning("Weekly digest failed for %s: %s", team_id, exc)


def _send_manager_digest(team_id: str, schedule_id: int | None = None) -> None:
    """Email today's standup answers.

    With a schedule_id this covers that standup only and goes to that
    standup's own recipient. Without one it is the workspace-wide digest,
    which sends every standup to a single address: unusable for a workspace
    running several, since each lead would receive the other teams' answers.
    """
    try:
        import src.core.db as db  # noqa: PLC0415
        from src.modules.standup.mailer import send_manager_digest  # noqa: PLC0415

        inst = db.get_installation(team_id)
        workspace_name = inst.get("team_name", team_id) if inst else team_id

        if schedule_id:
            schedule = db.get_standup_schedule(team_id, schedule_id)
            if not schedule or not schedule.get("digest_enabled"):
                return
            to = (schedule.get("digest_email") or "").strip()
            if not to:
                return
            local_day = _schedule_today(team_id, schedule)
            date_str = local_day.isoformat()
            standups = db.get_standups_for_schedule(team_id, schedule_id, days=1, for_date=local_day)
            if not standups:
                logger.info("schedule digest %s: nothing answered today", schedule_id)
                return
            scope_label = schedule.get("name") or workspace_name
        else:
            config = db.get_workspace_config(team_id)
            if not config or not config.get("manager_digest_enabled"):
                return
            to = (config.get("manager_email") or "").strip()
            if not to:
                return
            date_str = local_today(config.get("schedule_tz") or "UTC").isoformat()
            standups = db.get_standups(team_id, from_date=date_str, to_date=date_str)
            scope_label = ""

        send_manager_digest(
            manager_email=to,
            workspace_name=workspace_name,
            standups=standups,
            date_str=date_str,
            scope_label=scope_label,
        )
    except Exception as exc:
        logger.warning("Digest failed for %s/%s: %s", team_id, schedule_id or "workspace", exc)


def _nudge_missing(team_id: str, bot_token: str, schedule_id: int, due_zones: dict | None = None) -> None:
    """Privately remind whoever has not filed, shortly before the window closes.

    A DM rather than a channel post, deliberately. Naming people in a channel
    produces compliance through embarrassment: the answers get shorter and less
    honest, and the bot becomes something the team works around.

    Every existing way of saying "not today" is honoured, because a nudge that
    ignores them is worse than no nudge at all: people on leave, anyone who has
    skipped today, and anyone not on this standup.

    In local time mode each person is nudged once, at whichever comes first:
    two hours after their own DM (`due_zones`, from their tick) or this
    closing nudge in the reference zone (see local_time.nudge_branch).
    """
    import src.core.db as db  # noqa: PLC0415
    from src.core.roster import eligible_members  # noqa: PLC0415

    try:
        schedule = db.get_standup_schedule(team_id, schedule_id)
        if not schedule or not schedule.get("active") or not schedule.get("nudge_missing"):
            return

        participants = [p for p in (schedule.get("participants") or []) if p]
        if not participants:
            return

        # Vacation and deactivation are handled here, by construction.
        eligible = {m.user_id for m in eligible_members(team_id)}
        # Answers and skips are filed under the schedule's local day, so that
        # is the day to look them up by. The UTC date nagged a Sydney team
        # every morning for answers they had already given.
        local_day = _schedule_today(team_id, schedule)
        day_of = {uid: local_day for uid in participants}
        if local_time.is_local(schedule):
            anchor = local_time.anchor_zone(schedule)
            zones = {m["user_id"]: local_time.zone_or(m.get("tz"), anchor) for m in db.get_active_members(team_id)}
            picked = []
            for uid in participants:
                zone = zones.get(uid, anchor)
                if due_zones is None:
                    wanted = local_time.nudge_branch(schedule, zone, local_day) == "close"
                else:
                    wanted = zone in due_zones and (local_time.nudge_branch(schedule, zone, due_zones[zone]) == "early")
                    if wanted:
                        day_of[uid] = due_zones[zone]
                if wanted and not is_company_holiday(team_id, day_of[uid]):
                    picked.append(uid)
            participants = picked
        elif is_company_holiday(team_id, local_day):
            logger.info("nudge %s: %s is a company holiday", schedule_id, local_day)
            return
        answered = {
            (row["user_id"], day)
            for day in set(day_of[uid] for uid in participants)
            for row in db.get_standups_for_schedule(team_id, schedule_id, days=1, for_date=day)
        }

        outstanding = [
            uid
            for uid in participants
            if uid in eligible
            and (uid, day_of[uid]) not in answered
            and not db.is_skipped_today(team_id, uid, for_date=day_of[uid])
        ]
        if not outstanding:
            logger.info("nudge %s: everyone has filed", schedule_id)
            return

        bot_token = _fresh_bot_token(team_id, bot_token)
        if not bot_token:
            return
        from slack_sdk import WebClient  # noqa: PLC0415

        client = WebClient(token=bot_token)
        name = schedule.get("name") or "standup"
        minutes = int(schedule.get("nudge_minutes_before") or 20)
        if due_zones is None:
            lead = f"Your {name} closes in about {_minutes(minutes)} and I have not heard from you. "
        else:
            lead = f"You have not filed your {name} yet. "
        for user_id in outstanding:
            try:
                client.chat_postMessage(
                    channel=user_id,
                    text=lead + "Send me `standup` to file it, or `skip` if today is not one for it.",
                )
            except Exception as exc:
                logger.info("nudge %s: could not DM %s (%s)", schedule_id, user_id, exc)
        logger.info("nudge %s: reminded %d of %d", schedule_id, len(outstanding), len(participants))
    except Exception:
        logger.exception("nudge failed for %s/%s", team_id, schedule_id)


def _post_scheduled_report(team_id: str, bot_token: str, channel_id: str, schedule_id: int | None = None) -> None:
    """Post the standup report at the scheduled report_time, regardless of completion."""
    bot_token = _fresh_bot_token(team_id, bot_token)
    try:
        import json as _json

        import src.core.db as db  # noqa: PLC0415

        # The schedule is loaded first because its timezone decides which day
        # "today" is. The UTC date skipped a Sydney 10:00 report every day,
        # since its answers were filed under the local date.
        sched_cfg = {}
        if schedule_id:
            sched_cfg = db.get_standup_schedule(team_id, schedule_id) or {}
        if not sched_cfg:
            try:
                sched_cfg = db.get_standup_schedule_for_channel(team_id, channel_id) or {}
            except Exception:
                pass
        local_day = _schedule_today(team_id, sched_cfg)
        if is_company_holiday(team_id, local_day):
            # No standup was sent, so there is nothing to report and no
            # participation to judge.
            logger.info("Report %s/%s skipped: %s is a company holiday", team_id, schedule_id, local_day)
            return

        today_standups = db.get_today_standups(team_id, for_date=local_day)
        # Report time is when the standup's window has closed, so this is the
        # one moment a participation figure means something. It runs before
        # the "nothing to report" exit because a day nobody answered is exactly
        # the day the rule exists for.
        try:
            from src.modules.standup.workflow import evaluate_low_participation  # noqa: PLC0415

            evaluate_low_participation(team_id, sched_cfg, local_day, today_standups, WebClient(token=bot_token))
        except Exception as exc:
            logger.warning("Participation check failed for %s/%s: %s", team_id, schedule_id, exc)
        if not today_standups:
            logger.info("No submissions for team %s — skipping report", team_id)
            return

        client = WebClient(token=bot_token)
        try:
            _call_with_auth_retry(team_id, client, lambda c: c.auth_test())
        except Exception as exc:
            logger.error("Bot token invalid for report %s: %s", team_id, exc)
            return
        bot_token = client.token

        # Filter standups to only include this schedule's participants
        participants = sched_cfg.get("participants") or []
        if participants:
            participant_set = set(participants)
            today_standups = [s for s in today_standups if s.get("user_id") in participant_set]
            if not today_standups:
                logger.info(
                    "No submissions from schedule participants for %s/%s — skipping report", team_id, schedule_id
                )
                return

        # Honor per-schedule opt-out for the end-of-day summary.
        if sched_cfg.get("post_summary") is False:
            logger.info("Summary disabled for %s/%s — skipping report", team_id, schedule_id)
            return

        group_by = sched_cfg.get("group_by", "member")
        # Use schedule-specific questions, falling back to workspace config
        questions = sched_cfg.get("questions") or []
        if isinstance(questions, str):
            try:
                questions = _json.loads(questions)
            except Exception:
                questions = []
        if not questions:
            config = db.get_workspace_config(team_id) or {}
            questions = config.get("questions") or []
            if isinstance(questions, str):
                try:
                    questions = _json.loads(questions)
                except Exception:
                    questions = []

        # Only fetch profiles for relevant members
        relevant_user_ids = {s.get("user_id") for s in today_standups}
        active_members = [m for m in db.get_active_members(team_id) if m["user_id"] in relevant_user_ids]
        user_profiles = {}
        for m in active_members:
            try:
                info = client.users_info(user=m["user_id"]).get("user", {})
                profile = info.get("profile", {})
                user_profiles[m["user_id"]] = {
                    "display_name": profile.get("real_name") or m.get("real_name", ""),
                    "avatar_url": profile.get("image_48", ""),
                }
            except Exception:
                user_profiles[m["user_id"]] = {"display_name": m.get("real_name", ""), "avatar_url": ""}

        import src.modules.standup.blocks as _blocks  # noqa: PLC0415

        if group_by == "question":
            summary_blocks = _blocks.build_summary_by_question(today_standups, questions, user_profiles=user_profiles)
        else:
            summary_blocks = _blocks.build_summary_by_member(today_standups, questions, user_profiles=user_profiles)

        # "Report Channel" on the schedule sends the summary somewhere other
        # than the standup channel, which is how a team keeps the working
        # channel quiet and the summary where managers read it. Empty means
        # the standup channel, matching the field's own placeholder.
        report_channel = (sched_cfg.get("report_channel") or "").strip() or channel_id

        # Thread the summary under today's daily thread parent to reduce
        # channel clutter. Prefer the DB-backed lookup (survives pod restarts)
        # and fall back to the in-memory cache used by the Bolt handler.
        # Only when the summary lands in the standup channel: a thread_ts from
        # one channel is not a valid parent in another, and Slack rejects it.
        thread_ts = None
        # Same local day the member path keys the thread on.
        today_str = local_day.isoformat()
        sched_id_int = int(schedule_id or sched_cfg.get("id") or 0)
        if report_channel == channel_id:
            try:
                thread_ts = db.get_daily_thread_ts(team_id, channel_id, today_str, sched_id_int)
            except Exception:
                thread_ts = None
            if not thread_ts:
                try:
                    from src.modules.standup.handlers import _daily_thread_cache  # noqa: PLC0415

                    thread_ts = _daily_thread_cache.get(f"{team_id}:{channel_id}:{today_str}:{sched_id_int}")
                except Exception:
                    thread_ts = None

        post_kwargs = {"channel": report_channel, "text": "📋 Standup summary", "blocks": summary_blocks}
        if thread_ts:
            post_kwargs["thread_ts"] = thread_ts
        summary_resp = client.chat_postMessage(**post_kwargs)
        summary_thread_ts = thread_ts or summary_resp.get("ts")
        logger.info(
            "Posted scheduled report for team %s to %s (%d submissions)", team_id, report_channel, len(today_standups)
        )

        # AI summary
        try:
            from src.modules.standup.ai_summary import configured, generate_summary, safe_summary  # noqa: PLC0415

            ws_config = db.get_workspace_config(team_id) or {}
            # Without a key the switch means nothing: the dashboard hides it,
            # and a value saved before that is ignored here.
            if ws_config.get("ai_summary_enabled") and configured():
                inst = db.get_installation(team_id)
                team_name = (inst or {}).get("team_name", "")
                summary_text = generate_summary(today_standups, team_name, ws_config.get("ai_provider") or "")
                if summary_text:
                    summary_text = safe_summary(summary_text)
                    ai_kwargs = {"channel": report_channel, "text": f"✨ *AI Summary*\n\n{summary_text}"}
                    if summary_thread_ts:
                        ai_kwargs["thread_ts"] = summary_thread_ts
                    client.chat_postMessage(**ai_kwargs)
        except Exception as exc:
            logger.warning("AI summary in scheduled report failed: %s", exc)

    except Exception as exc:
        logger.error("Scheduled report failed for %s: %s", team_id, exc)


def register_workspace_job(
    scheduler: BackgroundScheduler,
    team_id: str,
    bot_token: str,
    config: dict,
) -> None:
    """Add or replace a cron job for a single workspace."""
    schedule_time: str = config.get("schedule_time", "09:00")
    schedule_tz: str = config.get("schedule_tz", "UTC")
    schedule_days: str = config.get("schedule_days", "mon,tue,wed,thu,fri")
    channel_id: str = config.get("channel_id") or ""

    try:
        hour, minute = schedule_time.split(":")
        tz = pytz.timezone(canonical_tz(schedule_tz))
    except Exception as exc:
        logger.error("Invalid schedule config for %s: %s", team_id, exc)
        return

    trigger = CronTrigger(
        hour=int(hour),
        minute=int(minute),
        day_of_week=schedule_days,
        timezone=tz,
    )

    scheduler.add_job(
        _send_standup_to_workspace,
        trigger=trigger,
        args=[team_id, bot_token, channel_id],
        id=f"standup_{team_id}",
        name=f"Standup — {team_id}",
        replace_existing=True,
    )
    logger.info(
        "Registered standup job for %s at %s %s (%s)",
        team_id,
        schedule_time,
        schedule_tz,
        schedule_days,
    )

    # Reminder job
    reminder_minutes = int(config.get("reminder_minutes") or 0)
    if reminder_minutes > 0:
        standup_dt = datetime(2000, 1, 1, int(hour), int(minute))  # noqa: DTZ001 - wall clock arithmetic only, never an instant
        reminder_dt = standup_dt - timedelta(minutes=reminder_minutes)
        reminder_days = schedule_days
        if reminder_dt.date() < standup_dt.date():
            day_map = {"mon": "sun", "tue": "mon", "wed": "tue", "thu": "wed", "fri": "thu", "sat": "fri", "sun": "sat"}
            reminder_days = ",".join(day_map.get(d, d) for d in schedule_days.split(","))
        scheduler.add_job(
            _send_reminder_to_workspace,
            trigger=CronTrigger(
                hour=reminder_dt.hour,
                minute=reminder_dt.minute,
                day_of_week=reminder_days,
                timezone=tz,
            ),
            args=[team_id, bot_token, reminder_minutes],
            id=f"reminder_{team_id}",
            name=f"Reminder — {team_id}",
            replace_existing=True,
        )
        logger.info("Registered reminder job for %s (%d min before)", team_id, reminder_minutes)

    # Weekly digest job (Sunday 18:00 in workspace tz)
    scheduler.add_job(
        _send_weekly_digest,
        trigger=CronTrigger(day_of_week="sun", hour=18, minute=0, timezone=tz),
        args=[team_id, bot_token],
        id=f"digest_{team_id}",
        name=f"Weekly Digest — {team_id}",
        replace_existing=True,
    )

    # Manager digest job — runs daily at standup time (after standup completes)
    # Use a 30-minute offset after the standup time so responses are in by then
    standup_plus_30 = datetime(2000, 1, 1, int(hour), int(minute)) + timedelta(minutes=30)  # noqa: DTZ001 - wall clock arithmetic only, never an instant
    scheduler.add_job(
        _send_manager_digest,
        trigger=CronTrigger(
            hour=standup_plus_30.hour,
            minute=standup_plus_30.minute,
            day_of_week=schedule_days,
            timezone=tz,
        ),
        args=[team_id],
        id=f"manager_digest_{team_id}",
        name=f"Manager Digest — {team_id}",
        replace_existing=True,
    )

    # And one per standup, for teams that want their own lead on their own
    # answers rather than everyone's in a single workspace-wide email.
    schedule_id = config.get("id")
    if schedule_id:
        scheduler.add_job(
            _send_manager_digest,
            trigger=CronTrigger(
                hour=standup_plus_30.hour,
                minute=standup_plus_30.minute,
                day_of_week=schedule_days,
                timezone=tz,
            ),
            args=[team_id, schedule_id],
            id=f"schedule_digest_{team_id}_{schedule_id}",
            name=f"Standup Digest — {team_id}/{schedule_id}",
            replace_existing=True,
        )

    # Scheduled report job — posts summary at report_time regardless of completion
    report_time = config.get("report_time") or schedule_time
    try:
        r_hour, r_minute = report_time.split(":")
    except Exception:
        r_hour, r_minute = hour, minute

    scheduler.add_job(
        _post_scheduled_report,
        trigger=CronTrigger(
            hour=int(r_hour),
            minute=int(r_minute),
            day_of_week=schedule_days,
            timezone=tz,
        ),
        args=[team_id, bot_token, channel_id],
        id=f"report_{team_id}",
        name=f"Report — {team_id}",
        replace_existing=True,
    )
    logger.info("Registered report job for %s at %s %s", team_id, report_time, schedule_tz)


def register_workspace_digests_only(
    scheduler: BackgroundScheduler,
    team_id: str,
    bot_token: str,
    config: dict,
) -> None:
    """Register only digest jobs for a workspace that has schedule-level standups.

    Skips standup DMs, reminders, and reports — those are handled per-schedule.
    """
    schedule_time: str = config.get("schedule_time", "09:00")
    schedule_tz: str = config.get("schedule_tz", "UTC")
    schedule_days: str = config.get("schedule_days", "mon,tue,wed,thu,fri")
    try:
        hour, minute = schedule_time.split(":")
        tz = pytz.timezone(canonical_tz(schedule_tz))
    except Exception as exc:
        logger.error("Invalid schedule config for %s: %s", team_id, exc)
        return

    # Weekly digest
    scheduler.add_job(
        _send_weekly_digest,
        trigger=CronTrigger(day_of_week="sun", hour=18, minute=0, timezone=tz),
        args=[team_id, bot_token],
        id=f"digest_{team_id}",
        name=f"Weekly Digest — {team_id}",
        replace_existing=True,
    )

    # Manager digest
    standup_plus_30 = datetime(2000, 1, 1, int(hour), int(minute)) + timedelta(minutes=30)  # noqa: DTZ001 - wall clock arithmetic only, never an instant
    scheduler.add_job(
        _send_manager_digest,
        trigger=CronTrigger(
            hour=standup_plus_30.hour,
            minute=standup_plus_30.minute,
            day_of_week=schedule_days,
            timezone=tz,
        ),
        args=[team_id],
        id=f"manager_digest_{team_id}",
        name=f"Manager Digest — {team_id}",
        replace_existing=True,
    )

    # And one per standup, for teams that want their own lead on their own
    # answers rather than everyone's in a single workspace-wide email.
    schedule_id = config.get("id")
    if schedule_id:
        scheduler.add_job(
            _send_manager_digest,
            trigger=CronTrigger(
                hour=standup_plus_30.hour,
                minute=standup_plus_30.minute,
                day_of_week=schedule_days,
                timezone=tz,
            ),
            args=[team_id, schedule_id],
            id=f"schedule_digest_{team_id}_{schedule_id}",
            name=f"Standup Digest — {team_id}/{schedule_id}",
            replace_existing=True,
        )
    logger.info("Registered digest-only jobs for %s (schedule-level standups active)", team_id)


def next_run_at(schedule: dict, now: Optional[datetime] = None, zones: Optional[set[str]] = None) -> Optional[datetime]:
    """When `schedule` next fires, in its own timezone, or None if it cannot.

    For a local time standup pass the participants' `zones`: the answer is the
    earliest of their next local fires, still expressed in the reference zone.

    Built from the same CronTrigger the scheduler registers, so it cannot drift
    from the real firing time. Used to tell whoever saved a standup when it will
    run (#119), which is the only way to distinguish a registered schedule from
    one that silently never fires.
    """
    if schedule_config_error(schedule):
        return None
    try:
        hour, minute = (schedule.get("schedule_time") or "09:00").split(":")
        tz = pytz.timezone(canonical_tz(schedule.get("schedule_tz") or "UTC"))
        reference = (now or datetime.now(tz=timezone.utc)).astimezone(tz)
        fires = []
        for zone in {tz.zone} | (zones or set()):
            trigger = CronTrigger(
                hour=int(hour),
                minute=int(minute),
                day_of_week=schedule.get("schedule_days", "mon,tue,wed,thu,fri"),
                timezone=pytz.timezone(zone),
            )
            fires.append(trigger.get_next_fire_time(None, reference.astimezone(pytz.timezone(zone))).astimezone(tz))
        return min(fires)
    except Exception as exc:
        logger.debug("Could not compute next run for schedule %s: %s", schedule.get("id"), exc)
        return None


# How long after the standup DMs the channel summary posts when a schedule
# carries no explicit report_time.
_DEFAULT_REPORT_DELAY_MINUTES = 60


def _default_report_time(schedule_time: str) -> str:
    """The report time to use when a schedule has none: standup time plus an hour.

    Wraps past midnight. Returns `schedule_time` unchanged if it cannot be parsed,
    leaving the existing validation to reject the row.
    """
    try:
        hour, minute = (int(part) for part in schedule_time.split(":"))
    except Exception:
        return schedule_time
    total = (hour * 60 + minute + _DEFAULT_REPORT_DELAY_MINUTES) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"


def _local_time_tick(team_id: str, bot_token: str, schedule_id: int, kind: str) -> None:
    """One firing of a local time standup's tick: act for the zones that are due.

    `kind` is "standup", "reminder", "weekend" or "nudge". The zones checked are the
    participants' own and the reference zone, which also covers anyone with no
    timezone yet. Most firings find nothing due and return after two queries.
    """
    import src.core.db as db  # noqa: PLC0415

    schedule = db.get_standup_schedule(team_id, schedule_id)
    if not schedule or not schedule.get("active") or not local_time.is_local(schedule):
        return
    anchor = local_time.anchor_zone(schedule)
    wanted = set(schedule.get("participants") or [])
    zones = {anchor} | {
        local_time.zone_or(m.get("tz"), anchor)
        for m in db.get_active_members(team_id)
        if not wanted or m["user_id"] in wanted
    }
    reminder_minutes = int(schedule.get("reminder_minutes") or 0)
    offset = {"reminder": -reminder_minutes, "nudge": local_time.NUDGE_AFTER_OPEN_MINUTES}.get(kind, 0)
    # The weekend reminder goes out at standup time on each person's Friday.
    days = {**schedule, "schedule_days": "fri"} if kind == "weekend" else schedule
    due = local_time.due_zones(zones, days, offset, datetime.now(tz=timezone.utc))
    if not due:
        return
    logger.info("Local time %s for %s/%s: %s", kind, team_id, schedule_id, sorted(due))
    if kind == "standup":
        _send_standup_to_workspace(team_id, bot_token, schedule.get("channel_id") or "", schedule_id, due_zones=due)
    elif kind in ("reminder", "weekend"):
        minutes = reminder_minutes if kind == "reminder" or reminder_minutes > 0 else 0
        _send_reminder_to_workspace(team_id, bot_token, minutes, schedule_id, due_zones=due)
    else:
        _nudge_missing(team_id, bot_token, schedule_id, due_zones=due)


def _register_local_ticks(scheduler: BackgroundScheduler, schedule: dict) -> None:
    """The DM, reminder, weekend reminder and early nudge jobs of a local time standup.

    Each fires every 15 minutes, on the UTC minutes its local time can fall on,
    and reuses the job id the fixed mode job has, so the sync and the
    registration checks treat both modes alike.
    """
    # ponytail: up to 3 jobs x 96 firings a day per local standup, each two cheap
    # queries. Register per zone instead if local standups ever number in the hundreds.
    team_id, schedule_id = schedule["team_id"], schedule["id"]
    schedule_time = schedule.get("schedule_time") or "09:00"
    reminder_minutes = int(schedule.get("reminder_minutes") or 0)
    ticks = [("standup", 0, f"schedule_{team_id}_{schedule_id}")]
    if reminder_minutes > 0:
        ticks.append(("reminder", -reminder_minutes, f"reminder_schedule_{team_id}_{schedule_id}"))
    if schedule.get("weekend_reminder") or reminder_minutes == -1:
        ticks.append(("weekend", 0, f"weekend_reminder_schedule_{team_id}_{schedule_id}"))
    if schedule.get("nudge_missing"):
        ticks.append(("nudge", local_time.NUDGE_AFTER_OPEN_MINUTES, f"nudge_local_{team_id}_{schedule_id}"))
    for kind, offset, job_id in ticks:
        scheduler.add_job(
            _local_time_tick,
            trigger=CronTrigger(minute=local_time.tick_minutes(schedule_time, offset), timezone=pytz.utc),
            args=[team_id, schedule["bot_token"], schedule_id, kind],
            id=job_id,
            name=f"{schedule.get('name', 'Standup')} local {kind} — {team_id}",
            replace_existing=True,
        )
    logger.info(
        "Registered local time jobs for schedule %s at %s in each member's timezone", schedule_id, schedule_time
    )


def register_schedule_job(scheduler: BackgroundScheduler, schedule: dict) -> None:
    """Register a cron job for a standup_schedules row."""
    team_id = schedule["team_id"]
    bot_token = schedule["bot_token"]
    schedule_id = schedule["id"]
    schedule_time = schedule.get("schedule_time") or "09:00"
    schedule_tz = schedule.get("schedule_tz") or "UTC"
    schedule_days = schedule.get("schedule_days", "mon,tue,wed,thu,fri")
    channel_id = schedule.get("channel_id") or ""
    reminder_minutes = int(schedule.get("reminder_minutes") or 0)

    config_error = schedule_config_error(schedule)
    if config_error:
        # The row stays Active in the DB with no job behind it, so it would
        # otherwise never fire and never say why (#67). get_unregistered_schedules
        # reports the same problem to the dashboard API.
        logger.error(
            "Schedule %s (%s) is active but cannot be registered: %s",
            schedule_id,
            schedule.get("name"),
            config_error,
        )
        return

    hour, minute = schedule_time.split(":")
    tz = pytz.timezone(canonical_tz(schedule_tz))
    # Local time mode swaps the DM, reminders and early nudge for ticks. The
    # report and closing nudge run in the reference zone.
    local_mode = local_time.is_local(schedule)
    if local_mode:
        _register_local_ticks(scheduler, schedule)
    else:
        scheduler.add_job(
            _send_standup_to_workspace,
            trigger=CronTrigger(hour=int(hour), minute=int(minute), day_of_week=schedule_days, timezone=tz),
            args=[team_id, bot_token, channel_id, schedule_id],
            id=f"schedule_{team_id}_{schedule_id}",
            name=f"{schedule.get('name', 'Standup')} — {team_id}",
            replace_existing=True,
        )
        logger.info(
            "Registered schedule job %s (%s) at %s %s", schedule_id, schedule.get("name"), schedule_time, schedule_tz
        )

    if reminder_minutes > 0 and not local_mode:
        standup_dt = datetime(2000, 1, 1, int(hour), int(minute))  # noqa: DTZ001 - wall clock arithmetic only, never an instant
        reminder_dt = standup_dt - timedelta(minutes=reminder_minutes)
        reminder_days = schedule_days
        if reminder_dt.date() < standup_dt.date():
            day_map = {"mon": "sun", "tue": "mon", "wed": "tue", "thu": "wed", "fri": "thu", "sat": "fri", "sun": "sat"}
            reminder_days = ",".join(day_map.get(d, d) for d in schedule_days.split(","))
        scheduler.add_job(
            _send_reminder_to_workspace,
            trigger=CronTrigger(
                hour=reminder_dt.hour, minute=reminder_dt.minute, day_of_week=reminder_days, timezone=tz
            ),
            args=[team_id, bot_token, reminder_minutes, schedule_id],
            id=f"reminder_schedule_{team_id}_{schedule_id}",
            replace_existing=True,
        )

    weekend_reminder = bool(schedule.get("weekend_reminder")) or reminder_minutes == -1
    if weekend_reminder and not local_mode:
        scheduler.add_job(
            _send_reminder_to_workspace,
            trigger=CronTrigger(hour=int(hour), minute=int(minute), day_of_week="fri", timezone=tz),
            # schedule_id limits the reminder to this schedule's participants.
            # Without it the reminder went to every active member of the
            # workspace, once per schedule with a weekend reminder.
            args=[team_id, bot_token, reminder_minutes if reminder_minutes > 0 else 0, schedule_id],
            id=f"weekend_reminder_schedule_{team_id}_{schedule_id}",
            name=f"Weekend Reminder — {schedule.get('name', 'Standup')} — {team_id}",
            replace_existing=True,
        )
        logger.info(
            "Registered weekend reminder job %s (%s) on Fridays at %s", schedule_id, schedule.get("name"), schedule_time
        )

    # Scheduled report job — posts summary at report_time regardless of completion.
    # With no report_time the fallback used to be schedule_time itself, which put
    # both jobs on the same cron minute. The report then ran in the same second as
    # the first DM, found nothing in `standups`, and skipped every single day (#118).
    report_time = schedule.get("report_time") or _default_report_time(schedule_time)
    try:
        r_hour, r_minute = report_time.split(":")
    except Exception:
        r_hour, r_minute = hour, minute
    scheduler.add_job(
        _post_scheduled_report,
        trigger=CronTrigger(
            hour=int(r_hour),
            minute=int(r_minute),
            day_of_week=schedule_days,
            timezone=tz,
        ),
        args=[team_id, bot_token, channel_id, schedule_id],
        id=f"report_schedule_{team_id}_{schedule_id}",
        name=f"Report — {schedule.get('name', 'Standup')} — {team_id}",
        replace_existing=True,
    )
    logger.info("Registered report job for schedule %s at %s %s", schedule_id, report_time, schedule_tz)

    # A private nudge shortly before that report, to anyone on this standup who
    # has not filed. Registered only when asked for, and the job re-reads the
    # setting when it runs, so switching it off takes effect without rebuilding
    # the scheduler.
    if schedule.get("nudge_missing"):
        before = int(schedule.get("nudge_minutes_before") or 20)
        nudge_dt = datetime(2000, 1, 1, int(r_hour), int(r_minute)) - timedelta(minutes=before)  # noqa: DTZ001 - wall clock arithmetic only, never an instant
        scheduler.add_job(
            _nudge_missing,
            trigger=CronTrigger(
                hour=nudge_dt.hour,
                minute=nudge_dt.minute,
                day_of_week=schedule_days,
                timezone=tz,
            ),
            args=[team_id, bot_token, schedule_id],
            id=f"nudge_missing_{team_id}_{schedule_id}",
            name=f"Nudge — {schedule.get('name', 'Standup')} — {team_id}",
            replace_existing=True,
        )
        logger.info("Registered nudge job for schedule %s, %d minutes before %s", schedule_id, before, report_time)


# ---------------------------------------------------------------------------
# DB → scheduler reconciliation
#
# The dashboard and Slack HTTP endpoints are served by a forked gunicorn
# worker, whose copy of this scheduler has no running timer thread — jobs
# registered there never fire. The running scheduler lives in the parent
# process and only reads the DB at startup, so schedules created or edited
# at runtime would otherwise stay invisible until a restart. This periodic
# reconcile job closes that gap.
# ---------------------------------------------------------------------------

_SYNC_INTERVAL_MINUTES = 2

# Fields that feed the cron triggers / job args in register_schedule_job and
# register_workspace_job. Questions and participants are re-read from the DB
# at fire time, so they don't require a re-registration.
_SCHEDULE_TRIGGER_FIELDS = (
    "name",
    "channel_id",
    "schedule_time",
    "schedule_tz",
    "schedule_days",
    "reminder_minutes",
    "weekend_reminder",
    "report_time",
    "nudge_missing",
    "nudge_minutes_before",
    "time_mode",
)
_WORKSPACE_TRIGGER_FIELDS = (
    "channel_id",
    "schedule_time",
    "schedule_tz",
    "schedule_days",
    "reminder_minutes",
    "report_time",
)

# What the sync loop last registered, keyed by (team_id, schedule_id) and
# team_id respectively. Values are trigger fingerprints.
_synced_schedule_fps: dict[tuple[str, int], str] = {}
_synced_workspace_fps: dict[str, str] = {}


def _schedule_fingerprint(sched: dict) -> str:
    return repr([sched.get(f) for f in _SCHEDULE_TRIGGER_FIELDS])


def _workspace_fingerprint(config: dict, digests_only: bool) -> str:
    return repr([digests_only] + [config.get(f) for f in _WORKSPACE_TRIGGER_FIELDS])


def _schedule_job_ids(team_id: str, schedule_id: int) -> tuple[str, ...]:
    return (
        f"schedule_{team_id}_{schedule_id}",
        f"reminder_schedule_{team_id}_{schedule_id}",
        f"weekend_reminder_schedule_{team_id}_{schedule_id}",
        f"report_schedule_{team_id}_{schedule_id}",
        f"nudge_missing_{team_id}_{schedule_id}",
        f"nudge_local_{team_id}_{schedule_id}",
    )


def _workspace_job_ids(team_id: str, digests_too: bool = False) -> tuple[str, ...]:
    ids = (f"standup_{team_id}", f"reminder_{team_id}", f"report_{team_id}")
    if digests_too:
        ids += (f"digest_{team_id}", f"manager_digest_{team_id}")
    return ids


# Recorded for a schedule or workspace whose registration raised, so the next
# DB sync sees a changed fingerprint and tries it again.
_UNREGISTERED_FP = ""


def _register_schedule_safely(scheduler: BackgroundScheduler, sched: dict) -> bool:
    """Register one schedule's jobs, logging and returning False if that raises.

    Startup and the DB sync both walk every schedule in one loop, so a single
    row that cannot be turned into a trigger (a timezone the tz database does
    not know, for one) used to abort the loop and leave every later schedule
    without jobs.
    """
    try:
        register_schedule_job(scheduler, sched)
    except Exception:
        logger.exception(
            "Could not register schedule %s for %s (tz %r); skipping it",
            sched.get("id"),
            sched.get("team_id"),
            sched.get("schedule_tz"),
        )
        return False
    return True


def _register_workspace_safely(
    scheduler: BackgroundScheduler,
    team_id: str,
    bot_token: str,
    config: dict,
    digests_only: bool,
) -> bool:
    """Register one workspace's jobs, logging and returning False if that raises."""
    try:
        if digests_only:
            register_workspace_digests_only(scheduler, team_id, bot_token, config)
        else:
            register_workspace_job(scheduler, team_id, bot_token, config)
    except Exception:
        logger.exception(
            "Could not register workspace jobs for %s (tz %r); skipping it",
            team_id,
            config.get("schedule_tz"),
        )
        return False
    return True


def _remove_jobs(scheduler: BackgroundScheduler, job_ids: tuple[str, ...]) -> None:
    for job_id in job_ids:
        try:
            scheduler.remove_job(job_id)
        except Exception:  # noqa: S110 — job may simply not exist
            pass


def get_unregistered_schedules(
    scheduler: Optional[BackgroundScheduler] = None,
    schedules: Optional[list[dict]] = None,
) -> list[dict]:
    """Report active schedules that have no standup job behind them (#67).

    A schedule can be Active in the DB and still never fire in two ways: its
    time or timezone is unusable, so register_schedule_job refuses it, or its
    job is missing from the running scheduler. Both are invisible to the user
    today, since the only trace is a log line.

    Pass `schedules` to check rows the caller already has, otherwise the active
    rows are read from the DB. Returns one dict per affected schedule with
    `team_id`, `id`, `name` and a human readable `reason`.
    """
    if schedules is None:
        try:
            import src.core.db as db  # noqa: PLC0415

            schedules = db.get_all_active_schedules()
        except Exception as exc:
            logger.warning("Could not load schedules to check job registration: %s", exc)
            return []
    if scheduler is None:
        scheduler = _scheduler

    problems: list[dict] = []
    for sched in schedules:
        if not sched.get("active", True):
            continue
        reason = schedule_config_error(sched)
        if not reason and scheduler is not None:
            job_id = f"schedule_{sched.get('team_id')}_{sched.get('id')}"
            try:
                if scheduler.get_job(job_id) is None:
                    reason = "No standup job is registered for this schedule."
            except Exception as exc:
                logger.debug("Could not inspect job %s: %s", job_id, exc)
        if reason:
            problems.append(
                {
                    "team_id": sched.get("team_id"),
                    "id": sched.get("id"),
                    "name": sched.get("name"),
                    "reason": reason,
                }
            )
    return problems


# The last schedules_change_marker seen by this process's scheduler.
_schedule_marker: tuple | None = None
# The change poll and the interval sync can overlap on the bulk executor.
_sync_lock = threading.Lock()

# How often the scheduler asks whether any schedule changed. Schedules are
# edited in the web workers, which cannot reach the scheduler: it runs in the
# gunicorn master, and a forked worker only holds a dead copy of it. The
# database is the source of truth, and this poll is what makes an App Home or
# dashboard change apply within seconds instead of at the next full sync.
_CHANGE_POLL_SECONDS = 15


def _poll_schedule_changes() -> None:
    """Run the schedule sync when any schedule row changed since the last look."""
    global _schedule_marker
    try:
        import src.core.db as db  # noqa: PLC0415

        marker = db.schedules_change_marker()
    except Exception as exc:
        logger.debug("Schedule change poll failed: %s", exc)
        return
    if marker == _schedule_marker:
        return
    _sync_jobs_from_db()
    _schedule_marker = marker


def _sync_jobs_from_db() -> None:
    """Reconcile the running scheduler's jobs with the DB.

    Registers jobs for new/edited schedules and removes jobs for deleted or
    deactivated ones, so dashboard changes take effect without a restart.
    """
    if _scheduler is None:
        return
    with _sync_lock:
        _sync_jobs_from_db_locked()


def _sync_jobs_from_db_locked() -> None:
    try:
        import src.core.db as db  # noqa: PLC0415

        schedules = db.get_all_active_schedules()
        installations = db.get_all_installations()
    except Exception as exc:
        logger.warning("Schedule sync: could not load config from DB: %s", exc)
        return

    # Schedule-level jobs
    desired: dict[tuple[str, int], str] = {}
    for sched in schedules:
        key = (sched["team_id"], sched["id"])
        fp = _schedule_fingerprint(sched)
        desired[key] = fp
        if _synced_schedule_fps.get(key) != fp:
            # Drop the whole job group first so sub-jobs that are no longer
            # configured (e.g. a reminder switched off) don't linger.
            _remove_jobs(_scheduler, _schedule_job_ids(*key))
            if not _register_schedule_safely(_scheduler, sched):
                # Retried on the next pass instead of being recorded as done.
                desired[key] = _UNREGISTERED_FP
    for key in set(_synced_schedule_fps) - set(desired):
        _remove_jobs(_scheduler, _schedule_job_ids(*key))
        logger.info("Schedule sync: removed jobs for deleted/inactive schedule %s/%s", key[0], key[1])
    _synced_schedule_fps.clear()
    _synced_schedule_fps.update(desired)

    # Workspace-level jobs
    teams_with_schedules = {s["team_id"] for s in schedules}
    desired_ws: dict[str, str] = {}
    for inst in installations:
        team_id = inst.get("team_id")
        if not team_id:
            continue
        try:
            config = db.get_workspace_config(team_id) or {}
        except Exception as exc:
            logger.warning("Schedule sync: could not load workspace config for %s: %s", team_id, exc)
            continue
        if not config.get("active", True):
            continue
        # No standup schedule yet: no workspace jobs. The old workspace-level
        # standup DMed only the installer at 09:00 UTC, which read as spam.
        if team_id not in teams_with_schedules:
            continue
        digests_only = True
        fp = _workspace_fingerprint(config, digests_only)
        desired_ws[team_id] = fp
        if _synced_workspace_fps.get(team_id) != fp:
            bot_token = inst.get("bot_token") or ""
            _remove_jobs(_scheduler, _workspace_job_ids(team_id))
            if not _register_workspace_safely(_scheduler, team_id, bot_token, config, digests_only):
                desired_ws[team_id] = _UNREGISTERED_FP
    for team_id in set(_synced_workspace_fps) - set(desired_ws):
        _remove_jobs(_scheduler, _workspace_job_ids(team_id, digests_too=True))
        logger.info("Schedule sync: removed jobs for uninstalled/inactive workspace %s", team_id)
    _synced_workspace_fps.clear()
    _synced_workspace_fps.update(desired_ws)


_MEMBER_SYNC_INTERVAL_HOURS = 6


_MEMBER_SYNC_PAUSE_SECONDS = 4


def _rate_limited_client(token: str) -> WebClient:
    """A WebClient that waits and retries when Slack says it is being called too fast.

    Without this a 429 surfaces as a generic SlackApiError, the workspace is
    skipped, and the skip looks identical to a revoked token.
    """
    client = WebClient(token=token)
    try:
        from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler  # noqa: PLC0415

        client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=3))
    except Exception as exc:  # pragma: no cover - depends on slack_sdk internals
        logger.debug("Could not attach the rate limit retry handler: %s", exc)
    return client


def sync_members_from_slack() -> None:
    """Reconcile the members table with who is actually in each Slack workspace.

    Nothing ever deactivated a member who left. Rows were created on first
    contact and stayed active forever, so the dashboard listed people who had
    left the company, the bot itself, and rows with no name at all, and every
    one of them sat in participation denominators.

    Rules:
      * anyone Slack no longer reports as a real, active person is deactivated
      * anyone active in Slack whose row was deactivated is restored, so
        rejoining is not a manual fix
      * names and timezones are backfilled for rows that never got a profile
      * rows are never deleted, so standup history survives

    A workspace whose user list cannot be read is skipped entirely. Treating a
    failed lookup as "nobody is here" would deactivate the whole workspace.
    """
    try:
        import src.core.db as db  # noqa: PLC0415

        installations = db.get_all_installations()
    except Exception as exc:
        logger.warning("Member sync: could not load installations: %s", exc)
        return

    # Who each workspace's schedules say should be taking part. Loaded once
    # rather than per installation.
    listed: dict[str, set[str]] = {}
    try:
        for sched in db.get_all_active_schedules():
            team = sched.get("team_id")
            if team:
                listed.setdefault(team, set()).update(sched.get("participants") or [])
    except Exception as exc:
        logger.warning("Member sync: could not load schedules, not registering participants: %s", exc)

    for index, inst in enumerate(installations):
        team_id = inst.get("team_id")
        token = inst.get("bot_token")
        if not team_id or not token:
            continue

        # users.list is Tier 2, roughly 20 calls a minute, and this loop walks
        # every installation. Firing them back to back rate limited every
        # workspace including the ones that were perfectly healthy. This job
        # runs every six hours, so it can afford to be slow.
        if index:
            time.sleep(_MEMBER_SYNC_PAUSE_SECONDS)
        try:
            client = _rate_limited_client(token)
            directory, error_code = fetch_workspace_directory(client)
            live = set(directory) if directory is not None else None
            if live is None:
                if is_dead_install(error_code):
                    # The app has been uninstalled. Stop polling it every six
                    # hours; a reinstall revives the row.
                    db.deactivate_installation(team_id, error_code or "unknown")
                    logger.info("Member sync: retired %s, Slack says %s", team_id, error_code)
                else:
                    logger.warning(
                        "Member sync: skipping %s, could not read the user list (%s)", team_id, error_code or "unknown"
                    )
                continue

            stored = db.get_all_members(team_id)

            # A workspace that reports zero people while we hold members is far
            # more likely to be a bad response than a genuinely empty Slack.
            if not live:
                logger.warning("Member sync: %s reported no users but has %d members, skipping", team_id, len(stored))
                continue

            # No `if not stored: continue` here. A workspace we hold no members
            # for is precisely the one that most needs its participants
            # registered, and returning early would skip that.

            # Register anyone a schedule lists who we have no row for. Until
            # now this only happened at delivery time, inside
            # resolve_participants, so a schedule could sit for days reaching a
            # fraction of the people named on it and report nothing wrong. One
            # workspace was delivering to 1 of 15 for exactly this reason.
            #
            # The directory above already cost a users.list call, so confirming
            # these ids and reading their profiles is free.
            known = {m["user_id"] for m in stored}
            registered = 0
            for uid in sorted(listed.get(team_id, set()) - known):
                user = directory.get(uid)
                if not user:
                    # Listed on a schedule but not a real, active human. Leave
                    # it: the participant prune is the right place for that.
                    continue
                try:
                    db.upsert_member(team_id, uid, **member_profile(user))
                    registered += 1
                except Exception as exc:
                    logger.warning("Member sync: could not register %s: %s", uid, exc)

            to_deactivate = [m["user_id"] for m in stored if m.get("active") and m["user_id"] not in live]
            to_restore = [m["user_id"] for m in stored if not m.get("active") and m["user_id"] in live]

            gone = db.set_members_active(team_id, to_deactivate, False)
            back = db.set_members_active(team_id, to_restore, True)

            # Profiles of people with no members row (dates imported for the
            # whole workspace) are stamped from the same directory. Only
            # left_at changes; nothing a person entered is touched.
            try:
                db.sync_profile_departures(team_id, live)
            except Exception as exc:
                logger.warning("Member sync: could not update profile departures for %s: %s", team_id, exc)

            # Deactivating the member row is not enough. Anyone still named in a
            # schedule's participants is treated as expected by the
            # participation model, which invents a row for them when they are
            # missing from the members table, so a leaver would keep inflating
            # the denominator and keep being listed on the standup.
            #
            # This works from current state rather than from this pass's
            # deltas. Pruning only `to_deactivate` stranded anyone who was
            # deactivated by an earlier run: they were no longer active, so they
            # never appeared in a later delta, and nothing ever removed them.
            #
            # Members we have never seen were registered just above, so they
            # are in `known` and not at risk of being pruned here.
            # `stored` is the snapshot from before this pass deactivated anyone,
            # so it must be combined with this pass's deactivations. Using only
            # one or the other misses half the cases.
            stale = sorted({m["user_id"] for m in stored if not m.get("active")} | set(to_deactivate))
            pruned = db.remove_participants_everywhere(team_id, stale) if stale else 0

            # Backfill anyone still missing a name, which is what left raw Slack
            # ids showing in the dashboard.
            nameless = [m["user_id"] for m in stored if m["user_id"] in live and not (m.get("real_name") or "").strip()]
            if nameless:
                found = fetch_human_users(client, nameless)
                for uid, user in found.items():
                    if not user:
                        continue
                    try:
                        db.upsert_member(team_id, uid, **member_profile(user))
                    except Exception as exc:
                        logger.warning("Member sync: could not backfill %s: %s", uid, exc)

            if gone or back or nameless or pruned or registered:
                logger.info(
                    "Member sync %s: registered %d, deactivated %d, restored %d, backfilled %d, "
                    "pruned from %d schedules",
                    team_id,
                    registered,
                    gone,
                    back,
                    len(nameless),
                    pruned,
                )
        except Exception as exc:
            logger.warning("Member sync failed for %s: %s", team_id, exc)


class ClaimingExecutor(ThreadPoolExecutor):
    """Run each cron firing on one pod only.

    Every pod runs its own in-memory scheduler, and during a rollout the old
    and new pods overlap for up to a minute, so a standup, report or reminder
    due in that window used to go out twice. Before a cron job runs, its
    (job id, scheduled time) is claimed in scheduler_runs, and a pod that loses
    the claim skips that firing.

    Only cron jobs are claimed. Interval jobs are the per-pod reconcile loops,
    which must run on every pod, and their run times differ per pod anyway.
    If the claim cannot be made (database down) the job runs, as it always did.
    """

    def submit_job(self, job, run_times):  # noqa: ANN001
        if isinstance(job.trigger, CronTrigger):
            run_times = [t for t in run_times if _claim_run(job.id, t)]
            if not run_times:
                return
        super().submit_job(job, run_times)

    def _do_submit_job(self, job, run_times):  # noqa: ANN001
        # BasePoolExecutor._do_submit_job, with run_job timed and counted, and
        # the job's name set so messages it sends are counted against it.
        def callback(f):  # noqa: ANN001
            exc, tb = f.exception_info() if hasattr(f, "exception_info") else (f.exception(), None)
            if exc:
                self._run_job_error(job.id, exc, tb or getattr(exc, "__traceback__", None))
            else:
                self._run_job_success(job.id, f.result())

        f = self._pool.submit(_metered_run_job, job, job._jobstore_alias, run_times, self._logger.name)
        f.add_done_callback(callback)


_JOB_RESULTS = {EVENT_JOB_EXECUTED: "success", EVENT_JOB_ERROR: "error", EVENT_JOB_MISSED: "missed"}


def _metered_run_job(job, jobstore_alias, run_times, logger_name):  # noqa: ANN001, ANN201
    name = metrics.job_name(job.id)
    start = time.perf_counter()
    with _job_span(job.id, name) as span, metrics.job_context(name):
        events = run_job(job, jobstore_alias, run_times, logger_name)
        results = [_JOB_RESULTS.get(e.code, "error") for e in events]
        if span is not None and "error" in results:
            span.set_status(Status(StatusCode.ERROR, "job failed"))
    metrics.record_job(name, results, time.perf_counter() - start)
    return events


def _job_span(job_id: str, name: str):  # noqa: ANN202
    """One trace per job run, so its database queries and Slack calls are children of it
    instead of each being a trace of its own. A no-op when tracing is not installed."""
    if _otel_trace is None:
        return contextlib.nullcontext()
    return _otel_trace.get_tracer(__name__).start_as_current_span(
        f"job {name}",
        kind=_otel_trace.SpanKind.INTERNAL,
        attributes={"job.id": job_id, "job.name": name},
    )


def _claim_run(job_id: str, run_at: datetime) -> bool:
    try:
        import src.core.db as db  # noqa: PLC0415

        claimed = db.claim_scheduler_run(job_id, run_at)
    except Exception:
        logger.exception("Could not claim %s at %s; running it anyway", job_id, run_at)
        return True
    if not claimed:
        logger.info("Skipping %s at %s: another pod claimed it", job_id, run_at)
    return claimed


# How late a firing may start and still run. APScheduler's default is one
# second, and ClaimingExecutor claims each cron firing in the database serially
# on the scheduler thread, so the second of two jobs due at the same minute
# started over a second late and was dropped as missed (a standup report was
# lost this way on 2026-09-29). The claim in scheduler_runs already stops a
# late firing from running twice across pods, so a longer grace is safe.
# coalesce folds a backlog of missed firings into one run.
MISFIRE_GRACE_SECS = 300

# Executor for jobs that may run long: syncs, purges and every module job.
BULK_EXECUTOR = "bulk"


def build_scheduler(installations: list[tuple[str, str, dict]]) -> BackgroundScheduler:
    """Build scheduler from a list of (team_id, bot_token, config) tuples."""
    global _scheduler
    scheduler = BackgroundScheduler(
        # Two pools. APScheduler checks the misfire grace inside the worker
        # thread, and connect delivery (a pause per match plus Retry-After
        # waits), member sync and the DB syncs can hold every thread of one
        # shared pool for minutes, so a standup queued behind them was dropped
        # as missed. Background upkeep and module jobs run on "bulk"; standups,
        # reminders, reports, digests and nudges keep "default" to themselves.
        executors={"default": ClaimingExecutor(), BULK_EXECUTOR: ClaimingExecutor(max_workers=6)},
        job_defaults={"misfire_grace_time": MISFIRE_GRACE_SECS, "coalesce": True},
    )
    _synced_schedule_fps.clear()
    _synced_workspace_fps.clear()

    # Collect teams that have schedule-level standups so we skip
    # duplicate workspace-level standup/report jobs for them.
    teams_with_schedules: set[str] = set()
    try:
        import src.core.db as db  # noqa: PLC0415

        all_schedules = db.get_all_active_schedules()
    except Exception as exc:
        logger.warning("Could not load standup_schedules: %s", exc)
        all_schedules = []

    for sched in all_schedules:
        teams_with_schedules.add(sched["team_id"])
        # One unusable row must not stop the rows after it from registering.
        # Its fingerprint is left out so the next DB sync tries it again.
        if _register_schedule_safely(scheduler, sched):
            _synced_schedule_fps[(sched["team_id"], sched["id"])] = _schedule_fingerprint(sched)

    for team_id, bot_token, config in installations:
        # Only digest/manager jobs when schedules own the standup and report,
        # and none at all before the first schedule (see _sync_jobs_from_db_locked).
        if team_id not in teams_with_schedules:
            continue
        digests_only = True
        if _register_workspace_safely(scheduler, team_id, bot_token, config, digests_only):
            _synced_workspace_fps[team_id] = _workspace_fingerprint(config, digests_only)

    # Background bot-token maintenance: refresh any token nearing expiry every 30 minutes.
    # Runs once shortly after startup so freshly-booted pods don't wait half an hour.
    scheduler.add_job(
        _refresh_all_tokens_job,
        trigger=IntervalTrigger(minutes=30),
        id="token_maintenance",
        executor=BULK_EXECUTOR,
        name="Background bot-token refresh",
        replace_existing=True,
        next_run_time=datetime.now(tz=timezone.utc) + timedelta(minutes=1),
    )

    # Keep the members table matching who is actually in each Slack workspace,
    # so people who left stop appearing and stop skewing participation.
    scheduler.add_job(
        sync_members_from_slack,
        trigger=IntervalTrigger(hours=_MEMBER_SYNC_INTERVAL_HOURS),
        id="member_sync",
        executor=BULK_EXECUTOR,
        name="Slack member reconciliation",
        replace_existing=True,
        next_run_time=datetime.now(tz=timezone.utc) + timedelta(minutes=2),
    )

    # Reconcile jobs with the DB so schedules created/edited via the dashboard
    # (which runs in a forked worker process) take effect without a restart.
    scheduler.add_job(
        _sync_jobs_from_db,
        trigger=IntervalTrigger(minutes=_SYNC_INTERVAL_MINUTES),
        id="schedule_sync",
        executor=BULK_EXECUTOR,
        name="DB → scheduler schedule sync",
        replace_existing=True,
    )
    # The quick path for schedule edits: a cheap poll that runs the same sync
    # only when a schedule row changed. The full sync above still covers
    # workspace settings and anything the marker cannot see.
    scheduler.add_job(
        _poll_schedule_changes,
        trigger=IntervalTrigger(seconds=_CHANGE_POLL_SECONDS),
        id="schedule_change_poll",
        executor=BULK_EXECUTOR,
        name="Schedule change poll",
        replace_existing=True,
        max_instances=1,
    )

    # Modules declare their own jobs. Reconciled on an interval as well as at
    # startup so a program created from the dashboard takes effect without a
    # restart, and so disabling a module removes its jobs.
    scheduler.add_job(
        sync_module_jobs,
        trigger=IntervalTrigger(minutes=_SYNC_INTERVAL_MINUTES),
        id="module_job_sync",
        executor=BULK_EXECUTOR,
        name="Module job sync",
        replace_existing=True,
        next_run_time=datetime.now(tz=timezone.utc) + timedelta(seconds=20),
    )

    # A week after install, ask one question. Daily rather than hourly because
    # the message is about a week having passed, and the hour it lands is worth
    # keeping sane: 15:00 UTC is mid-morning in Toronto and late afternoon in
    # Europe, which beats 03:00 for whoever reads it.
    scheduler.add_job(
        _send_install_followups,
        trigger=CronTrigger(hour=15, minute=0, timezone="UTC"),
        id="install_followups",
        executor=BULK_EXECUTOR,
        name="Install follow-up email",
        replace_existing=True,
    )

    # Two days after install, one Slack DM to an installer whose workspace
    # has no standup yet. Hourly so it lands near hour 48, not up to a day
    # late; the claiming executor keeps each firing to one replica.
    scheduler.add_job(
        _send_day2_nudges,
        trigger=CronTrigger(minute=17, timezone="UTC"),
        id="day2_nudge",
        executor=BULK_EXECUTOR,
        name="Day-2 nudge for workspaces with no standup",
        replace_existing=True,
    )

    # Monday morning, one message to the operator's alert channel saying
    # whether outside teams used Morgenruf last week.
    scheduler.add_job(
        _post_usage_report,
        trigger=CronTrigger(day_of_week="mon", hour=7, minute=30, timezone="UTC"),
        id="weekly_usage_report",
        executor=BULK_EXECUTOR,
        name="Monday usage report",
        replace_existing=True,
    )

    # Profiles of people who left the workspace more than 30 days ago are
    # deleted. Every pod schedules this; the advisory lock inside the purge
    # lets exactly one of them do the work.
    scheduler.add_job(
        _purge_departed_profiles,
        trigger=CronTrigger(hour=3, minute=17, timezone="UTC"),
        id="profile_purge",
        executor=BULK_EXECUTOR,
        name="Remove profiles of people who left",
        replace_existing=True,
    )

    # Holidays more than a year old are deleted: nothing plans backwards, and
    # the list HR keeps should not grow forever. Idempotent, so every pod may
    # run it.
    scheduler.add_job(
        _purge_old_holidays,
        trigger=CronTrigger(hour=3, minute=27, timezone="UTC"),
        id="holiday_purge",
        executor=BULK_EXECUTOR,
        name="Remove holidays more than a year old",
        replace_existing=True,
    )

    scheduler.add_job(
        _purge_scheduler_runs,
        trigger=CronTrigger(hour=3, minute=37, timezone="UTC"),
        id="scheduler_run_purge",
        executor=BULK_EXECUTOR,
        name="Remove week-old cron claims",
        replace_existing=True,
    )

    # What each workspace did, in counts and dates, kept current for every
    # installation so it is there when the workspace's data is purged.
    scheduler.add_job(
        _refresh_workspace_history,
        trigger=CronTrigger(hour=3, minute=47, timezone="UTC"),
        id="workspace_history_refresh",
        executor=BULK_EXECUTOR,
        name="Refresh workspace history",
        replace_existing=True,
    )

    # Workspaces Slack reports as gone have their data deleted after a grace
    # period. A dry run unless PURGE_INACTIVE_WORKSPACES=1.
    scheduler.add_job(
        _sweep_inactive_workspaces,
        trigger=CronTrigger(hour=3, minute=57, timezone="UTC"),
        id="inactive_workspace_sweep",
        executor=BULK_EXECUTOR,
        name="Delete data of removed workspaces",
        replace_existing=True,
    )

    scheduler.add_listener(_alert_on_job_problem, EVENT_JOB_ERROR | EVENT_JOB_MISSED)

    _scheduler = scheduler
    return scheduler


# A job that keeps failing alerts once per window, not on every firing.
JOB_ALERT_WINDOW_SECS = 6 * 3600
_job_alerted_at: dict[tuple[int, str], float] = {}


def _alert_on_job_problem(event) -> None:  # noqa: ANN001
    """Tell the operator when a scheduled job raised or missed its time.

    A dropped coffee round on 2026-09-28 left nothing but one WARNING line on
    stdout, gone with the pod. Missed interval jobs are skipped: they are the
    per-pod sync loops, and their next run a minute later covers the gap.
    """
    try:
        if event.code == EVENT_JOB_MISSED:
            job = _scheduler.get_job(event.job_id) if _scheduler else None
            if job is not None and not isinstance(job.trigger, CronTrigger):
                return
            text = f":warning: Scheduled job `{event.job_id}` missed its {event.scheduled_run_time} run."
        else:
            text = (
                f":rotating_light: Scheduled job `{event.job_id}` failed at {event.scheduled_run_time}: "
                f"{type(event.exception).__name__}: {event.exception}"[:500]
            )
        key = (event.code, event.job_id)
        now = time.monotonic()
        last = _job_alerted_at.get(key)
        if last is not None and now - last < JOB_ALERT_WINDOW_SECS:
            return
        _job_alerted_at[key] = now

        from src.core.alerts import notify  # noqa: PLC0415

        notify(text)
    except Exception:
        logger.exception("Could not alert on scheduler event for %s", getattr(event, "job_id", "?"))


def _send_day2_nudges() -> None:
    """Hourly: the activation nudges to installers (day 2, 3 and 7), and switch
    on quick start standups whose channel the bot is now in."""
    try:
        from src.core.activation import send_activation_nudges  # noqa: PLC0415

        send_activation_nudges()
    except Exception:
        logger.exception("Activation nudges failed")
    try:
        from src.core.standup_invites import sweep_waiting_standups  # noqa: PLC0415

        sweep_waiting_standups()
    except Exception:
        logger.exception("Waiting standup sweep failed")


def _post_usage_report() -> None:
    """Mondays: the weekly usage report to the operator's alert channel."""
    try:
        from src.core.usage_report import post_weekly  # noqa: PLC0415

        post_weekly()
    except Exception:
        logger.exception("Usage report failed")


def _refresh_workspace_history() -> None:
    """Nightly: refresh workspace_history for every installation, live or retired."""
    try:
        import src.core.db as db  # noqa: PLC0415

        refreshed = db.record_all_workspace_history()
        logger.info("Refreshed workspace history for %d workspaces", refreshed)
    except Exception:
        logger.exception("Workspace history refresh failed")


def _sweep_inactive_workspaces() -> None:
    """Nightly: purge, or list in a dry run, workspaces removed past their grace period."""
    try:
        from src.core.workspace_retention import sweep_inactive_workspaces  # noqa: PLC0415

        sweep_inactive_workspaces()
    except Exception:
        logger.exception("Inactive workspace sweep failed")


def _purge_scheduler_runs() -> None:
    """Nightly: delete cron claims more than a week old."""
    try:
        import src.core.db as db  # noqa: PLC0415

        db.purge_scheduler_runs(7)
        db.purge_login_token_uses()
    except Exception:
        logger.exception("Scheduler claim purge failed")


def _purge_old_holidays() -> None:
    """Nightly: delete workspace holidays more than a year in the past."""
    try:
        import src.core.db as db  # noqa: PLC0415
        from src.core.workspace_calendar import HOLIDAY_RETENTION_DAYS  # noqa: PLC0415

        removed = db.purge_old_holidays(HOLIDAY_RETENTION_DAYS)
        if removed:
            logger.info("Removed %d holidays more than a year old", removed)
    except Exception:
        logger.exception("Holiday purge failed")


def _purge_departed_profiles() -> None:
    """Nightly: delete member profiles whose owner left over 30 days ago."""
    try:
        import src.core.db as db  # noqa: PLC0415

        removed = db.purge_departed_profiles()
        if removed:
            logger.info("Removed %d profiles of people who left", removed)
    except Exception:
        logger.exception("Profile purge failed")


def _send_install_followups() -> None:
    """One email per workspace, a week after it was installed."""
    try:
        from src.core.mailer import send_install_followups  # noqa: PLC0415

        send_install_followups()
    except Exception:
        logger.exception("Install follow-up pass failed")


@dataclass(frozen=True)
class JobSpec:
    """One scheduled job a module wants to exist for a workspace."""

    key: str
    trigger: Any
    func: Any
    args: tuple = ()


def job_id(module: str, team_id: str, key: str) -> str:
    """Namespaced job id, so a module's jobs can be found and removed as a set."""
    return f"{module}:{team_id}:{key}"


def reconcile_jobs(scheduler, desired: dict, keep: tuple[str, ...] = ()) -> tuple[list[str], list[str]]:
    """Make the live job set match `desired`, for namespaced ids only.

    Live jobs whose id starts with a prefix in `keep` are never removed. Those
    are the workspaces or modules whose plan could not be read this pass: an
    empty plan there means "unknown", not "none wanted".

    Ids without a colon are left alone. Every job id this scheduler creates
    today is of the form standup_T01ABC, report_schedule_T01ABC_7, member_sync
    and so on, none of which contain a colon, so reconciliation provably cannot
    remove a live standup job.

    A live job whose trigger or args no longer match its spec is replaced, so
    a programme moved to another day or hour stops firing at the old time.
    Unchanged jobs are left alone: replacing them would reset next_run_time on
    every pass.
    """
    live = {j.id: j for j in scheduler.get_jobs() if ":" in j.id}
    wanted = set(desired)
    added = sorted(wanted - set(live))
    removed = sorted(jid for jid in set(live) - wanted if not jid.startswith(keep))
    changed = sorted(jid for jid in wanted & set(live) if _job_differs(live[jid], desired[jid]))
    for jid in removed:
        scheduler.remove_job(jid)
    for jid in added + changed:
        spec = desired[jid]
        scheduler.add_job(
            spec.func, spec.trigger, args=spec.args, id=jid, replace_existing=True, executor=BULK_EXECUTOR
        )
    if changed:
        logger.info("module jobs replaced after a trigger or args change: %d", len(changed))
    return added, removed


def _trigger_signature(trigger) -> tuple[str, str]:
    """What decides when a trigger fires. str() of a CronTrigger leaves the
    timezone out, so it is compared on its own."""
    return str(trigger), str(getattr(trigger, "timezone", ""))


def _job_differs(job, spec: JobSpec) -> bool:
    """True when a live job would fire at other times, or with other args, than its spec."""
    return _trigger_signature(job.trigger) != _trigger_signature(spec.trigger) or tuple(job.args) != tuple(spec.args)


def _module_job_context(team_id: str, bot_token: str):
    """What a module needs to plan its jobs for one workspace."""
    return {"team_id": team_id, "bot_token": bot_token}


def sync_module_jobs(scheduler=None) -> tuple[list[str], list[str]]:
    """Ask every active module what jobs it wants, and make it so.

    Runs on an interval as well as at startup, so a program created from the
    dashboard (which lives in a forked worker) takes effect without a restart,
    and so disabling a module removes its jobs on the next pass.

    Reads the registry rather than importing any module by name, keeping core
    module-agnostic.
    """
    scheduler = scheduler or _scheduler
    if scheduler is None:
        return [], []
    try:
        from src.core.modules import active_modules, deploy_allowlist  # noqa: PLC0415
        from src.modules import REGISTRY  # noqa: PLC0415
    except Exception:
        return [], []

    import src.core.db as db  # noqa: PLC0415

    desired: dict = {}
    # Prefixes whose live jobs stay as they are because their plan failed. One
    # transient database error used to leave a workspace out of `desired`, and
    # reconciliation then deleted its live jobs: the same failure that pruned
    # coffee chat follow-ups before 1.8.14.
    keep: list[str] = []
    try:
        installations = db.get_all_installations()
    except Exception as exc:
        logger.warning("module job sync could not list installations: %s", exc)
        return [], []

    allowlist = deploy_allowlist()
    for inst in installations:
        team_id = inst.get("team_id")
        if not team_id:
            continue
        try:
            mods = active_modules(
                REGISTRY,
                granted_scopes=db.granted_scopes(team_id),
                settings=db.module_settings(team_id),
                allowlist=allowlist,
            )
        except Exception as exc:
            logger.warning("could not resolve modules for %s, keeping its jobs: %s", team_id, exc)
            keep.extend(j.id for j in scheduler.get_jobs() if j.id.split(":")[1:2] == [team_id])
            continue

        ctx = _module_job_context(team_id, inst.get("bot_token", ""))
        for spec in mods:
            if spec.plan_jobs is None:
                continue
            try:
                for job in spec.plan_jobs(ctx) or []:
                    desired[job_id(spec.name, team_id, job.key)] = job
            except Exception:
                logger.exception("module %s failed to plan jobs for %s, keeping its jobs", spec.name, team_id)
                keep.append(job_id(spec.name, team_id, ""))

    added, removed = reconcile_jobs(scheduler, desired, tuple(keep))
    if added or removed:
        logger.info("module jobs reconciled: +%d -%d", len(added), len(removed))
    return added, removed
