"""specs/001-guest-mode: try Compass with no account, then keep everything
by signing up (the guest row is converted in place)."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

import main
from .conftest import db_query_all, db_query_first


@pytest.fixture(autouse=True)
def _reset_guest_limits():
    main._guest_start_hits.clear()
    main._guest_parses_today.update({"day": None, "count": 0})
    main._last_guest_purge["at"] = None
    yield


def _guest(client, sample=False):
    data = {"sample": "1"} if sample else {}
    r = client.post("/guest/start", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/", r.text
    uid = client.get("/me.json", headers={"Accept": "application/json"}).json()["id"]
    return uid


def _user(uid):
    with Session(main.engine) as s:
        return s.get(main.User, uid)


def test_guest_start_signs_in_and_shows_banner(client):
    uid = _guest(client)
    u = _user(uid)
    assert u.is_guest and u.guest_expires_at is not None
    assert u.email.endswith("@" + main.GUEST_EMAIL_DOMAIN)
    home = client.get("/")
    assert home.status_code == 200
    assert "trying Compass as a guest" in home.text
    me = client.get("/me.json", headers={"Accept": "application/json"}).json()
    assert me["is_guest"] is True and me["free_parse_limit"] == main.GUEST_PARSE_LIMIT


def test_sample_class_has_dated_items(client):
    uid = _guest(client, sample=True)
    classes = db_query_all(select(main.Class).where(main.Class.user_id == uid))
    assert [c.code for c in classes] == ["BIO 101"]
    events = db_query_all(select(main.CalendarEvent).where(
        main.CalendarEvent.class_id == classes[0].id))
    assert len(events) == 12 and all(e.added_to_calendar for e in events)


def test_login_page_offers_guest_mode(client):
    r = client.get("/login")
    assert 'action="/guest/start"' in r.text
    assert "sample class" in r.text


def test_guest_blocked_from_account_features(client):
    _guest(client)
    r = client.get("/settings", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/signup?from_guest=1")
    r = client.post("/calendars/import", data={"name": "x", "source_url": "https://example.com/a.ics"},
                    headers={"Accept": "application/json"})
    assert r.status_code == 403 and r.json()["needs_account"] is True
    r = client.get("/calendar.ics", headers={"Accept": "application/json"})
    assert r.status_code == 403
    # The token feed hides guests too.
    token = db_query_first(select(main.User).where(main.User.is_guest == True)).calendar_token  # noqa: E712
    assert client.get(f"/calendar/{token}.ics").status_code == 404


def test_guest_gets_one_parse_then_needs_account(client, monkeypatch):
    uid = _guest(client)
    monkeypatch.setattr(main, "XAI_API_KEY", "xai-server-key")
    monkeypatch.setattr(main, "parse_syllabus_with_grok",
                        lambda text, user_key: {"events": []})
    with Session(main.engine) as s:
        cls = main.Class(user_id=uid, code="CHM 1", name="Chem")
        s.add(cls)
        s.flush()
        syl = main.Syllabus(class_id=cls.id, filename="s.pdf", raw_text="Quiz Sept 5",
                            parsed_at=datetime.now(timezone.utc))
        s.add(syl)
        s.commit()
        syl_id = syl.id
    r1 = client.post(f"/syllabus/{syl_id}/reparse", headers={"Accept": "application/json"})
    assert r1.status_code == 200, r1.text
    r2 = client.post(f"/syllabus/{syl_id}/reparse", headers={"Accept": "application/json"})
    assert r2.status_code == 403 and r2.json()["needs_account"] is True
    r3 = client.post(f"/syllabus/{syl_id}/reparse", follow_redirects=False)
    assert r3.headers["location"] == "/signup?from_guest=1&reason=parse"


def test_global_guest_parse_cap(client, monkeypatch):
    uid = _guest(client)
    monkeypatch.setattr(main, "XAI_API_KEY", "xai-server-key")
    main._guest_parses_today.update({"day": datetime.now(timezone.utc).date(),
                                     "count": main.GUEST_DAILY_PARSE_CAP})
    assert main._parse_usage(_user(uid))["free_parses_remaining"] == 0


def test_signup_converts_guest_in_place(client):
    uid = _guest(client, sample=True)
    r = client.get("/signup")
    assert "keep the classes and tasks" in r.text
    r = client.post("/signup", data={"email": "new@example.com", "password": "password1"},
                    follow_redirects=False)
    assert r.status_code == 303
    u = _user(uid)
    assert u.email == "new@example.com" and not u.is_guest and u.guest_expires_at is None
    assert db_query_all(select(main.Class).where(main.Class.user_id == uid))
    assert "trying Compass as a guest" not in client.get("/").text
    # A fresh client can log in with the new account and sees the same class.
    with TestClient(main.app) as other:
        other.post("/login", data={"email": "new@example.com", "password": "password1"})
        classes = other.get("/classes.json", headers={"Accept": "application/json"})
        assert classes.status_code == 200 and "BIO 101" in classes.text


def test_signup_rejects_guest_domain(client):
    r = client.post("/signup", data={"email": "x@" + main.GUEST_EMAIL_DOMAIN, "password": "password1"})
    assert r.status_code == 400


def test_guest_start_rate_limited_per_ip(client):
    _guest(client)
    client.post("/logout")
    r = client.post("/guest/start", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?guest=limit"


def test_expired_guest_is_purged_with_their_data(client):
    uid = _guest(client, sample=True)
    with Session(main.engine) as s:
        u = s.get(main.User, uid)
        u.guest_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        s.add(u)
        s.commit()
    assert main._purge_expired_guests(force=True) == 1
    assert _user(uid) is None
    assert not db_query_all(select(main.Class).where(main.Class.user_id == uid))
    assert not db_query_all(select(main.Tag).where(main.Tag.user_id == uid))
    assert not db_query_all(select(main.CalendarEvent).where(main.CalendarEvent.class_code == "BIO 101"))


def test_real_accounts_never_purged(auth_client):
    assert main._purge_expired_guests(force=True) == 0
    assert db_query_first(select(main.User).where(main.User.email == "test@example.com"))
