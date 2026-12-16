"""Signing out ends every session the person holds, not only this browser's.

Dashboard sessions are signed cookies, so a copied cookie kept working after
its owner signed out. A security report asked for exactly this: the owner of
a hijacked session must be able to lock the other copy out.
"""

from __future__ import annotations

import time

import src.core.dashboard as dashboard

from tests.browser_fixtures import create_test_app


def _fake_revocations(monkeypatch):
    revoked: dict[tuple[str, str], int] = {}
    monkeypatch.setattr(
        dashboard.db, "session_member_active", lambda team, user, issued_at=0: issued_at >= revoked.get((team, user), 0)
    )
    monkeypatch.setattr(dashboard.db, "revoke_sessions", lambda team, user, at: revoked.__setitem__((team, user), at))
    return revoked


def _clock(monkeypatch, start=1_000_000):
    now = [start]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


def test_signing_out_in_one_browser_ends_the_other(monkeypatch):
    app = create_test_app(monkeypatch)
    _fake_revocations(monkeypatch)
    now = _clock(monkeypatch)
    a, b = app.test_client(), app.test_client()
    csrf = a.post("/__test__/session?role=member").json["csrf_token"]
    b.post("/__test__/session?role=member")
    assert a.get("/dashboard/api/me").status_code == 200
    assert b.get("/dashboard/api/me").status_code == 200

    now[0] += 5
    assert a.post("/dashboard/api/logout", headers={"X-CSRF-Token": csrf}).status_code == 200

    now[0] += dashboard._ACTIVE_CHECK_SECONDS
    assert b.get("/dashboard/api/me").status_code == 401


def test_signing_in_again_after_signing_out_works(monkeypatch):
    app = create_test_app(monkeypatch)
    _fake_revocations(monkeypatch)
    now = _clock(monkeypatch)
    client = app.test_client()
    client.post("/__test__/session?role=member")
    client.get("/dashboard/api/me")
    client.get("/dashboard/logout")

    now[0] += 1
    client.post("/__test__/session?role=member")
    assert client.get("/dashboard/api/me").status_code == 200


def test_a_session_ends_thirty_days_after_sign_in_even_if_used_daily(monkeypatch):
    app = create_test_app(monkeypatch)
    _fake_revocations(monkeypatch)
    now = _clock(monkeypatch)
    client = app.test_client()
    client.post("/__test__/session?role=member")
    for _ in range(30):
        assert client.get("/dashboard/api/me").status_code == 200
        now[0] += 24 * 3600
    now[0] += 3600
    assert client.get("/dashboard/api/me").status_code == 401


def test_a_cookie_from_before_stamping_is_refused_after_sign_out(monkeypatch):
    """Cookies issued before this change carry no issued_at; a sign out still ends them."""
    app = create_test_app(monkeypatch)
    revoked = _fake_revocations(monkeypatch)
    _clock(monkeypatch)
    client = app.test_client()
    client.post("/__test__/session?role=member")
    with client.session_transaction() as s:
        s.pop("issued_at")
    revoked[("T_BROWSER", "U_MEMBER")] = 1
    assert client.get("/dashboard/api/me").status_code == 401


def test_an_unstamped_cookie_cannot_pick_up_a_stamp_while_the_check_is_cached(monkeypatch):
    app = create_test_app(monkeypatch)
    revoked = _fake_revocations(monkeypatch)
    now = _clock(monkeypatch)
    client = app.test_client()
    client.post("/__test__/session?role=member")
    with client.session_transaction() as s:
        s.pop("issued_at")
        s["active_checked_at"] = now[0]
    revoked[("T_BROWSER", "U_MEMBER")] = now[0]
    now[0] += 10
    assert client.get("/dashboard/api/me").status_code == 200  # cached, not checked yet
    now[0] += dashboard._ACTIVE_CHECK_SECONDS
    assert client.get("/dashboard/api/me").status_code == 401
