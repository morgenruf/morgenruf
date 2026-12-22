"""Dashboard Flask blueprint — workspace configuration UI and API."""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import secrets
from functools import wraps

from flask import Blueprint as FlaskBlueprint
from flask import (
    Response,
    jsonify,
    redirect,
    request,
    session,
)
from flask_smorest import Blueprint

import src.core.db as db
from src.core import api_schemas as schemas
from src.core import feedback, local_time, rate_limit
from src.core.api import api_errors, csrf_token
from src.core.oauth import consume_login_token
from src.core.schedule_validation import DEFAULT_QUESTIONS, schedule_config_error, schedule_payload_error
from src.core.scopes import SCOPE_STRING
from src.core.timezones import local_today
from src.core.url_guard import is_safe_webhook_url

logger = logging.getLogger(__name__)

dashboard_bp = Blueprint("dashboard", __name__)
browser_bp = FlaskBlueprint("browser", __name__)

_APP_URL = os.environ.get("APP_URL", "http://localhost:3000")
_CLIENT_ID = os.environ.get("SLACK_CLIENT_ID", "")
_SCOPES = SCOPE_STRING


def _is_safe_webhook_url(url: str) -> bool:
    """Kept as a thin alias so existing call sites and tests are unaffected.

    The implementation moved to url_guard so workflow.py can share it (#81).
    """
    return is_safe_webhook_url(url)


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------


# How often a session is checked against the roster. Each check also re-signs
# the cookie, which is what makes PERMANENT_SESSION_LIFETIME a sliding window.
_ACTIVE_CHECK_SECONDS = 60
# How often a signed-in person is looked up in Slack itself. The members table
# is reconciled with Slack only every few hours, so without this someone
# deactivated in Slack kept their dashboard session until the next sync.
_SLACK_CHECK_SECONDS = 600
# The sliding window above lets a session that keeps being used live forever,
# a copied cookie included. Past this age from sign-in it ends regardless.
_MAX_SESSION_SECONDS = 30 * 24 * 3600


def _end_session():
    session.clear()
    if request.path.startswith("/dashboard/api/"):
        return jsonify({"error": "Unauthorized"}), 401
    return redirect("/dashboard/login")


def _sign_out_everywhere() -> None:
    """End this session and every other one its person holds, then clear the cookie."""
    import time  # noqa: PLC0415

    team_id, user_id = session.get("team_id"), session.get("user_id")
    session.clear()
    if team_id and user_id:
        try:
            db.revoke_sessions(team_id, user_id, int(time.time()))
        except Exception as exc:
            logger.warning("could not revoke sessions for %s: %s", user_id, exc)


def _still_in_slack(team_id: str, user_id: str) -> bool | None:
    """True or False from Slack, None when Slack could not be asked.

    Deactivated (`deleted`), a bot, or unknown to Slack is False. A Slack
    outage is None, so it never signs everyone out.
    """
    try:
        inst = db.get_installation(team_id) or {}
        token = inst.get("bot_token") if isinstance(inst, dict) else None
    except Exception:
        return None
    if not token or not user_id:
        return None
    try:
        from slack_sdk import WebClient  # noqa: PLC0415

        response = WebClient(token=token).users_info(user=user_id)
    except Exception as exc:
        body = getattr(exc, "response", None)
        error = body.get("error") if hasattr(body, "get") else None
        if error in ("user_not_found", "account_inactive"):
            return False
        logger.info("session check could not reach Slack for %s: %s", user_id, exc)
        return None
    user = response.get("user") if hasattr(response, "get") else None
    if not isinstance(user, dict):
        return None
    return not (user.get("deleted") is True or user.get("is_bot") is True)


def _session_revoked():
    """A response ending the session if its person or workspace is gone, else None.

    A signed cookie outlives the job it was issued for: someone deactivated in
    Slack, or a workspace that removed the app, kept dashboard access until
    the cookie expired.
    """
    import time  # noqa: PLC0415

    now = int(time.time())
    try:
        issued_at = int(session.get("issued_at") or 0)
    except (TypeError, ValueError):
        issued_at = 0
    if issued_at and now - issued_at > _MAX_SESSION_SECONDS:
        return _end_session()
    try:
        if now - int(session.get("active_checked_at") or 0) < _ACTIVE_CHECK_SECONDS:
            return None
    except (TypeError, ValueError):
        pass
    try:
        active = db.session_member_active(session.get("team_id") or "", session.get("user_id") or "", issued_at)
    except Exception as exc:
        logger.warning("session check DB error: %s", exc)
        return jsonify({"error": "Service unavailable"}), 503
    if active:
        try:
            due = now - int(session.get("slack_checked_at") or 0) >= _SLACK_CHECK_SECONDS
        except (TypeError, ValueError):
            due = True
        if due:
            team_id, user_id = session.get("team_id") or "", session.get("user_id") or ""
            in_slack = _still_in_slack(team_id, user_id)
            session["slack_checked_at"] = now
            if in_slack is False:
                active = False
                try:
                    # The same flag the periodic sync sets, so standups stop
                    # asking them too, not only the dashboard.
                    db.set_members_active(team_id, [user_id], False)
                except Exception as exc:
                    logger.warning("could not mark %s inactive: %s", user_id, exc)
    if not active:
        return _end_session()
    if not issued_at:
        # A cookie from before sessions were stamped: its age is unknown, so
        # the cap counts from now. Stamped only here, after the check above
        # ran with issued_at 0, so a sign out before now still refused it.
        session["issued_at"] = now
    session["active_checked_at"] = now
    return None


def _login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("team_id"):
            if request.path.startswith("/dashboard/api/"):
                return jsonify({"error": "Unauthorized"}), 401
            return redirect("/dashboard/login")
        revoked = _session_revoked()
        if revoked is not None:
            return revoked
        return f(*args, **kwargs)

    return wrapper


def _no_grant_message(module: str) -> str:
    """Why the request was refused, naming the feature as the sidebar does.

    The registry holds the label, so core still knows no feature by name.
    """
    try:
        from src.modules import REGISTRY  # noqa: PLC0415

        spec = next((s for s in REGISTRY if s.name == module), None)
        label = spec.nav[0].label if spec and spec.nav else module
    except Exception:
        label = module
    return f"Ask an admin to put you in charge of {label}"


def _admin_required(arg=None):
    """Require workspace admin, or admin of one named feature.

    Used bare, `@_admin_required`, it means workspace admin, which is right
    for the things that belong to the whole workspace: roles, invitations, API
    keys, the public feed. Used with a feature, `@_admin_required("standup")`,
    a person holding that grant passes too.

    Both spellings work so the change adds a capability without touching the
    seventeen routes that were already correct.
    """
    module = arg if isinstance(arg, str) else None

    def decorate(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            team_id = session.get("team_id")
            user_id = session.get("user_id")
            if not team_id:
                return jsonify({"error": "Unauthorized"}), 401
            revoked = _session_revoked()
            if revoked is not None:
                return revoked
            try:
                if not db.can_administer(team_id, user_id or "", module):
                    return jsonify({"error": "Admin required" if module is None else _no_grant_message(module)}), 403
            except Exception as exc:
                logger.warning("_admin_required DB error: %s", exc)
                return jsonify({"error": "Service unavailable"}), 503
            return f(*args, **kwargs)

        return wrapper

    # Bare use: the decorator was applied directly to the function.
    return decorate(arg) if callable(arg) else decorate


def _standup_manager_required(f):
    """Require someone who may change the standup in the URL.

    That is a workspace admin, a Standups admin, or a manager of this one
    standup (see db.can_manage_standup). Routes that create or delete
    standups keep `_admin_required("standup")`.
    """

    @wraps(f)
    def wrapper(*args, **kwargs):
        team_id = session.get("team_id")
        user_id = session.get("user_id")
        if not team_id:
            return jsonify({"error": "Unauthorized"}), 401
        revoked = _session_revoked()
        if revoked is not None:
            return revoked
        try:
            allowed = bool(db.can_administer(team_id, user_id or "", "standup")) or (
                int(kwargs.get("standup_id") or 0) in _managed_ids(team_id, user_id or "")
            )
        except Exception as exc:
            logger.warning("_standup_manager_required DB error: %s", exc)
            return jsonify({"error": "Service unavailable"}), 503
        if not allowed:
            return jsonify({"error": "Ask an admin to make you a manager of this standup"}), 403
        return f(*args, **kwargs)

    return wrapper


def _managed_ids(team_id: str, user_id: str) -> set[int]:
    """The standups this person manages; empty when that cannot be read, which refuses."""
    try:
        ids = db.managed_schedule_ids(team_id, user_id)
        return set(ids) if isinstance(ids, (set, frozenset, list, tuple)) else set()
    except Exception as exc:
        logger.warning("could not read the standups %s manages: %s", user_id, exc)
        return set()


def _team_managers(team_id: str) -> dict:
    try:
        managers = db.team_standup_managers(team_id)
        return managers if isinstance(managers, dict) else {}
    except Exception as exc:
        logger.warning("could not read standup managers for %s: %s", team_id, exc)
        return {}


# A manager runs one standup but does not choose where it posts or where its
# answers are sent: those could point a team's answers at any channel or
# address, so they stay with the admins.
_MANAGER_LOCKED_FIELDS = ("channel_id", "report_channel", "digest_email")


def _get_bot_token() -> str | None:
    team_id = session.get("team_id")
    if not team_id:
        return None
    try:
        inst = db.get_installation(team_id)
        return inst["bot_token"] if inst else None
    except Exception as exc:
        logger.warning("Could not get bot token: %s", exc)
        return None


# ---------------------------------------------------------------------------
# Page routes
# ---------------------------------------------------------------------------


@browser_bp.route("/dashboard")
def dashboard():
    # Accept one-time login token from OAuth redirect to bootstrap session
    token = request.args.get("t")
    if token:
        result = consume_login_token(token)
        if result:
            team_id, user_id = result
            import time  # noqa: PLC0415

            session.clear()
            session["team_id"] = team_id
            session["user_id"] = user_id
            session["issued_at"] = int(time.time())
            try:
                inst = db.get_installation(team_id)
                session["team_name"] = inst["team_name"] if inst else team_id
            except Exception:
                session["team_name"] = team_id
            return redirect("/dashboard/", code=303)
        return redirect("/dashboard/login?error=invalid-link", code=303)

    if not session.get("team_id"):
        return redirect("/dashboard/login")

    return redirect("/dashboard/", code=303)


@browser_bp.route("/dashboard/open-in-slack")
def open_in_slack():
    """The login page's main button. Members sign in from inside Slack.

    "Sign in with Slack" is the install flow, which a workspace that approves
    apps refuses to anyone but an admin, so members are sent to the app in
    Slack, where the Dashboard button gives them a link of their own.
    """
    from src.core.links import slack_app_url  # noqa: PLC0415

    url = slack_app_url()
    return redirect(url or "/dashboard/login?error=open-in-slack", code=302)


@browser_bp.route("/dashboard/logout")
def logout():
    _sign_out_everywhere()
    return redirect("/dashboard/login")


# ---------------------------------------------------------------------------
# Standup config API
# Each standup_schedules row is one "standup".
# ---------------------------------------------------------------------------


def _next_run(row: dict, zones: set[str] | None = None) -> str:
    """When this schedule next fires, ISO 8601 in its own timezone, or "".

    Derived from the schedule's own config, so it is the same answer here in the
    forked dashboard worker as in the process holding the live jobs. Empty for an
    inactive schedule and for one the scheduler would refuse (#119).
    """
    if not row.get("active", True):
        return ""
    try:
        from src.core.scheduler import next_run_at  # noqa: PLC0415

        moment = next_run_at(row, zones=zones)
    except Exception as exc:
        logger.debug("Could not compute next run for schedule %s: %s", row.get("id"), exc)
        return ""
    return moment.isoformat() if moment else ""


def _post_summary_default(data: dict) -> bool:
    """Whether a new standup posts its daily summary.

    Migration 021 defaulted this to FALSE and shipped no control to change it,
    so no install could post a summary at all (#117). New standups post one
    unless the caller says otherwise.
    """
    return bool(data.get("post_summary", True))


def _schedule_to_standup(row: dict, workspace: dict | None = None) -> dict:
    """Normalise a standup_schedules row into a standup API object."""
    questions = row.get("questions") or []
    if isinstance(questions, str):
        try:
            questions = json.loads(questions)
        except Exception:
            questions = []

    participants = row.get("participants") or []
    if isinstance(participants, str):
        try:
            participants = json.loads(participants)
        except Exception:
            participants = []

    raw_days = row.get("schedule_days") or "mon,tue,wed,thu,fri"
    if isinstance(raw_days, str):
        # The column is TEXT, so it may hold a plain list or a Postgres array
        # literal such as {mon,tue}. Splitting the latter on commas leaves the
        # braces attached to the first and last day.
        schedule_days = [d.strip().strip('{}"') for d in raw_days.strip("{}").split(",")]
        schedule_days = [d for d in schedule_days if d]
    else:
        schedule_days = raw_days

    ws = workspace if workspace is not None else {}

    # Local time mode (#333): the participants' zones decide the next run, and
    # whether the report leaves any of them too little time.
    warning, window_hours, zones = None, None, None
    if local_time.is_local(row):
        try:
            members = db.get_active_members(row["team_id"]) if row.get("team_id") else []
            anchor = local_time.anchor_zone(row)
            wanted = set(participants)
            zones = {local_time.zone_or(m.get("tz"), anchor) for m in members if not wanted or m["user_id"] in wanted}
            warning, window_hours = local_time.window_warning(row, members, local_today(anchor))
        except Exception as exc:
            logger.debug("Could not check local times for schedule %s: %s", row.get("id"), exc)

    def _ws(key, default=""):
        """Workspace value, falling back to the row for older callers."""
        if key in ws:
            return ws[key]
        return row.get(key, default)

    return {
        "id": row["id"],
        "name": row.get("name") or "Morning Standup",
        "channel_id": row.get("channel_id") or "",
        "schedule_time": row.get("schedule_time") or "09:00",
        "schedule_tz": row.get("schedule_tz") or "UTC",
        "schedule_days": schedule_days,
        "questions": questions,
        "active": row.get("active", True),
        "participants": participants,
        "reminder_minutes": int(row.get("reminder_minutes") or 0),
        # Extended fields — may not be present in all rows
        "report_channel": row.get("report_channel") or "",
        "digest_email": row.get("digest_email") or "",
        "digest_enabled": bool(row.get("digest_enabled")),
        "nudge_missing": bool(row.get("nudge_missing")),
        # Set from the Slack modal. While on, every run replaces participants
        # with the channel's members, so the form must show it.
        "sync_with_channel": bool(row.get("sync_with_channel")),
        "nudge_minutes_before": row.get("nudge_minutes_before") or 20,
        "report_time": row.get("report_time") or "",
        "group_by": row.get("group_by") or "member",
        "post_as": row.get("post_as") or "combined",
        "sort_order": row.get("sort_order") or "chronological",
        "edit_window": _HOURS_TO_EDIT_WINDOW.get(_ws("edit_window_hours", 4), "none"),
        "display_avatar": bool(row.get("display_avatar", True)),
        "jira_base_url": _ws("jira_base_url") or "",
        # Not stored: Zendesk autolinking is not implemented. linkify_issues
        # can render it but is never given a URL, and there is no column. The
        # form shows the field as unavailable rather than accepting a value it
        # would throw away.
        "zendesk_base_url": "",
        "github_repo": _ws("github_repo") or "",
        "linear_team": _ws("linear_team") or "",
        "ai_summary_enabled": bool(_ws("ai_summary_enabled", False)),
        "ai_provider": _ws("ai_provider") or "openai",
        "feed_token": _ws("feed_token") or "",
        "feed_public": bool(_ws("feed_public", False)),
        "manager_email": _ws("manager_email") or "",
        "manager_digest_enabled": bool(_ws("manager_digest_enabled", False)),
        "post_to_thread": bool(row.get("post_to_thread", False)),
        "notify_on_report": bool(row.get("notify_on_report", True)),
        "post_summary": bool(row.get("post_summary", False)),
        # #67: an active schedule whose time or timezone the scheduler cannot
        # parse is never registered, so it silently never fires. None when the
        # schedule is fine (or inactive, where not firing is the point).
        "registration_error": schedule_config_error(row) if row.get("active", True) else None,
        # #119: when it next fires, so a standup that runs can be told apart from
        # one that silently never will.
        "next_run": _next_run(row, zones),
        "time_mode": row.get("time_mode") or "fixed",
        "local_time_warning": warning,
        "local_window_min_hours": window_hours,
        # Filled in per viewer by the routes that know who is asking.
        "can_manage": False,
        "managers": [],
    }


# Settings the schedule form shows but that belong to the workspace, not to one
# schedule. Every one of these was accepted by the PUT below, passed to
# update_standup_schedule, and dropped on the floor by its allowlist: the
# dashboard reported success and stored nothing. They are written to
# workspace_config now, which is where their consumers already read them.
_WORKSPACE_SETTING_FIELDS = (
    "ai_summary_enabled",
    "ai_provider",
    "jira_base_url",
    "github_repo",
    "linear_team",
    "manager_email",
    "manager_digest_enabled",
    "feed_public",
)

_BOOL_WORKSPACE_FIELDS = ("ai_summary_enabled", "manager_digest_enabled", "feed_public")

# Settings that reach beyond one standup: publishing the feed, mailing every
# standup to an outside address daily, sending answers to an AI provider, and
# where issue keys link to. Running a standup does not need any of them.
# feed_token is not among them at all: only the feed-token endpoint sets it.
_WORKSPACE_ADMIN_FIELDS = (
    "feed_public",
    "manager_email",
    "manager_digest_enabled",
    "ai_summary_enabled",
    "ai_provider",
    "jira_base_url",
)

# "Until report time", "4 hours", "No limit" in the form, against the integer
# hours that can_edit_response reads.
_EDIT_WINDOW_TO_HOURS = {"report": 0, "4h": 4, "none": None}
_HOURS_TO_EDIT_WINDOW = {0: "report", 4: "4h"}


def _workspace_settings(team_id: str) -> dict:
    """Workspace-level settings, for merging into a schedule response.

    The feed token is the only secret guarding the public feed, so it goes
    to workspace admins only.
    """
    try:
        ws = dict(db.get_workspace_config(team_id) or {})
    except Exception:
        return {}
    if not _is_workspace_admin():
        ws.pop("feed_token", None)
    return ws


def _is_workspace_admin() -> bool:
    """True for a full workspace admin, false for a feature admin or member."""
    try:
        return db.get_member_role(session.get("team_id") or "", session.get("user_id") or "") == "admin"
    except Exception:
        return False


def _split_workspace_fields(data: dict) -> dict:
    """Pull the workspace-level settings out of a schedule payload.

    The standup form also carries settings for the whole workspace, such as
    the public feed switch and the manager digest. Someone who administers
    standups should not reach those through the form when they cannot reach
    them directly, so they need workspace admin.
    """
    workspace_admin = _is_workspace_admin()
    ws: dict = {}
    for field in _WORKSPACE_SETTING_FIELDS:
        if field not in data:
            continue
        if field in _WORKSPACE_ADMIN_FIELDS and not workspace_admin:
            continue
        ws[field] = bool(data[field]) if field in _BOOL_WORKSPACE_FIELDS else data[field]
    if "edit_window" in data:
        ws["edit_window_hours"] = _EDIT_WINDOW_TO_HOURS.get(str(data["edit_window"]), 4)
    return ws


@dashboard_bp.route("/dashboard/api/standups", methods=["GET"])
@_login_required
@dashboard_bp.doc(operationId="listStandups", tags=["Standups"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Standup(many=True))
def api_list_standups():
    team_id = session["team_id"]
    user_id = session.get("user_id") or ""
    try:
        rows = db.get_standup_schedules(team_id)
        # Merged so the form reads back what was saved. Without this the
        # workspace settings always came back as their defaults, which is why
        # choosing Anthropic and reloading snapped the dropdown to OpenAI.
        ws = _workspace_settings(team_id)
        admin = _sees_every_standup()
        managed = set() if admin else _managed_ids(team_id, user_id)
        managers = _team_managers(team_id)
        out = []
        for r in _visible_schedules(rows, also=managed):
            standup = _schedule_to_standup(r, ws)
            can_manage = bool(admin or r.get("id") in managed)
            standup["can_manage"] = can_manage
            standup["managers"] = managers.get(r.get("id"), []) if can_manage else []
            out.append(standup)
        return out
    except Exception as exc:
        logger.error("api_list_standups error: %s", exc)
        return []


@dashboard_bp.route("/dashboard/api/standups", methods=["POST"])
@_admin_required("standup")
@dashboard_bp.doc(operationId="createStandup", tags=["Standups"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.StandupInput, error_status_code=400)
@dashboard_bp.response(201, schemas.Standup)
def api_create_standup(data):
    team_id = session["team_id"]

    invalid = schedule_payload_error(data)
    if invalid:
        return jsonify({"error": invalid}), 400
    try:
        days = data.get("schedule_days", ["mon", "tue", "wed", "thu", "fri"])
        if isinstance(days, list):
            days = ",".join(days)
        row = db.create_standup_schedule(
            team_id,
            name=data.get("name", "Morning Standup"),
            channel_id=data.get("channel_id", ""),
            schedule_time=data.get("schedule_time", "09:00"),
            schedule_tz=data.get("schedule_tz", "UTC"),
            schedule_days=days,
            questions=data.get("questions", list(DEFAULT_QUESTIONS)),
            participants=data.get("participants", []),
            active=data.get("active", True),
            reminder_minutes=int(data.get("reminder_minutes") or 0),
            post_to_thread=bool(data.get("post_to_thread", False)),
            notify_on_report=bool(data.get("notify_on_report", True)),
            post_summary=_post_summary_default(data),
            **{
                key: data[key]
                for key in (
                    "report_channel",
                    "report_time",
                    "digest_email",
                    "digest_enabled",
                    "nudge_missing",
                    "nudge_minutes_before",
                    "group_by",
                    "sync_with_channel",
                    "time_mode",
                )
                if key in data
            },
        )
        ws_fields = _split_workspace_fields(data)
        if ws_fields:
            db.upsert_workspace_config(team_id, **ws_fields)
        standup = _schedule_to_standup(row, _workspace_settings(team_id))
        standup["can_manage"] = True
        return standup, 201
    except Exception as exc:
        logger.error("api_create_standup error: %s", exc)
        return jsonify({"error": str(exc)}), 500


@dashboard_bp.route("/dashboard/api/standups/<int:standup_id>", methods=["PUT"])
@_standup_manager_required
@dashboard_bp.doc(operationId="updateStandup", tags=["Standups"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.StandupInput, error_status_code=400)
@dashboard_bp.response(200, schemas.Standup)
def api_update_standup(data, standup_id: str):
    team_id = session["team_id"]

    invalid = schedule_payload_error(data)
    if invalid:
        return jsonify({"error": invalid}), 400
    admin = bool(db.can_administer(team_id, session.get("user_id") or "", "standup"))
    if not admin:
        current = db.get_standup_schedule(team_id, int(standup_id))
        if current is None:
            return jsonify(error="Standup not found"), 404
        for field in _MANAGER_LOCKED_FIELDS:
            if field in data and (data[field] or "") != (current.get(field) or ""):
                return jsonify(
                    {"error": "Only standup admins can change where a standup posts or sends its answers"}
                ), 403
    try:
        kwargs: dict = {}
        for field in (
            "name",
            "channel_id",
            "schedule_time",
            "schedule_tz",
            "questions",
            "participants",
            "active",
            "report_channel",
            "report_time",
            "digest_email",
            "digest_enabled",
            "nudge_missing",
            "nudge_minutes_before",
            "group_by",
            "sync_with_channel",
            "time_mode",
        ):
            if field in data:
                kwargs[field] = data[field]
        if "schedule_days" in data:
            days = data["schedule_days"]
            kwargs["schedule_days"] = ",".join(days) if isinstance(days, list) else days
        if "reminder_minutes" in data:
            kwargs["reminder_minutes"] = int(data.get("reminder_minutes") or 0)
        if "post_to_thread" in data:
            kwargs["post_to_thread"] = bool(data["post_to_thread"])
        if "notify_on_report" in data:
            kwargs["notify_on_report"] = bool(data["notify_on_report"])
        if "post_summary" in data:
            kwargs["post_summary"] = bool(data["post_summary"])
        row = db.update_standup_schedule(team_id, int(standup_id), **kwargs)
        if row is None:
            return jsonify(error="Standup not found"), 404

        # The workspace-level half of the same form. A manager runs one
        # standup, not the workspace, so their copy of these is ignored.
        ws_fields = _split_workspace_fields(data) if admin else {}
        if ws_fields:
            db.upsert_workspace_config(team_id, **ws_fields)

        standup = _schedule_to_standup(row, _workspace_settings(team_id))
        standup["can_manage"] = True
        standup["managers"] = _team_managers(team_id).get(int(standup_id), [])
        return standup
    except Exception as exc:
        logger.error("api_update_standup error: %s", exc)
        return jsonify({"error": str(exc)}), 500


@dashboard_bp.route("/dashboard/api/standups/<int:standup_id>", methods=["DELETE"])
@_admin_required("standup")
@dashboard_bp.doc(operationId="deleteStandup", tags=["Standups"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Ok)
def api_delete_standup(standup_id: str):
    team_id = session["team_id"]
    try:
        db.delete_standup_schedule(team_id, int(standup_id))
        return {"ok": True}
    except Exception as exc:
        logger.error("api_delete_standup error: %s", exc)
        return jsonify({"error": str(exc)}), 500


@dashboard_bp.route("/dashboard/api/standups/<int:standup_id>/managers", methods=["PUT"])
@_admin_required("standup")
@dashboard_bp.doc(
    operationId="setStandupManagers", tags=["Standups"], security=[{"sessionCookie": [], "csrfHeader": []}]
)
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.StandupManagersInput, error_status_code=400)
@dashboard_bp.response(200, schemas.StandupManagers)
def api_set_standup_managers(data, standup_id: str):
    """Replace who manages this standup. New managers are told in Slack."""
    team_id = session["team_id"]
    user_ids = list(dict.fromkeys(u.strip() for u in data.get("user_ids") or [] if u.strip()))
    if len(user_ids) > db.MAX_STANDUP_MANAGERS:
        message = f"A standup can have at most {db.MAX_STANDUP_MANAGERS} managers."
        return jsonify({"error": message, "details": {"user_ids": [message]}}), 400
    try:
        added = db.set_standup_managers(team_id, int(standup_id), user_ids, added_by=session.get("user_id") or "")
    except LookupError:
        return jsonify(error="Standup not found"), 404
    except Exception as exc:
        logger.error("api_set_standup_managers error: %s", exc)
        return jsonify({"error": "Service unavailable"}), 503
    if added:
        _tell_new_managers(team_id, int(standup_id), added)
    return {"user_ids": db.standup_managers(team_id, int(standup_id))}


def _tell_new_managers(team_id: str, schedule_id: int, user_ids: list[str]) -> None:
    """A DM to each new manager, so they know what they can now change and where."""
    token = _get_bot_token()
    if not token:
        return
    from slack_sdk import WebClient  # noqa: PLC0415

    try:
        row = db.get_standup_schedule(team_id, schedule_id) or {}
    except Exception:
        row = {}
    name = row.get("name") or "a standup"
    channel = f" in <#{row['channel_id']}>" if row.get("channel_id") else ""
    text = (
        f"You now manage *{name}*{channel}. You can change its questions, schedule and participants, "
        "or pause it, from the Home tab (Configure) or the dashboard (`/morgenruf dashboard`)."
    )
    client = WebClient(token=token)
    for user_id in user_ids:
        try:
            client.chat_postMessage(channel=user_id, text=text)
        except Exception as exc:
            logger.warning("could not tell %s they manage standup %s: %s", user_id, schedule_id, exc)


@browser_bp.route("/email/subscribe", methods=["GET", "POST"])
@rate_limit.rate_limited(rate_limit.EMAIL_LINKS)
def email_subscribe():
    """Record an express opt-in to product update emails.

    The link is in the welcome email, nothing is pre-ticked, and until it is
    pressed the only email anybody gets is about their own install. The record
    is the proof Canadian law asks for, so it keeps when and from where.
    """
    from src.core import mailer  # noqa: PLC0415

    email = (request.args.get("e") or "").strip()
    token = (request.args.get("t") or "").strip()
    if not mailer.check_email_token(email, token, "subscribe"):
        return _email_result("invalid", 400)
    try:
        db.grant_email_consent(email, source="welcome-email", ip=request.headers.get("CF-Connecting-IP", ""))
        mailer.sync_contact(email)
    except Exception as exc:
        logger.error("Could not record consent: %s", exc)
        return _email_result("error", 500)
    return _email_result("subscribed")


@browser_bp.route("/email/unsubscribe", methods=["GET", "POST"])
@rate_limit.rate_limited(rate_limit.EMAIL_LINKS)
def email_unsubscribe():
    """Stop emailing this address. No login, one click, works from the header.

    Mail clients hit this with POST via List-Unsubscribe-Post, and people click
    it with GET from the footer. Both do the same thing.
    """
    from src.core.mailer import check_email_token  # noqa: PLC0415

    email = (request.args.get("e") or "").strip()
    token = (request.args.get("t") or "").strip()
    if not check_email_token(email, token, "unsubscribe"):
        return _email_result("invalid", 400)
    try:
        db.suppress_email(email)
        db.revoke_email_consent(email)
        from src.core import mailer as _mailer  # noqa: PLC0415

        _mailer.unsync_contact(email)
    except Exception as exc:
        logger.error("unsubscribe failed for one address: %s", exc)
        return _email_result("error", 500)
    return _email_result("unsubscribed")


@browser_bp.route("/webhooks/resend", methods=["POST"])
def resend_webhook():
    """Resend telling us a message bounced or was marked as spam.

    Public by necessity: Resend has no session with us. The Svix signature is
    the authentication, and an unverified delivery is dropped without being
    parsed.

    Always answers 200 once the signature checks out, including for events we
    ignore. A non-2xx makes Resend retry, and retrying an event nobody handles
    is just noise arriving repeatedly.
    """
    from src.core import inbound_hooks  # noqa: PLC0415

    body = request.get_data()
    ok = inbound_hooks.verify(
        body,
        request.headers.get("svix-id", ""),
        request.headers.get("svix-timestamp", ""),
        request.headers.get("svix-signature", ""),
    )
    if not ok:
        logger.warning("Rejected an unverified Resend webhook delivery")
        return "", 401

    payload = inbound_hooks.parse(body)
    if payload is None:
        return "", 400

    inbound_hooks.suppress_after(payload)
    inbound_hooks.handle(payload)
    return "", 200


def _email_result(status: str, status_code: int = 200):
    # Mail clients use POST for one-click unsubscribe and do not render pages.
    if request.method == "POST":
        body = {"status": status} if status_code < 400 else {"error": status}
        return jsonify(body), status_code
    return redirect(f"/email/result?status={status}", code=303)


# ---------------------------------------------------------------------------
# Me / Role API
# ---------------------------------------------------------------------------


@dashboard_bp.route("/dashboard/api/me", methods=["GET"])
@_login_required
@dashboard_bp.doc(operationId="getSession", tags=["Session"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Session)
def api_me():
    team_id = session["team_id"]
    user_id = session.get("user_id", "")
    try:
        role = db.get_member_role(team_id, user_id)
    except Exception:
        role = "member"
    try:
        modules = sorted(db.module_admin_grants(team_id, user_id))
    except Exception:
        modules = []
    return {
        "team_id": team_id,
        "user_id": user_id,
        "team_name": session.get("team_name", ""),
        "role": role,
        # Features this person administers without being a workspace admin.
        # An admin administers all of them, which the page derives from the
        # role rather than from a list that would go stale.
        "module_admin": modules,
        "mcp_endpoint": f"{os.environ.get('APP_URL', _APP_URL).rstrip('/')}/mcp",
        "csrf_token": csrf_token(),
        # Whether this server files feedback anywhere; the dialog is hidden if not.
        "feedback": feedback.enabled(),
    }


@dashboard_bp.route("/dashboard/api/feedback", methods=["POST"])
@_login_required
@dashboard_bp.doc(operationId="sendFeedback", tags=["Session"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.FeedbackInput, error_status_code=400)
@dashboard_bp.response(200, schemas.Ok)
def api_send_feedback(data):
    """File a bug report, suggestion or question from anyone signed in."""
    team_id = session["team_id"]
    user_id = session.get("user_id", "")
    if not feedback.enabled():
        return jsonify({"error": "Feedback is not set up on this server"}), 503
    if not rate_limit.FEEDBACK.hit(f"{team_id}:{user_id}"):
        return rate_limit.too_many()
    try:
        email = db.get_member_email(team_id, user_id) or ""
    except Exception:
        email = ""
    from src.core.version import APP_VERSION  # noqa: PLC0415

    team_name = session.get("team_name", "")
    url = feedback.file_issue(
        data["kind"],
        data["title"],
        data.get("details", ""),
        {
            "workspace": f"{team_name} ({team_id})" if team_name else team_id,
            "sender": " ".join(part for part in (user_id, email) if part),
            "page": data.get("page", ""),
            "browser": request.headers.get("User-Agent", "")[:300],
            "version": APP_VERSION,
        },
    )
    if url is None:
        return jsonify({"error": "Could not send your feedback. Try again in a minute."}), 502
    try:
        from src.core import alerts  # noqa: PLC0415

        alerts.notify(
            f"New feedback from {alerts._escape(team_name or team_id)}: {alerts._escape(data['title'])} {url}"
        )
    except Exception:
        pass
    return {"ok": True}


@dashboard_bp.route("/dashboard/api/members/<user_id>/role", methods=["PUT"])
@_login_required
@_admin_required
@dashboard_bp.doc(operationId="updateMemberRole", tags=["Members"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.RoleInput, error_status_code=400)
@dashboard_bp.response(200, schemas.MemberRole)
def api_set_member_role(data, user_id: str):
    team_id = session["team_id"]

    role = data.get("role", "member")

    # Demoting the last admin leaves nobody who can promote anyone, and every
    # admin-only route shut. The installer still counts as an admin underneath,
    # so this is not strictly a lockout, but it is a foot-gun with no upside.
    if role != "admin":
        try:
            if db.get_member_role(team_id, user_id) == "admin" and db.count_admins(team_id) <= 1:
                return jsonify({"error": "Promote someone else to admin first"}), 400
        except Exception as exc:
            logger.warning("api_set_member_role admin count failed: %s", exc)
    try:
        db.set_member_role(team_id, user_id, role)
        return {"ok": True, "user_id": user_id, "role": role}
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@dashboard_bp.route("/dashboard/api/members/<user_id>/modules/<module>", methods=["PUT"])
@_admin_required
@dashboard_bp.doc(operationId="grantModuleAdmin", tags=["Members"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.ModuleGrant)
def api_set_module_admin(user_id: str, module: str):
    return _set_module_admin(user_id, module)


@dashboard_bp.route("/dashboard/api/members/<user_id>/modules/<module>", methods=["DELETE"])
@_admin_required
@dashboard_bp.doc(operationId="revokeModuleAdmin", tags=["Members"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.ModuleGrant)
def api_revoke_module_admin(user_id: str, module: str):
    return _set_module_admin(user_id, module)


def _set_module_admin(user_id: str, module: str):
    """Give one person charge of one feature, or take it back.

    This is how a team lead runs the standups and someone else runs a feature
    of their own, without either of them being able to mint API keys or
    publish the workspace's standups. Only a workspace admin hands out a
    grant, including for a feature they have delegated already.

    The feature names come from the registry, so core never knows one by name.
    """
    from src.modules import REGISTRY  # noqa: PLC0415

    team_id = session["team_id"]
    # A feature with nothing to administer cannot be handed to anybody: the
    # grant would sit in the table and change nothing.
    if module not in {spec.name for spec in REGISTRY if getattr(spec, "delegable", False)}:
        return jsonify({"error": "that feature cannot be delegated"}), 404
    try:
        if request.method == "DELETE":
            db.revoke_module_admin(team_id, user_id, module)
        else:
            db.grant_module_admin(team_id, user_id, module, session.get("user_id", ""))
        return {"ok": True, "user_id": user_id, "module": module, "granted": request.method == "PUT"}
    except Exception as exc:
        logger.error("api_set_module_admin: %s", exc)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Members API
# ---------------------------------------------------------------------------


# The Slack directory, per workspace, for a few minutes. users.list is Tier 2
# (about 20 calls a minute) and the Members page and every participant picker
# used to page through it on each load, so a few admins clicking around could
# rate limit the workspace for everyone, the standup jobs included. The members
# table cannot stand in for it: it only holds people the bot has met, and the
# pickers need everyone. Five minutes means someone who just joined Slack shows
# up shortly, which is all the page needs.
_DIRECTORY_TTL_SECONDS = 300
_directory_cache: dict[str, tuple[float, dict]] = {}


def _rate_limited_slack_client(token: str):
    """A WebClient that waits and retries when Slack answers 429."""
    from slack_sdk import WebClient  # noqa: PLC0415

    client = WebClient(token=token)
    try:
        from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler  # noqa: PLC0415

        client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=2))
    except Exception as exc:  # pragma: no cover - depends on slack_sdk internals
        logger.debug("Could not attach the rate limit retry handler: %s", exc)
    return client


def _slack_directory(team_id: str, client) -> dict:
    """Every real person in the workspace as {id: user}, cached briefly.

    Raises when Slack cannot be read, so callers keep their own fallback to
    the members table. A failure is not cached.
    """
    import time  # noqa: PLC0415

    from src.core.slack_users import fetch_workspace_directory  # noqa: PLC0415

    cached = _directory_cache.get(team_id)
    if cached and time.monotonic() - cached[0] < _DIRECTORY_TTL_SECONDS:
        return cached[1]
    directory, error = fetch_workspace_directory(client)
    if directory is None:
        raise RuntimeError(f"users.list failed: {error or 'unknown'}")
    _directory_cache[team_id] = (time.monotonic(), directory)
    return directory


@dashboard_bp.route("/dashboard/api/members", methods=["GET"])
@_login_required
@dashboard_bp.doc(operationId="listMembers", tags=["Members"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.MemberQuery, location="query", error_status_code=400)
@dashboard_bp.response(200, schemas.Member(many=True))
def api_members(query):
    team_id = session["team_id"]
    token = _get_bot_token()
    if not token:
        return []

    # Roles, and who the bot actually holds a row for. This endpoint lists
    # everyone in the Slack workspace, which is right for the participant
    # pickers but meant the Members page said 42 while Analytics said 26 with
    # nothing on either page explaining the difference. Marking each person
    # tells the page which population it is looking at.
    role_map: dict[str, str] = {}
    tracked: set[str] = set()
    try:
        for r in db.get_active_members(team_id):
            role_map[r["user_id"]] = r.get("role", "member")
            tracked.add(r["user_id"])
    except Exception as e:
        logger.warning("Unexpected error in api_members loading role map: %s", e)

    try:
        grants = db.team_module_admins(team_id)
    except Exception as e:
        logger.warning("Unexpected error in api_members loading module grants: %s", e)
        grants = {}

    channel_id = query.get("channel_id")
    # Addresses are for the people who set standups up; membership of a
    # channel only for someone who could see that channel in Slack.
    privileged = _sees_every_standup()

    try:
        client = _rate_limited_slack_client(token)
        if channel_id and not privileged and not _can_see_channel(client, channel_id, session.get("user_id") or ""):
            return []

        # If channel_id provided, fetch only that channel's members
        channel_member_ids = None
        if channel_id:
            channel_member_ids = set()
            cursor = None
            while True:
                resp = client.conversations_members(channel=channel_id, limit=500, cursor=cursor or "")
                channel_member_ids.update(resp.get("members", []))
                cursor = resp.get("response_metadata", {}).get("next_cursor")
                if not cursor:
                    break

        members = []
        for uid, u in _slack_directory(team_id, client).items():
            if channel_member_ids is not None and uid not in channel_member_ids:
                continue
            profile = u.get("profile", {})
            members.append(
                {
                    "id": uid,
                    "name": profile.get("real_name") or u.get("name", ""),
                    "display_name": profile.get("display_name") or u.get("name", ""),
                    "avatar": profile.get("image_48", ""),
                    "email": profile.get("email", "") if privileged else "",
                    "tz": u.get("tz", "UTC"),
                    "role": role_map.get(uid, "member"),
                    "module_admin": sorted(grants.get(uid, ())),
                    # False means: in Slack, but the bot holds no active row,
                    # so they are in no standup and in no participation figure.
                    "tracked": uid in tracked,
                }
            )
        return members
    except Exception as exc:
        logger.error("api_members error: %s", exc)
        # Fall back to DB members
        try:
            rows = db.get_active_members(team_id)
            return [
                {
                    "id": r["user_id"],
                    "name": r.get("real_name", ""),
                    # Stored on the last roster sync, so the page still
                    # shows faces and handles when Slack is unreachable.
                    "display_name": r.get("display_name") or "",
                    "avatar": r.get("avatar_url") or "",
                    "email": r.get("email", "") if privileged else "",
                    "tz": r.get("tz", "UTC"),
                    "role": r.get("role", "member"),
                    "module_admin": sorted(grants.get(r["user_id"], ())),
                    "tracked": True,
                }
                for r in rows
            ]
        except Exception:
            return []


@dashboard_bp.route("/dashboard/api/members/invite", methods=["POST"])
@_login_required
@_admin_required
@dashboard_bp.doc(operationId="inviteMember", tags=["Members"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.InviteMemberInput, error_status_code=400)
@dashboard_bp.response(200, schemas.MemberRole)
def api_invite_admin(data):
    """Look up a Slack user by name/email and grant them admin role."""
    team_id = session["team_id"]

    user_id = data.get("user_id", "").strip()
    role = data.get("role", "admin")
    if not user_id:
        return jsonify({"error": "user_id required"}), 400
    token = _get_bot_token()
    if not token:
        return jsonify(
            {"error": "Morgenruf is not connected to Slack for this workspace. Reinstall it, then try again."}
        ), 500
    try:
        from slack_sdk import WebClient  # noqa: PLC0415

        client = WebClient(token=token)
        info = client.users_info(user=user_id)
        u = info["user"]
        profile = u.get("profile", {})
        db.upsert_member(
            team_id=team_id,
            user_id=user_id,
            real_name=profile.get("real_name") or u.get("name", ""),
            email=profile.get("email", ""),
            tz=u.get("tz", "UTC"),
        )
        db.set_member_role(team_id, user_id, role)
        return {"ok": True, "user_id": user_id, "role": role, "name": profile.get("real_name") or u.get("name", "")}
    except Exception as exc:
        logger.error("api_invite_admin error: %s", exc)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Member profile API
#
# Two halves. /profile is the signed-in person's own, and needs only a
# session: the user id comes from the session, never from the request, so a
# member can read and change their own profile and nobody else's. /profiles
# is the admin side: every profile, any profile, and the CSV import.
# ---------------------------------------------------------------------------


def _profile_error(exc: Exception):
    """A refused write, shaped like the schema errors the form already maps."""
    messages = getattr(exc, "messages", None) or {"root.server": [str(exc)]}
    return jsonify({"error": str(exc) or "Invalid profile", "details": messages}), 400


@dashboard_bp.route("/dashboard/api/profile", methods=["GET"])
@_login_required
@dashboard_bp.doc(operationId="getMyProfile", tags=["Profile"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.MemberProfileRecord)
def api_my_profile():
    from src.core.profile import to_record  # noqa: PLC0415

    team_id = session["team_id"]
    user_id = session.get("user_id") or ""
    if not user_id:
        return jsonify({"error": "Sign in again to see your profile"}), 401
    try:
        return to_record(user_id, db.get_member_profile(team_id, user_id))
    except Exception as exc:
        logger.error("api_my_profile: %s", exc)
        return jsonify({"error": "Service unavailable"}), 503


@dashboard_bp.route("/dashboard/api/profile", methods=["PUT"])
@_login_required
@dashboard_bp.doc(operationId="updateMyProfile", tags=["Profile"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.MemberProfile, error_status_code=400)
@dashboard_bp.response(200, schemas.MemberProfileRecord)
def api_update_my_profile(data):
    from src.core.profile import to_record  # noqa: PLC0415

    team_id = session["team_id"]
    user_id = session.get("user_id") or ""
    if not user_id:
        return jsonify({"error": "Sign in again to change your profile"}), 401
    try:
        row = db.upsert_member_profile(team_id, user_id, data, updated_by=user_id)
    except ValueError as exc:
        return _profile_error(exc)
    except Exception as exc:
        logger.error("api_update_my_profile: %s", exc)
        return jsonify({"error": "Could not save your profile"}), 500
    return to_record(user_id, row)


@dashboard_bp.route("/dashboard/api/profiles", methods=["GET"])
@_admin_required
@dashboard_bp.doc(operationId="listProfiles", tags=["Profile"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.MemberProfileRecord(many=True))
def api_list_profiles():
    from src.core.profile import to_record  # noqa: PLC0415

    team_id = session["team_id"]
    try:
        rows = db.list_member_profiles(team_id)
    except Exception as exc:
        logger.error("api_list_profiles: %s", exc)
        return jsonify({"error": "Service unavailable"}), 503
    return [to_record(r["user_id"], r) for r in rows]


@dashboard_bp.route("/dashboard/api/profiles/<user_id>", methods=["PUT"])
@_admin_required
@dashboard_bp.doc(operationId="updateProfile", tags=["Profile"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.MemberProfile, error_status_code=400)
@dashboard_bp.response(200, schemas.MemberProfileRecord)
def api_update_profile(data, user_id: str):
    from src.core.profile import is_user_id, to_record  # noqa: PLC0415

    team_id = session["team_id"]
    if not is_user_id(user_id):
        return jsonify({"error": "That is not a Slack member id"}), 404
    try:
        row = db.upsert_member_profile(team_id, user_id, data, updated_by=session.get("user_id") or "")
    except ValueError as exc:
        return _profile_error(exc)
    except Exception as exc:
        logger.error("api_update_profile: %s", exc)
        return jsonify({"error": "Could not save the profile"}), 500
    return to_record(user_id, row)


def _import_candidates(team_id: str) -> list[dict]:
    """Everyone an import row may match: `{user_id, email}` per person.

    The Slack directory rather than the members table, because an HR export
    covers the whole company and the members table only holds people the bot
    has met. Falls back to the table when Slack cannot be reached.
    """
    token = _get_bot_token()
    if token:
        try:
            directory = _slack_directory(team_id, _rate_limited_slack_client(token))
            if directory:
                return [
                    {"user_id": uid, "email": (user.get("profile") or {}).get("email", "")}
                    for uid, user in directory.items()
                ]
        except Exception as exc:
            logger.warning("profile import: Slack directory unavailable, using stored members: %s", exc)
    return [{"user_id": r["user_id"], "email": r.get("email") or ""} for r in db.get_active_members(team_id)]


@dashboard_bp.route("/dashboard/api/profiles/import", methods=["POST"])
@_admin_required
@dashboard_bp.doc(operationId="importProfiles", tags=["Profile"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.ProfileImportInput, error_status_code=400)
@dashboard_bp.response(200, schemas.ProfileImportResult)
def api_import_profiles(data):
    """Birthdays and start dates from `email,birthday,start_date`.

    Preview (the default) reports what would happen and writes nothing. A
    birthday given as a full date has its year dropped before anything else
    sees it. A profile the person wrote themselves is kept unless `overwrite`.
    """
    from src.core import profile  # noqa: PLC0415

    team_id = session["team_id"]
    preview = bool(data.get("preview", True))
    overwrite = bool(data.get("overwrite", False))
    try:
        rows = profile.read_import(data["csv"])
    except profile.ImportFormatError as exc:
        return jsonify({"error": str(exc), "details": {"csv": [str(exc)]}}), 400

    try:
        existing = {r["user_id"]: r for r in db.list_member_profiles(team_id, include_departed=True)}
        planned = profile.plan_import(rows, _import_candidates(team_id), existing, overwrite)
    except Exception as exc:
        logger.error("api_import_profiles: %s", exc)
        return jsonify({"error": "Service unavailable"}), 503

    written = 0
    if not preview:
        admin_id = session.get("user_id") or ""
        for row in planned:
            if row["status"] != "ready":
                continue
            try:
                db.upsert_member_profile(team_id, row["user_id"], profile.import_fields(row), updated_by=admin_id)
                written += 1
            except ValueError as exc:
                row["status"], row["error"] = "invalid", str(exc)
            except Exception as exc:
                logger.error("api_import_profiles: line %s: %s", row["line"], exc)
                row["status"], row["error"] = "invalid", "Could not be saved"
    return profile.summarise_import(planned, preview, overwrite, written)


# ---------------------------------------------------------------------------
# Channels API (helper for dropdowns)
# ---------------------------------------------------------------------------


@dashboard_bp.route("/dashboard/api/channels", methods=["GET"])
@_login_required
@dashboard_bp.doc(operationId="listChannels", tags=["Workspace"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Channel(many=True))
def api_channels():
    token = _get_bot_token()
    if not token:
        logger.warning("api_channels: no bot token found for team %s", session.get("team_id"))
        return []
    try:
        from slack_sdk import WebClient  # noqa: PLC0415

        client = WebClient(token=token)
        channels = []
        cursor = None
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
        return sorted(channels, key=lambda c: c["name"])
    except Exception as exc:
        logger.error("api_channels error: %s", exc)
        return []


# ---------------------------------------------------------------------------
# Stats API
# ---------------------------------------------------------------------------


def _participation_summary(overview: dict) -> dict:
    """Return the headline participation figures without the per-member rows.

    The denominator travels with the percentage so the UI can say
    "of N enrolled members" rather than showing a bare number.
    """
    return {
        "days": int(overview.get("days") or 7),
        "completion_rate": int(overview.get("completion_rate") or 0),
        "expected": int(overview.get("expected") or 0),
        "completed": int(overview.get("completed") or 0),
        "missed": int(overview.get("missed") or 0),
        "responses": int(overview.get("responses") or 0),
        "total_members": int(overview.get("total_members") or 0),
        "enrolled_members": int(overview.get("enrolled_members") or 0),
        "unenrolled_members": int(overview.get("unenrolled_members") or 0),
        "on_vacation_members": int(overview.get("on_vacation_members") or 0),
        "responding_members": int(overview.get("responding_members") or 0),
    }


@dashboard_bp.route("/dashboard/api/stats", methods=["GET"])
@_admin_required("standup")
@dashboard_bp.doc(operationId="getStats", tags=["Analytics"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Stats)
def api_stats():
    team_id = session["team_id"]
    try:
        stats = db.get_dashboard_stats(team_id)
        return stats
    except Exception as exc:
        logger.warning("api_stats error: %s", exc)
        return {
            "completion_rate": 0,
            "active_members": 0,
            "total_responses": 0,
            "responses_this_week": 0,
            "total_members": 0,
            "enrolled_members": 0,
            "unenrolled_members": 0,
            "on_vacation_members": 0,
            "expected_responses": 0,
            "completed_responses": 0,
            "missed_responses": 0,
            "days": 7,
            "schedules": [],
        }


# Channel names the bot is not a member of, resolved once per process.
# users.conversations only lists channels the bot has joined, so a standup that
# mentions any other channel rendered the raw id: "#C0B3JSAQWPL" instead of a
# name.
_CHANNEL_NAME_CACHE: dict[str, str] = {}
_CHANNEL_MENTION = re.compile(r"<#(C[A-Z0-9]+)(?:\|[^>]*)?>")


def _resolve_channel_names(token: str, standups: list[dict]) -> dict[str, str]:
    """Look up the channels mentioned in these answers, by id."""
    referenced: set[str] = set()
    for row in standups:
        for field in ("yesterday", "today", "blockers"):
            value = row.get(field)
            if value:
                referenced.update(_CHANNEL_MENTION.findall(str(value)))
    if not referenced:
        return {}

    found = {cid: _CHANNEL_NAME_CACHE[cid] for cid in referenced if cid in _CHANNEL_NAME_CACHE}
    missing = referenced - set(found)
    if not missing:
        return found

    try:
        from slack_sdk import WebClient  # noqa: PLC0415

        client = WebClient(token=token)
    except Exception as exc:
        logger.warning("Could not build a client to resolve channel names: %s", exc)
        return found

    # Bounded, so a standup full of mentions cannot turn one page load into
    # dozens of Slack calls.
    for cid in sorted(missing)[:25]:
        try:
            info = client.conversations_info(channel=cid)
            name = (info.get("channel") or {}).get("name")
            if name:
                _CHANNEL_NAME_CACHE[cid] = name
                found[cid] = name
        except Exception as exc:
            # Private, archived, or in another workspace. Nothing to show.
            logger.debug("Could not resolve channel %s: %s", cid, exc)
    return found


def _attach_questions(team_id: str, standups: list[dict]) -> None:
    """Label each standup with the questions it was actually asked.

    The report hardcoded "Yesterday", "Today" and "Blockers", which are the
    default questions and not necessarily the ones a schedule asks. A schedule
    asking "Availability in Hours" third had "4:30 Hrs" printed under a red
    Blockers heading. Same mistake as counting that answer as a blocker, which
    `blockers.py` already fixed on the computing side.

    `schedule_id` on the standup is the reliable answer, but it only exists on
    rows written since it was added. For older rows, fall back to the
    schedules the person belongs to, and only when they all ask the same
    thing: someone in a morning and an evening standup with different
    questions is genuinely ambiguous, so those keep the generic labels rather
    than being given a guess.
    """
    if not standups:
        return
    try:
        schedules = db.get_standup_schedules(team_id)
    except Exception as exc:
        logger.warning("Could not load schedules for report labels: %s", exc)
        return

    by_id: dict[int, list] = {}
    per_user: dict[str, list[list]] = {}
    for sched in schedules:
        questions = sched.get("questions") or []
        if not questions:
            continue
        by_id[int(sched.get("id") or 0)] = questions
        if not sched.get("active"):
            continue
        for user_id in sched.get("participants") or []:
            per_user.setdefault(user_id, []).append(questions)

    def unanimous(user_id: str) -> list | None:
        found = per_user.get(user_id) or []
        if not found:
            return None
        first = found[0]
        return first if all(q == first for q in found) else None

    for row in standups:
        schedule_id = row.get("schedule_id")
        questions = by_id.get(int(schedule_id)) if schedule_id else None
        row["questions"] = questions or unanimous(row.get("user_id", "")) or None


# Same cap as db.MAX_WINDOW_DAYS and DaysQuery.
_MAX_REPORT_DAYS = 365


def _clamp_date_from(date_from: str | None) -> str | None:
    """Move a date_from older than the longest report window up to its start.

    Typing a year into the date picker sends 0002, 0020 and 0202 on the way to
    2026, and a window that long used to run the pod out of memory.
    """
    if not date_from:
        return date_from
    from datetime import date, datetime, timedelta, timezone

    try:
        parsed = date.fromisoformat(date_from)
    except ValueError:
        return date_from
    # A memory bound, not a calendar day, so the UTC date is precise enough.
    earliest = datetime.now(timezone.utc).date() - timedelta(days=_MAX_REPORT_DAYS - 1)
    return earliest.isoformat() if parsed < earliest else date_from


# Whether a channel is public, per process for a few minutes. Visibility checks
# run on every report and feed load, and privacy changes rarely.
_CHANNEL_PUBLIC_CACHE: dict[str, tuple[float, bool]] = {}
_CHANNEL_PUBLIC_TTL = 600


def _channel_is_public(client, channel_id: str) -> bool:
    """True for a public channel. Anything that cannot be confirmed is not."""
    import time  # noqa: PLC0415

    cached = _CHANNEL_PUBLIC_CACHE.get(channel_id)
    if cached and time.monotonic() - cached[0] < _CHANNEL_PUBLIC_TTL:
        return cached[1]
    try:
        info = client.conversations_info(channel=channel_id).get("channel") or {}
    except Exception as exc:
        logger.info("Could not read channel %s: %s", channel_id, exc)
        return False
    public = not (info.get("is_private") or info.get("is_im") or info.get("is_mpim") or info.get("is_group"))
    _CHANNEL_PUBLIC_CACHE[channel_id] = (time.monotonic(), public)
    return public


def _in_channel(client, channel_id: str, user_id: str) -> bool:
    """Whether this person is a member of the channel, bounded to 20 pages."""
    cursor = None
    try:
        for _ in range(20):
            resp = client.conversations_members(channel=channel_id, limit=1000, cursor=cursor or "")
            if user_id in (resp.get("members") or []):
                return True
            cursor = (resp.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
    except Exception as exc:
        logger.info("Could not list members of %s: %s", channel_id, exc)
    return False


def _can_see_channel(client, channel_id: str, user_id: str) -> bool:
    """What Slack would show them: any public channel, or a private one they are in."""
    return _channel_is_public(client, channel_id) or _in_channel(client, channel_id, user_id)


def _sees_every_standup() -> bool:
    """Workspace and standup admins see every schedule, answer and email."""
    try:
        return db.can_administer(session.get("team_id") or "", session.get("user_id") or "", "standup")
    except Exception as exc:
        logger.warning("visibility check failed: %s", exc)
        return False


def _visible_schedules(schedules: list[dict], also: set[int] | frozenset = frozenset()) -> list[dict]:
    """The schedules this viewer may read.

    A member sees a standup they are in, one posting to a channel they could
    read in Slack anyway, or one they manage (`also`). Without this anyone
    signed in could read the answers from a private channel's standup.
    """
    if _sees_every_standup():
        return schedules
    user_id = session.get("user_id") or ""
    client = None
    token = _get_bot_token()
    if token:
        from slack_sdk import WebClient  # noqa: PLC0415

        client = WebClient(token=token)
    visible = []
    for sched in schedules:
        channel_id = sched.get("channel_id") or ""
        if (
            sched.get("id") in also
            or user_id in (sched.get("participants") or [])
            or (client is not None and channel_id and _can_see_channel(client, channel_id, user_id))
        ):
            visible.append(sched)
    return visible


def _visible_schedule_ids(team_id: str) -> set[int] | None:
    """Ids of the schedules this viewer may read, or None for all of them."""
    if _sees_every_standup():
        return None
    try:
        schedules = db.get_standup_schedules(team_id)
    except Exception as exc:
        logger.warning("Could not load schedules for visibility: %s", exc)
        return set()
    return {int(s["id"]) for s in _visible_schedules(schedules) if s.get("id") is not None}


def _visible_rows(rows: list[dict], visible: set[int] | None) -> list[dict]:
    """Answers from visible schedules. A row older than schedule ids is shown
    only to the person who wrote it, since its standup cannot be told."""
    if visible is None:
        return rows
    user_id = session.get("user_id") or ""
    return [
        r for r in rows if (int(r["schedule_id"]) in visible if r.get("schedule_id") else r.get("user_id") == user_id)
    ]


def _parse_report_date(value: str | None):
    """A YYYY-MM-DD query value as a date, or None when absent or unreadable."""
    if not value:
        return None
    from datetime import date

    try:
        return date.fromisoformat(value)
    except ValueError:
        logger.info("Ignoring unreadable report date %r", value)
        return None


@dashboard_bp.route("/dashboard/api/reports", methods=["GET"])
@_login_required
@dashboard_bp.doc(operationId="getReports", tags=["Reports"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.ReportQuery, location="query", error_status_code=400)
@dashboard_bp.response(200, schemas.Reports)
def api_reports(query):
    """Return standup history with participation stats, filterable by date/member."""
    team_id = session["team_id"]
    date_from = _clamp_date_from(query.get("date_from"))
    date_to = query.get("date_to")
    user_id_filter = query.get("user_id")
    try:
        standups = db.get_standups(
            team_id,
            from_date=date_from or None,
            to_date=date_to or None,
            days=30,
        )
        if user_id_filter:
            standups = [s for s in standups if s.get("user_id") == user_id_filter]
        visible = _visible_schedule_ids(team_id)
        standups = _visible_rows(standups, visible)

        _attach_questions(team_id, standups)
        channel_names = _resolve_channel_names(token, standups) if (token := _get_bot_token()) else {}

        # Participation covers the same from..to range as the standups list.
        # It used to count from date_from to the server's UTC today and ignore
        # date_to, so a report for last month was scored against this week.
        overview = db.get_participation_overview(
            team_id, days=7, start=_parse_report_date(date_from), end=_parse_report_date(date_to)
        )
        total_days = int(overview.get("days") or 7)

        overview_schedules = overview.get("schedules") or []
        overview_members = overview.get("members") or []
        if visible is not None:
            overview_schedules = [r for r in overview_schedules if r.get("schedule_id") in visible]
            overview_members = [
                p
                for p in overview_members
                if p.get("user_id") == session.get("user_id") or set(p.get("schedule_ids") or []) & visible
            ]

        member_summary = []
        for p in overview_members:
            expected = int(p.get("expected") or 0)
            rate = int(p.get("completion_rate") or 0)
            member_summary.append(
                {
                    "user_id": p.get("user_id", ""),
                    "name": p.get("real_name") or p.get("user_id", ""),
                    "responses": int(p.get("responses") or 0),
                    "completed": int(p.get("completed") or 0),
                    "expected": expected,
                    # "total" used to be the length of the window, which asked
                    # a three-day-a-week member for five standups. It is now
                    # what that member was actually asked for.
                    "total": expected,
                    "enrolled": bool(p.get("enrolled")),
                    "on_vacation": bool(p.get("on_vacation")),
                    "schedules": p.get("schedules") or [],
                    "completion_rate": rate,
                    "stars": int(rate * 5 / 100 + 0.5) if expected else 0,
                }
            )

        return {
            "standups": standups,
            "channel_names": channel_names,
            "participation": member_summary,
            "total_days": total_days,
            "summary": _participation_summary(overview),
            "schedules": overview_schedules,
        }
    except Exception as exc:
        logger.error("api_reports error: %s", exc)
        return {
            "standups": [],
            "participation": [],
            "total_days": 7,
            "summary": _participation_summary({}),
            "schedules": [],
        }


# ---------------------------------------------------------------------------
# Webhooks API
# ---------------------------------------------------------------------------

# Bytes of entropy in a signing secret. token_urlsafe(32) yields 43 characters.
_WEBHOOK_SECRET_BYTES = 32


def _new_webhook_secret() -> str:
    """Generate a signing secret. The raw value is handed to the operator once."""
    return secrets.token_urlsafe(_WEBHOOK_SECRET_BYTES)


def _iso(value):
    """Render a timestamp for JSON, passing through anything already a string."""
    return value.isoformat() if hasattr(value, "isoformat") else value


def _public_webhook(hook: dict) -> dict:
    """Strip the signing secret out of a webhook row before it leaves the server.

    The raw secret is returned exactly twice in its life, by the create and
    rotate endpoints, and never again. Listings get ``has_secret`` plus a short
    prefix, enough for the UI to tell two secrets apart and to warn about rows
    that predate signing and are still delivering unsigned.
    """
    secret = hook.get("secret") or ""
    return {
        "id": hook.get("id"),
        "url": hook.get("webhook_url"),
        "webhook_url": hook.get("webhook_url"),
        "events": list(hook.get("events") or []),
        "has_secret": bool(secret),
        "secret_prefix": secret[:6] if secret else None,
        "signed": bool(secret),
        "created_at": _iso(hook.get("created_at")),
    }


def _clean_events(raw) -> tuple[list[str] | None, str | None]:
    """Validate an ``events`` field from a request body.

    Returns ``(events, error)``. ``events`` is None when the caller did not
    supply the field at all, which means "leave it alone".
    """
    if raw is None:
        return None, None
    if not isinstance(raw, list):
        return None, "events must be a list"
    if not raw:
        return None, "events must not be empty"
    cleaned: list[str] = []
    for item in raw:
        name = db.normalize_webhook_event(str(item))
        if name not in db.WEBHOOK_EVENTS:
            return None, f"Unknown event {item!r}. Valid events: {', '.join(db.WEBHOOK_EVENTS)}"
        if name not in cleaned:
            cleaned.append(name)
    return cleaned, None


@dashboard_bp.route("/dashboard/api/webhooks", methods=["GET"])
@_admin_required
@dashboard_bp.doc(operationId="listWebhooks", tags=["Webhooks"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Webhook(many=True))
def api_list_webhooks():
    team_id = session["team_id"]
    try:
        hooks = db.get_webhooks(team_id)
        return [_public_webhook(h) for h in hooks]
    except Exception as exc:
        logger.warning("api_list_webhooks error: %s", exc)
        return []


@dashboard_bp.route("/dashboard/api/webhooks/events", methods=["GET"])
@_admin_required
@dashboard_bp.doc(operationId="getWebhookEvents", tags=["Webhooks"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.WebhookEvents)
def api_webhook_events():
    """List the event names a webhook can subscribe to."""
    return {"events": list(db.WEBHOOK_EVENTS), "default": list(db.DEFAULT_WEBHOOK_EVENTS)}


@dashboard_bp.route("/dashboard/api/webhooks", methods=["POST"])
@_admin_required
@dashboard_bp.doc(operationId="createWebhook", tags=["Webhooks"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.WebhookInput, error_status_code=400)
@dashboard_bp.response(201, schemas.Webhook)
def api_add_webhook(data):
    team_id = session["team_id"]

    url_val = data.get("url", "").strip()
    if not url_val:
        return jsonify({"error": "url is required"}), 400
    if not _is_safe_webhook_url(url_val):
        return jsonify(
            {"error": "Use a public https address. localhost and private network addresses are blocked."}
        ), 400
    events, err = _clean_events(data.get("events"))
    if err:
        return jsonify({"error": err}), 400
    try:
        secret = _new_webhook_secret()
        hook = db.add_webhook(team_id, url_val, secret=secret, events=events)
        body = _public_webhook(hook)
        # The only time the raw secret is ever returned. Store it now or rotate.
        body["secret"] = secret
        body["secret_shown_once"] = True
        return body, 201
    except Exception as exc:
        logger.error("api_add_webhook error: %s", exc)
        return jsonify({"error": str(exc)}), 500


@dashboard_bp.route("/dashboard/api/webhooks/<hook_id>", methods=["PATCH"])
@_admin_required
@dashboard_bp.doc(operationId="updateWebhook", tags=["Webhooks"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.WebhookInput, error_status_code=400)
@dashboard_bp.response(200, schemas.Webhook)
def api_update_webhook(data, hook_id: str):
    """Update a webhook's URL and/or its event subscription."""
    team_id = session["team_id"]

    url_val = data.get("url")
    if url_val is not None:
        url_val = str(url_val).strip()
        if not url_val:
            return jsonify({"error": "url must not be empty"}), 400
        if not _is_safe_webhook_url(url_val):
            return jsonify(
                {"error": "Use a public https address. localhost and private network addresses are blocked."}
            ), 400

    events, err = _clean_events(data.get("events"))
    if err:
        return jsonify({"error": err}), 400
    if url_val is None and events is None:
        return jsonify({"error": "Nothing to update"}), 400

    try:
        hook = db.update_webhook(team_id, int(hook_id), url=url_val, events=events)
        if not hook:
            return jsonify({"error": "Webhook not found"}), 404
        return _public_webhook(hook)
    except ValueError:
        return jsonify({"error": "Invalid webhook id"}), 400
    except Exception as exc:
        logger.error("api_update_webhook error: %s", exc)
        return jsonify({"error": str(exc)}), 500


@dashboard_bp.route("/dashboard/api/webhooks/<hook_id>/rotate", methods=["POST"])
@_admin_required
@dashboard_bp.doc(
    operationId="rotateWebhookSecret", tags=["Webhooks"], security=[{"sessionCookie": [], "csrfHeader": []}]
)
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Webhook)
def api_rotate_webhook_secret(hook_id: str):
    """Issue a new signing secret and return it once.

    Rotating is also how a pre-signing webhook adopts signing: those rows keep
    a NULL secret and deliver unsigned until an operator rotates deliberately,
    because turning on signatures behind the receiver's back would break a
    strict verifier that has never been given a key.
    """
    team_id = session["team_id"]
    try:
        secret = _new_webhook_secret()
        hook = db.rotate_webhook_secret(team_id, int(hook_id), secret)
        if not hook:
            return jsonify({"error": "Webhook not found"}), 404
        body = _public_webhook(hook)
        body["secret"] = secret
        body["secret_shown_once"] = True
        return body
    except ValueError:
        return jsonify({"error": "Invalid webhook id"}), 400
    except Exception as exc:
        logger.error("api_rotate_webhook_secret error: %s", exc)
        return jsonify({"error": str(exc)}), 500


@dashboard_bp.route("/dashboard/api/webhooks/<hook_id>/test", methods=["POST"])
@_admin_required
@dashboard_bp.doc(operationId="testWebhook", tags=["Webhooks"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.WebhookTest)
def api_test_webhook(hook_id: str):
    """Send a synthetic event through the real signing and logging path."""
    team_id = session["team_id"]
    try:
        hook = db.get_webhook(team_id, int(hook_id))
        if not hook:
            return jsonify({"error": "Webhook not found"}), 404
        if not _is_safe_webhook_url(hook.get("webhook_url") or ""):
            return jsonify(
                {"error": "Use a public https address. localhost and private network addresses are blocked."}
            ), 400

        from datetime import datetime, timezone  # noqa: PLC0415

        from src.modules.standup.handlers import deliver_webhook  # noqa: PLC0415

        events = list(hook.get("events") or db.DEFAULT_WEBHOOK_EVENTS)
        event_type = events[0] if events else "standup.completed"
        payload = {
            "team_id": team_id,
            "test": True,
            "message": "Test delivery from the Morgenruf dashboard.",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        result = deliver_webhook(hook, event_type, payload, team_id=team_id)
        return result
    except ValueError:
        return jsonify({"error": "Invalid webhook id"}), 400
    except Exception as exc:
        logger.error("api_test_webhook error: %s", exc)
        return jsonify({"error": str(exc)}), 500


@dashboard_bp.route("/dashboard/api/webhooks/<hook_id>/deliveries", methods=["GET"])
@_admin_required
@dashboard_bp.doc(operationId="listWebhookDeliveries", tags=["Webhooks"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.LimitQuery, location="query", error_status_code=400)
@dashboard_bp.response(200, schemas.WebhookDelivery(many=True))
def api_webhook_deliveries(query, hook_id: str | None = None):
    """Recent delivery attempts, newest first, for the team or one webhook."""
    team_id = session["team_id"]
    try:
        limit = int(query.get("limit", 20))
    except (TypeError, ValueError):
        limit = 20
    try:
        webhook_id = int(hook_id) if hook_id is not None else None
    except ValueError:
        return jsonify({"error": "Invalid webhook id"}), 400
    try:
        rows = db.get_webhook_deliveries(team_id, webhook_id=webhook_id, limit=limit)
        for row in rows:
            row["created_at"] = _iso(row.get("created_at"))
        return rows
    except Exception as exc:
        logger.warning("api_webhook_deliveries error: %s", exc)
        return []


@dashboard_bp.route("/dashboard/api/webhooks/<hook_id>", methods=["DELETE"])
@_admin_required
@dashboard_bp.doc(operationId="deleteWebhook", tags=["Webhooks"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Ok)
def api_delete_webhook(hook_id: str):
    team_id = session["team_id"]
    try:
        db.delete_webhook(team_id, int(hook_id))
        return {"ok": True}
    except Exception as exc:
        logger.error("api_delete_webhook error: %s", exc)
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Analytics API
# ---------------------------------------------------------------------------


@dashboard_bp.route("/dashboard/api/analytics", methods=["GET"])
@_admin_required("standup")
@dashboard_bp.doc(operationId="getAnalytics", tags=["Analytics"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.DaysQuery, location="query", error_status_code=400)
@dashboard_bp.response(200, schemas.Analytics)
def api_analytics(query):
    """Per-member participation for the last N days.

    Members in no active schedule stay in the list with `enrolled` false and an
    expected count of 0, so the UI can render them as "not enrolled" instead of
    a misleading "0 of 7".
    """
    team_id = session["team_id"]
    days = int(query.get("days", 7))
    try:
        overview = db.get_participation_overview(team_id, days)
        stats = overview["members"]
        for row in stats:
            last = row.get("last_standup")
            if last is not None and hasattr(last, "isoformat"):
                row["last_standup"] = last.isoformat()
            row["responses"] = int(row.get("responses") or 0)
            row["days_with_blockers"] = int(row.get("days_with_blockers") or 0)
            row["expected"] = int(row.get("expected") or 0)
            row["completed"] = int(row.get("completed") or 0)
            row["missed"] = int(row.get("missed") or 0)
            row["completion_rate"] = int(row.get("completion_rate") or 0)
            row["enrolled"] = bool(row.get("enrolled"))
            row["on_vacation"] = bool(row.get("on_vacation"))
            row["schedules"] = row.get("schedules") or []
            row["schedule_ids"] = [int(s) for s in (row.get("schedule_ids") or [])]
        # Return the workspace totals alongside the rows so the page shows the
        # same completion rate as the Standups card. The client used to average
        # the per-member ratios, which weights a member with one expected
        # standup the same as one with ten and produced a different headline for
        # the same window (#85).
        return {
            "members": stats,
            "days": overview["days"],
            # The dates the grid draws columns for. This endpoint builds its
            # payload from an explicit key list, so anything added to
            # compute_participation has to be named here too or the client
            # silently gets nothing.
            "window_days": overview.get("window_days") or [],
            "expected": overview["expected"],
            "completed": overview["completed"],
            "missed": overview["missed"],
            "completion_rate": overview["completion_rate"],
            "enrolled_members": overview["enrolled_members"],
            "unenrolled_members": overview["unenrolled_members"],
            "on_vacation_members": overview["on_vacation_members"],
            "schedules": overview["schedules"],
        }
    except Exception as exc:
        logger.error("api_analytics error: %s", exc)
        return {
            "members": [],
            "schedules": [],
            "window_days": [],
            "days": days,
            "expected": 0,
            "completed": 0,
            "missed": 0,
            "completion_rate": 0,
            "enrolled_members": 0,
            "unenrolled_members": 0,
            "on_vacation_members": 0,
        }


# ---------------------------------------------------------------------------
# CSV Export API
# ---------------------------------------------------------------------------
@dashboard_bp.route("/dashboard/api/export/csv", methods=["GET"])
@_login_required
@dashboard_bp.doc(operationId="exportCsv", tags=["Reports"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.ExportQuery, location="query", error_status_code=400)
@dashboard_bp.response(200, {"type": "string", "format": "binary"}, content_type="text/csv")
def api_export_csv(query):
    team_id = session["team_id"]
    from_date = query.get("from")
    to_date = query.get("to")
    try:
        rows = db.export_standups(team_id, from_date, to_date)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500
    rows = _visible_rows(rows, _visible_schedule_ids(team_id))
    output = io.StringIO()
    writer = csv.DictWriter(
        output,
        fieldnames=[
            "standup_date",
            "user_id",
            "yesterday",
            "today",
            "blockers",
            "has_blockers",
            "submitted_at",
            "mood",
        ],
    )
    writer.writeheader()
    for row in rows:
        writer.writerow(
            {
                "standup_date": row.get("standup_date", ""),
                "user_id": row.get("user_id", ""),
                "yesterday": row.get("yesterday", ""),
                "today": row.get("today", ""),
                "blockers": row.get("blockers", ""),
                "has_blockers": row.get("has_blockers", ""),
                "submitted_at": row.get("submitted_at", ""),
                "mood": row.get("mood", ""),
            }
        )
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=standups-{team_id}.csv"},
    )


# ── Templates API ──────────────────────────────────────────────────────────


@dashboard_bp.route("/dashboard/api/templates", methods=["GET"])
@_login_required
@dashboard_bp.doc(operationId="listTemplates", tags=["Standups"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.StandupTemplate(many=True))
def api_templates():
    from src.modules.standup.templates_library import TEMPLATES  # noqa: PLC0415

    return TEMPLATES


# ── Workflow Rules API ──────────────────────────────────────────────────────


@dashboard_bp.route("/dashboard/api/rules", methods=["GET"])
@_admin_required("standup")
@dashboard_bp.doc(operationId="listRules", tags=["Automation"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Rule(many=True))
def api_list_rules():
    team_id = session["team_id"]
    try:
        from src.modules.standup.workflow import get_rules  # noqa: PLC0415

        rules = get_rules(team_id)
        return rules
    except Exception as exc:
        logger.error("api_list_rules: %s", exc)
        return []


@dashboard_bp.route("/dashboard/api/rules", methods=["POST"])
@_admin_required("standup")
@dashboard_bp.doc(operationId="createRule", tags=["Automation"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.RuleInput, error_status_code=400)
@dashboard_bp.response(201, schemas.CreatedId)
def api_create_rule(data):
    team_id = session["team_id"]

    try:
        from src.modules.standup.workflow import save_rule  # noqa: PLC0415

        rule_id = save_rule(
            team_id=team_id,
            name=data.get("name", ""),
            trigger=data.get("trigger", ""),
            condition_value=data.get("condition_value") or None,
            action=data.get("action", ""),
            action_target=data.get("action_target", ""),
            action_message=data.get("action_message") or None,
        )
        if rule_id is None:
            return jsonify({"error": "Could not save rule"}), 500
        return {"id": rule_id}, 201
    except Exception as exc:
        logger.error("api_create_rule: %s", exc)
        return jsonify({"error": str(exc)}), 500


@dashboard_bp.route("/dashboard/api/rules/<int:rule_id>", methods=["DELETE"])
@_admin_required("standup")
@dashboard_bp.doc(operationId="deleteRule", tags=["Automation"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Ok)
def api_delete_rule(rule_id: int):
    team_id = session["team_id"]
    try:
        from src.modules.standup.workflow import delete_rule  # noqa: PLC0415

        delete_rule(rule_id, team_id)
        return {"ok": True}
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ── Public Feed ─────────────────────────────────────────────────────────────


@dashboard_bp.route("/api/public/feed/<token>", methods=["GET"])
@dashboard_bp.doc(operationId="getFeed", tags=["Public"], security=[])
@dashboard_bp.alt_response(404, schema=schemas.Error)
@dashboard_bp.response(200, schemas.PublicFeed)
@rate_limit.rate_limited(rate_limit.FEED)
def public_feed(token: str):
    config = db.get_workspace_by_feed_token(token)
    if not config or not config.get("feed_public"):
        return jsonify(error="Feed not found or not public"), 404
    team_id = config["team_id"]
    public = _public_schedule_ids(team_id)
    # The team's own day, not the server's: the feed showed an empty "today"
    # to a Sydney team every morning because answers are filed on local dates.
    today = db.workspace_local_today(team_id).isoformat()
    return {
        "title": config.get("standup_name") or "Team Standup",
        "date": today,
        "standups": [
            r for r in db.get_standups(team_id, from_date=today, to_date=today) if r.get("schedule_id") in public
        ],
    }


def _public_schedule_ids(team_id: str) -> set:
    """Schedules posting to a public channel, the only ones the feed shows.

    Publishing the feed is meant to share what the team already shares in
    Slack, not a private channel's standup. A channel that cannot be checked
    counts as private, and so does an answer with no schedule.
    """
    try:
        inst = db.get_installation(team_id) or {}
        schedules = db.get_standup_schedules(team_id)
    except Exception as exc:
        logger.warning("feed: could not load schedules for %s: %s", team_id, exc)
        return set()
    if not inst.get("bot_token"):
        return set()
    from slack_sdk import WebClient  # noqa: PLC0415

    client = WebClient(token=inst["bot_token"])
    return {s["id"] for s in schedules if s.get("channel_id") and _channel_is_public(client, s["channel_id"])}


@dashboard_bp.route("/dashboard/api/logout", methods=["POST"])
@_login_required
@dashboard_bp.doc(operationId="logout", tags=["Session"], security=[{"sessionCookie": [], "csrfHeader": []}])
@dashboard_bp.alt_response(401, schema=schemas.Error)
@dashboard_bp.alt_response(403, schema=schemas.Error)
@dashboard_bp.response(200, schemas.Ok)
def api_logout():
    _sign_out_everywhere()
    return {"ok": True}


@dashboard_bp.route("/dashboard/api/feed-token", methods=["POST"])
@_admin_required
@dashboard_bp.doc(operationId="createFeedToken", tags=["Workspace"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.FeedToken)
def api_generate_feed_token():
    team_id = session["team_id"]
    token = secrets.token_urlsafe(24)
    db.upsert_workspace_config(team_id, feed_token=token, feed_public=True)
    app_url = os.environ.get("APP_URL", "")
    return {"token": token, "url": f"{app_url}/feed/{token}"}


@dashboard_bp.route("/dashboard/api/feed-token", methods=["DELETE"])
@_admin_required
@dashboard_bp.doc(operationId="deleteFeedToken", tags=["Workspace"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Ok)
def api_disable_feed():
    team_id = session["team_id"]
    db.upsert_workspace_config(team_id, feed_public=False)
    return {"ok": True}


# ── MCP API Key management ───────────────────────────────────────────────────


@dashboard_bp.route("/dashboard/api/mcp/keys", methods=["GET"])
@_admin_required
@dashboard_bp.doc(operationId="listKeys", tags=["Mcp"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.McpKeys)
def api_get_mcp_keys():
    team_id = session["team_id"]
    keys = db.get_mcp_keys(team_id)
    return {"keys": keys}


@dashboard_bp.route("/dashboard/api/mcp/keys", methods=["POST"])
@_admin_required
@dashboard_bp.doc(operationId="createKey", tags=["Mcp"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.arguments(schemas.McpKeyInput, error_status_code=400)
@dashboard_bp.response(200, schemas.McpKeyCreated)
def api_create_mcp_key(data):
    team_id = session["team_id"]
    name = data.get("name", "Default")
    key = db.generate_mcp_key(team_id, name, created_by=session.get("user_id") or None)
    return {"key": key, "message": "Save this key now. It won't be shown again."}


@dashboard_bp.route("/dashboard/api/mcp/keys/<int:key_id>", methods=["DELETE"])
@_admin_required
@dashboard_bp.doc(operationId="revokeKey", tags=["Mcp"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.Ok)
def api_revoke_mcp_key(key_id: int):
    team_id = session["team_id"]
    db.revoke_mcp_key(key_id, team_id)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Module toggles
# ---------------------------------------------------------------------------


@dashboard_bp.route("/dashboard/api/modules", methods=["GET"])
@_login_required
@dashboard_bp.doc(operationId="listModules", tags=["Workspace"], security=[{"sessionCookie": []}])
@api_errors(dashboard_bp)
@dashboard_bp.response(200, schemas.WorkspaceModule(many=True))
def api_list_modules():
    """Every registered module, with whether it is active for this workspace.

    The registry is read lazily so core keeps no import-time dependency on any
    module.
    """
    from src.core.modules import active_modules, deploy_allowlist  # noqa: PLC0415
    from src.modules import REGISTRY  # noqa: PLC0415

    team_id = session["team_id"]
    granted = db.granted_scopes(team_id)
    settings = db.module_settings(team_id)
    allowlist = deploy_allowlist()
    active = {m.name for m in active_modules(REGISTRY, granted, settings, allowlist)}
    return [
        {
            "name": spec.name,
            "active": spec.name in active,
            "enabled": settings.get(spec.name, spec.default_enabled),
            "required_scopes": list(spec.required_scopes),
            "missing_scopes": sorted(set(spec.required_scopes) - set(granted)),
            "available": allowlist is None or spec.name in allowlist,
            # Whether the Members page may offer this as a grant.
            "delegable": bool(getattr(spec, "delegable", False)),
            "nav": [{"label": n.label, "path": n.path} for n in spec.nav],
        }
        for spec in REGISTRY
    ]


@dashboard_bp.route("/dashboard/api/modules/<name>", methods=["POST"])
@_admin_required
@dashboard_bp.doc(operationId="updateModule", tags=["Workspace"], security=[{"sessionCookie": [], "csrfHeader": []}])
@api_errors(dashboard_bp, conflict=schemas.ModuleScopeError)
@dashboard_bp.arguments(schemas.ModuleInput, error_status_code=400)
@dashboard_bp.response(200, schemas.ModuleUpdated)
def api_set_module(data, name: str):
    """Enable or disable one module for this workspace.

    Enabling a module whose scopes are not granted returns 409 rather than
    silently doing nothing, so the dashboard can offer a re-authorise link
    instead of a toggle that appears to work.
    """
    from src.modules import REGISTRY  # noqa: PLC0415

    team_id = session["team_id"]
    spec = next((s for s in REGISTRY if s.name == name), None)
    if spec is None:
        return jsonify({"error": "There is no feature with that name."}), 404
    enabled = bool(data.get("enabled"))
    if enabled and not db.has_scopes(team_id, spec.required_scopes):
        return jsonify(
            {
                "error": "Morgenruf needs more Slack permissions for this. Re-authorise the app, then try again.",
                "required": list(spec.required_scopes),
                "reauthorise_url": "/install",
            }
        ), 409
    db.set_module_enabled(team_id, name, enabled)
    if not enabled and spec.on_disable is not None:
        try:
            spec.on_disable(team_id)
        except Exception:
            logger.exception("module %s could not wind down for %s", name, team_id)

    from src.core.analytics import capture  # noqa: PLC0415

    capture("module_enabled" if enabled else "module_disabled", team_id, module=name)
    return {"module": name, "enabled": enabled}
