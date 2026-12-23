"""
SP-2859 the assistant API (api/assistant.py, assistant_auth.py): the owner's AI assistant reads a day, the
activities, the sync state, the plan changes, the season and a week — the same numbers as the pages, nothing
changed by reading — and with the other key answers a held change or adds / edits a race. The keys open these
paths only. Synthetic data; COROS is never called.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from backend import assistant_auth as AA
from backend.api import assistant as AS
from backend.api import plan_auto as AUTO_API
from backend.api import plan_sessions as API
from backend.db.models import AssistantKey, AssistantLog, PlanChangeLog
from backend.engine import plan_auto as PA
from backend.sync import coros_workouts as CW
from backend.tests import test_debug_integration as DI
from backend.tests import test_login_sp58 as LOGIN
from backend.tests.test_coros_workouts import run
from backend.tests.test_debug_integration import DAY, _keys
from backend.tests.test_login_sp58 import OWNER_EMAIL, browser, csrf, sign_in, sign_up
from backend.tests.test_plan_auto import Box, Push
from backend.tests.test_plan_risk_sp2858 import by_key, plan, risky_db

A = "/api/assistant"
KEYS = "/api/v1/settings/assistant-keys"
OWN_TABLES = ("assistant_keys", "assistant_log")

client = DI.client                                                              # fixture: a real app on FIT files
env, started, app, c = LOGIN.env, LOGIN.started, LOGIN.app, LOGIN.c             # fixtures: sign-in mode


@pytest.fixture(autouse=True)
def _limits():
    AA.reset_limits()
    AS._PAST.clear()
    yield
    AA.reset_limits()


def h(tok: str) -> dict:
    return {"X-TRC-Assistant-Token": tok}


def keys(cl, headers=None) -> tuple[str, str]:
    """(read key, write key), made as the settings page does."""
    out = []
    for k in ("read", "write"):
        r = cl.post(f"{KEYS}/{k}", headers=headers or {})
        assert r.status_code == 200, r.text
        out.append(r.json()["token"])
    return out[0], out[1]


def tables(db) -> dict:
    """Every table's rows but the assistant's own two."""
    names = [r[0] for r in run(db.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))).all()]
    return {n: [tuple(r) for r in run(db.execute(text(f'SELECT * FROM "{n}" ORDER BY 1'))).all()]
            for n in names if n not in OWN_TABLES and not n.startswith("sqlite_")}


@pytest.fixture
def plan_app(monkeypatch, tmp_path):
    """The 課表 on hand-built inputs (today = Wed 2026-09-30) with 「只問有風險的」 on, and the assistant API."""
    from backend.api import plan as plan_api
    from backend.db.database import get_db
    monkeypatch.setenv("WKO5COACH_HOME", str(tmp_path))
    monkeypatch.setattr(CW, "real_today", lambda: date(2026, 9, 30))
    monkeypatch.setattr(API, "_range_extras", lambda a, b: {"activities": [], "phases": []})
    box = Box(monkeypatch, plan(), Push())
    db = run(risky_db())

    async def fake_db():
        yield db
    a = FastAPI()
    for r in (API.router, AUTO_API.router, plan_api.router, AS.router, AS.keys_router):
        a.include_router(r)
    a.dependency_overrides[get_db] = fake_db
    cl = TestClient(a, raise_server_exceptions=False)
    r, w = keys(cl)
    return SimpleNamespace(c=cl, db=db, box=box, r=h(r), w=h(w))


def held(e, **kw):
    """A saved plan, then a run whose week grows too fast: a change that waits for a yes. Its id."""
    run(PA.run(e.db))
    e.box.inp = plan(new=1, easy=120, next_quality=65, **kw)
    run(PA.run(e.db))
    return run(PA.pending(e.db)).id


# ---------------------------------------------------------------- 驗收 1: a day as on the 課表 page

def test_a_day_is_what_the_schedule_page_shows_even_before_the_page_was_opened(plan_app):
    e = plan_app
    days = ["2026-09-29", "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04", "2026-10-06", "2026-10-11"]
    before = tables(e.db)
    got = {}
    for d in days:
        r = e.c.get(f"{A}/day?date={d}", headers=e.r)
        assert r.status_code == 200, r.text
        got[d] = r.json()
    assert tables(e.db) == before and not before["plan_sessions"]             # nothing planned or saved by reading
    page = e.c.get("/api/v1/overview/plan/sessions").json()["sessions"]
    for d in days:
        want = [(s["title"], s["minutes"], s.get("distance_km") or None, s.get("climb_m") or None, s.get("target") or None)
                for s in page if s["day"] == d and s["state"] in ("active", "done")]
        assert [(x["title"], x["duration_min"], x["distance_km"], x["elevation_m"], x["target"])
                for x in got[d]["plan"]] == want, d
    assert got["2026-10-03"]["plan"] == [] and got["2026-10-04"]["plan"][0]["type"] == "long"
    assert got["2026-10-01"]["plan"][0]["type"] == "tempo" and got["2026-10-02"]["plan"][0]["type"] == "easy"
    body = got["2026-10-01"]
    assert body["format"] == 1 and body["date"] == "2026-10-01" and body["sleep"] is None and body["recovery"] is None


def test_a_shortened_and_a_moved_session_say_why_and_what_they_were(plan_app):
    e = plan_app
    run(PA.run(e.db))
    e.box.inp = plan(new=1, easy=30, quality="2026-10-03", long_min=110)
    assert run(PA.run(e.db))["status"] == "applied"
    short = e.c.get(f"{A}/day?date=2026-10-02", headers=e.r).json()["plan"][0]
    assert short["duration_min"] == 30 and "原本 45 分鐘" in short["note"]
    moved = e.c.get(f"{A}/day?date=2026-10-03", headers=e.r).json()["plan"][0]
    assert "原本排在" in moved["note"] and "10" in moved["note"]
    items = {i["title"]: i for i in e.c.get(f"{A}/changes", headers=e.r).json()["recent"][0]["items"]}
    assert items["輕鬆跑"]["reason"] and items["輕鬆跑"]["reason"] in short["note"]      # the log's own reason


def test_a_reduced_week_and_a_waiting_change_are_named_on_the_day(plan_app):
    e = plan_app
    held(e)
    wait = e.c.get(f"{A}/day?date=2026-10-02", headers=e.r).json()["plan"][0]
    assert wait["duration_min"] == 45 and "等你同意" in wait["note"]              # still as it was
    e.box.inp["weeks"][0].update(mode="recovery_week", mode_label="恢復週")
    d = e.c.get(f"{A}/day?date=2026-10-07", headers=e.r).json()
    assert "這週是恢復週" in d["plan"][0]["note"] and d["week"]["mode"] == "recovery_week"


def test_a_plan_that_cannot_be_computed_is_a_503_and_a_bad_date_a_400(plan_app, monkeypatch):
    e = plan_app

    def boom(*a):
        raise RuntimeError("secret detail")
    assert e.c.get(f"{A}/day?date=10/1", headers=e.r).status_code == 400
    monkeypatch.setattr(API, "_compute_inputs", boom)
    r = e.c.get(f"{A}/day?date=2026-10-01", headers=e.r)
    assert r.status_code == 503 and r.json()["detail"]["code"] == "NOT_READY" and "secret" not in r.text


# ---------------------------------------------------------------- 驗收 4, 6: the changes and the answers to them

def test_a_waiting_change_and_the_applied_ones_say_which_sessions_and_why(plan_app):
    e = plan_app
    pid = held(e)
    before = tables(e.db)
    b = e.c.get(f"{A}/changes", headers=e.r).json()
    assert tables(e.db) == before
    assert b["asks"] == "risky" and b["pending"]["id"] == pid and b["pending"]["status"] == "pending"
    it = b["pending"]["items"]
    assert [(i["date"], i["title"], i["minutes"], i["before"]["minutes"]) for i in it] == [("2026-10-02", "輕鬆跑", 120, 45)]
    assert it[0]["reason"] and b["pending"]["why_ask"][0]["text"]
    assert pid not in [x["id"] for x in b["recent"]] and b["recent"][0]["status"] == "applied"
    assert {i["date"] for i in b["recent"][0]["items"]} == {"2026-10-06"} and b["recent"][0]["can_undo"] is True
    assert e.c.get(f"{A}/changes?limit=1", headers=e.r).json()["recent"] == b["recent"][:1]


def _plan_now(db):
    return {(k, v["day"], v["minutes"], v["title"]) for k, v in run(by_key(db)).items()}


@pytest.mark.parametrize("action,site", [("approve", "proposal/{}/approve"), ("reject", "proposal/{}/reject")])
def test_answering_does_what_the_pages_button_does(plan_app, monkeypatch, action, site):
    e = plan_app
    pid = held(e)
    r = e.c.post(f"{A}/changes/{pid}/{action}", headers=e.w)
    assert r.status_code == 200, r.text
    mine, mine_push = _plan_now(e.db), e.box.push.calls[-1]["sessions"]
    status = run(e.db.get(PlanChangeLog, pid)).status
    # the same plan and change, answered on the site
    b2 = Box(monkeypatch, plan(), Push())
    db2 = run(risky_db())
    run(PA.run(db2))
    b2.inp = plan(new=1, easy=120, next_quality=65)
    run(PA.run(db2))
    p2 = run(PA.pending(db2)).id
    res = run(getattr(AUTO_API, action)(p2, db=db2))
    assert _plan_now(db2) == mine and res["status"] == r.json()["status"]
    assert run(db2.get(PlanChangeLog, p2)).status == status
    assert [(s["day"], s["minutes"]) for s in b2.push.calls[-1]["sessions"]] == [(s["day"], s["minutes"]) for s in mine_push]
    assert ((("2026-09-28", "easy1"), "2026-10-02", 120, "輕鬆跑") in mine) is (action == "approve")
    assert e.c.get(f"{A}/changes", headers=e.r).json()["pending"] is None
    row = run(AA.log_rows(e.db))[0]
    assert (row["action"], row["ref"], row["status"]) == (action, str(pid), 200) and row["detail"]["summary"]


def test_undo_puts_the_plan_back_and_an_unknown_change_is_refused(plan_app):
    e = plan_app
    run(PA.run(e.db))
    was = _plan_now(e.db)
    e.box.inp = plan(new=1, easy=50)
    run(PA.run(e.db))
    last = e.c.get(f"{A}/changes", headers=e.r).json()["recent"][0]
    assert last["can_undo"] and _plan_now(e.db) != was
    r = e.c.post(f"{A}/changes/{last['id']}/undo", headers=e.w)
    assert r.status_code == 200, r.text
    assert _plan_now(e.db) == was
    for act in ("approve", "reject", "undo"):
        r = e.c.post(f"{A}/changes/9999/{act}", headers=e.w)
        assert 400 <= r.status_code < 500, (act, r.text)
    assert [x["status"] for x in run(AA.log_rows(e.db))][:3] != [200] * 3


# ---------------------------------------------------------------- 驗收 7: races

def _site_events(e):
    return {x["name"]: x for x in e.c.get("/api/v1/plan").json()["events"]}


@pytest.fixture
def replans(monkeypatch):
    out = []
    monkeypatch.setattr(PA, "after_settings", lambda: out.append(1))
    return out


def test_adding_and_moving_a_race_saves_it_and_replans(plan_app, replans, monkeypatch):
    from backend.api import plan as plan_api
    monkeypatch.setattr(plan_api, "_notify", lambda *a, **k: None)
    e = plan_app
    run(PA.run(e.db))
    assert (run(PA.settings(e.db))["state"] or {}).get("stamp")
    r = e.c.post(f"{A}/events", headers=e.w, json={"name": "合成越野賽", "date": "2027-01-10", "priority": "A",
                                                   "distance_km": 50, "climbing_m": 2500})
    assert r.status_code == 200, r.text
    ev = r.json()["event"]
    assert r.json()["replan"] == "started" and replans == [1]
    assert not (run(PA.settings(e.db))["state"] or {}).get("stamp")          # the run looks again without a new activity
    on = _site_events(e)["合成越野賽"]
    assert (on["id"], on["date"], on["distance_km"], on["climbing_m"], on["priority"]) == (ev["id"], "2027-01-10", 50, 2500, "A")
    r = e.c.patch(f"{A}/events/{ev['id']}", headers=e.w, json={"date": "2027-01-17", "priority": "B"})
    assert r.status_code == 200 and replans == [1, 1]
    on = _site_events(e)["合成越野賽"]
    assert (on["date"], on["priority"], on["distance_km"], on["climbing_m"]) == ("2027-01-17", "B", 50, 2500)
    row = run(AA.log_rows(e.db))[0]
    assert row["action"] == "event_edit" and row["detail"]["before"] == {"date": "2027-01-10", "priority": "A"}
    # the same race sent twice is not two races
    again = {"name": "合成越野賽", "date": "2027-01-17", "priority": "A"}
    assert e.c.post(f"{A}/events", headers=e.w, json=again).status_code == 409 and len(_site_events(e)) == 1


def test_editing_keeps_what_the_site_knows_and_a_race_is_never_deleted(plan_app, replans, monkeypatch):
    from backend.api import plan as plan_api
    monkeypatch.setattr(plan_api, "_notify", lambda *a, **k: None)
    e = plan_app
    full = {"name": "站上的比賽", "date": "2027-02-07", "kind": "race", "priority": "A", "distance_km": 42.0,
            "climbing_m": 1800, "est_hours": 7.5, "cutoff_hours": 10, "note": "帶頭燈", "poles": True,
            "trail_pct": 70, "heat": "cool", "result": "完賽"}
    ev = e.c.put("/api/v1/plan/events", json=full).json()["event"]
    trip = e.c.put("/api/v1/plan/events", json={
        "name": "兩天行程", "date": "2027-03-06", "kind": "baiyue", "days": 2, "priority": "B",
        "day_plan": [{"km": 10, "gain_m": 1000}, {"km": 12, "gain_m": 300}]}).json()["event"]
    was = _site_events(e)
    assert e.c.patch(f"{A}/events/{ev['id']}", headers=e.w, json={"climbing_m": 2000}).status_code == 200
    now = _site_events(e)

    def rest(x):
        return {k: v for k, v in x.items() if k not in ("climbing_m", "climb_per_km")}

    assert rest(now["站上的比賽"]) == rest(was["站上的比賽"]) and was["站上的比賽"]["poles"] is True
    assert now["站上的比賽"]["climbing_m"] == 2000
    r = e.c.patch(f"{A}/events/{trip['id']}", headers=e.w, json={"distance_km": 30})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "MULTI_DAY"
    assert e.c.patch(f"{A}/events/{trip['id']}", headers=e.w, json={"date": "2027-03-13"}).status_code == 200
    assert _site_events(e)["兩天行程"]["day_plan"] == trip["day_plan"]
    before = _site_events(e)
    n = len(replans)
    r = e.c.delete(f"{A}/events/{ev['id']}", headers=e.w)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "DELETE_NOT_ALLOWED"
    for bad in ({}, {"note": "x"}, {"priority": "S"}, {"date": "下週"}, {"distance_km": -1}):
        assert e.c.patch(f"{A}/events/{ev['id']}", headers=e.w, json=bad).status_code == 400, bad
    assert e.c.patch(f"{A}/events/nope", headers=e.w, json={"name": "x"}).status_code == 404
    assert e.c.post(f"{A}/events", headers=e.w, json={"name": "沒說重要程度", "date": "2027-01-01"}).status_code == 400
    assert _site_events(e) == before and len(replans) == n
    assert ("event_delete", 403) in [(x["action"], x["status"]) for x in run(AA.log_rows(e.db))]


# ---------------------------------------------------------------- 驗收 8: what a key opens

READS = ("/day?date=2026-10-01", "/activities", "/sync", "/changes", "/season", "/week?start=2026-09-28")
WRITES = (("POST", "/changes/1/approve"), ("POST", "/changes/1/reject"), ("POST", "/changes/1/undo"),
          ("POST", "/events"), ("PATCH", "/events/x"), ("DELETE", "/events/x"))


def test_each_key_does_its_own_part_only(plan_app):
    e = plan_app
    before = tables(e.db)
    for m, p in WRITES:
        r = e.c.request(m, A + p, headers=e.r, json={"name": "x", "date": "2027-01-01", "priority": "A"})
        assert r.status_code == 403 and r.json()["detail"]["code"] == "SCOPE", (m, p, r.text)
    for p in READS:
        r = e.c.get(A + p, headers=e.w)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "SCOPE", p
    assert tables(e.db) == before and run(AA.log_rows(e.db)) == []


def test_no_key_a_wrong_one_a_revoked_one_and_a_replaced_one_get_nothing(plan_app):
    e = plan_app
    assert e.c.get(f"{A}/changes").status_code == 401
    assert e.c.get(f"{A}/changes?token={e.r['X-TRC-Assistant-Token']}").status_code == 401
    assert e.c.get(f"{A}/changes", headers=h("trcar_" + "x" * 43)).status_code == 401
    old = e.r["X-TRC-Assistant-Token"]
    assert e.c.get(f"{A}/changes", headers={"Authorization": f"Bearer {old}"}).status_code == 200
    # behind the site's password proxy: its Authorization, the key in the other header
    assert e.c.get(f"{A}/changes", headers={"Authorization": "Basic eDp5", **e.r}).status_code == 200
    new = e.c.post(f"{KEYS}/read").json()["token"]
    assert e.c.get(f"{A}/changes", headers=h(old)).json()["detail"]["code"] == "TOKEN_REVOKED"
    assert e.c.get(f"{A}/changes", headers=h(new)).status_code == 200
    r = e.c.delete(f"{KEYS}/read").json()
    assert r["revoked"] == 1 and r["keys"]["read"] is None and r["keys"]["write"]      # the other one stays
    assert e.c.get(f"{A}/changes", headers=h(new)).status_code == 401
    rows = run(e.db.execute(select(AssistantKey))).scalars().all()
    assert len(rows) == 3 and not [x for x in rows if new in (x.token_hash, x.prefix) or len(x.token_hash) != 64]
    assert new not in json.dumps(e.c.get(KEYS).json())


def test_an_ip_that_keeps_failing_and_a_key_that_asks_too_often_are_held_off(plan_app, monkeypatch):
    from backend.security import ratelimit as RL
    monkeypatch.setattr(RL, "clock", lambda: 1000.0)                            # no refill however slow the machine is
    e = plan_app
    got = [e.c.get(f"{A}/changes", headers=h("trcar_" + "x" * 43)).status_code for _i in range(12)]
    assert got[:10] == [401] * 10 and got[-1] == 429
    assert e.c.get(f"{A}/changes", headers=e.r).status_code == 200              # the good key still works from there
    got = [e.c.get(f"{A}/changes", headers=e.r).status_code for _i in range(62)]
    assert got[-1] == 429 and e.c.get(f"{A}/changes", headers=e.w).status_code == 403


def _routes(a):
    stack, out = list(a.routes), set()
    while stack:
        r = stack.pop(0)
        sub = getattr(r, "original_router", None)
        if sub is not None:
            stack.extend(sub.routes)
            continue
        for m in (getattr(r, "methods", None) or {"GET"}) - {"HEAD", "OPTIONS"}:
            out.add((m, re.sub(r"\{[^}]+\}", "x", getattr(r, "path", "") or "/")))
    return sorted(out)


def test_a_key_opens_no_other_path_of_the_app(client):
    r, w = keys(client)
    rest = [(m, p) for m, p in _routes(client.app) if not p.startswith(A + "/")]
    assert len(rest) > 400 and ("DELETE", "/api/v1/plan/events/x") in rest
    for m, p in rest:
        for hd in (h(r), {"Authorization": f"Bearer {w}"}):
            x = client.request(m, p, headers=hd)
            assert x.status_code == 403 and x.json() == {"detail": {"code": "ASSISTANT_KEY_ONLY"}}, (m, p)
    assert client.get("/api/v1/plan").status_code == 200                         # the site itself: as before


def test_the_demo_has_no_assistant(monkeypatch):
    from backend.main import build_app
    assert not [p for _m, p in _routes(build_app(demo=True)) if p.startswith((A, KEYS))]
    mine = {(m, p) for m, p in _routes(build_app(demo=False)) if p.startswith(A)}
    assert mine == {("GET", A + p.split("?")[0]) for p in READS} | {(m, A + p.replace("/1/", "/x/")) for m, p in WRITES}


# ---------------------------------------------------------------- 驗收 9: the owner only (sign-in mode)

def test_only_the_owner_makes_a_key_and_it_opens_the_owners_data(app, c):
    sign_up(c, "g-alice", "alice@example.com")
    ah = {"X-TRC-CSRF": csrf(c)}
    assert c.get(KEYS).status_code == 403                                        # 設定頁: the block stays hidden
    for k in ("read", "write"):
        assert c.post(f"{KEYS}/{k}", headers=ah).status_code == 403
        assert c.delete(f"{KEYS}/{k}", headers=ah).status_code == 403
    o = browser(app)
    sign_in(o, "g-owner", OWNER_EMAIL)
    r, w = keys(o, {"X-TRC-CSRF": csrf(o)})
    assert c.put("/api/v1/plan/events", json={"name": "別人的比賽", "date": "2027-01-01"}, headers=ah).status_code == 200
    bot = browser(app)                                                          # no cookie, no CSRF header
    x = bot.post(f"{A}/events", headers=h(w), json={"name": "站主的比賽", "date": "2027-02-01", "priority": "C"})
    assert x.status_code == 200, x.text

    def names(cl):
        return [e["name"] for e in cl.get("/api/v1/plan").json()["events"]]

    assert names(o) == ["站主的比賽"] and names(c) == ["別人的比賽"]
    assert bot.get(f"{A}/changes", headers=h(r)).status_code == 200
    assert bot.get(f"{A}/changes", headers={"Authorization": f"Bearer {r}"}).status_code == 200
    # a session is no key — not even the owner's —, and a key is no session, with or without one
    assert o.get(f"{A}/changes").status_code == 401 and c.get(f"{A}/changes").status_code == 401
    for cl in (bot, o):
        for p in ("/api/v1/plan", "/api/v1/session", KEYS, "/api/v1/app/workouts", "/api/v1/debug/sync"):
            assert cl.get(p, headers=h(r)).status_code == 403, p
    assert bot.post(f"{A}/events", headers=h(r), json={"name": "x", "date": "2027-02-02", "priority": "C"}).status_code == 403
    assert o.delete(f"{KEYS}/read", headers={"X-TRC-CSRF": csrf(o)}).json()["revoked"] == 1
    assert bot.get(f"{A}/changes", headers=h(r)).status_code == 401
    assert bot.patch(f"{A}/events/nope", headers=h(w), json={"name": "x"}).status_code == 404      # the other key: still on
    assert o.post(f"{KEYS}/read").status_code == 403                             # no CSRF header


# ---------------------------------------------------------------- 驗收 2, 3, 5, 10, 12: on a real Dataset

def _get(cl, tok, path):
    r = cl.get(A + path, headers=h(tok))
    assert r.status_code == 200, (path, r.text[:500])
    return r.json()


@pytest.fixture
def logins(monkeypatch):
    """The live login check replaced: {source: verdict}."""
    from backend.sync import session_check
    out = {}

    async def check(db, src, athlete_id=1):
        return out.get(src, session_check.OK)
    monkeypatch.setattr(session_check, "check", check)
    return out


def test_activities_are_the_lists_rows_newest_first(client):
    r, _w = keys(client)
    page = client.get("/api/v1/app/workouts").json()
    got = _get(client, r, "/activities?days=30")["activities"]
    assert len(got) == len(page) == 4
    assert [g["start"][:19] for g in got] == [p["start"][:19] for p in page]
    assert [g["date"] for g in got] == sorted((g["date"] for g in got), reverse=True) and got[0]["date"] == DAY.isoformat()
    for g, p in zip(got, page):
        assert g["distance_km"] == round(p["distance"], 2) and g["duration_min"] == round(p["duration"] / 60)
        assert g["elevation_m"] == (None if p["climbing"] is None else round(p["climbing"]))
        assert g["avg_hr"] and g["title"] and g["type"] in ("easy", "long", "tempo", "interval")
    assert _get(client, r, "/activities?days=4")["activities"] == got[:1]
    assert client.get(f"{A}/activities?days=0", headers=h(r)).status_code == 400


def test_an_expired_login_a_failed_run_and_no_login_are_told_apart(client, logins):
    from backend.db.database import db_path
    from backend.sync import session_check
    import sqlite3
    r, _w = keys(client)
    assert client.put("/api/v1/sync/settings", json={"primary_source": "coros", "coros_enabled": True}).status_code == 200

    def page():
        return client.get("/api/v1/auth/session-alerts").json()

    ok = _get(client, r, "/sync")
    assert (ok["login"], ok["problem"], ok["problem_text"], ok["expired"]) == ("ok", None, None, [])
    assert ok["last_activity"]["date"] == DAY.isoformat()
    logins["coros"] = session_check.EXPIRED
    got = _get(client, r, "/sync")
    assert got["login"] == "expired" and got["problem"] == page()["sync"]["problem"] == "expired"
    assert got["problem_text"] == "COROS 登入已過期，要到設定頁重新登入"
    assert [x["name"] for x in got["expired"]] == ["COROS"] and got["last_activity"]["date"] == DAY.isoformat()
    # the last run failed (as the runner stores it), the login is fine
    con = sqlite3.connect(db_path())
    con.execute("INSERT INTO user_settings (user_id, key, value_json, updated_at) VALUES (1, 'sync.coros.last_result', ?, ?)",
                (json.dumps({"at": "2026-12-01T00:00:00Z", "status": "failed", "error": "HTTP 500", "errors": 2}), "2026-12-01 00:00:00"))
    con.commit()
    con.close()
    logins["coros"] = session_check.OK
    got = _get(client, r, "/sync")
    assert got["problem"] == page()["sync"]["problem"] == "failed" and got["problem_text"] == "上次從 COROS 同步失敗"
    logins["coros"] = session_check.LOGGED_OUT
    got = _get(client, r, "/sync")
    assert got["problem"] == page()["sync"]["problem"] == "logged_out" and got["expired"] == []


def test_what_is_not_on_the_watch_is_listed_with_its_reason(plan_app, monkeypatch):
    from backend.sync import primary, session_check
    e = plan_app
    run(primary.current(e.db))                                                   # settled at startup on a real site
    run(e.db.commit())

    async def check(db, src, athlete_id=1):
        return session_check.OK
    monkeypatch.setattr(session_check, "check", check)
    monkeypatch.setattr(AS, "_dataset", lambda: SimpleNamespace(workouts=[]))
    e.c.get("/api/v1/overview/plan/sessions")                                    # planned, never pushed
    before = tables(e.db)
    p = _get(e.c, e.r["X-TRC-Assistant-Token"], "/sync")["push"]
    assert tables(e.db) == before
    assert [(x["date"], x["status"]) for x in p["not_on_watch"]] == \
           [(d, "not_pushed") for d in ("2026-10-01", "2026-10-02", "2026-10-04", "2026-10-06")]
    assert (p["from"], p["to"]) == ("2026-09-30", "2026-10-06")


def _race(cl, days: int, **kw):
    d = (dt.date.today() + dt.timedelta(days=days)).isoformat()
    r = cl.put("/api/v1/plan/events", json={"name": "合成賽事", "date": d, "priority": "A", "kind": "race",
                                            "distance_km": 30, "climbing_m": 1200, **kw})
    assert r.status_code == 200, r.text
    return r.json()["event"]


def test_the_season_is_the_sites_phase_races_and_readiness(client):
    r, _w = keys(client)
    a = _race(client, 60, est_hours=5)
    b = _race(client, 20, name="練習賽", priority="C")
    _race(client, -30, name="比完的")
    got = _get(client, r, "/season")
    st = client.get("/api/v1/overview/status").json()
    assert got["phase"] == {k: st["phase"].get(k) for k in ("kind", "label", "goal", "start", "end", "why")}
    assert [(x["id"], x["name"], x["days_to"]) for x in got["events"]] == [(b["id"], "練習賽", 20), (a["id"], "合成賽事", 60)]
    page = client.get("/api/v1/overview/feasibility").json()
    race = next(x for x in page["races"] if x["event_id"] == a["id"])
    mine = got["events"][1]
    assert mine["feasibility"]["level"] == race["level"] and mine["feasibility"]["label"] == race["label"]
    assert mine["readiness_text"] == page["ready_line"]["text"]


def _monday(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=d.weekday())


def test_a_week_is_the_overviews_numbers(client, logins):
    r, _w = keys(client)
    _race(client, 60)
    mon = _monday(DAY)
    sun = mon + dt.timedelta(days=6)
    got = _get(client, r, f"/week?start={mon.isoformat()}")
    assert got["meta"]["schema_version"] == 1 and "error" not in got
    page = client.get(f"/api/v1/overview/summary?unit=week&anchor={mon.isoformat()}&n=5").json()["current"]
    for k in ("sessions", "days", "moving_s", "distance_km", "climbing_m", "tss"):
        assert got["week"][k] == pytest.approx(page[k]), k
    for k in ("moving_s", "distance_km", "climbing_m", "tss", "sessions"):
        if got["typical"] is not None and got["typical"][k] is not None:
            assert got["typical"][k] == pytest.approx(page["typical"][k]), k
    end = min(sun, dt.date.today())
    pmc = client.get(f"/api/v1/overview/pmc?begin={(mon - dt.timedelta(days=1)).isoformat()}&end={end.isoformat()}").json()["series"]
    for k in ("date", "ctl", "atl", "tsb"):
        assert got["load"]["before"][k] == pytest.approx(pmc[0][k]) if k != "date" else got["load"]["before"][k] == pmc[0][k]
        assert got["load"]["end"][k] == pytest.approx(pmc[-1][k]) if k != "date" else got["load"]["end"][k] == pmc[-1][k]
    if sun >= dt.date.today():
        st = client.get("/api/v1/overview/status").json()
        assert [(x["id"], x["level"], x["judgment"]) for x in got["rules"]] == \
               [(x["id"], x["level"], x["verdict"] or None) for x in st["indicators"]]
    assert got["rules"] and {"id", "title", "level", "value", "judgment", "why", "action", "source", "over"} <= set(got["rules"][0])
    assert got["next_race"]["name"] == "合成賽事" and got["next_race"]["days_to"] == 60
    assert [d["date"] for d in got["days"]] == [(mon + dt.timedelta(days=n)).isoformat() for n in range(7)]
    done = [x for d in got["days"] for x in d["unmatched_activities"]] + \
           [s["activity"] for d in got["days"] for s in d["sessions"] if s["activity"]]
    assert len(done) == got["week"]["sessions"] and all(set(x) == {"date", "moving_s", "tss", "category"} for x in done)
    assert set(got["plan"]) == {"stored", "auto"} and set(got["plan"]["auto"]) == {"log", "pending"}
    assert set(got["sync"]["state"]) == {"coros_last_sync_at", "tp_last_sync_at"}


def test_a_week_with_nothing_in_it_is_empty_not_zero(client, logins):
    r, _w = keys(client)
    mon = _monday(DAY - dt.timedelta(days=70))                                   # before the first activity
    got = _get(client, r, f"/week?start={mon.isoformat()}")
    assert got["week"]["sessions"] == 0
    assert [got["week"][k] for k in ("moving_s", "distance_km", "climbing_m", "tss")] == [None] * 4
    assert got["typical"] is None and got["load"] is None and got["next_race"] is None
    assert got["health"] == [] and got["blackouts"] == []
    assert client.get(f"{A}/week?start={(mon + dt.timedelta(days=1)).isoformat()}", headers=h(r)).status_code == 400
    assert client.get(f"{A}/week?start={_monday(dt.date.today() + dt.timedelta(days=7)).isoformat()}",
                      headers=h(r)).status_code == 400


def test_injuries_pain_and_days_off_of_the_week(client, logins, monkeypatch):
    from backend.engine import blackouts as BL
    from backend.engine import injuries as INJ
    r, _w = keys(client)
    mon = _monday(DAY)

    def iso(n):
        return (mon + dt.timedelta(days=n)).isoformat()

    monkeypatch.setattr(INJ, "load_events", lambda *a, **k: [
        {"id": 1, "onset_date": iso(-10), "resolved_date": None, "area": "knee", "side": "left", "status": "active"},
        {"id": 2, "onset_date": iso(-40), "resolved_date": iso(-20), "area": "knee", "side": None, "status": "resolved"}])
    monkeypatch.setattr(BL, "load", lambda *a, **k: [
        SimpleNamespace(start=iso(2), end=iso(3), label="出差", kind="off"),
        SimpleNamespace(start=iso(4), end=iso(4), label="", kind="rest"),
        SimpleNamespace(start=iso(20), end=iso(21), label="以後", kind="off")])
    got = AS._health(mon, dt.date.today())
    assert [(x["kind"], x["from"], x["to"]) for x in got] == [("injury", iso(-10), None)] and got[0]["area"]
    assert AS._week_numbers(mon)["blackouts"] == [{"start": iso(2), "end": iso(3), "label": "出差"}]


def test_reading_changes_nothing_and_no_answer_has_gps_or_credentials(client, logins):
    from backend.db.database import db_path
    from backend.engine import debug_view as DV
    from backend.tests.test_debug_integration import _tables
    r, w = keys(client)
    _race(client, 60)
    client.get("/api/v1/overview/plan/sessions")

    def skip(t):
        return {k: v for k, v in t.items() if k not in OWN_TABLES}

    before = skip(_tables(db_path()))
    plan_before = client.get("/api/v1/plan").json()["events"]
    mon = _monday(DAY).isoformat()
    answers = [_get(client, r, p) for p in (f"/day?date={DAY.isoformat()}", "/day", "/activities?days=60", "/sync",
                                            "/changes", "/season", f"/week?start={mon}")]
    assert skip(_tables(db_path())) == before and client.get("/api/v1/plan").json()["events"] == plan_before
    for a in answers:
        ks = _keys(a, set())
        assert not {"lat", "lon", "latitude", "longitude", "file", "gps", "email", "account", "username"} & ks
        assert not [k for k in ks if DV.secret_key(k)], ks
        t = json.dumps(a, ensure_ascii=False)
        assert not re.search(r"25\.03\d|121\.56|@|trca[rw]_|gps_run", t), t[:300]
        assert a["format"] == 1


# ---------------------------------------------------------------- what 「太多」 means in the rules

@pytest.mark.parametrize("ind,phase,over", [
    ({"id": "fitness", "level": "bad", "value": 6, "extra": {"ramp_week": 6}}, "base", True),
    ({"id": "fitness", "level": "watch", "value": -3, "extra": {"ramp_week": -3}}, "base", False),    # losing fitness
    ({"id": "form", "level": "bad", "value": -35}, "base", True),
    ({"id": "form", "level": "watch", "value": 28}, "base", False),                                   # too rested
    ({"id": "volume", "level": "watch", "extra": {"step": 0.5}}, "base", True),
    ({"id": "volume", "level": "watch", "extra": {"step": 0.5, "step_exempt": True}}, "base", False),
    ({"id": "volume", "level": "watch", "extra": {"step": -0.4}}, "base", False),
    ({"id": "volume", "level": "good", "extra": {"step": 0.5}}, "base", False),
    ({"id": "easy", "level": "bad"}, "base", False),
])
def test_over_is_only_too_much_or_too_tired(ind, phase, over):
    assert AS._over(ind, phase) is over


def test_the_log_keeps_the_newest_rows(plan_app, monkeypatch):
    e = plan_app
    monkeypatch.setattr(AA, "LOG_KEEP", 5)
    ctx = AA.Ctx(key_id=1, kind="write", prefix="trcaw_abcd")
    for i in range(9):
        run(AA.record(e.db, ctx, "undo", i, {}, 200))
    assert [x.ref for x in run(e.db.execute(select(AssistantLog).order_by(AssistantLog.id))).scalars()] == list("45678")
