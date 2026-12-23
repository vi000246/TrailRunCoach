"""
The assistant API (SP-2859, docs/assistant-api.md; keys: backend/assistant_auth.py): what the owner's own AI
assistant reads and may press. The owner's app only, never mounted in the demo.

  read key (GET; nothing is written, no re-plan, no sync started):
    /api/assistant/day?date=            the sessions of a day as the 課表 page shows them, each with why it was changed
    /api/assistant/activities?days=     what was done, newest first
    /api/assistant/sync                 last good sync, an expired login, the last activity, sessions not on the watch
    /api/assistant/changes?limit=       the change waiting for a yes and the last automatic ones
    /api/assistant/season               the phase, the races ahead, how ready
    /api/assistant/week?start=          one week: totals, load, status rules, race, health + its sessions day by day
  write key:
    POST  /api/assistant/changes/{id}/approve | reject | undo     as the page's buttons (api/plan_auto.py)
    POST  /api/assistant/events          add a one-day race;  PATCH /api/assistant/events/{id}  name, date,
                                         distance, climb, priority. DELETE is refused (403): only on the site
  settings page (the owner's web session): /api/v1/settings/assistant-keys

The numbers come from the functions the pages call; nothing is computed another way here. A number that is not
there is null, never 0. No GPS, no credential, no account data (debug_view.scrub on every answer). Every call
that reaches a write endpoint is a row in assistant_log.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import math
import threading
from dataclasses import asdict
from typing import Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Path as Path_, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from backend import assistant_auth as AA
from backend import tenancy
from backend.api.debug import same_origin
from backend.db.database import get_db
from backend.engine import debug_view as DV
from backend.i18n import UserError, _

log = logging.getLogger("backend.api.assistant")

FORMAT = 1
MAX_DAYS = 90                       # /activities
LOG_BACK_DAYS = 28                  # /week: the change log from this many days before the week
TYPICAL_WEEKS = 4
REDUCED_MODES = ("taper", "event", "recovery", "recovery_week", "rebuild", "reentry", "transition")


class AssistantRoute(APIRoute):
    """A bad parameter → 400 BAD_REQUEST; anything unexpected → logged, a JSON 500 without its message."""

    def get_route_handler(self):
        inner = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await inner(request)
            except (HTTPException, UserError):
                raise
            except RequestValidationError as e:
                errs = [{"loc": list(x.get("loc") or ()), "msg": str(x.get("msg") or "")} for x in e.errors()]
                return JSONResponse({"detail": {"code": "BAD_REQUEST", "errors": errs}}, status_code=400)
            except Exception:               # noqa: BLE001
                log.exception("assistant API: %s failed", request.url.path)
                return JSONResponse({"detail": {"code": "INTERNAL"}}, status_code=500)
        return handler


router = APIRouter(prefix="/api/assistant", tags=["assistant"], include_in_schema=False, route_class=AssistantRoute)
keys_router = APIRouter(prefix="/api/v1/settings/assistant-keys", tags=["settings"], include_in_schema=False)


# ---------------------------------------------------------------------------- helpers

def _dataset():
    from backend.api.overview import _dataset as ds
    return ds()


def _answer(body: dict) -> Response:
    """`format` + body as plain JSON in the request's language, without GPS or anything credential-like."""
    from backend.engine import stored_text as ST
    from backend.i18n import DEFAULT_LOCALE, current_locale
    if current_locale() != DEFAULT_LOCALE:
        body = ST.shown_tree(body)
    out = DV.scrub(DV.jsonable({"format": FORMAT, **body}))
    return Response(json.dumps(out, ensure_ascii=False).encode("utf-8"), media_type="application/json",
                    headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"})


def _bad(message: str, code: str = "BAD_REQUEST", status: int = 400) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message})


def _not_ready(e: Exception) -> HTTPException:
    log.warning("assistant API: not ready (%s)", type(e).__name__, exc_info=True)
    return HTTPException(503, {"code": "NOT_READY", "message": _("資料還在整理，請稍後再試")},
                         headers={"Retry-After": "10"})


def _day(v: Optional[str], name: str) -> Optional[dt.date]:
    from backend.api.debug import parse_day
    try:
        return parse_day(v, name)
    except ValueError as e:
        raise _bad(str(e))


def _num(v, digits: Optional[int] = None) -> Optional[float]:
    """A number, None when there is none (NaN and inf too)."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    if digits is None:
        return f
    f = round(f, digits)
    return int(f) if digits == 0 else f


def _some(v, digits: Optional[int] = None) -> Optional[float]:
    """_num, with 0 as 「none given」: a planned distance / time / climb of 0."""
    return _num(v, digits) or None


# ---------------------------------------------------------------------------- the plan as the page shows it

async def _plan_base(db: AsyncSession) -> dict:
    """debug.plan_base with a page load's first-visit reconcile applied too (plan_sessions._ensure: a new
    week, last week's sessions still open): what the 課表 page would show now. In memory; nothing is saved."""
    from backend.api import plan_sessions as PSA
    from backend.engine import plan_auto as PA
    from backend.engine import plan_store as PS
    inp = await PSA._inputs(db)
    stored = await PS.load(db)
    rows = stored
    ws = inp["cur"]["week"]["start"]
    first = not await PS.initialized(db, ws)
    if first or await PS.has_leftovers(db, ws):
        cfg = await PA.settings(db)
        old, i2 = copy.deepcopy(stored), copy.deepcopy(inp)
        if PA.hold_mode(cfg) == "risky":
            rows = PA.risky_plan(old, i2, cfg)[0]
        elif first or await PA.pending(db) is None:
            rows = PS.reconcile_with_adapt(old, i2)[0]
    matched, changes = PS.match_only(rows, inp)
    return {"inp": inp, "stored": rows, "matched": matched, "match_changes": changes, "today": PSA._today(inp)}


def _type(s: dict, th: Optional[dict]) -> str:
    """The session's type in the assistant's words. easy | long | tempo | interval | hill | strength | race |
    heat (被動熱適應)."""
    from backend.engine import workout_templates as WTPL
    kind = s.get("kind")
    if kind == "quality":
        fam = WTPL.session_family(s, th) or {}
        return "tempo" if fam.get("id") == "aerobic" else "interval"
    if kind == "test":
        return "tempo" if s.get("protocol") and "aet" in str(s["protocol"]) else "interval"
    return {"hike": "hill", "heat_passive": "heat"}.get(kind, kind or "easy")


def _week_of(inp: dict, day: str) -> Optional[dict]:
    """The generator's week `day` is in: {start, mode, mode_label, why}."""
    from backend.engine import reconcile as R
    ws = R.monday_of(day)
    cur = inp.get("cur") or {}
    if (cur.get("week") or {}).get("start") == ws:
        return {"start": ws, "mode": cur.get("mode"), "mode_label": cur.get("mode_label"), "why": cur.get("why")}
    return next(({k: w.get(k) for k in ("start", "mode", "mode_label", "why")}
                 for w in inp.get("weeks") or [] if w.get("start") == ws), None)


def _before_text(diff: list) -> list[str]:
    """What an automatic change replaced: the day, the time or the session."""
    was = {d["key"]: d.get("before") for d in diff or ()}
    out = []
    if was.get("day"):
        out.append(_("原本排在 {day}", day=was["day"]))
    if _some(was.get("minutes")):
        out.append(_("原本 {n} 分鐘", n=_num(was["minutes"], 0)))
    if was.get("title"):
        out.append(_("原本是「{title}」", title=was["title"]))
    return out


def _note(s: dict, mark: dict, week: Optional[dict], waiting: bool) -> Optional[str]:
    """Why the session is the way it is: the automatic change's reason and what it was before (the page's ↻),
    the session's own note, a week that is reduced on purpose, a change that waits for a yes."""
    parts = []
    if mark.get("state") == "auto" and mark.get("rule") != "cp":
        parts += [mark.get("reason") or "", *_before_text(mark.get("diff"))]
    if s.get("note"):
        parts.append(s["note"])
    if week and week.get("mode") in REDUCED_MODES and week.get("mode_label"):
        parts.append(_("這週是{mode}", mode=week["mode_label"]))
    if waiting:
        parts.append(_("這堂有改動在等你同意"))
    return "；".join(dict.fromkeys(p for p in parts if p)) or None


def _waiting_uids(entry: Optional[dict]) -> set:
    return {i.get("uid") for i in (entry or {}).get("items") or [] if isinstance(i, dict) and i.get("uid")}


async def _synced_at(db: AsyncSession) -> Optional[dt.datetime]:
    """The last good sync of the 資料來源 (read as stored: primary.current would write an old value back)."""
    from backend.settings.repository import SettingsRepository
    from backend.sync import primary as P, runner
    return await runner.last_sync_at(db, P.folder(await SettingsRepository(db).get(P.SETTING_KEY)))


@router.get("/day")
async def day(date: Optional[str] = None, ctx: AA.Ctx = Depends(AA.need(AA.READ)), db: AsyncSession = Depends(get_db)):
    from backend.api import debug as DBG
    from backend.engine import compliance as C
    from backend.engine import plan_auto as PA
    from backend.engine import plan_marks as PMK
    d = _day(date, "date")
    try:
        base = await _plan_base(db)
        d = d or dt.date.fromisoformat(base["today"])
        pv = await DBG.plan_view(db, d, d, base)
    except Exception as e:                  # noqa: BLE001 — the plan's inputs could not be computed
        raise _not_ready(e)
    D, inp, today = d.isoformat(), base["inp"], base["today"]
    ss = [s for s in pv["sessions"] if s.get("day") == D and s.get("kind") != PA.NOTICE_KIND]
    marks = await PMK.load_safe(db, base["matched"], today)
    pend = await PA.pending(db)
    waiting = _waiting_uids(PA.entry_dict(pend) if pend is not None else None)
    week = _week_of(inp, D)
    plan = [{"uid": s["uid"], "title": s.get("title"), "type": _type(s, inp.get("thresholds")),
             "distance_km": _some(s.get("distance_km"), 1), "duration_min": _some(s.get("minutes"), 0),
             "elevation_m": _some(s.get("climb_m"), 0), "target": s.get("target") or None,
             "note": _note(s, PMK.of(marks, s["uid"]), week, s["uid"] in waiting),
             "state": s.get("state"), "status": C.status_of(s, s.get("compliance"), today)} for s in ss]
    return _answer({"date": D, "plan": plan, "sleep": None, "recovery": None, "week": week,
                    "synced_at": await _synced_at(db)})


# ---------------------------------------------------------------------------- activities

_ACT_TYPE = {"easy": "easy", "long": "long", "hard_long": "long", "test_cp": "interval", "test_aet": "tempo",
             "strength": "strength"}


def _activity_type(session: dict, category: str) -> str:
    typ = session.get("type")
    if typ == "quality":
        return "tempo" if session.get("stimulus") == "z3" else "interval"
    return _ACT_TYPE.get(typ) or category


def _activities(days: int) -> list[dict]:
    from backend.engine import activity_tags as AT
    from backend.engine import overview as O
    ds = _dataset()
    today = O.day_to_date(ds.today)
    tags = AT.load()
    out = []
    for w in sorted(O.workouts_between(ds, today - dt.timedelta(days=days - 1), today + dt.timedelta(days=1)),
                    key=lambda w: w.entry.start, reverse=True):
        m, cat = w.metrics, O.category(w)
        ses = O.session_of(ds, w) if cat in O.FOOT else {}
        name = AT.name_of(AT.find(tags, w.entry.start, getattr(w.entry, "file", None))) if tags else None
        avg = ds.averages(w) if hasattr(ds, "averages") else {}
        sec = _some(m.get("duration")) or _some(O.moving_s(w))
        out.append({"date": O.wdate(w).isoformat(), "start": w.entry.start,
                    "title": name or ses.get("type_label") or _(O.CATEGORIES[cat][0]),
                    "type": _activity_type(ses, cat), "category": cat,
                    "distance_km": _some(m.get("distance"), 2), "duration_min": _some(None if sec is None else sec / 60, 0),
                    "elevation_m": _num(m.get("climbing"), 0), "avg_hr": _some((avg or {}).get("avg_hr"), 0)})
    return out


@router.get("/activities")
async def activities(days: int = Query(14, ge=1, le=MAX_DAYS), ctx: AA.Ctx = Depends(AA.need(AA.READ))):
    try:
        rows = await run_in_threadpool(_activities, days)
    except Exception as e:                  # noqa: BLE001 — no dataset yet
        raise _not_ready(e)
    return _answer({"activities": rows})


# ---------------------------------------------------------------------------- sync

def _problem_text(problem: Optional[str], name: str) -> Optional[str]:
    if problem == "expired":
        return _("{name} 登入已過期，要到設定頁重新登入", name=name)
    if problem == "logged_out":
        return _("{name} 沒有登入，沒辦法同步", name=name)
    if problem == "failed":
        return _("上次從 {name} 同步失敗", name=name)
    return None


async def _not_on_watch(db: AsyncSession, base: dict) -> dict:
    """The sessions of the push window the watch does not have as they are now: failed | not_pushed |
    outdated (the 課表 page's push marks). A session that cannot be pushed is not one of them."""
    from backend.api import plan_sessions as PSA
    from backend.engine import plan_auto as PA
    from backend.engine import plan_marks as PMK
    from backend.engine import plan_store as PS
    from backend.sync import workout_targets as WT
    cfg = await PA.settings(db)
    prov = await WT.active(db)
    rows = await prov.all_rows(db)
    today, end = base["today"], PMK.window_end(base["today"], cfg.get("push_days"))
    prefs = PS.load_prefs_safe()
    out = []
    for s in sorted(base["matched"], key=lambda s: (s.get("day") or "", s["uid"])):
        if s["state"] != "active" or not s.get("day") or not today <= s["day"] <= end:
            continue
        v = PSA._view(s, base["inp"], rows, today, prov, None, prefs).get("coros") or {}
        if v.get("status") in ("failed", "not_pushed", "outdated"):
            out.append({"date": s["day"], "title": s.get("title"), "status": v["status"],
                        "reason": v.get("error") or v.get("reason") or None})
    return {"provider": prov.id, "provider_label": prov.label, "auto_push": bool(cfg.get("enabled") and cfg.get("push")),
            "from": today, "to": end, "not_on_watch": out}


def _last_activity() -> Optional[dict]:
    from backend.engine import overview as O
    ds = _dataset()
    w = max(ds.workouts, key=lambda w: w.entry.start, default=None)
    return None if w is None else {"date": O.wdate(w).isoformat(), "start": w.entry.start,
                                   "category": O.category(w)}


@router.get("/sync")
async def sync(ctx: AA.Ctx = Depends(AA.need(AA.READ)), db: AsyncSession = Depends(get_db)):
    """The banner's own check (auth.session_alerts: at most one live login check per 5 minutes)."""
    from backend.api import auth as AUTH
    al = await AUTH.session_alerts(db=db)
    s = al["sync"]
    out = {"source": s["source"], "source_name": s["name"], "enabled": s["enabled"], "login": s["login"],
           "problem": s["problem"], "problem_text": _problem_text(s["problem"], s["name"]),
           "expired": [{"name": x["name"], "needs": x["needs"], "message": x["message"]} for x in al["expired"]],
           "last_ok_at": s["last_ok_at"], "last_run": s["last_run"]}
    try:
        out["last_activity"] = await run_in_threadpool(_last_activity)
    except Exception as e:                  # noqa: BLE001 — the sync state still answers
        log.warning("assistant API: no last activity (%s)", type(e).__name__)
        out["last_activity"] = None
    try:
        out["push"] = await _not_on_watch(db, await _plan_base(db))
    except Exception as e:                  # noqa: BLE001
        log.warning("assistant API: no push state (%s)", type(e).__name__)
        out["push"] = None
    return _answer(out)


# ---------------------------------------------------------------------------- plan changes

_BEFORE = ("day", "title", "minutes", "target", "distance_km", "climb_m", "kind")


def _change(e: dict) -> dict:
    """A change-log row for the assistant: which sessions, what they were, why."""
    items = [{"uid": i.get("uid"), "action": i.get("action"), "date": i.get("day"), "title": i.get("title"),
              "minutes": _some(i.get("minutes"), 0), "reason": i.get("reason") or None,
              "before": {k: v for k, v in (i.get("before") or {}).items() if k in _BEFORE} or None}
             for i in e.get("items") or [] if isinstance(i, dict)]
    return {"id": e["id"], "at": e["at"], "status": e["status"], "summary": e["summary"],
            "why_ask": [{"text": b.get("text"), "date": b.get("day"), "uid": b.get("uid")}
                        for b in e.get("big") or [] if isinstance(b, dict)],
            "items": items, "can_undo": e["can_undo"], "push": (e.get("push") or {}).get("status")}


@router.get("/changes")
async def changes(limit: int = Query(10, ge=1, le=50), ctx: AA.Ctx = Depends(AA.need(AA.READ)),
                  db: AsyncSession = Depends(get_db)):
    from backend.engine import plan_auto as PA
    cfg = await PA.settings(db)
    p = await PA.pending(db)
    rows = [e for e in await PA.entries(db, limit + 1) if e["status"] != "pending"][:limit]
    return _answer({"auto": bool(cfg["enabled"]), "asks": PA.hold_mode(cfg),
                    "pending": None if p is None else _change(PA.entry_dict(p)), "recent": [_change(e) for e in rows]})


# ---------------------------------------------------------------------------- season

def _event(e, today: dt.date) -> dict:
    from backend.engine import planning as P
    j = P.event_json(e, today)
    return {"id": j["id"], "name": j["name"], "date": j["date"], "end": j["end"], "days": j["days"],
            "kind": j["kind"], "kind_label": _(j["kind_label"]), "priority": j["priority"],
            "distance_km": _some(j["distance_km"]), "climbing_m": _num(j["climbing_m"]), "days_to": j["days_to"]}


def _season() -> dict:
    from backend.api import overview as OV
    from backend.engine import overview as O
    from backend.engine.planning import Plan
    ds = _dataset()
    today = O.day_to_date(ds.today)
    ph = OV._status(ds, today).to_dict()["phase"]
    f = OV.feasibility()
    ready = {r["event_id"]: r for r in f.get("races") or []}
    line = f.get("ready_line") or None
    events = []
    for e in sorted((e for e in Plan.load().events if e.end >= today), key=lambda e: e.start):
        r = ready.get(e.id) or {}
        rd = r.get("readiness") or {}
        events.append({**_event(e, today),
                       "feasibility": None if not r.get("level") else
                       {"level": r["level"], "label": r.get("label"), "advice": (r.get("suggestions") or [None])[0]},
                       "readiness": None if not rd.get("level") else
                       {"level": rd["level"], "label": rd.get("label"), "checks": [c.get("text") for c in rd.get("checks") or []]},
                       "readiness_text": line["text"] if line and line.get("race_id") == e.id else None})
    return {"today": today.isoformat(),
            "phase": None if ph is None else {k: ph.get(k) for k in ("kind", "label", "goal", "start", "end", "why")},
            "events": events}


@router.get("/season")
async def season(ctx: AA.Ctx = Depends(AA.need(AA.READ))):
    try:
        body = await run_in_threadpool(_season)
    except Exception as e:                  # noqa: BLE001 — no dataset yet
        raise _not_ready(e)
    return _answer(body)


# ---------------------------------------------------------------------------- one week

_PAST: dict = {}                    # overview._status_key of a past day -> the status dict (newest last)
_PAST_MAX = 8
_PAST_LOCK = threading.Lock()


def _status_on(ds, day_: dt.date, today: dt.date) -> dict:
    """The status page's dict as of `day_` (a past day kept here: overview's cache holds today's)."""
    from backend import jobs
    from backend.api import overview as OV
    from backend.engine.status import Status
    if day_ >= today:
        return OV.history_mask(OV._status(ds, today).to_dict(), ds)
    key, prefs = OV._status_key(ds, day_)
    with _PAST_LOCK:
        hit = _PAST.get(key)
    if hit is None:
        hit = jobs.call(lambda: Status(ds, today=day_, prefs=prefs).compute().to_dict(), cls="single",
                        priority="user", label="assistant week status")
        with _PAST_LOCK:
            _PAST[key] = hit
            while len(_PAST) > _PAST_MAX:
                _PAST.pop(next(iter(_PAST)))
    return OV.history_mask(hit, ds)


def _over(i: dict, phase: Optional[str]) -> bool:
    """The rule says too much or too tired (not: too little, resting): the load rising past its line, a
    negative balance, running time over the line that says stop."""
    from backend.engine import load_guard as LG
    if i.get("level") not in ("watch", "bad"):
        return False
    x, v = i.get("extra") or {}, _num(i.get("value"))
    if i["id"] == "fitness":
        return x.get("ramp_level") in (LG.WATCH, LG.BLOCK) or (_num(x.get("ramp_week")) or 0) > 1
    if i["id"] == "form":
        return v is not None and v <= 0
    if i["id"] == "volume":
        if phase in ("recovery", "transition"):
            return True
        if phase == "taper":
            return i.get("verdict") == _("減得不夠")
        return not x.get("step_exempt") and (_num(x.get("step")) or 0) > LG.STEP_HOLD
    return False


def _rules(st: dict, start: dt.date) -> list[dict]:
    kind = (st.get("phase") or {}).get("kind")
    out = []
    for i in st.get("indicators") or []:
        r = {"id": i["id"], "title": i["title"], "level": i["level"], "value": i.get("text") or None,
             "judgment": i.get("verdict") or None, "why": i.get("why") or None, "action": i.get("action") or None,
             "source": i.get("source") or None, "over": _over(i, kind)}
        if i["id"] == "volume":             # its 「上週」, read on this week's Sunday, is the week before this one
            r["about_week"] = (start - dt.timedelta(days=7)).isoformat()
        out.append(r)
    return out


_TOTALS = {"moving_s": lambda O, w: O.moving_s(w), "distance_km": lambda O, w: w.metrics.get("distance"),
           "climbing_m": lambda O, w: w.metrics.get("climbing"), "tss": lambda O, w: w.metrics.get("tss")}


def _known(ws: list, totals: Optional[dict], keys) -> Optional[dict]:
    """`totals` with a sum no activity has a number for as None instead of 0."""
    from backend.engine import overview as O
    if totals is None:
        return None
    has = {k: any(_num(f(O, w)) is not None for w in ws) for k, f in _TOTALS.items()}
    return {k: totals.get(k) if has.get(k, True) else None for k in keys}


def _health(monday: dt.date, today: dt.date) -> list[dict]:
    """Injuries, illnesses and marked pain from that Monday to today."""
    from backend.engine import activity_tags as AT
    from backend.engine import injuries as INJ
    out = []
    for e in INJ.load_events():
        a = INJ._d(e.get("onset_date"))
        if a is None or a > today or INJ.end_of(e, today) < monday:
            continue
        ill = INJ.is_illness(e)
        out.append({"kind": "illness" if ill else "injury", "from": a.isoformat(),
                    "to": None if INJ.is_open(e) else (e.get("resolved_date") or None),
                    "area": None if ill else INJ.full_label(e.get("area"), e.get("side")) or None,
                    "label": INJ.event_label(e)})
    for m in INJ.pain_marks(AT.load()):
        if monday.isoformat() <= m["date"] <= today.isoformat():
            out.append({"kind": "pain", "from": m["date"], "to": m["date"],
                        "area": INJ.area_label(m.get("area")) or None, "label": None})
    return sorted(out, key=lambda x: x["from"])


def _week_numbers(start: dt.date) -> dict:
    from backend import coach_board as CB
    from backend.api import backfill as BF
    from backend.engine import blackouts as BL
    from backend.engine import overview as O
    ds = _dataset()
    today = O.day_to_date(ds.today)
    end = start + dt.timedelta(days=6)
    if start > today:
        raise _bad(_("這一週還沒開始"))
    asof = min(end, today)
    waiting = BF.pending(ds, None) if BF.coverage(ds) is not None else None      # a first import's back-fill
    cur = O.summary(ds, "week", start, TYPICAL_WEEKS + 1)["current"]
    ws = O.workouts_between(ds, start, end + dt.timedelta(days=1))
    before = O.workouts_between(ds, start - dt.timedelta(days=7 * TYPICAL_WEEKS), start)
    keys = ("moving_s", "distance_km", "climbing_m", "tss")
    load = None
    if waiting is None and any(d <= O.date_to_day(asof) for d in O.daily_tss(ds)):
        rows = O.pmc(ds, start - dt.timedelta(days=1), asof)["series"]
        pick = lambda r: {k: r.get(k) for k in ("date", "ctl", "atl", "tsb")}      # noqa: E731
        load = {"before": pick(rows[0]), "end": pick(rows[-1])}
    st = _status_on(ds, asof, today)
    ph = st.get("phase")
    race = CB.next_race(today)
    lo, hi = start.isoformat(), end.isoformat()
    return {
        "week": {"start": lo, "end": hi, "sessions": cur["sessions"], "days": cur["days"], **_known(ws, cur, keys)},
        "typical": None if not before or waiting is not None else _known(before, cur.get("typical"), (*keys, "sessions")),
        "load": load, "rules": _rules(st, start),
        "phase": None if ph is None else {k: ph.get(k) for k in ("label", "goal", "start", "end")},
        "next_race": None if race is None else
        {**{k: race[k] for k in ("name", "date", "priority")}, "distance_km": _some(race["distance_km"]),
         "climbing_m": _num(race["climbing_m"]), "days_to": (dt.date.fromisoformat(race["date"]) - today).days},
        "health": _health(start, today),
        "blackouts": [{"start": b.start, "end": b.end, "label": b.label or None} for b in BL.load()
                      if b.kind != "rest" and b.start <= hi and b.end >= lo]}


_ACT = ("date", "moving_s", "tss", "category")


def _day_row(r: dict) -> dict:
    a, vs = r.get("activity"), r.get("vs")
    return {**{k: r.get(k) for k in ("uid", "day", "kind", "title")}, "minutes": _some(r.get("minutes")),
            "distance_km": _some(r.get("distance_km")), "climb_m": _some(r.get("climb_m")),
            "target": r.get("target") or None, "state": r.get("state"), "status": r.get("status"),
            "activity": {k: a.get(k) for k in _ACT} if isinstance(a, dict) else None,
            "vs": {k: vs.get(k) for k in ("actual", "grade")} if isinstance(vs, dict) else None}


async def _week_plan(db: AsyncSession, start: dt.date) -> dict:
    """The week's sessions with the activity each was done by (/debug/day's rows, seven days) and the plan of
    that week and the next (/debug/plan's), from one reading of the plan."""
    from backend.api import debug as DBG
    from backend.engine import adapt as A
    base = await _plan_base(db)
    end, end2 = start + dt.timedelta(days=6), start + dt.timedelta(days=13)
    pv = await DBG.plan_view(db, start, end, base)
    days = []
    for n in range(7):
        d = (start + dt.timedelta(days=n)).isoformat()
        pr = DBG._pairing(pv, d, d)
        days.append({"date": d, "sessions": [_day_row(r) for r in pr["sessions"]],
                     "unmatched_activities": [{k: x.get(k) for k in _ACT} for x in pr["unmatched_activities"]]})
    lo, hi = start.isoformat(), end2.isoformat()
    ss = [{**{k: s.get(k) for k in ("uid", "day", "kind", "title")}, "minutes": _some(s.get("minutes")),
           "distance_km": _some(s.get("distance_km")), "climb_m": _some(s.get("climb_m")),
           "target": s.get("target") or None, "state": s["state"], "deleted": s["state"] in ("deleted", "superseded"),
           "overhard": A.note_kind(s.get("note")) if s["state"] == "done" else None}
          for s in sorted(base["matched"], key=lambda s: (s.get("day") or "", s["uid"])) if lo <= (s.get("day") or "") <= hi]
    return {"days": days, "plan": {"stored": {"sessions": ss}, "auto": await _auto_log(db, start)}}


async def _auto_log(db: AsyncSession, start: dt.date) -> dict:
    from backend.db.models import PlanChangeLog as T
    since = dt.datetime.combine(start - dt.timedelta(days=LOG_BACK_DAYS), dt.time.min)
    rows = (await db.execute(select(T.id, T.created_at, T.status).where(T.created_at >= since)
                             .order_by(T.id.desc()).limit(500))).all()
    row = lambda r: {"id": r[0], "at": r[1].isoformat() + "Z" if r[1] else None, "status": r[2]}      # noqa: E731
    pend = (await db.execute(select(T.id, T.created_at, T.status).where(T.status == "pending")
                             .order_by(T.id.desc()).limit(1))).first()
    return {"log": [row(r) for r in rows], "pending": None if pend is None else row(pend)}


async def _week_sync(db: AsyncSession) -> dict:
    """/debug/sync's `state` times and `failures`."""
    from backend.db.current import current_athlete_id
    from backend.db.models import SyncState
    from backend.settings.repository import SettingsRepository
    r = (await db.execute(select(SyncState.coros_last_sync_at, SyncState.last_sync_at)
                          .where(SyncState.athlete_id == current_athlete_id()))).first()
    repo = SettingsRepository(db)
    fails = []
    for src in ("coros", "trainingpeaks"):
        x = await repo.get(f"sync.{src}.last_result") or {}
        n = x.get("errors")
        n = len(n) if isinstance(n, list) else int(n) if isinstance(n, (int, float)) else 0
        if n or x.get("error"):
            fails.append({"source": src, "at": x.get("at"), "error": x.get("error"), "error_count": n})
    return {"state": {"coros_last_sync_at": r[0] if r else None, "tp_last_sync_at": r[1] if r else None},
            "failures": fails, "last_ok_at": await _synced_at(db)}


@router.get("/week")
async def week(start: Optional[str] = None, ctx: AA.Ctx = Depends(AA.need(AA.READ)), db: AsyncSession = Depends(get_db)):
    d = _day(start, "start")
    if d is None or d.weekday() != 0:
        raise _bad(_("start 要是週一的日期（YYYY-MM-DD）"))
    try:
        body = await run_in_threadpool(_week_numbers, d)
    except HTTPException:
        raise
    except Exception as e:                  # noqa: BLE001 — no dataset yet
        raise _not_ready(e)
    try:
        body.update(await _week_plan(db, d))
    except Exception as e:                  # noqa: BLE001 — the totals still answer, the error says why no plan
        log.warning("assistant API: no plan for the week (%s)", type(e).__name__, exc_info=True)
        body.update(days=None, plan=None, error=type(e).__name__)
    return _answer({"meta": {"schema_version": 1}, **body, "sync": await _week_sync(db)})


# ---------------------------------------------------------------------------- writes

async def _logged(db: AsyncSession, ctx: AA.Ctx, action: str, ref, detail: dict, fn):
    """Run `fn()` and log it, whatever came of it."""
    try:
        out = await fn()
    except Exception as e:                  # noqa: BLE001 — logged, then answered as it is
        await db.rollback()
        status = e.status_code if isinstance(e, HTTPException) else e.status if isinstance(e, UserError) else 500
        await AA.record(db, ctx, action, ref, detail, status)
        raise
    await AA.record(db, ctx, action, out.get("id", ref) if isinstance(out, dict) else ref, detail, 200)
    return out


async def _press(db: AsyncSession, ctx: AA.Ctx, action: str, entry_id: int, call) -> Response:
    from backend.db.models import PlanChangeLog
    r = await db.get(PlanChangeLog, entry_id)
    detail = {"summary": (r.summary or "")[:300]} if r is not None else {}

    async def go():
        return {"id": entry_id, "res": await call(entry_id, db=db)}
    res = (await _logged(db, ctx, action, entry_id, detail, go))["res"] or {}
    push = res.get("push")
    return _answer({"id": entry_id, "action": action, "status": res.get("status"),
                    "push": push.get("status") if isinstance(push, dict) else push})


@router.post("/changes/{entry_id}/approve")
async def approve(entry_id: int = Path_(ge=1, le=2 ** 62), ctx: AA.Ctx = Depends(AA.need(AA.WRITE)),
                  db: AsyncSession = Depends(get_db)):
    from backend.api import plan_auto as PAA
    return await _press(db, ctx, "approve", entry_id, PAA.approve)


@router.post("/changes/{entry_id}/reject")
async def reject(entry_id: int = Path_(ge=1, le=2 ** 62), ctx: AA.Ctx = Depends(AA.need(AA.WRITE)),
                 db: AsyncSession = Depends(get_db)):
    from backend.api import plan_auto as PAA
    return await _press(db, ctx, "reject", entry_id, PAA.reject)


@router.post("/changes/{entry_id}/undo")
async def undo(entry_id: int = Path_(ge=1, le=2 ** 62), ctx: AA.Ctx = Depends(AA.need(AA.WRITE)),
               db: AsyncSession = Depends(get_db)):
    from backend.api import plan_auto as PAA
    return await _press(db, ctx, "undo", entry_id, PAA.undo)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class EventNew(_Strict):
    """A one-day race. `priority` has no default: an A race re-plans the season, so the caller says it."""
    name: str = Field(min_length=1, max_length=100)
    date: dt.date
    priority: Literal["A", "B", "C"]
    kind: Literal["race", "road", "baiyue", "other"] = "race"
    distance_km: Optional[float] = Field(None, gt=0, le=1000)
    climbing_m: Optional[float] = Field(None, ge=0, le=30000)


class EventEdit(_Strict):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    date: Optional[dt.date] = None
    priority: Optional[Literal["A", "B", "C"]] = None
    distance_km: Optional[float] = Field(None, gt=0, le=1000)
    climbing_m: Optional[float] = Field(None, ge=0, le=30000)


EVENT_FIELDS = ("name", "date", "priority", "distance_km", "climbing_m")


def _events() -> list:
    from backend.engine.planning import Plan
    return list(Plan.load().events)


def _save_event(data: dict) -> dict:
    from backend.api import plan as PLA
    return PLA.put_event(PLA.EventIn(**data))["event"]


async def _replan(db: AsyncSession) -> str:
    """The plan follows the changed race now, not after the next activity: "started" (in the background; a
    risky change still waits for a yes), "auto_off" while 自動調整課表 is off (the site's 重算課表 does it)."""
    from backend.engine import plan_auto as PA
    if not (await PA.settings(db))["enabled"]:
        return "auto_off"
    await PA.forget_stamp(db)
    PA.after_settings()
    return "started"


async def _event_answer(db: AsyncSession, ev: dict) -> Response:
    from backend.engine.localtime import today_local
    e = next(x for x in await run_in_threadpool(_events) if x.id == ev["id"])
    return _answer({"event": _event(e, today_local()), "replan": await _replan(db)})


@router.post("/events")
async def add_event(body: EventNew = Body(...), ctx: AA.Ctx = Depends(AA.need(AA.WRITE)),
                    db: AsyncSession = Depends(get_db)):
    data = {**body.model_dump(), "date": body.date.isoformat()}

    async def go():
        for e in await run_in_threadpool(_events):
            if e.name.strip() == body.name and e.date[:10] == data["date"]:      # the same call sent twice
                raise HTTPException(409, {"code": "EXISTS", "id": e.id, "message": _("已經有這場賽事了")})
        return await run_in_threadpool(_save_event, data)
    return await _event_answer(db, await _logged(db, ctx, "event_add", None, {"after": data}, go))


@router.patch("/events/{eid}")
async def edit_event(eid: str = Path_(max_length=80), body: EventEdit = Body(...),
                     ctx: AA.Ctx = Depends(AA.need(AA.WRITE)), db: AsyncSession = Depends(get_db)):
    change = body.model_dump(exclude_none=True)
    if "date" in change:
        change["date"] = body.date.isoformat()
    old = next((e for e in await run_in_threadpool(_events) if e.id == eid), None)
    detail = {"name": old.name if old else None, "before": {k: getattr(old, k) for k in change} if old else None,
              "after": change}

    async def go():
        if old is None:
            raise _bad(_("找不到這場賽事"), "NOT_FOUND", 404)
        if not change:
            raise _bad(_("沒有要改的欄位"))
        if old.day_plan and ("distance_km" in change or "climbing_m" in change):
            # the totals of a trip with per-day numbers are their sum (planning.upsert_event)
            raise _bad(_("多日行程的距離和爬升是每天加起來的，要到網站上改"), "MULTI_DAY")
        return await run_in_threadpool(_save_event, {**asdict(old), **change})
    return await _event_answer(db, await _logged(db, ctx, "event_edit", eid, detail, go))


@router.delete("/events/{eid}")
async def delete_event(eid: str = Path_(max_length=80), ctx: AA.Ctx = Depends(AA.need(AA.WRITE)),
                       db: AsyncSession = Depends(get_db)):
    async def go():
        raise _bad(_("賽事不能從這裡刪除，要到網站上刪"), "DELETE_NOT_ALLOWED", 403)
    return await _logged(db, ctx, "event_delete", eid, {}, go)


# ---------------------------------------------------------------------------- settings page (the web session)

def owner_only() -> None:
    if not tenancy.is_owner():
        raise HTTPException(403, {"code": "OWNER_ONLY", "message": _("只有站主可以使用 AI 助理的金鑰")})


Kind = Literal["read", "write"]


async def _state(db: AsyncSession) -> dict:
    return {"keys": await AA.live(db), "log": await AA.log_rows(db)}


@keys_router.get("", dependencies=[Depends(owner_only)])
async def keys_state(db: AsyncSession = Depends(get_db)):
    return await _state(db)


@keys_router.post("/{kind}", dependencies=[Depends(owner_only), Depends(same_origin)])
async def make_key(kind: Kind, db: AsyncSession = Depends(get_db)):
    """A new key of `kind`, shown once; the one before stops working."""
    token = await AA.create(db, kind)
    return {"token": token, **(await _state(db))}


@keys_router.delete("/{kind}", dependencies=[Depends(owner_only), Depends(same_origin)])
async def revoke_key(kind: Kind, db: AsyncSession = Depends(get_db)):
    n = await AA.revoke(db, kind)
    return {"revoked": n, **(await _state(db))}
