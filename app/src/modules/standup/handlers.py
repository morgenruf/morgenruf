"""Standup message handlers — DM conversation and channel posting."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import pytz
import requests
from slack_bolt import App

from src.core.schedule_validation import schedule_time_error, schedule_timezone_error
from src.core.slack_users import filter_human_ids, is_human
from src.core.state import state_store
from src.modules.standup.blockers import find_blocker_answer, has_blockers, reports_a_blocker

logger = logging.getLogger(__name__)

# Cache daily thread parent message ts per channel: "team:channel:YYYY-MM-DD" -> ts
_daily_thread_cache: dict[str, str] = {}


def _clean_thread_cache() -> None:
    """Remove stale entries from the thread cache (keep only today).

    Keys are "team:channel:YYYY-MM-DD:schedule" and the date is the schedule's
    local day, which can be a day either side of UTC, so all three are kept.
    """
    utc_today = datetime.now(timezone.utc).date()
    keep = {f":{(utc_today + timedelta(days=d)).isoformat()}:" for d in (-1, 0, 1)}
    stale = [k for k in _daily_thread_cache if not any(day in k for day in keep)]
    for k in stale:
        del _daily_thread_cache[k]


def _daily_thread_parent(
    client, db, team_id: str, channel: str, today_str: str, schedule_id: int, header_text: str
) -> str:
    """Return the ts of today's thread header, posting it when there is none.

    The stored ts is the one everybody threads under, including the scheduled
    report. When two people finish together both see no thread and both post
    a header; the database keeps the first. The loser adopts the stored ts and
    deletes its own header, so the channel does not show two, and only a ts
    that is actually stored is cached.
    """
    thread_key = f"{team_id}:{channel}:{today_str}:{schedule_id}"
    parent_ts = _daily_thread_cache.get(thread_key)
    if parent_ts:
        return parent_ts
    try:
        # The in-memory cache is lost on restart and not shared between workers.
        parent_ts = db.get_daily_thread_ts(team_id, channel, today_str, schedule_id)
    except Exception:
        parent_ts = None
    if parent_ts:
        _daily_thread_cache[thread_key] = parent_ts
        return parent_ts

    ours = client.chat_postMessage(channel=channel, text=header_text)["ts"]
    try:
        stored = db.upsert_daily_thread(team_id, channel, today_str, ours, schedule_id)
    except Exception as exc:
        logger.warning("Could not persist daily thread ts: %s", exc)
        stored = None
    if not stored:
        # Not stored, so another worker cannot find it: use it for this post
        # but do not cache it, and the next answer checks the database again.
        return ours
    if stored != ours:
        try:
            client.chat_delete(channel=channel, ts=ours)
        except Exception as exc:
            logger.info("Could not delete duplicate thread header %s in %s: %s", ours, channel, exc)
    _daily_thread_cache[thread_key] = stored
    return stored


# Track which users are in configure mode: "team_id:user_id"
_configure_mode_users: set[str] = set()

_MOOD_QUESTION = "🎭 *How are you feeling today?* _(😊 great · 😐 okay · 😔 rough, or type anything)_"


def _send_mood_block(client, user_id: str) -> None:
    """Send the mood question as Block Kit buttons."""
    client.chat_postMessage(
        channel=user_id,
        text=_MOOD_QUESTION,
        blocks=[
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "🎭 *How are you feeling today?*"},
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "😊 Great"},
                        "action_id": "mood_great",
                        "value": "great",
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "😐 Okay"},
                        "action_id": "mood_okay",
                        "value": "okay",
                    },
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "😔 Rough"},
                        "action_id": "mood_rough",
                        "value": "rough",
                    },
                ],
            },
        ],
    )


def _get_bot_channels(client) -> list[dict]:
    """Return channels where the bot is a member: [{"id": ..., "name": ...}].

    Uses ``users_conversations`` which reliably returns only channels the
    calling bot user has joined — unlike ``conversations_list`` + ``is_member``
    which can be unreliable with refreshable (xoxe) tokens.
    """
    channels = []
    cursor = None
    try:
        while True:
            kwargs = {"types": "public_channel,private_channel", "exclude_archived": True, "limit": 200}
            if cursor:
                kwargs["cursor"] = cursor
            result = client.users_conversations(**kwargs)
            for c in result.get("channels", []):
                channels.append({"id": c["id"], "name": c["name"]})
            cursor = result.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
    except Exception as exc:
        logger.warning("_get_bot_channels error: %s", exc)
    return channels


def _standup_saved_confirmation(schedule: dict, creator_id: str, is_edit: bool = False) -> str:
    """The DM sent to whoever saved a standup, describing what will happen (#119)."""
    name = schedule.get("name") or "Team Standup"
    channel_id = schedule.get("channel_id") or ""
    schedule_time = schedule.get("schedule_time") or "09:00"
    schedule_tz = schedule.get("schedule_tz") or "UTC"
    days = schedule.get("schedule_days") or "mon,tue,wed,thu,fri"
    participants = list(schedule.get("participants") or [])

    verb = "updated" if is_edit else "created"
    lines = [
        f"✅ *{name}* {verb}.",
        "",
        f"• *Channel:* <#{channel_id}>" if channel_id else "• *Channel:* not set",
        f"• *Standup time:* {schedule_time} {schedule_tz} on {days}",
        f"• *Participants:* {len(participants)}",
    ]

    next_run = _next_run_text(schedule)
    if next_run:
        lines.append(f"• *Next run:* {next_run}")

    lines += [
        "",
        "Each participant gets a DM at the standup time. Their answers post to the "
        "channel as they reply, so the channel stays quiet until someone answers.",
    ]

    if creator_id not in participants:
        lines += [
            "",
            f"⚠️ You are *not on* the participant list, so you will not get the DM. "
            f"Edit *{name}* to add yourself, or switch on Channel sync to follow "
            f"channel membership.",
        ]

    return "\n".join(lines)


def _schedule_next_run(schedule: dict) -> str:
    """ISO 8601 next fire time for a schedules row, or "" when it will not fire."""
    if not schedule.get("active", True):
        return ""
    try:
        from src.core.scheduler import next_run_at  # noqa: PLC0415

        moment = next_run_at(schedule)
    except Exception as exc:
        logger.debug("Could not compute next run for schedule %s: %s", schedule.get("id"), exc)
        return ""
    return moment.isoformat() if moment else ""


def _report_time(schedule: dict) -> str:
    """When a schedules row posts its channel report, as HH:MM in its own timezone.

    The same fallback the scheduler registers the report job with, so App Home
    cannot promise a time the job does not fire at. App Home used to show
    `schedule_time` here, which is when the DMs go out, and told a standup
    reporting at 10:00 that it "Reports at 09:00 today".
    """
    from src.core.scheduler import _default_report_time  # noqa: PLC0415

    return schedule.get("report_time") or _default_report_time(schedule.get("schedule_time") or "09:00")


def _next_run_text(schedule: dict) -> str:
    """Human readable next fire time for a schedule, or "" if it cannot be computed."""
    try:
        from src.core.scheduler import next_run_at  # noqa: PLC0415

        moment = next_run_at(schedule)
    except Exception as exc:
        logger.debug("Could not compute next run: %s", exc)
        return ""
    if moment is None:
        return ""
    return moment.strftime("%a %d %b at %H:%M %Z")


_DEFAULT_LABELS = ["✅ Yesterday", "🎯 Today", "🚧 Blockers"]


def _format_standup(
    user_id: str, answers: list[str], mood: str | None = None, questions: list[str] | None = None
) -> str:
    """Format collected answers into a structured standup post."""
    import src.modules.standup.blocks as _blocks  # noqa: PLC0415

    date_str = datetime.now(timezone.utc).strftime("%B %d, %Y")

    labels = questions or _DEFAULT_LABELS
    parts = [f"📋 *Standup from <@{user_id}>* · {date_str}\n"]
    for i, label in enumerate(labels):
        raw = answers[i] if i < len(answers) else "n/a"
        # Detect "no blockers" only for the last default question
        if not questions and i == 2 and not reports_a_blocker(raw):
            formatted_answer = "_None_ ✅"
        else:
            formatted_answer = _blocks.linkify_issues(raw) if raw != "n/a" else raw
        parts.append(f"*{label}:*\n{formatted_answer}")

    text = "\n\n".join(parts)
    if mood:
        text += f"\n\n*🎭 Mood:* {mood}"
    return text


def _record_skip(team_id: str, user_id: str) -> None:
    """Record a skip under the local day the scheduler will check it on.

    Called before the session is cleared: an open session names the schedule
    that asked, and that schedule's timezone decides the day. Without one the
    member's own schedule is looked up.
    """
    try:
        import src.core.db as db  # noqa: PLC0415
        from src.core.scheduler import standup_local_date  # noqa: PLC0415

        session = state_store.get(f"{team_id}:{user_id}")
        schedule_id = getattr(session, "schedule_id", None) if session else None
        db.skip_today(team_id, user_id, for_date=standup_local_date(team_id, schedule_id, user_id))
    except Exception as e:
        logger.warning("Could not record skip for %s/%s: %s", team_id, user_id, e)


def _persist_standup(
    team_id: str,
    user_id: str,
    answers: list[str],
    mood: str | None = None,
    questions: list[str] | None = None,
    schedule_id: int | None = None,
) -> int | None:
    """Best-effort persist to DB; log and continue on failure. Returns standup ID.

    `questions` decides whether this standup reports a blocker at all. Without
    it the third answer is assumed to be one, which is wrong for any schedule
    that asks something else there.
    """
    try:
        import src.core.db as db  # noqa: PLC0415
        from src.core.analytics import capture  # noqa: PLC0415
        from src.core.scheduler import standup_local_date  # noqa: PLC0415

        standup_id = db.save_standup(
            team_id=team_id,
            user_id=user_id,
            yesterday=answers[0] if len(answers) > 0 else "",
            today=answers[1] if len(answers) > 1 else "",
            blockers=answers[2] if len(answers) > 2 else "",
            mood=mood,
            questions=questions,
            schedule_id=schedule_id,
            # Filed under the schedule's local day, which is the day the
            # report and the nudge look answers up by.
            standup_date=standup_local_date(team_id, schedule_id, user_id),
        )
        capture("standup_posted", team_id, scheduled=schedule_id is not None, with_mood=mood is not None)
        return standup_id
    except Exception as exc:
        logger.warning("Could not persist standup for %s/%s: %s", team_id, user_id, exc)
        return None


def _send_question_block(client, user_id: str, question: str, step: int, initial_value: str | None = None) -> None:
    """Send a standup question as a Block Kit input block plus a Submit button.

    Uses plain_text_input — rich_text_input is only valid in modals/Home tabs,
    not in chat.postMessage (Slack returns invalid_blocks). The toolbar is
    available via the "Fill in form" modal flow. Multiline plain_text_input
    does NOT dispatch on Enter, so we render an explicit Submit button.
    """
    element: dict = {
        "type": "plain_text_input",
        "action_id": f"standup_answer_{step}",
        "multiline": True,
        "placeholder": {"type": "plain_text", "text": "Type your answer (use bullet points with •)"},
    }
    if initial_value:
        element["initial_value"] = initial_value
    client.chat_postMessage(
        channel=user_id,
        text=question,  # fallback for notifications
        blocks=[
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*{question}*"},
            },
            {
                "type": "input",
                "block_id": f"answer_{step}",
                "dispatch_action": True,
                "element": element,
                "label": {"type": "plain_text", "text": "Your answer"},
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Submit"},
                        "action_id": f"submit_answer_{step}",
                        "value": str(step),
                        "style": "primary",
                    }
                ],
            },
        ],
    )


def _initial_answer_for(session, step: int) -> str | None:
    """Return the previous answer for `step` when the session is an edit of an existing standup."""
    if not getattr(session, "editing_standup_id", None):
        return None
    answers = getattr(session, "edit_initial_answers", None) or []
    if 0 <= step < len(answers):
        return answers[step] or None
    return None


def _start_standup_session(user_id: str, team_id: str, client, schedule_id: int | None = None) -> None:
    """Look up workspace config, create a session, and send the first question block.

    When `schedule_id` is provided (e.g. user clicked the per-schedule App Home
    button) we use that exact schedule and skip the user-to-schedule guess so
    members of multiple schedules land in the one they actually picked.
    """
    cache_key = f"{team_id}:{user_id}"
    # An explicit "standup"/"start" from the user means they want to begin
    # (or restart) now. Silently clear any prior session — the old behavior
    # of blocking left users stuck when a scheduled session was never
    # completed or when they belong to multiple schedules.
    if state_store.is_active(cache_key):
        state_store.clear(cache_key)

    channel = ""
    questions = None
    standup_name = "Team Standup"
    resolved_schedule_id: int | None = schedule_id
    try:
        import src.core.db as db  # noqa: PLC0415

        sched = None
        if schedule_id is not None:
            # Explicit schedule from a per-schedule UI (App Home button etc.)
            sched = db.get_standup_schedule(team_id, schedule_id)
        if sched is None:
            # Fall back to the user-to-schedule heuristic for paths that don't
            # carry an explicit schedule (DM "standup", /standup command).
            sched = db.get_schedule_for_user(team_id, user_id)
        if sched:
            channel = sched.get("channel_id", "") or ""
            qs = sched.get("questions") or []
            standup_name = sched.get("name") or standup_name
            resolved_schedule_id = sched.get("id")
        else:
            config = db.get_workspace_config(team_id) or {}
            channel = config.get("channel_id", "")
            qs = config.get("questions") or []

        if isinstance(qs, str):
            import json as _json  # noqa: PLC0415

            try:
                qs = _json.loads(qs)
            except Exception:
                qs = []
        if qs:
            questions = qs
    except Exception as e:
        logger.warning("Unexpected error in _start_standup_session loading config: %s", e)

    session = state_store.start(
        cache_key,
        channel,
        team_id=team_id,
        questions=questions,
        standup_name=standup_name,
        schedule_id=resolved_schedule_id,
    )
    import src.modules.standup.blocks as _blocks  # noqa: PLC0415

    dm = _blocks.standup_dm_message(session.questions, session.standup_name or "Standup")
    client.chat_postMessage(
        channel=user_id,
        text=f"🌅 Time for {session.standup_name or 'your standup'}",
        blocks=dm["blocks"],
    )


def _complete_standup(user_id: str, session, client) -> None:
    """Finalize a completed standup: send Block Kit confirmation, post to channel, persist, fire events."""
    _clean_thread_cache()
    n_questions = len(session.questions)
    question_answers = session.answers[:n_questions]
    mood = session.answers[n_questions] if len(session.answers) > n_questions else None

    # If this is an edit of a prior submission, update the existing row in place
    # instead of creating a duplicate standup record.
    is_edit = bool(getattr(session, "editing_standup_id", None))
    standup_id: int | None = None
    if is_edit:
        try:
            import src.core.db as db  # noqa: PLC0415

            update_fields: dict = {
                "yesterday": question_answers[0] if len(question_answers) > 0 else "",
                "today": question_answers[1] if len(question_answers) > 1 else "",
                "blockers": question_answers[2] if len(question_answers) > 2 else "",
                "has_blockers": has_blockers(session.questions, question_answers),
            }
            if mood is not None:
                update_fields["mood"] = mood
            db.update_standup(user_id=user_id, team_id=session.team_id, **update_fields)
            standup_id = session.editing_standup_id
        except Exception as exc:
            logger.warning("Could not update standup %s for %s: %s", session.editing_standup_id, user_id, exc)
    else:
        # Persist first so we have the standup ID for the edit button
        standup_id = _persist_standup(
            session.team_id,
            user_id,
            question_answers,
            mood=mood,
            questions=session.questions,
            schedule_id=session.schedule_id,
        )

    confirmation_text = (
        "✏️ *Standup updated!* Your edits have been saved."
        if is_edit
        else f"✅ *Standup submitted!* {edit_rule_text(session.team_id, session.schedule_id)}"
    )
    # Block Kit confirmation with edit button
    client.chat_postMessage(
        channel=user_id,
        text="✏️ Standup updated!" if is_edit else "✅ Standup submitted!",
        blocks=[
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": confirmation_text,
                },
            },
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "✏️ Edit my answers"},
                        "action_id": "standup_edit",
                        "value": str(standup_id) if standup_id else "0",
                        "style": "primary",
                    }
                ],
            },
        ],
    )

    formatted = _format_standup(user_id, question_answers, mood=mood, questions=session.questions)
    channel = session.channel
    if channel:
        try:
            import src.core.db as _db  # noqa: PLC0415

            sched_config = {}
            try:
                # Prefer an exact schedule_id lookup so workspaces with multiple
                # schedules sharing one channel (e.g. morning + evening standups)
                # don't get the wrong schedule's name / notify_on_report / flags.
                if getattr(session, "schedule_id", None):
                    sched_config = _db.get_standup_schedule(session.team_id, session.schedule_id) or {}
                if not sched_config:
                    sched_config = _db.get_standup_schedule_for_channel(session.team_id, channel) or {}
            except Exception as e:
                logger.warning("Unexpected error in _complete_standup fetching schedule config: %s", e)

            notify_on_report = sched_config.get("notify_on_report", True)
            if not notify_on_report:
                # Replace Slack mention with plain display name to avoid notifying the user
                member_name = user_id
                try:
                    for m in _db.get_active_members(session.team_id):
                        if m["user_id"] == user_id:
                            member_name = m.get("real_name") or user_id
                            break
                except Exception as e:
                    logger.warning("Unexpected error in _complete_standup resolving member name: %s", e)
                formatted = formatted.replace(f"<@{user_id}>", member_name)

            try:
                from src.modules.standup.autolink import autolink  # noqa: PLC0415

                cfg = _db.get_workspace_config(session.team_id) or {}
                formatted = autolink(formatted, cfg)
            except Exception as e:
                logger.warning("Unexpected error in _complete_standup applying autolink: %s", e)

            # Always post individual standups in a daily thread, scoped by
            # schedule so Morning and Evening standups don't share a thread.
            # Keyed on the schedule's local day so the scheduled report, which
            # uses the same day, finds this thread and replies under it.
            from src.core.scheduler import standup_local_date  # noqa: PLC0415

            schedule_id = int(getattr(session, "schedule_id", 0) or sched_config.get("id") or 0)
            local_day = standup_local_date(session.team_id, schedule_id or None, user_id)
            today_str = local_day.isoformat()
            standup_name = sched_config.get("name") or session.standup_name or "Team Standup"
            parent_ts = _daily_thread_parent(
                client,
                _db,
                session.team_id,
                channel,
                today_str,
                schedule_id,
                header_text=f"{standup_name} · {local_day.strftime('%a %-d %b')}",
            )

            # Mark edits so teammates can tell which message is the latest version;
            # we don't have the original reply's ts to update in place, so post
            # the updated version as a new thread reply with a clear indicator.
            channel_text = f"✏️ *Updated standup*\n{formatted}" if is_edit else formatted
            client.chat_postMessage(
                channel=channel,
                text=channel_text,
                thread_ts=parent_ts,
                unfurl_links=False,
            )
            logger.info(
                "Posted %s for %s to %s (thread)",
                "standup update" if is_edit else "standup",
                user_id,
                channel,
            )
        except Exception as exc:
            logger.error("Failed to post standup for %s: %s", user_id, exc)
            client.chat_postMessage(
                channel=user_id,
                text=f"⚠️ I couldn't post this to the channel. You can paste it there yourself:\n\n{formatted}",
            )

    # Ensure member exists in DB for reports/participation
    try:
        import src.core.db as db  # noqa: PLC0415

        user_info = client.users_info(user=user_id).get("user", {})
        profile = user_info.get("profile", {})
        db.upsert_member(
            team_id=session.team_id,
            user_id=user_id,
            real_name=profile.get("real_name", ""),
            email=profile.get("email", ""),
            tz=user_info.get("tz", "UTC"),
        )
    except Exception as e:
        logger.warning("Could not upsert member during standup: %s", e)

    state_store.clear(f"{session.team_id}:{user_id}")

    # Build answers dict keyed by question text
    answers_dict = {}
    for i, q in enumerate(session.questions):
        answers_dict[q] = question_answers[i] if i < len(question_answers) else ""
    # Also include legacy keys for backwards compatibility
    if len(question_answers) > 0:
        answers_dict["yesterday"] = question_answers[0]
    if len(question_answers) > 1:
        answers_dict["today"] = question_answers[1]
    if len(question_answers) > 2:
        answers_dict["blockers"] = question_answers[2]

    schedule_id = getattr(session, "schedule_id", None)
    timestamp = datetime.now(timezone.utc).isoformat()
    fire_webhooks(
        session.team_id,
        "standup.completed",
        {
            "team_id": session.team_id,
            "user_id": user_id,
            "schedule_id": schedule_id,
            "answers": answers_dict,
            "mood": mood,
            "timestamp": timestamp,
        },
    )

    # blocker.detected was offered as a webhook event but never sent. The
    # check is the one save_standup stores as has_blockers, so a webhook and
    # the dashboard agree on which standups reported a blocker.
    try:
        import src.modules.standup.blockers as _blockers  # noqa: PLC0415

        blocker_answer = _blockers.find_blocker_answer(session.questions, question_answers)
        if _blockers.has_blockers(session.questions, question_answers):
            fire_webhooks(
                session.team_id,
                "blocker.detected",
                {
                    "team_id": session.team_id,
                    "user_id": user_id,
                    "schedule_id": schedule_id,
                    "blockers": blocker_answer or "",
                    "answers": answers_dict,
                    "timestamp": timestamp,
                },
            )
    except Exception as exc:
        logger.warning("blocker.detected webhook failed for %s/%s: %s", session.team_id, user_id, exc)

    # Report posting is handled by the scheduled report job (_post_scheduled_report)
    # which fires at report_time regardless of whether all members submitted.

    try:
        from src.modules.standup.workflow import evaluate_rules  # noqa: PLC0415

        # Same check save_standup stores, so the rule and the report agree.
        blocker_text = find_blocker_answer(session.questions, question_answers) or ""
        evaluate_rules(
            session.team_id,
            "blocker_detected",
            {
                "has_blockers": has_blockers(session.questions, question_answers),
                "blockers": blocker_text,
                "team": session.team_id,
            },
            client,
        )
        evaluate_rules(session.team_id, "standup_complete", {"team": session.team_id}, client)
    except Exception as exc:
        logger.warning("Workflow rules evaluation failed: %s", exc)


# Legacy / workflow_rules spellings accepted for webhook event names. Mirrors
# db.WEBHOOK_EVENT_ALIASES; kept local so subscription matching never depends
# on a live db import.
_WEBHOOK_EVENT_ALIASES = {
    "standup_complete": "standup.completed",
    "standup_completed": "standup.completed",
    "blocker_detected": "blocker.detected",
    "low_participation": "participation.low",
}


def _canonical_event(event: str) -> str:
    """Map an underscore or legacy event spelling onto its canonical dotted name."""
    name = (event or "").strip()
    return _WEBHOOK_EVENT_ALIASES.get(name, name)


def _record_delivery(hook: dict, event_type: str, team_id: str | None, result: dict) -> None:
    """Append one delivery attempt to the log. Never raises."""
    webhook_id = hook.get("id")
    if not webhook_id:
        return  # unsaved or synthetic hook, nothing to attach the log row to
    try:
        import src.core.db as db  # noqa: PLC0415

        db.record_webhook_delivery(
            team_id=team_id or hook.get("team_id") or "",
            webhook_id=webhook_id,
            event_type=event_type,
            status_code=result.get("status_code"),
            ok=result.get("ok", False),
            signed=result.get("signed", False),
            error=result.get("error"),
            duration_ms=result.get("duration_ms"),
        )
    except Exception as exc:
        logger.warning("Could not record delivery for webhook %s: %s", webhook_id, exc)


def _delivery_error(exc: Exception) -> str:
    """A short reason for the delivery log, which admins read in the dashboard.

    It stored the Python exception ("ConnectTimeout: HTTPSConnectionPool(...)"),
    which says nothing to someone who did not write this code. Matched on the
    class name so it works whatever requests module is in use.
    """
    names = " ".join(cls.__name__ for cls in type(exc).__mro__)
    if "Timeout" in names:
        return "Timed out"
    if "SSL" in names:
        return "Secure connection failed"
    if "TooManyRedirects" in names:
        return "Too many redirects"
    if "Connection" in names or isinstance(exc, OSError):
        return "Could not connect"
    return "Could not deliver"


def deliver_webhook(hook: dict, event_type: str, payload: dict, team_id: str | None = None) -> dict:
    """Sign and POST one payload to one webhook, log the attempt, return the result.

    The request carries ``X-Morgenruf-Event`` and, when the webhook has a
    signing secret, ``X-Morgenruf-Signature: sha256=<hex>``. The HMAC is
    computed over the exact bytes handed to ``requests`` (``data=body``), not
    over a re-serialised copy, so the receiver can verify the body it read off
    the wire byte for byte.

    Receiver-side verification recipe (Flask shown, any framework works)::

        import hashlib, hmac

        body = request.get_data()  # RAW bytes, read before any JSON parsing
        expected = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        sent = request.headers.get("X-Morgenruf-Signature", "")
        if not hmac.compare_digest(expected, sent):
            abort(401)

    Two rules for receivers. Compare with ``hmac.compare_digest``, never with
    ``==``: a plain string compare short circuits on the first differing byte
    and leaks the correct signature one byte at a time to anyone who can time
    the response. And hash the raw body, never ``json.dumps(request.json)``:
    key order, spacing and unicode escaping all change the bytes and therefore
    the digest.

    Returns a dict with ``status_code`` (None when there was no HTTP
    response), ``ok``, ``signed``, ``error``, ``duration_ms``. Never raises.
    """
    event_type = _canonical_event(event_type)
    body = json.dumps(payload, default=str).encode()

    headers = {
        "Content-Type": "application/json",
        "X-Morgenruf-Event": event_type,
    }

    secret: str | None = hook.get("secret")
    signed = bool(secret)
    if signed:
        sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        headers["X-Morgenruf-Signature"] = f"sha256={sig}"

    url = hook.get("webhook_url") or ""
    status_code: int | None = None
    error: str | None = None
    ok = False
    started = time.monotonic()
    try:
        from src.core.url_guard import is_safe_webhook_url, resolves_to_public  # noqa: PLC0415

        if not (is_safe_webhook_url(url) and resolves_to_public(url)):
            # Checked here, at send time, and not only when the URL was saved:
            # a hostname can point at an internal address later.
            error = "Refused: not a public address"
            logger.warning("Webhook %s refused for %s: not a public address", hook.get("id"), event_type)
        else:
            # Redirects are refused so a public endpoint cannot bounce the
            # request to an internal address or the cloud metadata service.
            resp = requests.post(url, data=body, headers=headers, timeout=10, allow_redirects=False)
            status_code = getattr(resp, "status_code", None)
            ok = isinstance(status_code, int) and 200 <= status_code < 300
            if not ok:
                error = f"HTTP {status_code}"
            logger.info("Webhook %s fired for %s → HTTP %s", url, event_type, status_code)
    except Exception as exc:
        error = _delivery_error(exc)
        logger.warning("Webhook delivery failed for %s: %s", url, exc)
    duration_ms = int((time.monotonic() - started) * 1000)

    result = {
        "webhook_id": hook.get("id"),
        "event": event_type,
        "signed": signed,
        "status_code": status_code,
        "ok": ok,
        "error": error,
        "duration_ms": duration_ms,
    }
    _record_delivery(hook, event_type, team_id, result)
    return result


def fire_webhooks(team_id: str, event_type: str, payload: dict) -> None:
    """POST payload to every registered webhook for team_id subscribed to the event.

    Signing, the delivery log and error swallowing all live in
    ``deliver_webhook``. Failures are logged but never raised so they can't
    break the main flow.
    """
    try:
        import src.core.db as db  # noqa: PLC0415

        webhooks = db.get_webhooks(team_id)
    except Exception as exc:
        logger.warning("Could not fetch webhooks for %s: %s", team_id, exc)
        return

    if not webhooks:
        return

    wanted = _canonical_event(event_type)

    for hook in webhooks:
        events: list[str] = hook.get("events") or ["standup.completed"]
        if wanted not in {_canonical_event(e) for e in events}:
            continue
        deliver_webhook(hook, wanted, payload, team_id=team_id)


def _edit_window_hours(team_id: str) -> int | None:
    """Hours after sending that answers stay editable. None or 0 means no limit."""
    try:
        import src.core.db as db  # noqa: PLC0415

        return (db.get_workspace_config(team_id) or {}).get("edit_window_hours", 4)
    except Exception:
        return 4


def _hours(n: int) -> str:
    return f"{n} hour{'s' if n != 1 else ''}"


def _schedule_for(team_id: str, schedule_id) -> dict:  # noqa: ANN001
    if not schedule_id:
        return {}
    try:
        import src.core.db as db  # noqa: PLC0415

        return db.get_standup_schedule(team_id, int(schedule_id)) or {}
    except Exception:
        return {}


def _report_passed(schedule: dict, standup_date, now: datetime) -> bool:  # noqa: ANN001
    """Whether the report for the day these answers belong to has gone out.

    Compared in the standup's own timezone: an answer is filed under its
    local day, and the report fires at report_time on that day.
    """
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    from src.core.timezones import canonical_tz  # noqa: PLC0415

    try:
        zone = ZoneInfo(str(canonical_tz(schedule.get("schedule_tz") or "UTC")))
    except Exception:
        zone = timezone.utc
    local_now = now.astimezone(zone)
    if standup_date is None:
        return False
    if standup_date < local_now.date():
        return True
    if standup_date > local_now.date():
        return False
    hour, minute = (int(x) for x in _report_time(schedule).split(":"))
    return (local_now.hour, local_now.minute) >= (hour, minute)


def edit_rule_text(team_id: str, schedule_id=None) -> str:  # noqa: ANN001
    """The edit rule can_edit_response applies, in words."""
    hours = _edit_window_hours(team_id)
    if hours is None:
        return "You can change your answers any time."
    if hours == 0:
        schedule = _schedule_for(team_id, schedule_id)
        if schedule.get("allow_edit_after_report"):
            return "You can change your answers until the end of the day."
        if schedule:
            return f"You can change your answers until the report is posted at {_report_time(schedule)}."
        return "You can change your answers until the report is posted."
    return f"You can change your answers for {_hours(hours)} after you send them."


def edit_closed_text(team_id: str) -> str:
    hours = _edit_window_hours(team_id)
    if hours == 0:
        return "These answers can no longer be changed: the report has been posted."
    if not hours:
        return "These answers can no longer be changed."
    return f"These answers can no longer be changed. Answers stay editable for {_hours(hours)} after you send them."


def can_edit_response(team_id: str, user_id: str, standup_id: int) -> bool:
    """Return True if the user is still within their edit window.

    The edit window is ``edit_window_hours`` in workspace_config, set from the
    dashboard's "Editing answers" setting:
      * ``None`` : no limit
      * ``0``    : until that standup's report is posted, or until the end of
        its local day when the standup allows edits after the report
      * positive : that many hours after submission

    ``0`` used to mean "no limit" here, so the dashboard's "until the report"
    option and the per-standup "allow edits after the report" box did nothing.
    """
    try:
        import src.core.db as db  # noqa: PLC0415

        standup = db.get_standup_by_id(standup_id)
        if not standup:
            return False
        if standup["user_id"] != user_id or standup["team_id"] != team_id:
            return False

        config = db.get_workspace_config(team_id) or {}
        edit_window_hours = config.get("edit_window_hours", 4)
        now = datetime.now(tz=timezone.utc)

        if edit_window_hours is None:
            return True
        if edit_window_hours == 0:
            schedule = _schedule_for(team_id, standup.get("schedule_id"))
            if not schedule:
                # A standup with no schedule has no report to wait for.
                return True
            standup_date = standup.get("standup_date")
            if schedule.get("allow_edit_after_report"):
                from src.core.timezones import local_today  # noqa: PLC0415

                return standup_date is None or standup_date >= local_today(schedule.get("schedule_tz"))
            return not _report_passed(schedule, standup_date, now)

        submitted_at: datetime = standup["submitted_at"]
        if submitted_at.tzinfo is None:
            submitted_at = submitted_at.replace(tzinfo=timezone.utc)
        cutoff = submitted_at + timedelta(hours=edit_window_hours)
        return now <= cutoff

    except Exception as exc:
        logger.warning("can_edit_response check failed for %s/%s: %s", team_id, user_id, exc)
        return False


def register_handlers(app: App) -> None:
    """Register all Slack event handlers."""

    # ----- External select: timezone search -----
    @app.options("timezone")
    def handle_timezone_options(ack, payload):  # noqa: ANN001
        """Server-side search for timezone external_select."""
        import src.modules.standup.blocks as _blocks  # noqa: PLC0415

        query = payload.get("value", "")
        ack(options=_blocks.timezone_search(query))

    @app.event("tokens_revoked")
    def handle_tokens_revoked(event, logger) -> None:  # noqa: ANN001
        """Slack says the app is gone: record its history, then delete its data."""
        import src.core.db as db  # noqa: PLC0415

        team_id = event.get("team_id") or (event.get("authorizations") or [{}])[0].get("team_id", "")
        if not team_id:
            logger.warning("tokens_revoked received with no team_id: %s", event)
            return

        # Before the delete, not after: the address and the history this email
        # needs are in the rows about to be removed.
        from src.core.alerts import departed  # noqa: PLC0415
        from src.core.analytics import capture  # noqa: PLC0415
        from src.core.mailer import farewell  # noqa: PLC0415

        # Slack sends both events for one removal. The second finds the
        # workspace already purged and must not alert or email about it.
        install = db.get_installation(team_id)
        if not install or install.get("purged_at"):
            logger.info("tokens_revoked: team %s has no data left to delete", team_id)
            return

        departed(team_id)
        farewell(team_id)
        capture("workspace_uninstalled", team_id)
        purged = db.purge_workspace(team_id, reason="tokens_revoked")
        if purged is not None:
            logger.info("tokens_revoked: recorded history and deleted all data for team %s", team_id)
        else:
            logger.warning("tokens_revoked: nothing to delete for team %s", team_id)

    @app.event("app_uninstalled")
    def handle_app_uninstalled(event, logger) -> None:  # noqa: ANN001
        """Slack says the app is gone: record its history, then delete its data."""
        import src.core.db as db  # noqa: PLC0415

        team_id = event.get("team_id", "")
        if not team_id:
            logger.warning("app_uninstalled received with no team_id: %s", event)
            return

        # Before the delete, not after: the address and the history this email
        # needs are in the rows about to be removed.
        from src.core.alerts import departed  # noqa: PLC0415
        from src.core.analytics import capture  # noqa: PLC0415
        from src.core.mailer import farewell  # noqa: PLC0415

        # Slack sends both events for one removal. The second finds the
        # workspace already purged and must not alert or email about it.
        install = db.get_installation(team_id)
        if not install or install.get("purged_at"):
            logger.info("app_uninstalled: team %s has no data left to delete", team_id)
            return

        departed(team_id)
        farewell(team_id)
        capture("workspace_uninstalled", team_id)
        purged = db.purge_workspace(team_id, reason="app_uninstalled")
        if purged is not None:
            logger.info("app_uninstalled: recorded history and deleted all data for team %s", team_id)
        else:
            logger.warning("app_uninstalled: nothing to delete for team %s", team_id)

    @app.event("app_home_opened")
    def handle_app_home(event, client, body=None):  # noqa: ANN001
        """Render the App Home tab when a user opens it."""
        user_id = event["user"]
        team_id = (
            event.get("view", {}).get("team_id") or (body.get("team_id") if body else None) or event.get("team") or ""
        )
        logger.info("app_home_opened: user=%s team=%s", user_id, team_id)

        import src.modules.standup.blocks as _blocks  # noqa: PLC0415

        workspace_name = ""
        on_vacation = False
        streak = 0
        is_admin = False
        all_other_standups: list[dict] = []
        standups: list[dict] = []

        # One rule for who manages standups, the same one the buttons check
        # when pressed: a workspace admin or a standup admin.
        user_tz = ""
        try:
            user_info = client.users_info(user=user_id)
            user_tz = user_info.get("user", {}).get("tz", "")
        except Exception:
            pass
        is_admin = may_manage_standups(team_id, user_id)
        managed = set() if is_admin else _managed_ids(team_id, user_id)
        admin_contact = "" if is_admin else _admin_contact(team_id)

        try:
            import src.core.db as db  # noqa: PLC0415

            on_vacation = db.is_on_vacation(team_id, user_id)
            streak = db.get_standup_streak(team_id, user_id)

            # Get today's submissions for this user, on the local day their
            # standup files answers under.
            from src.core.scheduler import standup_local_date  # noqa: PLC0415

            today_standups = db.get_today_standups(team_id, for_date=standup_local_date(team_id, user_id=user_id))
            user_today = [s for s in today_standups if s.get("user_id") == user_id]
            user_responded_today = len(user_today) > 0
            user_last_response = user_today[-1] if user_today else None

            # Load standup schedules for this workspace
            all_other_standups: list[dict] = []
            schedules = db.get_standup_schedules(team_id)
            for s in schedules:
                # Parse schedule_days into a list
                days = s.get("schedule_days", "mon,tue,wed,thu,fri")
                if isinstance(days, str):
                    days = [d.strip() for d in days.split(",") if d.strip()]
                participants = s.get("participants") or []
                is_participant = not participants or user_id in participants
                # Parse questions from DB (stored as JSON string or list)
                raw_q = s.get("questions") or []
                if isinstance(raw_q, str):
                    try:
                        raw_q = json.loads(raw_q)
                    except Exception:
                        raw_q = []

                entry = {
                    "standup_id": str(s["id"]),
                    "standup_name": s.get("name", "Team Standup"),
                    "channel_id": s.get("channel_id", ""),
                    "standup_time": s.get("schedule_time", "09:00"),
                    "report_time": _report_time(s),
                    "timezone": s.get("schedule_tz", "UTC"),
                    "days": days,
                    "members": participants,
                    "active": s.get("active", True),
                    "awaiting_invite_by": s.get("awaiting_invite_by"),
                    "questions": raw_q,
                    "next_run": _schedule_next_run(s),
                    "is_participant": is_participant,
                    "can_manage": is_admin or s.get("id") in managed,
                    "user_responded_today": user_responded_today if is_participant else False,
                    "user_last_response_id": (_last_response_for(user_today, s.get("id")) or {}).get("id")
                    if is_participant
                    else None,
                    "user_last_response_time": (
                        _local_clock(user_last_response["submitted_at"], user_tz or s.get("schedule_tz"))
                        if user_last_response and user_last_response.get("submitted_at")
                        else None
                    ),
                }
                if is_participant:
                    standups.append(entry)
                elif entry["can_manage"]:
                    all_other_standups.append(entry)

            try:
                info = client.team_info()
                workspace_name = info.get("team", {}).get("name", "")
            except Exception:
                pass
        except Exception as e:
            logger.warning("handle_app_home error loading data: %s", e)

        view = _blocks.app_home_view(
            standups=standups,
            user_id=user_id,
            on_vacation=on_vacation,
            streak=streak,
            workspace_name=workspace_name,
            user_tz=user_tz,
            is_admin=is_admin,
            other_standups=all_other_standups,
            admin_contact=admin_contact,
        )

        # Other active modules add their own sections. Core reads the registry
        # and hands them back, so standup never imports another module to find
        # out what else belongs on this tab.
        try:
            from src.core.home import extra_home_blocks  # noqa: PLC0415

            extras = extra_home_blocks(team_id, user_id, exclude="standup")
            if extras and isinstance(view, dict) and isinstance(view.get("blocks"), list):
                # Slack rejects a view over 100 blocks outright, so trim rather
                # than lose the whole tab.
                room = 100 - len(view["blocks"])
                if room > 0:
                    view["blocks"].extend(extras[:room])
        except Exception:
            logger.exception("Could not add module sections to App Home")

        # Core's activation checklist goes above everything, for admins only.
        try:
            from src.core.home import top_home_blocks  # noqa: PLC0415

            top = top_home_blocks(team_id, user_id)
            if top and isinstance(view, dict) and isinstance(view.get("blocks"), list):
                view["blocks"] = (top + view["blocks"])[:100]
        except Exception:
            logger.exception("Could not add the activation checklist to App Home")

        try:
            client.views_publish(user_id=user_id, view=view)
        except Exception as exc:
            logger.warning("Failed to publish App Home for %s: %s", user_id, exc)

    @app.action("vacation_return")
    def handle_vacation_return(ack, body, client):  # noqa: ANN001
        ack()
        user_id = body["user"]["id"]
        team_id = body["user"]["team_id"]
        try:
            import src.core.db as db  # noqa: PLC0415

            db.set_vacation(team_id, user_id, False)
        except Exception as e:
            logger.warning("Unexpected error in handle_vacation_return clearing vacation: %s", e)
        handle_app_home({"user": user_id, "team": team_id}, client, body={"team_id": team_id})

    @app.action("im_away")
    def handle_im_away(ack, body, client):  # noqa: ANN001
        """Handle 'I'm away' button from DM or App Home."""
        ack()
        user_id: str = body["user"]["id"]
        team_id: str = body["user"]["team_id"]
        try:
            import src.core.db as db  # noqa: PLC0415

            db.set_vacation(team_id, user_id, True)
        except Exception as e:
            logger.warning("im_away handler error: %s", e)
        # Clear any active session
        cache_key = f"{team_id}:{user_id}"
        state_store.clear(cache_key)
        client.chat_postMessage(
            channel=user_id,
            text="🏖️ Got it! You're marked as away. I won't send you standups until you're back.\nMessage me *I'm back* or click the button in App Home when you return.",
        )
        # Refresh App Home to show "I'm back" state
        handle_app_home({"user": user_id, "team": team_id}, client, body={"team_id": team_id})

    @app.action("skip_standup")
    def handle_skip_standup_button(ack, body, client):  # noqa: ANN001
        """Handle 'Skip today' button from standup DM."""
        ack()
        user_id: str = body["user"]["id"]
        team_id: str = body["team"]["id"]
        cache_key = f"{team_id}:{user_id}"
        _record_skip(team_id, user_id)
        state_store.clear(cache_key)
        client.chat_postMessage(channel=user_id, text="✅ Got it! You've skipped today's standup. See you tomorrow! 👋")

    @app.action("fill_in_form")
    def handle_fill_in_form(ack, body, client):  # noqa: ANN001
        """Handle 'Fill in form' button — open modal with all questions at once."""
        ack()
        user_id: str = body["user"]["id"]
        team_id: str = body["team"]["id"]
        cache_key = f"{team_id}:{user_id}"
        session = state_store.get(cache_key)
        if not session:
            client.chat_postMessage(
                channel=user_id,
                text="⚠️ Your standup session expired. Run `/standup` to start a new one.",
            )
            return

        import src.modules.standup.blocks as _blocks  # noqa: PLC0415

        # Try to prefill with previous answers (if enabled for this standup)
        previous_answers = []
        try:
            import src.core.db as db  # noqa: PLC0415

            sched = db.get_standup_schedule_for_channel(team_id, session.channel)
            if sched and sched.get("prepopulate_answers", False):
                prev = db.get_latest_standup(user_id, team_id)
                if prev:
                    previous_answers = [
                        prev.get("yesterday", ""),
                        prev.get("today", ""),
                        prev.get("blockers", ""),
                    ]
        except Exception as e:
            logger.warning("fill_in_form: could not load previous answers: %s", e)

        modal = _blocks.standup_form_modal(
            session.questions, session.standup_name or "Standup", previous_answers=previous_answers
        )
        modal["private_metadata"] = cache_key
        client.views_open(trigger_id=body["trigger_id"], view=modal)

    @app.action("open_create_standup")
    def handle_open_create_standup(ack, body, client):  # noqa: ANN001
        """Handle 'Create a standup' button from App Home."""
        ack()
        if not may_manage_standups(
            body["user"].get("team_id") or body.get("team", {}).get("id", ""), body["user"]["id"]
        ):
            _refuse_standup_change(client, body["user"]["id"])
            return
        import src.modules.standup.blocks as _blocks  # noqa: PLC0415

        # Default new standup timezone to user's Slack timezone
        user_tz = ""
        try:
            user_id = body["user"]["id"]
            user_info = client.users_info(user=user_id)
            user_tz = user_info.get("user", {}).get("tz", "")
        except Exception:
            pass

        bot_channels = _get_bot_channels(client)
        modal = _blocks.create_standup_modal(
            existing_config={"timezone": user_tz} if user_tz else None,
            bot_channels=bot_channels,
        )
        client.views_open(trigger_id=body["trigger_id"], view=modal)

    @app.action("open_dashboard")
    def handle_open_dashboard(ack, body, client):  # noqa: ANN001
        """Open a modal with a sign-in link for whoever clicked.

        A plain link sent members to the install flow, which a workspace that
        approves apps refuses to anyone but an admin.
        """
        ack()
        from src.core.dashboard_signin import signin_modal  # noqa: PLC0415

        user_id = body["user"]["id"]
        team_id = (body.get("team") or {}).get("id") or body["user"].get("team_id", "")
        try:
            client.views_open(trigger_id=body["trigger_id"], view=signin_modal(team_id, user_id))
        except Exception as exc:
            logger.warning("Could not open the dashboard sign-in for %s: %s", user_id, exc)

    @app.action("dashboard_signin_link")
    def handle_dashboard_signin_link(ack):  # noqa: ANN001
        """The link button in that modal. Slack opens the URL; this only acknowledges."""
        ack()

    @app.action("open_support")
    def handle_open_support(ack):  # noqa: ANN001
        """Acknowledge the support link button (URL buttons still need ack)."""
        ack()

    @app.action("open_configure_mode")
    def handle_open_configure_mode(ack, body, client):  # noqa: ANN001
        """Switch App Home to settings mode (standup admins only)."""
        ack()
        user_id = body["user"]["id"]
        team_id = body["user"]["team_id"]

        if not may_manage_standups(team_id, user_id):
            _refuse_standup_change(client, user_id)
            return
        _configure_mode_users.add(f"{team_id}:{user_id}")
        _publish_configure_view(team_id, user_id, client)

    @app.action("close_configure_mode")
    def handle_close_configure_mode(ack, body, client):  # noqa: ANN001
        """Switch App Home back to normal mode."""
        ack()
        user_id = body["user"]["id"]
        team_id = body["user"]["team_id"]
        _configure_mode_users.discard(f"{team_id}:{user_id}")
        handle_app_home({"user": user_id, "team": team_id}, client, body={"team_id": team_id})

    @app.action("app_home_help")
    def handle_app_home_help(ack, body, client):  # noqa: ANN001
        """Open help modal from App Home."""
        ack()
        from src.core.profile_slack import help_modal  # noqa: PLC0415

        team_id = (body.get("team") or {}).get("id") or body["user"].get("team_id", "")
        client.views_open(trigger_id=body["trigger_id"], view=help_modal(team_id))

    def _refresh_home(team_id: str, user_id: str, client) -> None:  # noqa: ANN001
        """Refresh App Home — respects configure mode."""
        if f"{team_id}:{user_id}" in _configure_mode_users:
            _publish_configure_view(team_id, user_id, client)
        else:
            handle_app_home({"user": user_id, "team": team_id}, client, body={"team_id": team_id})

    # The quick start: two fields, from the welcome DM or an empty Home tab.
    from src.modules.standup import quickstart  # noqa: PLC0415

    quickstart.register(app, refresh_home=_refresh_home)

    # Core's own App Home buttons (the activation checklist) redraw through this.
    from src.core.home import set_refresher  # noqa: PLC0415

    set_refresher(_refresh_home)

    def _publish_configure_view(team_id: str, user_id: str, client) -> None:  # noqa: ANN001
        """Render and publish the configure mode App Home."""
        import src.core.db as db  # noqa: PLC0415
        import src.modules.standup.blocks as _blocks  # noqa: PLC0415

        standups: list[dict] = []
        workspace_name = ""
        try:
            schedules = db.get_standup_schedules(team_id)
            for s in schedules:
                days = s.get("schedule_days", "mon,tue,wed,thu,fri")
                if isinstance(days, str):
                    days = [d.strip() for d in days.split(",") if d.strip()]
                participants = s.get("participants") or []
                raw_q = s.get("questions") or []
                if isinstance(raw_q, str):
                    try:
                        raw_q = json.loads(raw_q)
                    except Exception:
                        raw_q = []
                standups.append(
                    {
                        "standup_id": str(s["id"]),
                        "standup_name": s.get("name", "Team Standup"),
                        "channel_id": s.get("channel_id", ""),
                        "standup_time": s.get("schedule_time", "09:00"),
                        "report_time": _report_time(s),
                        "timezone": s.get("schedule_tz", "UTC"),
                        "days": days,
                        "members": participants,
                        "active": s.get("active", True),
                        "awaiting_invite_by": s.get("awaiting_invite_by"),
                        "questions": raw_q,
                        "next_run": _schedule_next_run(s),
                    }
                )
            try:
                info = client.team_info()
                workspace_name = info.get("team", {}).get("name", "")
            except Exception:
                pass
        except Exception as e:
            logger.warning("_publish_configure_view error: %s", e)

        view = _blocks.app_home_configure_view(standups, user_id, workspace_name)
        try:
            client.views_publish(user_id=user_id, view=view)
        except Exception as exc:
            logger.warning("Failed to publish configure view for %s: %s", user_id, exc)

    @app.action("start_standup_now")
    def handle_start_standup_now(ack, body, client):  # noqa: ANN001
        """Handle 'Start standup' button from App Home.

        The button is rendered per-schedule and carries the schedule id in
        `value`. We pass it through so users belonging to multiple schedules
        get the exact one they clicked instead of a heuristic guess.
        """
        ack()
        user_id: str = body["user"]["id"]
        team_id: str = body["user"]["team_id"]
        schedule_id: int | None = None
        try:
            raw = body.get("actions", [{}])[0].get("value", "")
            if raw:
                schedule_id = int(raw)
        except (ValueError, TypeError):
            schedule_id = None
        _start_standup_session(user_id, team_id, client, schedule_id=schedule_id)

    @app.action("view_previous_standups")
    def handle_view_previous_standups(ack, body, client):  # noqa: ANN001
        """Handle 'Previous standups' button — open modal with recent history."""
        ack()
        user_id: str = body["user"]["id"]
        team_id: str = body["user"]["team_id"]
        try:
            import src.core.db as db  # noqa: PLC0415
            import src.modules.standup.blocks as _blocks  # noqa: PLC0415

            standups = db.get_standups(team_id, days=14)
            user_standups = [s for s in standups if s["user_id"] == user_id]
            standup_name = "Standup"
            questions: list[str] = []
            raw_id = body["actions"][0].get("value", "")
            schedule_id = int(raw_id) if str(raw_id).isdigit() else None
            if schedule_id:
                # Only this standup's answers. Rows from before answers carried
                # a schedule have none, and stay in so history is not lost.
                user_standups = [s for s in user_standups if s.get("schedule_id") in (schedule_id, None)]
                try:
                    sched = db.get_standup_schedule(team_id, schedule_id)
                    if sched:
                        standup_name = sched.get("name", "Standup")
                        questions = sched.get("questions") or []
                        if isinstance(questions, str):
                            questions = json.loads(questions)
                except Exception:
                    pass
            modal = _blocks.previous_standups_modal(user_standups, standup_name, questions)
            client.views_open(trigger_id=body["trigger_id"], view=modal)
        except Exception as exc:
            logger.warning("view_previous_standups error: %s", exc)
            _say_once(client, user_id, "⚠️ I couldn't load your previous standups just now. Please try again.")

    @app.action("edit_standup")
    def handle_edit_standup_button(ack, body, client):  # noqa: ANN001
        """Handle 'Edit' button on App Home standup card."""
        ack()
        standup_id = body["actions"][0].get("value", "")
        team_id = body["user"]["team_id"]
        if not may_manage_standup(team_id, body["user"]["id"], standup_id):
            _refuse_standup_change(client, body["user"]["id"])
            return
        channel_locked = not may_manage_standups(team_id, body["user"]["id"])
        try:
            import src.core.db as db  # noqa: PLC0415
            import src.modules.standup.blocks as _blocks  # noqa: PLC0415

            schedule = db.get_standup_schedule(team_id, int(standup_id))
            if schedule:
                questions = schedule.get("questions") or []
                if isinstance(questions, str):
                    try:
                        questions = json.loads(questions)
                    except Exception:
                        questions = []
                days = schedule.get("schedule_days", "mon,tue,wed,thu,fri")
                if isinstance(days, str):
                    days = [d.strip() for d in days.split(",") if d.strip()]
                cfg = {
                    "standup_id": str(schedule["id"]),
                    "channel_id": schedule.get("channel_id", ""),
                    "questions": questions,
                    "standup_time": schedule.get("schedule_time", "09:00"),
                    "report_time": schedule.get("report_time"),
                    "timezone": schedule.get("schedule_tz", "UTC"),
                    "reminder_minutes": schedule.get("reminder_minutes", 0),
                    "days": days,
                    "members": schedule.get("participants") or [],
                    "sync_with_channel": schedule.get("sync_with_channel", False),
                    "report_destination": "thread" if schedule.get("post_to_thread") else "channel",
                    "group_by": schedule.get("group_by", "member"),
                    "standup_name": schedule.get("name", ""),
                    "prepopulate_answers": schedule.get("prepopulate_answers", False),
                    "post_summary": schedule.get("post_summary", False),
                    "allow_edit_after_report": schedule.get("allow_edit_after_report", False),
                    "active": schedule.get("active", True),
                    "channel_locked": channel_locked,
                }
                bot_channels = _get_bot_channels(client)
                modal = _blocks.create_standup_modal(cfg, bot_channels=bot_channels)
                client.views_open(trigger_id=body["trigger_id"], view=modal)
        except Exception as exc:
            logger.warning("edit_standup_button error: %s", exc)

    @app.action("delete_standup")
    def handle_delete_standup_button(ack, body, client):  # noqa: ANN001
        """Handle 'Delete' button on App Home standup card."""
        ack()
        standup_id = body["actions"][0].get("value", "")
        user_id = body["user"]["id"]
        team_id = body["user"]["team_id"]
        if not may_manage_standups(team_id, user_id):
            _refuse_standup_change(client, user_id)
            return
        try:
            import src.core.db as db  # noqa: PLC0415

            db.delete_standup_schedule(team_id, int(standup_id))
            # No scheduler call here. The scheduler runs in the gunicorn
            # master and this handler in a forked worker, whose copy of it is
            # never started, so removing or adding jobs here changed nothing.
            # The database is the source of truth: the scheduler's change poll
            # (_poll_schedule_changes) applies this within about 15 seconds.
            # Refresh App Home (respects configure mode)
            _refresh_home(team_id, user_id, client)
        except Exception as exc:
            logger.warning("delete_standup_button error: %s", exc)

    @app.action("standup_overflow")
    def handle_standup_overflow(ack, body, client):  # noqa: ANN001
        """Handle overflow menu or button clicks on App Home standup cards."""
        ack()
        action = body["actions"][0]
        # Support both overflow menu (selected_option.value) and button (value)
        action_value = action.get("value", "") or action.get("selected_option", {}).get("value", "")
        user_id = body["user"]["id"]
        team_id = body["user"]["team_id"]
        # Every item in this menu changes a standup. Pause, enable and edit are
        # open to its managers; delete stays with the admins.
        _verb, _, target = action_value.partition("_")
        allowed = (
            may_manage_standups(team_id, user_id)
            if action_value.startswith("delete_")
            else may_manage_standup(team_id, user_id, target)
        )
        if not allowed:
            _refuse_standup_change(client, user_id)
            return

        if action_value.startswith("delete_"):
            standup_id = action_value.split("_", 1)[1]
            try:
                import src.core.db as db  # noqa: PLC0415

                db.delete_standup_schedule(team_id, int(standup_id))
                _refresh_home(team_id, user_id, client)
            except Exception as exc:
                logger.warning("overflow delete error: %s", exc)
        elif action_value.startswith("pause_"):
            standup_id = action_value.split("_", 1)[1]
            try:
                import src.core.db as db  # noqa: PLC0415

                # The scheduler's change poll removes the jobs; see the delete
                # handler above for why nothing is done to the scheduler here.
                db.update_standup_schedule(team_id, int(standup_id), active=False)
                _refresh_home(team_id, user_id, client)
            except Exception as exc:
                logger.warning("overflow pause error: %s", exc)
        elif action_value.startswith("enable_"):
            standup_id = action_value.split("_", 1)[1]
            try:
                import src.core.db as db  # noqa: PLC0415

                # The scheduler's change poll registers the jobs; see the
                # delete handler above for why nothing is done here.
                db.update_standup_schedule(team_id, int(standup_id), active=True)
                _refresh_home(team_id, user_id, client)
            except Exception as exc:
                logger.warning("overflow enable error: %s", exc)
        elif action_value.startswith("edit_"):
            standup_id = action_value.split("_", 1)[1]
            # Trigger the edit flow
            body["actions"][0]["value"] = standup_id
            handle_edit_standup_button(lambda: None, body, client)

    @app.event("app_mention")
    def handle_mention(event, say):  # noqa: ANN001
        say(
            "👋 I'm Morgenruf. Type `/morgenruf help` to see what I can do, "
            "or open my *Home* tab for your standups and settings."
        )

    @app.action(re.compile(r"submit_answer_\d+"))
    def handle_submit_answer(ack, body, client):  # noqa: ANN001
        """Handle Submit button click for each standup question.

        The typed answer lives in body['state']['values'][block_id][action_id]['value']
        because the dispatching element is the button, not the input itself.
        """
        ack()
        user_id: str = body["user"]["id"]
        team_id: str = body["team"]["id"]
        action = body["actions"][0]
        try:
            step = int(action.get("value", "0"))
        except (TypeError, ValueError):
            step = 0

        block_id = f"answer_{step}"
        input_action_id = f"standup_answer_{step}"
        answer = ""
        try:
            import src.modules.standup.blocks as _blocks  # noqa: PLC0415

            field = body.get("state", {}).get("values", {}).get(block_id, {}).get(input_action_id, {})
            rt = field.get("rich_text_value")
            answer = _blocks.rich_text_to_mrkdwn(rt) if rt else _blocks.escape_mrkdwn(field.get("value") or "")
        except Exception as e:
            logger.warning("submit_answer: could not read input value: %s", e)

        cache_key = f"{team_id}:{user_id}"
        session = state_store.get(cache_key)
        if not session:
            client.chat_postMessage(
                channel=user_id,
                text="⚠️ Your standup session expired. Run `/standup` to start a new one.",
            )
            return

        if step != session.step:
            # A Submit on a question already answered. Recording it would file
            # it as the answer to the current question and shift every answer
            # after it by one.
            _say_once(client, user_id, _ALREADY_ANSWERED)
            return

        if not answer.strip():
            # Slack can deliver the click before it has captured what was
            # typed, and a blank used to be saved as the answer without a word.
            # Leaving a question blank on purpose is what `pass` is for.
            _say_once(client, user_id, _NO_ANSWER_RECEIVED)
            return

        session = state_store.record_answer(cache_key, answer_value(answer))
        n_questions = len(session.questions)

        if session.step < n_questions:
            _send_question_block(
                client,
                user_id,
                session.questions[session.step],
                session.step,
                _initial_answer_for(session, session.step),
            )
        elif session.step == n_questions:
            # All main questions answered — ask mood
            _send_mood_block(client, user_id)
        # else: mood comes via button click or plain-text DM fallback

    # Backwards-compat: older messages still in user DMs use the old action_id
    # via dispatch_action. Accept those events so they don't 404 against Bolt.
    @app.action(re.compile(r"standup_answer_\d+"))
    def handle_standup_answer_legacy(ack):  # noqa: ANN001
        ack()

    @app.action(re.compile(r"mood_(great|okay|rough)"))
    def handle_mood_button(ack, body, client):  # noqa: ANN001
        """Handle mood button click to finalize standup."""
        ack()
        user_id: str = body["user"]["id"]
        team_id: str = body["team"]["id"]
        mood: str = body["actions"][0].get("value", "")

        cache_key = f"{team_id}:{user_id}"
        session = state_store.get(cache_key)
        if not session:
            _say_once(
                client,
                user_id,
                "⚠️ That standup is no longer open, so your mood was not saved. Run `/standup` to start a new one.",
            )
            return

        session = state_store.record_answer(cache_key, mood)
        _complete_standup(user_id, session, client)

    @app.command("/standup")
    @app.command("/morgenruf-standup")
    def handle_standup_command(ack, body, client):  # noqa: ANN001
        """Slash command to start a standup session."""
        ack()
        user_id: str = body["user_id"]
        team_id: str = body["team_id"]
        _start_standup_session(user_id, team_id, client)

    @app.command("/skip")
    @app.command("/morgenruf-skip")
    def handle_skip_command(ack, body, client):  # noqa: ANN001
        """Slash command to skip today's standup."""
        ack()
        user_id: str = body["user_id"]
        team_id: str = body["team_id"]
        _record_skip(team_id, user_id)
        cache_key = f"{team_id}:{user_id}"
        state_store.clear(cache_key)
        client.chat_postMessage(channel=user_id, text="✅ Got it! You've skipped today's standup. See you tomorrow! 👋")

    # /morgenruf moved to core (src/core/profile_slack.py): it is the product's
    # command, with subcommands, and its help lists every active feature.
    @app.command("/help")
    def handle_help_command(ack, body, client):  # noqa: ANN001
        """The old /help. Not in the manifest any more, kept for installs that still have it."""
        ack()
        from src.core.profile_slack import help_blocks  # noqa: PLC0415

        client.chat_postMessage(
            channel=body["user_id"], text="Morgenruf help", blocks=help_blocks(body.get("team_id", ""))
        )

    @app.view("create_standup_modal")
    def handle_create_standup_modal(ack, body, client):  # noqa: ANN001
        """Handle submission of the create/edit standup modal from App Home."""
        user_id: str = body["user"]["id"]
        team_id: str = body["team"]["id"]
        values = body["view"]["state"]["values"]
        private_metadata = body["view"].get("private_metadata", "")
        # Checked again here, not only when the modal opened: the submission is
        # what writes, and roles can change while a modal is open. Creating
        # needs a standup admin; editing, an admin or this standup's manager.
        admin = may_manage_standups(team_id, user_id)
        allowed = admin or (bool(private_metadata) and may_manage_standup(team_id, user_id, private_metadata))
        if not allowed:
            error_block = "standup_channel" if "standup_channel" in values else "questions"
            ack(response_action="errors", errors={error_block: _NOT_A_STANDUP_ADMIN})
            return

        standup_ch = values.get("standup_channel", {}).get("standup_channel", {})
        channel_id = (
            standup_ch.get("selected_option", {}).get("value")
            or standup_ch.get("selected_conversation")
            or standup_ch.get("selected_channel")
            or ""
        )
        if not admin:
            # A manager keeps the standup where it is. The modal shows the
            # channel as text; a crafted submission naming another is refused.
            try:
                import src.core.db as db  # noqa: PLC0415

                current_channel = (db.get_standup_schedule(team_id, int(private_metadata)) or {}).get("channel_id", "")
            except Exception:
                current_channel = ""
            if channel_id and channel_id != current_channel:
                ack(
                    response_action="errors",
                    errors={"standup_channel": "Only a standup admin can move a standup to another channel."},
                )
                return
            channel_id = current_channel
        questions_text = values.get("questions", {}).get("questions", {}).get("value", "")
        questions = [q.strip() for q in questions_text.split("\n") if q.strip()]
        # The DM time now comes from its own `standup_time` block. A modal opened
        # before the rename submits it under `report_time`, so fall back to that
        # only when `standup_time` is absent (#118).
        standup_time = values.get("standup_time", {}).get("standup_time", {}).get("selected_option", {}).get("value")
        legacy_time = values.get("report_time", {}).get("report_time", {}).get("selected_option", {}).get("value")
        if standup_time:
            report_time = legacy_time or ""
        else:
            standup_time, report_time = legacy_time or "09:00", ""
        timezone = values.get("timezone", {}).get("timezone", {}).get("selected_option", {}).get("value", "UTC")
        reminder_val = values.get("reminder", {}).get("reminder", {}).get("selected_option", {}).get("value", "0")
        members = values.get("members", {}).get("members", {}).get("selected_users", [])
        days_opts = values.get("days", {}).get("days", {}).get("selected_options", [])
        days = [o["value"] for o in days_opts]
        report_dest = (
            values.get("report_destination", {})
            .get("report_destination", {})
            .get("selected_option", {})
            .get("value", "channel")
        )
        group_by = values.get("group_by", {}).get("group_by", {}).get("selected_option", {}).get("value", "member")
        standup_name = values.get("standup_name", {}).get("standup_name", {}).get("value", "") or "Team Standup"
        sync_opts = values.get("sync_channel", {}).get("sync_channel", {}).get("selected_options", [])
        sync_with_channel = bool(sync_opts)

        # Prepopulate answers (available in both create and edit)
        prepop_opts = values.get("prepopulate_answers", {}).get("prepopulate_answers", {}).get("selected_options", [])
        prepopulate_answers = bool(prepop_opts)

        # Daily channel summary (#117). A modal opened before the toggle existed
        # carries no block for it, so leave the value alone in that case.
        summary_block = values.get("post_summary")
        post_summary = bool(summary_block.get("post_summary", {}).get("selected_options")) if summary_block else None

        # Edit-only fields
        allow_edit_opts = (
            values.get("allow_edit_after_report", {}).get("allow_edit_after_report", {}).get("selected_options", [])
        )
        allow_edit_after_report = bool(allow_edit_opts)
        active_val = (
            values.get("standup_active", {}).get("standup_active", {}).get("selected_option", {}).get("value", "true")
        )

        # The timezone picker is an external_select over a curated list, but a
        # value the scheduler cannot resolve would save a standup that never
        # fires and never says why (#67), so check before writing the row.
        # Errors go back to the modal, next to the field, and keep it open.
        errors: dict[str, str] = {}
        if not channel_id or channel_id == "_none":
            errors["standup_channel"] = "Pick a channel. If yours is not listed, invite @Morgenruf to it first."
        tz_error = schedule_timezone_error(timezone)
        if tz_error:
            errors["timezone"] = tz_error
        time_error = schedule_time_error(standup_time)
        if time_error:
            errors["standup_time" if "standup_time" in values else "report_time"] = time_error
        if report_time and schedule_time_error(report_time):
            errors["report_time"] = schedule_time_error(report_time)
        if errors:
            ack(response_action="errors", errors=errors)
            return
        ack()

        # The users picker lets you select apps; they can't answer a standup.
        _human_members = filter_human_ids(client, members)
        members = [uid for uid in members if uid in _human_members]

        try:
            import src.core.db as db  # noqa: PLC0415

            kwargs = {
                "name": standup_name,
                "channel_id": channel_id,
                "schedule_time": standup_time,
                "report_time": report_time or None,
                "schedule_tz": timezone,
                "schedule_days": ",".join(days) if days else "mon,tue,wed,thu,fri",
                "questions": questions,
                "participants": members,
                "reminder_minutes": int(reminder_val),
                "post_to_thread": report_dest == "thread",
                "group_by": group_by,
                "sync_with_channel": sync_with_channel,
                "prepopulate_answers": prepopulate_answers,
            }
            if post_summary is not None:
                kwargs["post_summary"] = post_summary

            if private_metadata:
                # Editing existing schedule — include edit-only fields
                kwargs["allow_edit_after_report"] = allow_edit_after_report
                kwargs["active"] = active_val == "true"
                schedule = db.update_standup_schedule(team_id, int(private_metadata), **kwargs)
            else:
                # Creating new schedule
                schedule = db.create_standup_schedule(team_id, **kwargs)

            # The scheduler picks the saved row up through its change poll
            # (_poll_schedule_changes); it cannot be reached from this worker.
            if schedule:
                # Tell the creator what was saved and when it will run (#119).
                # Without this, a standup that fires perfectly is indistinguishable
                # from one that never registered: the creator sees nothing at the
                # trigger time unless they are a participant and somebody answers.
                try:
                    client.chat_postMessage(
                        channel=user_id,
                        text=_standup_saved_confirmation(schedule, user_id, is_edit=bool(private_metadata)),
                    )
                except Exception as exc2:
                    logger.warning("Could not confirm standup save to %s: %s", user_id, exc2)

                # Ensure members are in the DB
                for uid in members:
                    try:
                        user_info = client.users_info(user=uid).get("user", {})
                        profile = user_info.get("profile", {})
                        db.upsert_member(
                            team_id=team_id,
                            user_id=uid,
                            real_name=profile.get("real_name", ""),
                            email=profile.get("email", ""),
                            tz=user_info.get("tz", "UTC"),
                        )
                    except Exception:
                        pass

            # Refresh App Home (respects configure mode)
            _refresh_home(team_id, user_id, client)
        except Exception as exc:
            logger.error("create_standup_modal error: %s", exc)
            _say_once(
                client,
                user_id,
                f"⚠️ I couldn't save *{standup_name}* just now. Nothing was changed. "
                "Please try again in a minute, or use the Dashboard.",
            )

    @app.view("standup_form_modal")
    def handle_standup_form_submit(ack, body, client):  # noqa: ANN001
        """Handle submission of the fill-in standup form modal."""
        ack()
        user_id: str = body["user"]["id"]
        team_id: str = body["team"]["id"]
        values = body["view"]["state"]["values"]
        cache_key = body["view"].get("private_metadata", f"{team_id}:{user_id}")

        session = state_store.get(cache_key)
        if not session:
            client.chat_postMessage(
                channel=user_id,
                text="⚠️ Your standup session expired. Run `/standup` to start a new one.",
            )
            return

        # Collect answers from all question fields (rich_text_input)
        import src.modules.standup.blocks as _blocks  # noqa: PLC0415

        for i in range(len(session.questions)):
            block_id = f"question_{i}"
            action_id = f"answer_{i}"
            field = values.get(block_id, {}).get(action_id, {})
            # rich_text_input → rich_text_value; fallback to plain value
            rt = field.get("rich_text_value")
            answer = _blocks.rich_text_to_mrkdwn(rt) if rt else _blocks.escape_mrkdwn(field.get("value") or "")
            session = state_store.record_answer(cache_key, answer_value(answer))

        # Ask mood after form submission
        _send_mood_block(client, user_id)

    @app.action("standup_edit")
    def handle_standup_edit(ack, body, say, client):  # noqa: ANN001
        """Handle 'Edit my answers': reopen the DM session for edits.

        The button sits on the DM confirmation, the channel summary and App
        Home. App Home has no channel for say(), so replies go to the DM.
        """
        ack()
        user_id: str = body["user"]["id"]
        team_id: str = body.get("team", {}).get("id", "") or body["user"].get("team_id", "")
        standup_id_str: str = body.get("actions", [{}])[0].get("value", "")

        try:
            standup_id = int(standup_id_str)
        except (ValueError, TypeError):
            _say_once(client, user_id, "⚠️ I couldn't find that standup. Please try again.")
            return

        if not can_edit_response(team_id, user_id, standup_id):
            _say_once(client, user_id, "⏰ " + edit_closed_text(team_id))
            return

        cache_key = f"{team_id}:{user_id}"
        channel = ""
        questions = None
        schedule_id: int | None = None
        standup_name = "Team Standup"
        try:
            import src.core.db as db  # noqa: PLC0415

            # Resolve the user's schedule first so edits post to the same
            # channel as the original standup (see _start_standup_session).
            sched = db.get_schedule_for_user(team_id, user_id)
            if sched:
                channel = sched.get("channel_id", "") or ""
                qs = sched.get("questions") or []
                schedule_id = sched.get("id")
                standup_name = sched.get("name") or standup_name
            else:
                config = db.get_workspace_config(team_id) or {}
                channel = config.get("channel_id", "")
                qs = config.get("questions") or []

            if isinstance(qs, str):
                import json as _json

                try:
                    qs = _json.loads(qs)
                except Exception:
                    qs = []
            if qs:
                questions = qs
        except Exception as e:
            logger.warning("Unexpected error in handle_edit_standup loading config: %s", e)

        # Load the user's previous answers so each question block pre-fills
        # with what they submitted — requested by users who didn't want to
        # retype everything just to correct a typo.
        initial_answers: list[str] = []
        try:
            import src.core.db as db  # noqa: PLC0415

            prev = db.get_standup_by_id(standup_id)
            if prev:
                initial_answers = [
                    prev.get("yesterday") or "",
                    prev.get("today") or "",
                    prev.get("blockers") or "",
                ]
        except Exception as e:
            logger.warning("Could not load previous standup %s for edit: %s", standup_id, e)

        session = state_store.start(
            cache_key,
            channel,
            team_id=team_id,
            questions=questions,
            standup_name=standup_name,
            schedule_id=schedule_id,
            editing_standup_id=standup_id,
            edit_initial_answers=initial_answers,
        )
        client.chat_postMessage(
            channel=user_id,
            text="✏️ Let's update your standup. Your previous answers are filled in, so change only what you need.",
        )
        _send_question_block(client, user_id, session.questions[0], 0, _initial_answer_for(session, 0))


def on_channel_join(event, client):  # noqa: ANN001
    """Register new members, and welcome those who join a standup channel.

    The welcome DM goes only to a join in a channel with an active standup
    schedule for the workspace. Called by core's single member_joined_channel listener (see
    main.register_channel_join_listener) rather than registered here, because
    Bolt runs only the first listener matching an event.
    """
    user_id: str = event.get("user", "")
    team_id: str = event.get("team", "")
    if not user_id or not team_id:
        return
    try:
        import src.core.db as db  # noqa: PLC0415

        user_info = client.users_info(user=user_id).get("user", {})
        if not is_human(user_info):
            # Morgenruf itself was invited: a quick start standup may be
            # waiting for exactly this.
            if user_id == (db.get_installation(team_id) or {}).get("bot_user_id"):
                from src.modules.standup import quickstart  # noqa: PLC0415

                quickstart.activate_waiting(client, team_id, event.get("channel", ""))
                return
            # Another bot joined the channel. It can't do a standup and
            # DMing it would fail on every run.
            logger.debug("Ignoring non-human join by %s in %s", user_id, team_id)
            return
        profile = user_info.get("profile", {})
        db.upsert_member(
            team_id=team_id,
            user_id=user_id,
            real_name=profile.get("real_name", ""),
            email=profile.get("email", ""),
            tz=user_info.get("tz", "UTC"),
        )
        # Core offers every join in every channel the bot is in, including the
        # celebrations channel and coffee chat channels, which may hold the
        # whole company. Only a channel with an active standup is a standup
        # team, so only a join there gets the standup welcome.
        channel_id: str = event.get("channel", "")
        if not channel_id or not db.get_standup_schedule_for_channel(team_id, channel_id):
            return
        client.chat_postMessage(
            channel=user_id,
            text=(
                f"👋 Welcome! I'm Morgenruf. <#{channel_id}> has a standup: when it runs, "
                "I'll DM you a few quick questions and share your answers with the team.\n\n"
                "Use `/standup` to try one now, or `/morgenruf help` to see everything I do."
            ),
        )
    except Exception as exc:
        logger.warning("member_joined_channel error: %s", exc)


def claim_dm(ctx) -> bool:
    """Handle an in-progress standup answer sent by DM.

    This was the @app.event("message") catch-all. Core now owns the single
    catch-all listener and offers each DM to every active module in turn, so
    this returns True when standup consumed the message and False when it did
    not, letting the next module see it.

    The three early returns below are the original listener's, unchanged.
    Keywords reach claim_dm_command first; `skip` and `pass` come through here
    as answers during a session, and a lone `pass` is stored blank.
    """
    event = ctx.event
    if event.get("channel_type") != "im":
        return False
    if event.get("subtype"):
        return False

    cache_key = f"{ctx.team_id}:{ctx.user_id}"

    session = state_store.get(cache_key)
    if not session:
        return False

    session = state_store.record_answer(cache_key, answer_value(ctx.text))
    n_questions = len(session.questions)

    if session.step < n_questions:
        # Still collecting question answers — send next question as Block Kit
        _send_question_block(
            ctx.client,
            ctx.user_id,
            session.questions[session.step],
            session.step,
            _initial_answer_for(session, session.step),
        )
    elif session.step == n_questions:
        # All questions answered — ask mood
        _send_mood_block(ctx.client, ctx.user_id)
    else:
        # Mood answered — finalize
        _complete_standup(ctx.user_id, session, ctx.client)
    return True


# DM keywords.
#
# Core owns the only message listener Bolt runs (Bolt stops at the first
# listener that matches, and core registers its catch-all first), so standup's
# keywords reach it through the DM router as claim_dm_command, not through
# @app.message listeners. Those listeners used to be substring matches that
# never ran in production.
#
# A DM is a keyword only when the whole message is the keyword: case does not
# matter, surrounding spaces and trailing punctuation are ignored ("Help!",
# " skip. "). A message that merely contains the word ("I need help with the
# deploy") is never a keyword.
#
# The rule while someone is answering a standup (a session is open):
#
# * `skip` and `pass` are answers, as they have always been in a session:
#   `skip` is stored as the text "skip", and `pass` leaves the question blank,
#   as the standup DM promises. Skipping the whole day mid-session is the
#   "Skip today" button on that DM.
# * `help` shows help and does not consume the answer; the question stays open.
# * `standup` says a standup is already in progress instead of restarting it.
#   `/standup` still starts over.
# * `I'm back` and `timezone <tz>` do what they always do, and the question
#   stays open.
# * `I'm away` marks the person away and closes the open standup, the same as
#   the "I'm away" button on the standup DM.
#
# Outside a session every keyword runs its command, and `pass` is not a
# keyword.

_KEYWORD_TRAILING_PUNCT = re.compile(r"[\s.!?,;:]+$")
_KEYWORD_SPACES = re.compile(r"\s+")
_TIMEZONE_COMMAND = re.compile(r"^timezone\s+(\S+)$", re.IGNORECASE)

_AWAY_PHRASES = frozenset(
    {
        "i'm away",
        "im away",
        "i'm on vacation",
        "im on vacation",
        "on vacation",
        "i'm going on vacation",
        "im going on vacation",
        "going on vacation",
    }
)
_BACK_PHRASES = frozenset(
    {
        "i'm back",
        "im back",
        "i'm back from vacation",
        "im back from vacation",
        "back from vacation",
    }
)
_KEYWORDS = {"help": "help", "standup": "standup", "skip": "skip"}
_KEYWORDS.update(dict.fromkeys(_AWAY_PHRASES, "away"))
_KEYWORDS.update(dict.fromkeys(_BACK_PHRASES, "back"))

# Answers that the rule above keeps as answers during a session.
_ANSWER_KEYWORDS = frozenset({"skip", "pass"})

_STILL_OPEN = "Your standup is still open. Reply to the question above to carry on."


def _keyword_text(text: str | None) -> str:
    """Lowercased message with curly apostrophes, spacing and end punctuation evened out."""
    t = (text or "").replace("’", "'").replace("‘", "'")
    t = _KEYWORD_SPACES.sub(" ", t).strip()
    return _KEYWORD_TRAILING_PUNCT.sub("", t).lower()


def match_dm_command(text: str | None) -> tuple[str, str] | None:
    """Return (command, argument) when the whole message is a standup keyword.

    Commands: help, standup, skip, away, back, timezone. The argument is only
    set for timezone. Returns None for anything else, including a message that
    contains a keyword alongside other words.
    """
    normalised = _keyword_text(text)
    if normalised in _KEYWORDS:
        return _KEYWORDS[normalised], ""
    raw = _KEYWORD_TRAILING_PUNCT.sub("", (text or "").strip())
    tz = _TIMEZONE_COMMAND.match(raw)
    if tz:
        return "timezone", tz.group(1)
    return None


_NO_ANSWER_RECEIVED = (
    "I didn't get an answer for that one. Type it in the box and press *Submit* again, "
    "or send `pass` to leave it blank."
)
_ALREADY_ANSWERED = "That question is already answered. Carry on with the latest one below."


def _say_once(client, user_id: str, text: str) -> None:  # noqa: ANN001
    try:
        client.chat_postMessage(channel=user_id, text=text)
    except Exception as exc:
        logger.warning("Could not tell %s about their answer: %s", user_id, exc)


_NOT_A_STANDUP_ADMIN = (
    "Only workspace admins and standup admins can create or change standups. "
    "Ask one of them, or ask an admin to make you a standup admin in the dashboard."
)


def may_manage_standups(team_id: str, user_id: str) -> bool:
    """The dashboard's rule for standups, applied to App Home as well.

    App Home created, edited, paused and deleted standups for any member,
    while the dashboard asked for the standup admin grant, so a member could
    set up daily DMs to anyone and posts to any channel the bot is in.
    """
    try:
        import src.core.db as db  # noqa: PLC0415

        return bool(db.can_administer(team_id, user_id, "standup"))
    except Exception as exc:
        logger.warning("Could not check standup admin for %s: %s", user_id, exc)
        return False


def may_manage_standup(team_id: str, user_id: str, standup_id) -> bool:  # noqa: ANN001
    """Whether this person may change this one standup: an admin, or one of its managers.

    The same rule as db.can_manage_standup. A failed lookup refuses.
    """
    if may_manage_standups(team_id, user_id):
        return True
    try:
        return int(standup_id) in _managed_ids(team_id, user_id)
    except (TypeError, ValueError):
        return False


def _managed_ids(team_id: str, user_id: str) -> set[int]:
    try:
        import src.core.db as db  # noqa: PLC0415

        return db.managed_schedule_ids(team_id, user_id)
    except Exception as exc:
        logger.warning("Could not list the standups %s manages: %s", user_id, exc)
        return set()


def _admin_contact(team_id: str) -> str:
    """Someone to ask about standups: the installer, when we know who that is."""
    try:
        import src.core.db as db  # noqa: PLC0415

        return (db.get_installation(team_id) or {}).get("installed_by_user_id") or ""
    except Exception:
        return ""


def _last_response_for(rows: list[dict], schedule_id) -> dict | None:  # noqa: ANN001
    """Today's latest answer for this schedule, or the latest one at all."""
    if not rows:
        return None
    own = [r for r in rows if schedule_id and r.get("schedule_id") == schedule_id]
    return (own or rows)[-1]


def _refuse_standup_change(client, user_id: str) -> None:  # noqa: ANN001
    try:
        client.chat_postMessage(channel=user_id, text=_NOT_A_STANDUP_ADMIN)
    except Exception as exc:
        logger.warning("Could not tell %s they cannot change standups: %s", user_id, exc)


def _local_clock(moment, tz_name: str | None) -> str:  # noqa: ANN001
    """A stored timestamp as a clock time in the reader's timezone.

    submitted_at comes back from Postgres in UTC, and formatting it as it was
    told a New York member they reported at 12:25 AM for an 8:25 PM answer.
    """
    from datetime import timezone as _tz  # noqa: PLC0415
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    from src.core.timezones import canonical_tz  # noqa: PLC0415

    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_tz.utc)
    try:
        zone = ZoneInfo(canonical_tz(tz_name)) if tz_name else _tz.utc
    except Exception:
        zone = _tz.utc
    return moment.astimezone(zone).strftime("%-I:%M %p")


def answer_value(text: str | None) -> str:
    """What gets stored for a typed answer. A lone `pass` leaves it blank."""
    if _keyword_text(text) == "pass":
        return ""
    from src.modules.standup.blocks import defuse_broadcasts  # noqa: PLC0415

    return defuse_broadcasts(text or "")


def _reply(ctx, text: str) -> None:
    ctx.client.chat_postMessage(channel=ctx.channel_id or ctx.user_id, text=text)


def _dm_help(ctx, in_session: bool) -> None:
    from src.core.profile_slack import help_blocks, help_text  # noqa: PLC0415

    suffix = _STILL_OPEN if in_session else ""
    text = help_text(ctx.team_id) + (f"\n\n{suffix}" if suffix else "")
    ctx.client.chat_postMessage(
        channel=ctx.channel_id or ctx.user_id, text=text, blocks=help_blocks(ctx.team_id, suffix=suffix)
    )


def _dm_standup(ctx, in_session: bool) -> None:
    if in_session:
        _reply(
            ctx,
            "You already have a standup in progress. Reply to the question above to carry on, "
            "or use `/standup` to start over.",
        )
        return
    _start_standup_session(ctx.user_id, ctx.team_id, ctx.client)


def _dm_skip(ctx) -> None:
    _record_skip(ctx.team_id, ctx.user_id)
    state_store.clear(f"{ctx.team_id}:{ctx.user_id}")
    _reply(ctx, "✅ Got it! You've skipped today's standup. See you tomorrow! 👋")


def _dm_away(ctx, in_session: bool) -> None:
    try:
        import src.core.db as db  # noqa: PLC0415

        db.set_vacation(ctx.team_id, ctx.user_id, True)
    except Exception as e:
        logger.warning("Unexpected error in DM away setting vacation: %s", e)
    if in_session:
        # Same as the "I'm away" button on the standup DM.
        state_store.clear(f"{ctx.team_id}:{ctx.user_id}")
    _reply(ctx, "🌴 Enjoy your vacation! I won't bother you until you're back. Message me *I'm back* when you return.")


def _dm_back(ctx, in_session: bool) -> None:
    try:
        import src.core.db as db  # noqa: PLC0415

        db.set_vacation(ctx.team_id, ctx.user_id, False)
    except Exception as e:
        logger.warning("Unexpected error in DM back clearing vacation: %s", e)
    _reply(ctx, "🎉 Welcome back! You're all set for standups again." + (f"\n\n{_STILL_OPEN}" if in_session else ""))


def _dm_timezone(ctx, tz_str: str, in_session: bool) -> None:
    suffix = f"\n\n{_STILL_OPEN}" if in_session else ""
    try:
        tz_name = pytz.timezone(tz_str).zone
    except Exception:
        _reply(
            ctx,
            f"❌ Unknown timezone `{tz_str}`. Use a TZ name like `America/New_York` or `Europe/London`.\n"
            "See: https://en.wikipedia.org/wiki/List_of_tz_database_time_zones" + suffix,
        )
        return
    try:
        import src.core.db as db  # noqa: PLC0415

        db.upsert_member(ctx.team_id, ctx.user_id, tz=tz_name)
    except Exception as exc:
        logger.warning("Could not save timezone for %s/%s: %s", ctx.team_id, ctx.user_id, exc)
        _reply(ctx, "⚠️ Could not save your timezone. Please try again in a moment." + suffix)
        return
    _reply(ctx, f"✅ Your timezone has been updated to *{tz_name}*." + suffix)


def claim_dm_command(ctx) -> bool:
    """Standup's DM keywords, offered by core's DM router before any claim_dm.

    Returns True when the message was a keyword and was handled here, False to
    let the router carry on (to kudos, then to claim_dm for answers). See the
    comment above _KEYWORD_TRAILING_PUNCT for the rule during an open session.
    """
    event = ctx.event
    if event.get("channel_type") != "im" or event.get("subtype") or event.get("bot_id"):
        return False
    command = match_dm_command(ctx.text)
    if command is None:
        return False
    name, arg = command
    in_session = state_store.get(f"{ctx.team_id}:{ctx.user_id}") is not None
    if in_session and name in _ANSWER_KEYWORDS:
        return False  # an answer; claim_dm records it
    if name == "help":
        _dm_help(ctx, in_session)
    elif name == "standup":
        _dm_standup(ctx, in_session)
    elif name == "skip":
        _dm_skip(ctx)
    elif name == "away":
        _dm_away(ctx, in_session)
    elif name == "back":
        _dm_back(ctx, in_session)
    elif name == "timezone":
        _dm_timezone(ctx, arg, in_session)
    return True
