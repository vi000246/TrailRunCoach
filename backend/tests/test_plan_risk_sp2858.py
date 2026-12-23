"""
SP-2858 「只問有風險的」 (plan.auto.confirm_risky, engine/plan_risk.py): with it on, only a week that
grows by more than 20 % or a hard session touched before an A race waits for the user, and only those
sessions stay as they are; the rest of the run is saved and pushed. Off (the default): a big change
holds the whole run, as before (test_plan_auto.py). COROS is never called (Push of test_plan_auto).
"""
import asyncio
import re

import pytest

from backend.api import plan_auto as AUTO_API
from backend.api import plan_sessions as API
from backend.db.models import PlanChangeLog
from backend.engine import plan_auto as PA
from backend.engine import plan_risk as RK
from backend.engine import plan_store as PS
from backend.engine import stored_text as ST
from backend.settings.repository import SettingsRepository
from backend.tests import test_plan_auto as TPA
from backend.tests.test_coros_workouts import make_db, run
from backend.tests.test_plan_auto import Box, Push, _log, later
from backend.tests.test_plan_store import ACT_929, cur_plan, g, inputs, next_week

_pin = TPA._pin                                  # its autouse fixture: the pinned day
THIS, NEXT = "2026-09-28", "2026-10-05"


def plan(new=0, easy=45, quality="2026-10-01", quality_min=60, long="2026-10-04", long_min=120, extra=(),
         next_quality=60, next_long=130, days_to_race=None, phase=None):
    """The generated plan: this week (today = Wed 9/30) and the next; None leaves a session out.
    The planned load of a session is 0.8 × its minutes."""
    ss = [g("easy2", "easy", "輕鬆跑", 40, "2026-09-29", done=True, done_by=ACT_929),
          g("easy1", "easy", "輕鬆跑", easy, "2026-10-02"), *extra]
    if quality:
        ss.append(g("quality", "quality", "有氧間歇（巡航）3×10 分", quality_min, quality))
    if long:
        ss.append(g("long", "long", "LSD（山路）", long_min, long))
    nxt = [g("quality", "quality", "有氧間歇（巡航）3×10 分", next_quality, "2026-10-06"),
           g("easy1", "easy", "輕鬆跑", 50, "2026-10-07"),
           g("long", "long", "LSD（山路）", next_long, "2026-10-11")]
    inp = inputs(cur=cur_plan(sessions=ss), weeks=[next_week(sessions=nxt)], horizon="2026-10-11")
    inp["days_to_next_a"] = days_to_race
    if phase:
        inp["phase"] = {**inp["phase"], "kind": phase}
    return later(inp, new) if new else inp


async def risky_db(**settings):
    db = await make_db()
    for k, v in {"confirm_risky": True, **settings}.items():
        await SettingsRepository(db).set(f"plan.auto.{k}", v)
    await db.commit()
    return db


async def by_key(db):
    return {(s["week_start"], s["gen_key"]): s for s in await PS.load(db) if s["state"] == "active" and s.get("gen_key")}


async def proposal(db):
    p = await PA.pending(db)
    return None if p is None else PA.entry_dict(p)


def sent(push):
    """{(day, title): minutes} of the last push of the window."""
    return {(s["day"], s["title"]): s["minutes"] for s in push.calls[-1]["sessions"]}


# ---- 需求 1: a phase change / many changes apply on their own ----

def test_a_phase_change_with_many_sessions_applies_and_is_pushed(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=50, quality_min=55, long_min=125, next_quality=65, next_long=135, phase="specific")
        r = await PA.run(db)
        assert r["status"] == "applied" and "pending" not in r
        assert await PA.pending(db) is None and not [s for s in await PS.load(db) if s["kind"] == "notice"]
        ss = await by_key(db)
        assert ss[THIS, "easy1"]["minutes"] == 50 and ss[NEXT, "long"]["minutes"] == 135
        out = sent(b.push)
        assert out["2026-10-02", "輕鬆跑"] == 50 and out["2026-10-06", "有氧間歇（巡航）3×10 分"] == 65
        assert (await PA.settings(db))["state"]["phase"] == "specific"      # not a new phase on the next sync
        # 需求 5: the log names the new phase, and each session has its reason
        e = PA.entry_dict((await _log(db))[-1])
        assert e["summary"].startswith("換期：基礎期 → 專項期；") and {x["rule"] for x in e["big"]} == {"phase", "many"}
        fw = [i for i in e["items"] if i["action"] == "changed"]
        assert len(fw) == 5 and all(i["reason"] == "換訓練周期，重新排課" for i in fw)
    run(go())


# ---- 需求 2, 3: a week + > 20 % waits; the other sessions go ahead ----

def test_a_week_growing_too_fast_waits_and_the_next_week_is_updated(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=120, quality_min=65, next_quality=65)      # this week 212 → 276 (+30 %)
        r = await PA.run(db)
        p = await proposal(db)
        assert r["status"] == "applied" and r["pending"] == p["id"]
        assert [(x["rule"], x["week"]) for x in p["big"]] == [("tss", THIS)]
        assert {(i["day"], i["title"]) for i in p["items"]} == {("2026-10-01", "有氧間歇（巡航）3×10 分"), ("2026-10-02", "輕鬆跑")}
        assert p["summary"] == "調整 2 堂（待你確認）" and all(i["reason"] for i in p["items"])
        ss = await by_key(db)
        assert (ss[THIS, "easy1"]["minutes"], ss[THIS, "quality"]["minutes"]) == (45, 60)     # as it was
        assert ss[NEXT, "quality"]["minutes"] == 65                                           # goes ahead
        out = sent(b.push)
        assert out["2026-10-02", "輕鬆跑"] == 45 and out["2026-10-06", "有氧間歇（巡航）3×10 分"] == 65
        # the notice went to the watch too, by itself, before the window
        assert [s["kind"] for s in b.push.calls[-2]["sessions"]] == ["notice"]
    run(go())


@pytest.mark.parametrize("easy,asked", [(97, False), (99, True)])
def test_the_limit_is_20_percent(monkeypatch, easy, asked):
    # by hand: 32 (done) + 48 + 96 + 0.8 × 45 = 212; 97 min: 253.6 (+ 19.6 %), 99 min: 255.2 (+ 20.4 %)
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=easy)
        await PA.run(db)
        assert (await PA.pending(db) is not None) is asked
    run(go())


def test_a_later_week_outside_the_push_window_is_asked_about_too(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=50, next_long=200)                          # 10/11: after the 7 days pushed
        await PA.run(db)
        assert [(x["rule"], x["week"]) for x in (await proposal(db))["big"]] == [("tss", NEXT)]
        ss = await by_key(db)
        assert ss[NEXT, "long"]["minutes"] == 130 and ss[THIS, "easy1"]["minutes"] == 50
    run(go())


def test_filling_up_a_week_that_was_planned_only_in_part_is_not_an_increase(monkeypatch):
    # the plan ended with the phase on Tue 10/13: that week had one easy run. The new phase plans on
    def upto(horizon, *more, **kw):
        inp = plan(**kw)
        ws = [g("easy1", "easy", "輕鬆跑", 45, "2026-10-13"), *more]
        inp["weeks"].append({**next_week(sessions=ws), "start": "2026-10-12"})
        inp["horizon_end"] = horizon
        return inp
    b = Box(monkeypatch, upto("2026-10-13"), Push())
    long = g("long", "long", "LSD（山路）", 140, "2026-10-18")

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = upto("2026-10-18", long, new=1, phase="specific")
        assert (await PA.run(db))["status"] == "applied" and await PA.pending(db) is None
        assert (await by_key(db))["2026-10-12", "long"]["minutes"] == 140
        # planned in full now: growing by more than 20 % is asked about
        b.inp = upto("2026-10-18", {**long, "minutes": 200, "tss": 160.0}, new=2, phase="specific")
        await PA.run(db)
        assert [x["week"] for x in (await proposal(db))["big"]] == ["2026-10-12"]
    run(go())


@pytest.mark.parametrize("change,word", [
    ({"long": None}, "拿掉 10/4 LSD（山路）"),
    ({"quality": "2026-10-03", "long": "2026-10-04"}, "把 10/1 有氧間歇（巡航）3×10 分 延到 10/3"),
    ({"long_min": 100}, "減輕 10/4 LSD（山路）"),
])
def test_a_hard_session_before_an_a_race_waits_alone(monkeypatch, change, word):
    b = Box(monkeypatch, plan(days_to_race=10), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        old = await by_key(db)
        b.inp = plan(new=1, easy=50, next_quality=62, days_to_race=10, **change)
        await PA.run(db)
        p = await proposal(db)
        assert [x["rule"] for x in p["big"]] == ["race"] and word in p["big"][0]["text"], p["big"]
        assert len(p["items"]) == 1
        ss = await by_key(db)
        for k in ((THIS, "quality"), (THIS, "long")):
            assert (ss[k]["day"], ss[k]["minutes"]) == (old[k]["day"], old[k]["minutes"])
        assert ss[THIS, "easy1"]["minutes"] == 50 and ss[NEXT, "quality"]["minutes"] == 62
    run(go())


@pytest.mark.parametrize("change", [{"long_min": 110}, {"long": "2026-10-03"}, {"easy": 30}])
def test_small_or_easy_changes_before_an_a_race_are_not_asked(monkeypatch, change):
    b = Box(monkeypatch, plan(days_to_race=10), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, days_to_race=10, **change)
        assert (await PA.run(db))["status"] == "applied" and await PA.pending(db) is None
    run(go())


def test_the_same_change_far_from_a_race_is_not_asked(monkeypatch):
    b = Box(monkeypatch, plan(days_to_race=60), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, long=None, days_to_race=60)
        assert (await PA.run(db))["status"] == "applied" and await PA.pending(db) is None
        assert (THIS, "long") not in await by_key(db)
    run(go())


# ---- 需求 3: what stays never ends up next to something it can't stand beside ----

def test_a_new_session_on_the_day_of_one_that_stays_waits_with_it(monkeypatch):
    b = Box(monkeypatch, plan(days_to_race=10), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, long=None, extra=[g("easy3", "easy", "輕鬆跑", 40, "2026-10-04")], days_to_race=10)
        await PA.run(db)
        on = [s["kind"] for s in await PS.load(db) if s["day"] == "2026-10-04" and s["state"] == "active"]
        assert on == ["long"]
        assert {i["action"] for i in (await proposal(db))["items"]} == {"added", "removed"}
        await PA.approve(db, (await proposal(db))["id"])
        on = [s["kind"] for s in await PS.load(db) if s["day"] == "2026-10-04" and s["state"] == "active"]
        assert on == ["easy"]
    run(go())


def _s(uid, day, kind="easy", minutes=50, week=THIS, **kw):
    return {"uid": uid, "day": day, "kind": kind, "title": uid, "minutes": minutes, "tss": minutes * 0.8, "week_start": week,
            "state": "active", "origin": "auto", "edited": False, **kw}


def _held(stored, new, race=None):
    items = PA.diff(stored, new, [], [])
    r = RK.split(stored, new, items, "2026-09-30", "2026-10-06", race)
    held = RK.held_uids(stored, new, items, r, "2026-09-30")
    return r, held, RK.merge(stored, new, held)


def test_two_hard_sessions_never_end_up_back_to_back():
    # Friday's hard session is gone (asked); the new one on Saturday would follow the one that stays
    st = [_s("q", "2026-10-02", "quality"), _s("e", "2026-10-03"), _s("e2", "2026-10-01")]
    new = [_s("e2", "2026-10-01", minutes=45), _s("l", "2026-10-03", "long")]
    r, held, merged = _held(st, new, race=10)
    assert [x["rule"] for x in r] == ["race"] and {"q", "l"} <= held and "e2" not in held
    assert {s["uid"] for s in merged if s["kind"] in PA.HARD_LONG} == {"q"}


def test_a_week_over_the_limit_only_because_of_what_stays_is_kept_whole():
    # stored 300 min; new: the 120 min long goes, two easy runs get 60 min each (no risk by itself);
    # with the long kept the week would be 420 min (+40 %)
    st = [_s("l", "2026-10-04", "long", 120), _s("a", "2026-10-01", minutes=90), _s("b", "2026-10-02", minutes=90)]
    new = [_s("a", "2026-10-01", minutes=150), _s("b", "2026-10-02", minutes=150)]
    r, held, merged = _held(st, new, race=10)
    assert [x["rule"] for x in r] == ["race"] and held == {"l", "a", "b"}
    assert sorted(s["minutes"] for s in merged) == [90, 90, 120]


def test_a_session_and_its_replacement_are_not_both_counted():
    # the long run is replaced by an easy run on its day (asked); the other sessions grow by 7 % and go
    # ahead: long 60 kept + 97 + 97 = 254 of 240 (+ 6 %), not 254 + the easy run's 45 (+ 25 %)
    st = [_s("l", "2026-10-04", "long", 60), _s("a", "2026-10-01", minutes=90), _s("b", "2026-10-02", minutes=90)]
    new = [_s("e", "2026-10-04", minutes=45), _s("a", "2026-10-01", minutes=97), _s("b", "2026-10-02", minutes=97)]
    r, held, merged = _held(st, new, race=10)
    assert [x["rule"] for x in r] == ["race"] and held == {"l", "e"}
    assert sorted(s["minutes"] for s in merged) == [60, 97, 97]


def test_what_is_applied_never_contains_a_risky_change():
    """The invariant, over many made-up plans: the part that goes ahead has nothing left to ask about."""
    import random
    rnd = random.Random(2858)
    days = [f"2026-10-0{i}" for i in range(1, 10)]
    week = lambda d: THIS if d < NEXT else NEXT

    def rows():
        out = []
        for u in rnd.sample("abcdefgh", rnd.randint(2, 7)):
            d = rnd.choice(days)
            out.append(_s(u, d, rnd.choice(["easy", "easy", "long", "quality", "test"]), rnd.randint(20, 180), week(d)))
        return out
    n = 0
    for _i in range(400):
        st, new, race = rows(), rows(), rnd.choice([None, 5, 10, 40])
        own = {s["uid"]: s["week_start"] for s in st}
        new = [s for s in new if own.get(s["uid"], s["week_start"]) == s["week_start"]]    # a generated one keeps its week
        r, held, merged = _held(st, new, race)
        assert bool(r) == bool(held)
        left = RK.split(st, merged, PA.diff(st, merged, [], []), "2026-09-30", "2026-10-06", race)
        assert left == [], (st, new, race, left)
        # and nothing was moved or added onto the day of a session that stays
        old = {s["uid"]: s["day"] for s in st}
        kept = {s["day"] for s in merged if s["uid"] in held}
        assert not [s for s in merged if s["uid"] not in held and s["day"] in kept and old.get(s["uid"]) != s["day"]]
        n += bool(r)
    assert n > 100


# ---- 需求 4: approve / refuse ----

def test_approving_applies_and_pushes_the_waiting_sessions(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=120)
        await PA.run(db)
        p = await proposal(db)
        r = await PA.approve(db, p["id"])
        assert r["status"] == "applied" and "pending" not in r
        assert (await by_key(db))[THIS, "easy1"]["minutes"] == 120 and sent(b.push)["2026-10-02", "輕鬆跑"] == 120
        assert (await db.get(PlanChangeLog, p["id"])).status == "approved" and await PA.pending(db) is None
        assert not [s for s in await PS.load(db) if s["kind"] == "notice"]
        # approved, then undone: back to before (需求 5)
        await PA.undo(db, r["id"])
        assert (await by_key(db))[THIS, "easy1"]["minutes"] == 45 and sent(b.push)["2026-10-02", "輕鬆跑"] == 45
    run(go())


def test_approving_does_not_let_through_a_risk_it_did_not_show(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=120)
        await PA.run(db)
        p = await proposal(db)
        b.inp = plan(new=2, easy=120, next_long=220)                         # meanwhile next week grows too
        r = await PA.approve(db, p["id"])
        ss = await by_key(db)
        assert ss[THIS, "easy1"]["minutes"] == 120 and ss[NEXT, "long"]["minutes"] == 130
        q = await proposal(db)
        assert q["id"] == r["pending"] != p["id"] and [x["week"] for x in q["big"]] == [NEXT]
    run(go())


def test_a_refused_change_is_not_asked_again_but_a_bigger_one_is(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=120)
        await PA.run(db)
        await PA.reject(db, (await proposal(db))["id"])
        assert (await by_key(db))[THIS, "easy1"]["minutes"] == 45
        # the next sync: the same change, a few minutes more; the other week still moves on
        b.inp = plan(new=2, easy=124, next_quality=63)
        r = await PA.run(db)
        assert r["status"] == "applied" and await PA.pending(db) is None
        ss = await by_key(db)
        assert ss[THIS, "easy1"]["minutes"] == 45 and ss[NEXT, "quality"]["minutes"] == 63
        assert [i["title"] for i in PA.entry_dict((await _log(db))[-1])["items"] if i["action"] == "changed"] == ["有氧間歇（巡航）3×10 分"]
        b.inp = plan(new=3, easy=200, next_quality=63)
        await PA.run(db)
        assert await PA.pending(db) is not None
    run(go())


def test_refusing_a_removed_long_run_keeps_it(monkeypatch):
    b = Box(monkeypatch, plan(days_to_race=10), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, long=None, days_to_race=10)
        await PA.run(db)
        await PA.reject(db, (await proposal(db))["id"])
        for n in (2, 3):
            b.inp = plan(new=n, long=None, days_to_race=10)
            await PA.run(db)
            assert await PA.pending(db) is None and (await by_key(db))[THIS, "long"]["minutes"] == 120
    run(go())


def test_no_answer_keeps_one_question(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=120)
        await PA.run(db)
        p = await proposal(db)
        n = sum(1 for c in b.push.calls if [s["kind"] for s in c["sessions"]] == ["notice"])
        b.inp = plan(new=2, easy=118, next_quality=64)                       # another sync: about the same change
        r = await PA.run(db)
        q = await proposal(db)
        assert q["id"] == p["id"] == r["pending"] and q["items"][0]["minutes"] == 118
        assert n == sum(1 for c in b.push.calls if [s["kind"] for s in c["sessions"]] == ["notice"]) == 1
        assert len([s for s in await PS.load(db) if s["kind"] == "notice"]) == 1
        ss = await by_key(db)
        assert ss[THIS, "easy1"]["minutes"] == 45 and ss[NEXT, "quality"]["minutes"] == 64
        # the plan no longer wants it: the question goes away by itself
        b.inp = plan(new=3, easy=50, next_quality=64)
        await PA.run(db)
        assert await PA.pending(db) is None and (await db.get(PlanChangeLog, p["id"])).status == "superseded"
    run(go())


# ---- 需求 5: undo of the part that was applied ----

def test_undo_of_the_applied_part_leaves_the_question(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=120, next_quality=65)
        r = await PA.run(db)
        await PA.undo(db, r["id"])
        ss = await by_key(db)
        assert ss[NEXT, "quality"]["minutes"] == 60 and ss[NEXT, "quality"]["edited"] is True
        assert ss[THIS, "easy1"]["minutes"] == 45 and not ss[THIS, "easy1"]["edited"]
        assert (await PA.pending(db)).id == r["pending"]
    run(go())


# ---- 需求 6: everybody else ----

def test_off_by_default_and_a_big_change_holds_the_whole_run(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await make_db()
        cfg = await PA.settings(db)
        assert cfg["confirm_big"] is True and cfg["confirm_risky"] is False and PA.hold_mode(cfg) == "all"
        await PA.run(db)
        b.inp = plan(new=1, easy=120, next_quality=65, phase="specific")
        assert (await PA.run(db))["status"] == "pending"
        ss = await by_key(db)
        assert ss[THIS, "easy1"]["minutes"] == 45 and ss[NEXT, "quality"]["minutes"] == 60
        assert (await PA.settings(db))["state"]["phase"] == "base"
    run(go())


def test_never_ask_wins_over_only_risky(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db(confirm_big=False)
        await PA.run(db)
        b.inp = plan(new=1, easy=200)
        assert (await PA.run(db))["status"] == "applied" and await PA.pending(db) is None
    run(go())


def test_switching_it_on_frees_a_plan_that_was_waiting(monkeypatch):
    b = Box(monkeypatch, plan(), Push())
    started = []

    async def go():
        db = await make_db()
        monkeypatch.setattr(PA, "after_settings", lambda: started.append(1))
        await PA.run(db)
        await AUTO_API.put_settings({"confirm_risky": True}, db)
        assert not started                                                   # nothing waits: nothing to do
        await AUTO_API.put_settings({"confirm_risky": False}, db)
        b.inp = plan(new=1, easy=50, phase="specific")
        assert (await PA.run(db))["status"] == "pending"
        old = (await PA.pending(db)).id
        res = await AUTO_API.put_settings({"confirm_risky": True}, db)
        assert res["settings"]["confirm_risky"] is True and started == [1]
        assert (await PA.run(db, trigger="settings"))["status"] == "applied"  # no new activity needed
        assert (await by_key(db))[THIS, "easy1"]["minutes"] == 50
        assert (await db.get(PlanChangeLog, old)).status == "superseded" and await PA.pending(db) is None
        with pytest.raises(Exception):
            await AUTO_API.put_settings({"confirm_risky": "yes"}, db)
    run(go())


# ---- the other ways a plan is reconciled ----

def test_opening_the_page_or_pushing_by_hand_never_applies_a_waiting_or_refused_change(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=120)
        await PA.run(db)
        monkeypatch.setattr(b, "inp", plan(new=1, easy=120, next_quality=66))
        prev = await API.push_preview(scope="week", day=None, db=db)
        assert {s["minutes"] for s in prev["sessions"] if s["day"] == "2026-10-02"} == {45}
        for step in ("waiting", "refused"):
            await API.push(scope="week", day=None, db=db)
            ss = await by_key(db)
            assert ss[THIS, "easy1"]["minutes"] == 45 and ss[NEXT, "quality"]["minutes"] == 66, step
            async with API._wlock():
                new, changes = await PA.page_reconcile(db, b.inp)
            assert (await by_key(db))[THIS, "easy1"]["minutes"] == 45, step
            assert ss[THIS, "easy1"]["uid"] not in {c["uid"] for c in changes}
            if step == "waiting":
                await PA.reject(db, (await PA.pending(db)).id)
    run(go())


def test_two_runs_at_once_ask_once(monkeypatch):
    b = Box(monkeypatch, plan(), Push())

    async def go():
        db = await risky_db()
        await PA.run(db)
        b.inp = plan(new=1, easy=120)
        await asyncio.gather(PA.run(db), PA.run(db))
        assert len([x for x in await _log(db) if x.status == "pending"]) == 1
    run(go())


# ---- texts ----

def test_the_new_texts_read_in_english():
    st = [_s("LSD（山路）", "2026-10-01", "long", 120), _s("有氧間歇（巡航）3×10 分", "2026-10-02", "quality", 60)]
    new = [{**st[0], "day": "2026-10-03"}, {**st[1], "minutes": 40, "tss": 32.0}]
    texts = [x["text"] for x in RK.split(st, new, PA.diff(st, new, [], []), "2026-09-30", "2026-10-06", 10)]
    assert texts == ["A 賽前 14 天內減輕 10/2 有氧間歇（巡航）3×10 分", "A 賽前 14 天內把 10/1 LSD（山路） 延到 10/3"]
    texts += [RK.phase_text("base", "maintain"), RK.phase_text("specific", "taper"),
              RK.with_why([{"action": "changed"}], True)[0]["reason"], RK.with_why([{"action": "added"}], False)[0]["reason"]]
    assert RK.phase_text("specific", "taper") == "換期：專項期 → 減量期"
    for t in texts:
        assert not re.search(r"[㐀-鿿]", ST.shown(t, "en")), (t, ST.shown(t, "en"))
