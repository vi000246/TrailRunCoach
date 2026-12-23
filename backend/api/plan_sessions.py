"""
Stored, editable plan + COROS push (engine/plan_store.py, engine/reconcile.py,
engine/projection.py, sync/coros_workouts.py).

  GET    /api/v1/overview/plan/sessions?start=&end=   stored sessions + COROS status
  POST   /api/v1/overview/plan/sessions               add a custom session
  PATCH  /api/v1/overview/plan/sessions/{uid}         edit (day / kind / minutes / title / target / detail)
  DELETE /api/v1/overview/plan/sessions/{uid}
  POST   /api/v1/overview/plan/sessions/{uid}/revert  還原成自動 (SP-469): an edited / deleted auto session
  GET    /api/v1/overview/plan/reconcile?reset_edited= preview: added / changed / removed per day
  POST   /api/v1/overview/plan/reconcile              apply ({decisions, reset_edited})
  GET    /api/v1/overview/plan/push-coros/preview?scope=day|week|phase&day=
  POST   /api/v1/overview/plan/push-coros?scope=&day= reconcile, then push the range
  DELETE /api/v1/overview/plan/push-coros?scope=&day= remove what was pushed in the range
"""
from __future__ import annotations

from backend import tenancy as _tenancy
import asyncio
import contextvars
import datetime as dt
import functools
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from backend.i18n.pages import render_page
from fastapi import APIRouter, Body, Depends, File, HTTPException, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from backend.db.current import current_athlete_id
from backend.db.database import get_db
from backend.singleflight import SingleFlight
from backend.tenant_cache import TenantLRU
from backend.engine import plan_match as PM
from backend.engine import plan_store as PS
from backend.engine import projection as P
from backend.engine import reconcile as R
from backend.engine import workout_templates as WTPL
from backend.sync import coros_workouts as CW
from backend.sync import workout_targets as WT

router = APIRouter(prefix="/api/v1/overview/plan", tags=["overview"])

SCOPES = ("day", "week", "phase")


def _shown(out):
    """A response in the request's language (SP-839): the stored zh-TW titles, reasons and type words,
    and the cached inputs' M_() texts (engine/stored_text.shown_tree; a changed title keeps the stored
    one as `title_src`). zh-TW: as it is."""
    from backend.engine import stored_text as ST
    from backend.i18n import DEFAULT_LOCALE, current_locale
    if current_locale() == DEFAULT_LOCALE:
        return out
    out = _shown_coros(ST.shown_tree(out))
    pairs: dict = {}

    def leaves(x):
        if isinstance(x, dict):
            return {k: leaves(v) for k, v in x.items()}
        y = ST.shown(x)
        if isinstance(x, str) and y != x:
            pairs[y] = x
        return y
    if isinstance(out, dict):
        # {kind: title} / {kind: {terrain: title}}; targets: the 課表 dialog's default 目標 per kind (SP-905)
        for k in ("default_titles", "family_titles", "auto_titles", "targets"):
            if isinstance(out.get(k), dict):
                out[k] = leaves(out[k])
        # the thresholds' sources and the 課表心率區間 (built with the inputs, in zh-TW); easy_cap_label
        # too (SP-905): the dialog writes 「心率 ≤ <it>」 into a session's 目標 — that pair is learnt here
        if isinstance(out.get("thresholds"), dict):
            th0 = out["thresholds"]
            out["thresholds"] = ST.shown_tree(th0, keys=_TH_KEYS)
            pairs.update(_easy_cap_pairs(th0, out["thresholds"]))
        if pairs:
            out["title_src_map"] = pairs            # shown → stored: what the dialog's fields read and send
    return out


def _shown_changes(out: dict) -> dict:
    """A reconcile answer's changes (重算課表, 不排課日期 previews: titles, reasons, before values) in the request's
    language (SP-909 R1, engine/stored_text) — only those: its blackouts are the user's and go back as they are."""
    from backend.engine import stored_text as ST
    from backend.i18n import DEFAULT_LOCALE, current_locale
    if current_locale() == DEFAULT_LOCALE:
        return out
    return {**out, **{k: ST.shown_tree(out[k]) for k in ("changes", "by_day") if k in out}}


# what the 課表 shows of a session's watch copy (SP-908): why it is not pushed / why a push failed — not its
# name or steps (the watch's own text)
_COROS_KEYS = frozenset({"reason", "error"})


def _shown_coros(x):
    """Every `coros` dict of a response with its reason / error in the request's language (made in zh-TW by a
    background push or a handler that stores texts; engine/stored_text)."""
    from backend.engine import stored_text as ST
    if isinstance(x, list):
        return [_shown_coros(v) for v in x]
    if not isinstance(x, dict):
        return x
    out = {}
    for k, v in x.items():
        if k == "coros" and isinstance(v, dict):
            out[k] = {kk: ST.shown(vv) if kk in _COROS_KEYS and isinstance(vv, str) else _shown_coros(vv)
                      for kk, vv in v.items()}
        else:
            out[k] = _shown_coros(v)
    return out


_TH_KEYS = frozenset({"cp_source", "lthr_source", "aet_source", "easy_cap_tip", "label", "short", "source", "name",
                      "reason", "easy_source", "easy_cap_label"})


def _easy_cap_pairs(th: dict, shown: dict) -> dict:
    """The 課表 dialog's easy-run 目標 (schedule.html aetText: aet.hr_le / aet.hr_cap_n, the page's catalog)
    as the page shows it → as stored (zh-TW), so the dialog sends it back in the source language."""
    from backend.i18n import DEFAULT_LOCALE, current_locale
    from backend.i18n.pages import page_catalog
    loc = current_locale()
    zh, here = page_catalog(("schedule",), DEFAULT_LOCALE), page_catalog(("schedule",), loc)
    out = {}
    try:
        if isinstance(th.get("easy_cap_label"), str):
            out[here["schedule.aet.hr_le"].format(x=shown.get("easy_cap_label"))] = \
                zh["schedule.aet.hr_le"].format(x=th["easy_cap_label"])
        if th.get("aet"):
            n = round(float(th["aet"]))
            out[here["schedule.aet.hr_cap_n"].format(n=n)] = zh["schedule.aet.hr_cap_n"].format(n=n)
        out[here["schedule.aet.hr_cap"]] = zh["schedule.aet.hr_cap"]
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return {k: v for k, v in out.items() if k != v}


# the texts a body may send back as the English page showed them (SP-839 title; SP-905 目標／說明／出處)
_TEXT_IN = ("title", "target", "detail", "source")


def _title_in(data: dict) -> dict:
    """A body's texts as stored (SP-839, SP-905): the English page sends a generated title / 目標 / 說明
    back as it showed it (the 課表 dialog's fields) — those are stored in zh-TW again (engine/stored_text
    .to_source); the user's own words stay as written."""
    from backend.engine import stored_text as ST
    if not isinstance(data, dict):
        return data
    loc = _REQ_LOC.get()                        # inside _stored_texts: the request's (the context runs zh-TW)
    for k in _TEXT_IN:
        if isinstance(data.get(k), str):
            src = ST.to_source(data[k], loc)
            if src != data[k]:
                data = {**data, k: src}
    return data


def _src_locale():
    """A block that makes texts a session is stored with (a suggestion, a library variant, a test
    protocol, a structure's 目標) in the source language, whatever the request's (SP-905): code reads
    them (「；」 parts, 「心率 x–y bpm」, 「目標配速」) and a page shows them in its own (_shown)."""
    from backend.i18n import DEFAULT_LOCALE, use_locale
    return use_locale(DEFAULT_LOCALE)


# the request's language while a handler runs in the source language (_stored_texts); None = not inside one
_REQ_LOC: contextvars.ContextVar = contextvars.ContextVar("plan_req_locale", default=None)


def _stored_texts(fn):
    """A handler that makes texts a session is stored with (SP-905): it runs in zh-TW (_src_locale) and
    its answer is shown in the request's language (_shown; an error's message too). The watch push it
    triggers keeps the request's language (_sync_watch: what the watch gets is unchanged, SP-908)."""
    @functools.wraps(fn)
    async def run(*a, **kw):
        from backend.i18n import DEFAULT_LOCALE, current_locale
        loc = current_locale()
        if loc == DEFAULT_LOCALE:
            return await fn(*a, **kw)
        tok = _REQ_LOC.set(loc)
        try:
            with _src_locale():
                out = await fn(*a, **kw)
        except HTTPException as e:
            raise HTTPException(e.status_code, _shown_detail(e.detail), headers=e.headers) from None
        finally:
            _REQ_LOC.reset(tok)
        return _shown(out) if isinstance(out, (dict, list)) else out
    return run


def _shown_detail(d):
    """An error's detail made in zh-TW, in the request's language (a msgid filled in; engine/stored_text)."""
    from backend.engine import stored_text as ST
    if isinstance(d, str):
        return ST.shown(d)
    if isinstance(d, dict):
        return {k: (ST.shown(v) if k in ("message", "detail") and isinstance(v, str) else
                    [ST.shown(x) for x in v] if k == "errors" and isinstance(v, list) else v) for k, v in d.items()}
    return d


_lock = threading.Lock()
# the stored plan + a preview or two, for each tenant (SP-374 第 4 條: was 3 for the whole server)
_cache = TenantLRU(per_tenant=3)
_flight = SingleFlight()        # one _compute_inputs per key at a time (SP-362)


# stale-while-revalidate for the 課表 page (SP-362 B4): GET /calendar sets _STALE_OK for its own
# request. A cache miss caused only by new data (a new dataset generation: a sync imported files)
# or a new day then answers the tenant's previous computed inputs (_last), marked `stale`, and
# computes the fresh ones in the background (_refresh, through _flight: never twice). Display only:
# every other caller — reconcile, done / missed, 每週課表存檔, the edits, plan_auto — leaves the
# flag off and gets fresh inputs (it waits for the flight). Bounded (review M3): _last keeps the
# _LAST_MAX most recent tenants (LRU), demo tenants (one per visitor) are never kept nor served
# stale, and the background computations share a 2-thread pool.
_STALE_OK: contextvars.ContextVar[bool] = contextvars.ContextVar("plan_inputs_stale_ok", default=False)
# _range_extras' `tph` (the dataset's TSS / h: 180 days of runs through the session classifier);
# 課表統計 turns it off and prices the plan with the inputs' own, the same numbers (SP-446)
_EXTRAS_TPH: contextvars.ContextVar[bool] = contextvars.ContextVar("range_extras_tph", default=True)
_LAST_MAX = 64
_last: OrderedDict = OrderedDict()   # tenant id -> (key, inputs, time.time() computed) of its newest stored-plan inputs
_REFRESH_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="plan-inputs-refresh")
_refreshing: dict = {}      # tenant id -> the key computed in the background now
_failed: dict = {}          # tenant id -> a key whose background computation failed (served fresh next time)
STALE_REASONS = ("sync", "day", "hr")
# _inputs_key's layout: (tenant, dataset generation, day, the self-ratings stamp | the settings…);
# _K_HR: the 課表心率區間 / COROS max-rest HR stamp (HRP.stamp()) among the settings — the one
# setting whose change is served stale too (SP-361 Q1 = B: the new HR targets follow in seconds)
_K_GEN, _K_DAY, _K_SETTINGS, _K_HR = 1, 2, 4, 10


def _compute_inputs(blackouts: Optional[list] = None) -> dict:
    """week_plan() for this week, the projection to the horizon, activities
    of the last few weeks (for done / missed) and the current phase.
    `blackouts`: a candidate 不排課日期 list (preview before saving); None = the stored one.
    Single flight (SP-362): on a cache miss, concurrent callers of the same key wait for one
    computation (_build_inputs). With _STALE_OK (GET /calendar only) a miss after new data or a
    new day answers the previous inputs at once, marked `stale` (_stale_view, SP-362 B4).
    The key and the computation read the settings inside one settings_memo() (SP-752): each once,
    and the computation sees the very values its key was made from."""
    from backend.engine.wko5expr.datasource import settings_memo
    with settings_memo():
        return _compute_inputs_in(blackouts)


def _compute_inputs_in(blackouts: Optional[list]) -> dict:
    key, build = _inputs_key(blackouts)
    with _lock:
        hit = _cache.get(key)
    if hit is None and blackouts is None and _STALE_OK.get():
        old = _stale_view(key, build)
        if old is not None:
            return old
    out = hit if hit is not None else _flight.do(key, build)
    if blackouts is None:
        _remember(key, out)
    return out


def _remember(key: tuple, out: dict) -> None:
    """The tenant's newest stored-plan inputs: what a stale view shows (SP-362 B4). LRU of
    _LAST_MAX tenants; a demo tenant is never kept."""
    if _tenancy.current().is_demo:
        return
    with _lock:
        prev = _last.get(key[0])
        if prev is None or prev[0] != key:
            _last[key[0]] = (key, out, time.time())
        _last.move_to_end(key[0])
        while len(_last) > _LAST_MAX:
            _last.popitem(last=False)
        _failed.pop(key[0], None)               # computed after all: a later miss may be served stale again


def _stale_view(key: tuple, build) -> Optional[dict]:
    """The previous inputs of this tenant marked `stale` ({reason: sync | day | hr, at}) when
    only the data or the day changed since they were computed (the user's own settings are the
    same) — or, of the settings, only the HR stamp (課表心率區間 switched, SP-361: reason hr) — and
    the fresh computation started in the background (once per key); else None. Never for a
    demo tenant."""
    if _tenancy.current().is_demo:
        return None
    with _lock:
        prev = _last.get(key[0])
        if prev is None or _failed.get(key[0]) == key:
            return None
        pkey, pinp, at = prev
        hr = pkey[_K_HR:_K_HR + 1] != key[_K_HR:_K_HR + 1]
        if pkey == key or _but_hr(pkey) != _but_hr(key) or pkey[_K_DAY] > key[_K_DAY]:
            return None
        reason = "hr" if hr else "day" if pkey[_K_DAY] != key[_K_DAY] else "sync"
        start = _refreshing.get(key[0]) != key
        if start:
            _refreshing[key[0]] = key
    if start:
        ctx = contextvars.copy_context()        # the tenant, the athlete: the request's
        _REFRESH_POOL.submit(ctx.run, _refresh, key, build)
    return {**pinp, "stale": {"reason": reason, "at": at}}


def _but_hr(key: tuple) -> tuple:
    """The settings part of an inputs key without the HR stamp (_K_HR)."""
    return key[_K_SETTINGS:_K_HR] + key[_K_HR + 1:]


def _refresh(key: tuple, build) -> None:
    """The background half of a stale view: the fresh inputs, through the single flight (a
    request or plan_auto computing the same key is joined, not repeated)."""
    _STALE_OK.set(False)
    try:
        out = _flight.do(key, build)
    except Exception as e:                      # noqa: BLE001 — the next calendar load computes it itself
        import logging
        logging.getLogger(__name__).warning("plan inputs refresh failed: %s", type(e).__name__)
        with _lock:
            _failed[key[0]] = key
    else:
        _remember(key, out)
    finally:
        with _lock:
            if _refreshing.get(key[0]) == key:
                del _refreshing[key[0]]


def inputs_key_now() -> tuple:
    """The key the stored-plan inputs have now (cheap: memoised reads; the Dataset if one is
    being built). Sync: call it in the thread pool."""
    return _inputs_key()[0]


def refreshing() -> bool:
    """This tenant's fresh plan inputs are being computed in the background (GET /fresh)."""
    with _lock:
        return _tenancy.current().id in _refreshing


def _inputs_key(blackouts: Optional[list] = None) -> tuple:
    """(key, build): the cache key of the inputs from what they are computed from, and the
    computation of exactly that key. Key layout (tenant, dataset generation, day, self-ratings
    stamp, then the user's own settings — _K_SETTINGS on): a stale view needs the settings part
    unchanged (SP-362 B4)."""
    from backend.api.overview import _dataset, _plan_stamp
    from backend.engine import b2b as B2B
    from backend.engine import blackouts as BL
    from backend.engine import overview as O
    from backend.engine import plan_prefs as PP
    ds = _dataset()
    today = O.day_to_date(ds.today)
    prefs = PP.load()
    bos = BL.load() if blackouts is None else BL.from_list(blackouts)
    acc = B2B.load_accepted()                    # accepted B2B weekends (the user's own days)
    from backend.engine.wko5expr.datasource import read_setting
    auto_on = read_setting("plan.auto.enabled", True) is not False
    # 跑後自評 (SP-231): the rule's switch and the stored ratings (a rating read after the
    # activity's import changes no FIT file, so the dataset alone would not notice)
    rpe_on = read_setting("plan.auto.rpe_rule", True) is not False
    from backend.engine import activity_tags as AT
    recorded = AT.load_recorded()
    # saving 課表偏好 or 不排課日期, or accepting / cancelling a B2B, regenerates
    # 主要訓練項目 (engine/primary_sport.py): switching it regenerates too
    from backend.engine import primary_sport as PSP
    # 課表心率區間 and the COROS account's max / rest HR (engine/hr_profile.py) change the HR targets
    from backend.engine import hr_profile as HRP
    # the user's own RPE ≥ 7 技術地形 sessions take part of the week's quality budget (engine/technical.py)
    from backend.engine import technical as TECH
    # the Zone 3 unlock rule of 進階設定 (SP-295): a change re-plans (the gate opens / closes)
    from backend.engine import advanced_params as AP
    # the 跑步經驗問卷 (SP-288 / SP-291): the cold week / ramp and the data level's line follow the answers
    from backend.engine import experience as EX
    # 課表功率區間 (SP-363): the power targets' zone set
    from backend.engine import power_zone_plan as PZP
    # the self-ratings come with a sync (data); everything after them is the user's own settings
    key = (*_tenancy.ds_key(ds), today, _recorded_stamp(recorded), _plan_stamp(), prefs.stamp(), BL.stamp(bos),
           auto_on, B2B.accepted_stamp(acc), PSP.stored(), HRP.stamp(), TECH.user_stamp(), rpe_on,
           AP.z3_rule_stamp(), EX.stamp(), PZP.stamp())
    return key, functools.partial(_build_inputs, key, ds, today, prefs, bos, acc, auto_on, rpe_on, recorded)


def _build_inputs(key: tuple, ds, today: dt.date, prefs, bos, acc, auto_on: bool, rpe_on: bool,
                  recorded) -> dict:
    """One key's computation (the single flight's leader, SP-362): from exactly the inputs the
    key was built from, stored under that key, so every waiter gets its own key's result.
    Inside datasource.settings_memo() (SP-752): one computation read the settings DB ~1,070 times
    (read_setting / current_source for every session and activity it looked at); now each setting
    once. A setting saved meanwhile is seen by the next computation, as with the key.
    Always in zh-TW (SP-839): the inputs are one cache for every language (the key has no locale)
    and the sessions they plan are stored as they are — in the source language, whose titles code
    reads (「N×M 分」, 「長爬坡反覆」); a page shows them in its own (engine/stored_text, M_())."""
    from backend.engine.wko5expr.datasource import settings_memo
    from backend.i18n import DEFAULT_LOCALE, use_locale
    with settings_memo(), use_locale(DEFAULT_LOCALE):
        return _build_inputs_in(key, ds, today, prefs, bos, acc, auto_on, rpe_on, recorded)


def _build_inputs_in(key: tuple, ds, today: dt.date, prefs, bos, acc, auto_on: bool, rpe_on: bool,
                     recorded) -> dict:
    from backend.api.overview import _status
    from backend.engine import overview as O
    from backend.engine import planning
    with _lock:                                  # a flight that just ended stored it
        hit = _cache.get(key)
    if hit is not None:
        return hit
    st = _status(ds, today)
    from backend.engine.panels.race_refs import calculator_hours
    cur = O.week_plan(ds, st, today, prefs=prefs, blackouts=bos, b2b_accepted=acc, race_predict=calculator_hours,
                      tpace=_tpace())
    monday = dt.date.fromisoformat(cur["week"]["start"])
    ph = st.phase
    phase_end = dt.date.fromisoformat(ph.end) if ph else None
    phases = [{"kind": p.kind, "start": p.start, "end": p.end, "note": p.note,
               "maintain_from": getattr(p, "maintain_from", None),           # SP-102 維持期
               "light": bool(getattr(p, "light", False)), "event_id": p.event_id}   # SP-102 B 賽輕量準備
              for p in planning.phases(st.plan, today - dt.timedelta(days=400), today + dt.timedelta(days=400))]
    horizon = horizon_of(monday, today, phase_end, phases)
    weeks = P.project_weeks(cur, phases, horizon, ds.athlete.ctlconstant, ds.athlete.atlconstant, prefs=prefs,
                            blackouts=bos, events=st.plan.events, b2b_accepted=acc,
                            weight=st.plan.weight_on(today))
    since = monday - dt.timedelta(weeks=4)
    acts = activity_rows(ds, since, today + dt.timedelta(days=1), recorded)
    last_act = max((O.wdate(w) for w in ds.workouts if O.wdate(w) <= today), default=None)
    # 每週爬升量目標 (SP-87, engine/vert_target.py): this week and the projected ones, display only
    from backend.engine import vert_target as VT
    climb_targets = VT.annotate(cur, weeks, st.plan.events, acts)
    out = {"cur": cur, "weeks": weeks, "activities": acts, "today": cur["week"]["today"],
           "climb_targets": climb_targets,
           # the first day `activities` covers (engine/plan_history.py: a week inside it has its totals)
           "activities_since": since.isoformat(),
           "horizon_end": horizon.isoformat(),
           # + threshold pace (s/km, 推估): % / zone pace targets reach the watch (COROS intensityType 3)
           "thresholds": {**(cur.get("thresholds") or {}), "tpace": _tpace(),
                          # SP-64 (engine/threshold_confidence.py): LTHR / HRmax not believable →
                          # the editor badges HR-target templates and sessions
                          "thr_warn": _thr_warn(st)},
           "phase": None if ph is None else {"kind": ph.kind, "label": ph.label, "start": ph.start, "end": ph.end,
                                             "maintain": bool(getattr(ph, "maintain", False))},
           "phase_push_end": phase_push_end(today, phase_end).isoformat(),
           "max_weeks": P.MAX_WEEKS, "last_activity": last_act.isoformat() if last_act else None,
           "cc": ds.athlete.ctlconstant, "ac": ds.athlete.atlconstant, "prefs": prefs.to_dict(),
           "blackouts": [b.to_dict() for b in bos],
           "days_to_next_a": (st.goals or {}).get("days_to_next_a"),
           # engine/zone_events.py (status 測試 indicator): retests suggested, zones recomputed
           "zone": {"suggestions": list(getattr(st, "test_suggestions", None) or []),
                    "events": next(((i.extra or {}).get("zone_events") or [] for i in st.indicators
                                    if i.id == "testing"), [])},
           # 基線測試 (engine/baseline_test.py, SP-71): the latest CP / AeT test the review found
           "tests": _latest_tests(st),
           "adapt": _adapt_ctx(ds, st, cur, monday, today, auto_on, recorded, rpe_on)}
    from backend.engine import coros_rpe as CR
    out["rpe_stamp"] = CR.stamp(out["adapt"].get("rpe")) if rpe_on else ""
    # what these inputs were computed from: plan_auto.run checks it again inside the writer lock
    # (a 不排課日期 / 課表偏好 saved, or newer data, while it computed — review H1)
    out["inputs_key"] = key
    with _lock:
        _cache[key] = out
    return out


NEXT_PHASE_DAYS = 14          # the current phase ends within this many days: plan through the next one (SP-327)


def horizon_of(monday: dt.date, today: dt.date, phase_end: Optional[dt.date], phases: list) -> dt.date:
    """The last day the stored plan is scheduled to (`horizon_end`): the current phase's end, at
    least to the end of next week, at most MAX_WEEKS weeks after this one; no phase = that cap.
    SP-327: when the current phase ends within NEXT_PHASE_DAYS of today (end − today ≤ 14), the
    next phase's end instead (the first of `phases` — {start, end} — starting after it; none = as
    before). On a phase's last days the horizon used to drop to the two-week floor: reconcile
    removed the later weeks (rule 5) and, once they were back inside the horizon, could only add
    them as new rows with new uids, so the calendar feed and COROS saw them deleted and created
    again (the phase cut short by a new / moved race does the same). Now the horizon already
    reaches into the next phase on those days, never moves back from one day to the next while
    the phases stay the same, and reconcile keeps each later row and its uid."""
    cap = monday + dt.timedelta(weeks=P.MAX_WEEKS, days=6)
    if phase_end is None:
        return cap
    end = phase_end
    if (phase_end - today).days <= NEXT_PHASE_DAYS:
        later = sorted((dt.date.fromisoformat(p["start"]), dt.date.fromisoformat(p["end"])) for p in phases
                       if dt.date.fromisoformat(p["start"]) > phase_end)
        if later:
            end = max(end, later[0][1])
    return min(cap, max(end, monday + dt.timedelta(days=13)))


def phase_push_end(today: dt.date, phase_end: Optional[dt.date]) -> dt.date:
    """The last day of the 整個周期 push / unpush scope (_range): the current phase's end, at most
    MAX_WEEKS weeks from today; no phase = those MAX_WEEKS weeks. The current phase only, also on
    its last days when the horizon already reaches into the next one (SP-327): the menu shows this
    range next to the phase the page names; the days after it go out with 這週 / 這天 or the
    automatic push (plan.auto.push_days), and 整個周期 covers the next phase from its first day."""
    far = today + dt.timedelta(weeks=P.MAX_WEEKS)
    return far if phase_end is None else min(phase_end, far)


def _latest_tests(st) -> dict:
    """The testing indicator's latest CP / AeT test (status.i_testing: workout_review.latest_cp_test,
    aet_test.latest_aet_test), trimmed to what engine/baseline_test.latest reads. A CP test counts
    (`ok`) when it gave WKO5's mFTP (SP-468: nothing is applied any more; no PD fit = no CP)."""
    tx = next(((i.extra or {}) for i in st.indicators if i.id == "testing"), {})
    cp, ae = tx.get("cp_test") or {}, tx.get("aet_test") or {}
    return {"cp": {"date": cp.get("date"), "method": cp.get("method"), "protocol": cp.get("protocol"),
                   "ok": cp.get("cp") is not None} if cp else None,
            "aet": {"date": ae.get("date"), "ok": bool(ae.get("ok"))} if ae else None}


def _thr_warn(st) -> Optional[dict]:
    """status.i_testing's threshold check (engine/threshold_confidence.warn_of), or None."""
    try:
        from backend.engine import threshold_confidence as TC
        return TC.warn_of(getattr(st, "thr_check", None))
    except Exception:                       # noqa: BLE001 — no badge
        return None


def _recorded_stamp(recorded: list) -> tuple:
    return tuple(sorted((str(r.get("start_local")), r.get("rpe"), r.get("source"), r.get("coros_feel"))
                        for r in recorded or ()))


def activity_rows(ds, a: dt.date, b: dt.date, recorded: Optional[list] = None) -> list[dict]:
    """overview.activity_row for the workouts in [a, b) plus `hard_s`: seconds at /
    above threshold (power ≥ 95 % CP or HR ≥ LTHR, the generator's done rule for
    a quality session) — engine/plan_match.py tells an interval run from an easy one —
    and `self_rating` (SP-231): the post-run rating, 「自評：Hard（COROS）」 (coros_rpe.self_rating)."""
    from backend.engine import activity_tags as AT
    from backend.engine import coros_rpe as CR
    from backend.engine import overview as O
    try:
        recorded = AT.load_recorded() if recorded is None else recorded
    except Exception:                       # noqa: BLE001 — no rating shown
        recorded = []
    ws = O.workouts_between(ds, a, b)
    hard: dict = {}
    runs = [w for w in ws if O.category(w) in ("road", "trail", "hike")]
    if runs:
        try:
            hard = O._hard_seconds(ds, runs, int(O.date_to_day(a)), int(O.date_to_day(b)))
        except Exception:                   # noqa: BLE001 — no intensity verdict, still matched
            hard = {}
    out = []
    for w in ws:
        r = O.activity_row(w, ds)          # + `session` (workout_review.classify: type, label, icon)
        if w in runs:
            # SP-952: a run not judged by power (stale CP that day / no power meter) — HR or flat-road pace
            r["hard_s"] = O._hard_done_s(ds, w, hard) if hard else None
        if recorded:
            sr = CR.self_rating(AT.recorded_of(recorded, w.entry.start, getattr(w.entry, "file", None)))
            if sr:
                r["self_rating"] = sr
        out.append(r)
    return out


def _adapt_ctx(ds, st, cur: dict, monday: dt.date, today: dt.date, enabled: bool,
               recorded: Optional[list] = None, rpe_on: bool = True) -> dict:
    """engine/adapt.py's context: per-run review numbers of this week's runs
    (workout_review.measure, disk-memoised), the actual CTL ramp (status
    fitness indicator), TSB today and the first day sessions can still go on;
    `rpe`: this week's runs with a post-run self-rating (SP-231). The review numbers also cover the runs of
    the last adapt.STREAK_LOOKBACK days before Monday (SP-484: R3's 「輕鬆跑連續偏強」 reads the last 3 easy
    runs across the week line) — those only get a review row, never a hard day or a rating."""
    from backend.engine import adapt as A
    from backend.engine import overview as O
    reviews: dict = {}
    rated: dict = {}
    hard_days: set = set()
    if enabled:
        try:
            from backend.engine import workout_review as WR
            lo = min(monday, today - dt.timedelta(days=A.STREAK_LOOKBACK - 1))
            for w in O.workouts_between(ds, lo, today + dt.timedelta(days=1)):
                if O.category(w) not in ("road", "trail", "hike"):
                    continue
                this_week = O.wdate(w) >= monday
                if not this_week:
                    if O.category(w) != "hike":
                        m = WR.measure(ds, w) or {}
                        sess = O.session_of(ds, w)
                        reviews[w.idx] = {**{k: m.get(k) for k in ("avg_hr", "aet", "lthr", "avg_power", "easy_cap")},
                                  "cp": WR.judge_cp(m)}        # SP-952: no CP when not judged by power
                        reviews[w.idx].update(tss=O._n(w.metrics.get("tss")), session_type=sess.get("type"),
                                              stimulus=sess.get("stimulus"))
                    continue
                # a hard day done this week, planned or not (Z5 / Z3 / 高強度長跑 / CP test):
                # adapt keeps the remaining hard sessions 48 h away from it
                sess = O.session_of(ds, w)
                if sess.get("type") in WR.HARD_TYPES:
                    hard_days.add(O.wdate(w).isoformat())
                if O.category(w) == "hike":
                    continue
                rec = _rated(recorded, w) if rpe_on else None
                if rec:
                    rated[w.idx] = rec
                m = WR.measure(ds, w) or {}
                # rule D (SP-301): 偏強 reads power (else HR vs the easy cap, SP-565) and TSS; 太強 the session class
                reviews[w.idx] = {**{k: m.get(k) for k in ("avg_hr", "aet", "lthr", "avg_power", "easy_cap")},
                                  "cp": WR.judge_cp(m)}        # SP-952: no CP when not judged by power
                reviews[w.idx]["tss"] = O._n(w.metrics.get("tss"))
                reviews[w.idx]["session_type"] = sess.get("type")
                reviews[w.idx]["stimulus"] = sess.get("stimulus")
            WR._flush(ds)
        except Exception:                   # noqa: BLE001 — a review failure never breaks the plan
            pass
    fx = next(((i.extra or {}) for i in st.indicators if i.id == "fitness"), {})
    ramp, ramp_base = fx.get("ramp_week"), fx.get("ramp_base")
    load = cur.get("load") or {}
    done_today = any(a.get("date") == today.isoformat() for a in (cur.get("done") or {}).get("activities") or [])
    return {"enabled": enabled, "reviews": reviews, "ramp": ramp, "ramp_base": ramp_base, "tsb": load.get("tsb_today"),
            "tsb_ctl": load.get("ctl_yesterday"),
            "hard_days": sorted(hard_days), "rpe": rated, "rpe_rule": rpe_on,
            "first_free": (today + dt.timedelta(days=1 if done_today else 0)).isoformat()}


def _rated(recorded: Optional[list], w) -> Optional[dict]:
    """{rpe, source, coros_feel} of a run with a recorded RPE, else None."""
    if not recorded:
        return None
    from backend.engine import activity_tags as AT
    r = AT.recorded_of(recorded, w.entry.start, getattr(w.entry, "file", None))
    if not r or r.get("rpe") is None:
        return None
    return {"rpe": r.get("rpe"), "source": r.get("source"), "coros_feel": r.get("coros_feel")}


async def _covered(db: AsyncSession, last_activity: Optional[str]) -> Optional[str]:
    """Last day the synced data covers: the latest activity's day, or the day
    before the latest successful sync, whichever is later."""
    from sqlalchemy import select
    from backend.db.models import SyncState
    days = [last_activity] if last_activity else []
    st = (await db.execute(select(SyncState).where(SyncState.athlete_id == current_athlete_id()))).scalar_one_or_none()
    for t in (getattr(st, "coros_last_sync_at", None), getattr(st, "last_sync_at", None)):
        if t is not None:
            days.append((t.date() - dt.timedelta(days=1)).isoformat())
    return max(days) if days else None


async def _inputs(db: Optional[AsyncSession] = None, blackouts: Optional[list] = None) -> dict:
    if blackouts is None:
        inp = await run_in_threadpool(_compute_inputs)
    else:
        inp = await run_in_threadpool(functools.partial(_compute_inputs, blackouts))
    if db is not None:
        inp = {**inp, "covered": await _covered(db, inp.get("last_activity")),
               "unlinked": await _unlinked(db, inp.get("activities") or [])}
    return inp


async def _unlinked(db: AsyncSession, acts: list[dict]) -> set:
    """Activity indexes the user unlinked from a session, and those sessions' uids (plan_match: never
    auto-matched)."""
    from backend.settings.repository import SettingsRepository
    try:
        entries = await SettingsRepository(db).get(PS.UNLINKED_KEY)
    except Exception:                        # noqa: BLE001 — a missing table in an old DB
        entries = []
    return PS.unlinked_indexes(entries or [], acts)


# one writer at a time: two tabs / a preview racing a push must not generate
# the same week twice (fresh uids each time) and push the duplicates.
# Per tenant (SP-374 第 1 條): one person's automatic adjustment or edit never makes another
# person's 課表 page wait. Keyed by (event loop, tenant id): tests run several loops.
_locks: dict = {}


def _lock_key() -> tuple:
    return id(asyncio.get_running_loop()), _tenancy.current().id


def _wlock() -> asyncio.Lock:
    k = _lock_key()
    lk = _locks.get(k)
    if lk is None:
        lk = _locks[k] = asyncio.Lock()
    return lk


# one push to the watch at a time (SP-362 B3), per tenant (SP-374). COROS takes 20–30 s on the
# NAS: a push holds this lock, never _wlock, so the page's GET /sessions / calendar and the
# user's edits don't wait for it. Rules: never take _wlock while holding _plock (or the other
# way round); a push re-reads the stored plan after taking _plock, so it sends what is stored
# then — an edit saved meanwhile is sent as edited, and an edit saved after that read is sent by
# the edit's own _sync_watch, which queues on this lock (the user's edit wins; the fingerprint
# keeps an up-to-date copy from being uploaded again). Two tenants push at the same time; the
# COROS calls themselves go through the server-wide rate limit (sync/coros_limits.py, SP-385).
_plocks: dict = {}


def _plock() -> asyncio.Lock:
    k = _lock_key()
    lk = _plocks.get(k)
    if lk is None:
        lk = _plocks[k] = asyncio.Lock()
    return lk


def _today(inp: dict) -> str:
    return max(inp["today"], CW.real_today().isoformat())


async def _ensure(db: AsyncSession, inp: dict) -> None:
    """First visit of a week, or last week's sessions still open: reconcile, so the
    week is generated into the table and leftovers are marked done / missed."""
    from backend.engine import plan_auto as PA
    ws = inp["cur"]["week"]["start"]
    if not await PS.initialized(db, ws):
        await PA.page_reconcile(db, inp, unless_pending=False)
    elif await PS.has_leftovers(db, ws):
        # a 課表待確認 proposal is waiting (engine/plan_auto.py): don't apply it behind
        # the user's back; the automatic run already applied the done / missed part
        await PA.page_reconcile(db, inp)


def _range(scope: str, day: Optional[str], inp: dict) -> tuple[str, str]:
    today = _today(inp)
    if scope not in SCOPES:
        raise HTTPException(400, f"scope must be one of {SCOPES}")
    d = day or today
    try:
        dt.date.fromisoformat(d)
    except ValueError:
        raise HTTPException(400, f"bad day {d!r}")
    if scope == "day":
        return d, d
    if scope == "week":
        a = R.monday_of(d)
        b = (dt.date.fromisoformat(a) + dt.timedelta(days=6)).isoformat()
        if b < today:
            # max(a, today) > b would be an empty range: preview / push / unpush
            # would silently do nothing
            raise HTTPException(400, f"{a}–{b} 這週已經過去（今天 {today}），不能推送或移除")
        return max(a, today), b
    return today, inp["phase_push_end"]


def _view(s: dict, inp: dict, rows: dict, today: str, prov=None, walk: Optional[dict] = None,
          prefs=PS.PREFS_UNREAD) -> dict:
    """`coros` keeps its name in the API: the push status at the active provider.
    `quality_family`: a 強度課's 有氧間歇 / VO2max 間歇 / 速度 (workout_templates.session_family: the
    stored `family` the user picked, else read from the steps); `steps_family` = what the steps
    read as (the editor's 「步驟看起來像…」 hint when it differs, SP-79).
    `walk_hint` (SP-298): on a planned hill easy run / long run, 「坡度超過約 X% 用走的比較省」
    (engine/walk_hint.py, `walk` = _walk_hint) — shown next to the detail, never stored or pushed.
    (SP-286's 「課前要吃」 line was removed, owner 2026-10-07.)
    `prefs`: 課表偏好 read once for every session of the view (SP-462; plan_store.push_dict)."""
    prov = prov or WT.get(WT.DEFAULT)
    v = dict(s)
    from backend.engine import walk_hint as WH
    wh = WH.for_session(s, walk)
    if wh:
        v["walk_hint"] = wh
        v["walk_grade"] = walk.get("grade")          # SP-484: 標準 shows 「≥ X% 走」 only, the sentence in the hover
    if s.get("state") == "done":
        from backend.engine import adapt as A
        od = A.note_kind(s.get("note"))              # SP-484: rule D's 偏強 (a dot) / 太強 (⚠) on the card
        if od:
            v["overhard"] = od
    got = WTPL.steps_family(s, inp["thresholds"])
    v["quality_family"] = WTPL.session_family(s, inp["thresholds"], derived=got)
    v["steps_family"] = got
    if s["state"] == "active":
        v["coros"] = prov.status_of(PS.push_dict(s, prefs, inp["thresholds"]), inp["thresholds"], rows.get(s["uid"]),
                                    today)
        note = pace_note(s, inp["thresholds"])
        if note:
            v["coros"] = {**v["coros"], "pace_note": note, "tpace_link": tpace_link()}
    elif s["uid"] in rows:
        v["coros"] = {"status": "pushed_" + s["state"], **prov.row_view(rows[s["uid"]])}
    return v


def _meta(inp: dict) -> dict:
    return {"today": _today(inp), "week": inp["cur"]["week"], "horizon_end": inp["horizon_end"],
            "phase": inp["phase"], "phase_push_end": inp["phase_push_end"], "max_weeks": inp["max_weeks"],
            "blackouts": inp.get("blackouts") or [],
            "weeks": [{k: w[k] for k in ("start", "phase", "mode", "mode_label", "hours", "tss", "provisional")}
                      for w in inp["weeks"]]}


# where a 課表 calendar request's time goes (SP-362; applog.phases): {phase: seconds} while
# GET /calendar runs, None otherwise. sessions() adds its own phases to it.
_TIMING: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("plan_calendar_timing", default=None)


def _took(phase: str, t0: float) -> float:
    """Add the time since `t0` to `phase` of the running calendar timing; a new t0."""
    now = time.perf_counter()
    tm = _TIMING.get()
    if tm is not None:
        tm[phase] = tm.get(phase, 0.0) + (now - t0)
    return now


@router.get("/sessions")
async def sessions(start: Optional[str] = None, end: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    t = time.perf_counter()
    inp = await _inputs(db)
    t = _took("inputs", t)
    return _shown(await _sessions_body(db, inp, start, end, t))


async def _reconciled(db: AsyncSession, inp: dict, t: float) -> tuple[list[dict], float]:
    """The stored sessions after the first-visit reconcile (done / missed, a run synced since the
    last one, 每週課表存檔): what the 課表 view and 課表統計 (SP-446) both read; (rows, a new t)."""
    if inp.get("stale"):
        # a stale view (SP-362 B4) is for display only: no reconcile, no done / missed matching,
        # no 每週課表存檔 — those wait for the fresh inputs (the page reloads when they are ready)
        every = await PS.load(db)
    else:
        async with _wlock():
            t = _took("lock_wait", t)
            await _ensure(db, inp)
            every = await PS.load(db)
            # a run synced since the last reconcile shows on its session right away
            new, ch = PS.match_only(every, inp)
            if ch:
                await PS.save(db, new)
                every = await PS.load(db)
            # 每週課表存檔 (engine/plan_history.py, SP-71): this week's snapshot / last week's result, when due
            from backend.engine import plan_history as PH
            await PH.record_safe(db, inp, every)
        # SP-468: the CP in effect moved since the automatic run last saw it (a refit after a deploy,
        # no new activity): start the cp_change run that re-zones the stored sessions (it takes the
        # writer lock after this request; the page shows the new watts on its next load)
        from backend.engine import plan_auto as PA
        try:
            await PA.check_cp(db, inp)
        except Exception as e:              # noqa: BLE001 — never fail the page over it
            import logging
            logging.getLogger(__name__).warning("plan: CP check failed (%s)", type(e).__name__)
        await PA.check_hr_model(db, inp)    # SP-493: the 自動 課表心率區間 switched (never raises)
    return every, _took("reconcile", t)


async def _sessions_body(db: AsyncSession, inp: dict, start: Optional[str], end: Optional[str], t: float) -> dict:
    every, t = await _reconciled(db, inp, t)
    ss = [s for s in every if not (start or end) or (s.get("day") and (not start or s["day"] >= start)
                                                     and (not end or s["day"] <= end))]
    today = _today(inp)
    prov = await WT.active(db)
    rows = await prov.all_rows(db)
    walk = await run_in_threadpool(_walk_hint, inp)
    # SP-318: auto / user / none per session, from plan_change_log (engine/plan_marks.py); the
    # 課表 page and the 總覽 both read it here; never pushed (push_dict leaves it out); ↻ only in
    # the push window; an error means no markers, never a failed page
    from backend.engine import plan_marks as PMK
    mk = await PMK.load_safe(db, every, today)
    prefs = PS.load_prefs_safe()                # once, not per session (SP-462)
    out = {**_meta(inp), "summary": _summary(every, inp),
           "sessions": [{**_view(s, inp, rows, today, prov, walk, prefs), "mark": PMK.of(mk, s["uid"]),
                         # SP-469: 還原成自動 offered on an edited auto session
                         **({"revertible": True} if s["state"] == "active" and PS.revertible(s, every, today) else {}),
                         # SP-454: a 賽事計算機 export (edited, so reconcile keeps it) is 「已修改」 only once
                         # it was changed on the 課表 page since (the export's fingerprint, ext_sig)
                         **({"ext_edited": PS.user_edited(s)} if s.get("ext_key") else {})}
                        for s in ss if s["state"] != "deleted" and s["state"] != "superseded"],
           # SP-469: deleted auto sessions 還原成自動 can bring back, shown on their day
           "deleted_auto": [d for d in PS.deleted_revertible(every, today)
                            if not (start or end) or ((not start or d["day"] >= start) and (not end or d["day"] <= end))]}
    if inp.get("stale"):
        st = inp["stale"]
        out["stale"] = {"reason": st["reason"], "age_s": max(0, int(time.time() - st["at"])),
                        "since": dt.datetime.fromtimestamp(st["at"], dt.timezone.utc).isoformat()}
    return out


@router.get("/fresh")
def fresh():
    """SP-362 B4: {updating}: the fresh plan behind a stale 課表 view is still being computed in
    the background. The page polls this (it computes nothing) and reloads the calendar after."""
    return {"updating": refreshing()}


def _summary(every: list[dict], inp: dict) -> dict:
    """Bars + PMC projection from the stored plan (edits included). A session's planned TSS is
    the calendar's own (est_tss with plan_rates, SP-219): one with only minutes counts too."""
    cur = inp["cur"]
    load = cur.get("load") or {}
    rates = plan_rates(inp, every)
    # a B / C race's predicted load (SP-504: a mark on the day, no session) counts like its session did
    out = PS.plan_summary(every + race_rows(inp, every), cur["week"]["start"], inp["today"],
                          float(load.get("ctl_today") or 0.0), float(load.get("atl_today") or 0.0),
                          float(inp.get("cc") or 42.0), float(inp.get("ac") or 7.0), inp.get("horizon_end"),
                          est=lambda s: est_tss(s, rates))
    return history_summary(out)


def history_summary(out: dict) -> dict:
    """SP-394 (owner 2026-10-13): during a first import's back-fill the projected CTL / ATL / TSB
    (SP-219) start from an incomplete CTL: None, with `history_pending`; hours / TSS stay."""
    from backend.api import backfill as BF
    from backend.api.overview import _dataset
    try:
        ds = _dataset()
    except Exception:                         # noqa: BLE001 — no Dataset: nothing to hold back
        return out
    p = BF.pending(ds, None) if BF.coverage(ds) is not None else None
    if p is None:
        return out
    return {**out, "projection": [{"date": r.get("date")} for r in out.get("projection") or []],
            "ctl_end": None, "atl_end": None, "tsb_next": None, "history_pending": p}


def _err(e: Exception):
    return HTTPException(400, str(e))


def day_cap(prefs, day: Optional[str]) -> Optional[float]:
    """The time cap of a day (課表偏好): Mon–Fri the weekday cap, Sat / Sun the long-day cap."""
    if prefs is None or not prefs.active or not day:
        return None
    wd = dt.date.fromisoformat(day).weekday()
    c = prefs.long_cap if wd >= 5 else prefs.cap_weekday
    return float(c) if c is not None else None


def _variant_ctx(inp: dict, day: Optional[str]) -> dict:
    from backend.engine import overview as O
    from backend.engine import plan_prefs as PP
    prefs = PP.load()
    gate = (inp.get("cur") or {}).get("quality_gate") or {}
    before = dt.date.fromisoformat(day) if day else dt.date.fromisoformat(_today(inp))
    return {"th": inp.get("thresholds") or {}, "prefs": prefs, "cap": day_cap(prefs, day),
            "history": O.variant_history(before, gate), "gate": gate}


def _with_variant(data: dict, inp: dict, rung: Optional[str], day: Optional[str]) -> dict:
    """A body that names a library variant (`variant_key`, optional `variant_reps`): the
    stored variant fields, built server-side (interval_library.variant_patch). The text
    fields the user typed win; the rest come from the library."""
    from backend.engine import interval_library as IL
    key = data.get("variant_key")
    if not key:
        return data
    ctx = _variant_ctx(inp, day or data.get("day"))
    try:
        vp = IL.variant_patch(key, rung, ctx["th"], ctx["prefs"], ctx["cap"], data.get("variant_reps"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    body = {k: v for k, v in data.items() if k not in ("variant_key", "variant_reps")}
    for k in ("title", "minutes", "target", "detail", "tss"):
        body.setdefault(k, vp[k])
    body["kind"] = "quality"
    body["_variant"] = {k: vp[k] for k in ("variant_key", "rung_key", "equiv", "swap", "swap_reason", "variant_reps",
                                           "variant_blocks", "source")}
    # 每堂課前加熱身 (SP-364): the warm-up floor as it is now (None = off); plan_store merges it into the
    # row's variant_adj, keeping the state machine's rest / power tweak
    body["_variant"]["variant_adj"] = vp.get("variant_adj")
    # SP-628 R2 (owner 2026-10-19: 「要讓使用者能自己新增想要的課表，不需要擋，擋的是自動產生的邏輯」): a Zone 5
    # variant inserted by hand (插入範本) is saved and counted as it was before SP-628, the Zone 5 track
    # open or not — only the session the 新增課表 dialog fills in by itself is marked (_with_suggestion)
    return body


def _suggest_quality(inp: dict, family: str, day: Optional[str], terrain: Optional[str] = None,
                     tpl: Optional[dict] = None) -> dict:
    """新增課表's 強度課 (SP-628, engine/session_suggest.py) for `day`: the ladder's session for
    有氧間歇 / VO2max 間歇, the best speed template for 速度 (needs `tpl`)."""
    from backend.engine import session_suggest as SS
    ctx = _variant_ctx(inp, day)
    if family == "speed":
        ter = "trail" if terrain in ("trail", "hike") else "road"
        pick = SS.speed(tpl or {}, cap=ctx["cap"], terrain=ter, phase=_phase_on(inp, day),
                        sport=(inp.get("cur") or {}).get("primary_sport") or "trail") if tpl is not None else None
        # SP-628 R2 (Q2-1): 速度 is a Zone 5 session too (template_recs treats it so) — before the Zone 5
        # track opens it is marked like VO2max: 「還沒解鎖：手動加的，不算進階」, asked once on save
        return {"speed": pick, "locked": SS.locked_info(ctx["gate"])}
    if family == "aerobic":
        # SP-733: the generator's own pick for that day (overview.ladder_session: 3 區上限／平日上限 → 巡航版,
        # 增量週 → 只排閾值, 越野專項期 → 上坡版); a plan without a gate state keeps the ladder's step
        a = SS.aerobic(inp, day, ctx["gate"], ctx["th"], cap=ctx["cap"], prefs=ctx["prefs"])
        if a is not None:
            return a
    return SS.ladder(family, ctx["gate"], ctx["th"], cap=ctx["cap"], history=ctx["history"], prefs=ctx["prefs"],
                     mountain=SS.mountain_of(inp))


def _with_suggestion(data: dict, inp: dict) -> Optional[dict]:
    """A new 強度課 saved as the dialog suggested it (`suggest` = its family, SP-628): the variant
    fields of that suggestion, recomputed here for the day (the reps re-cut to the day's cap, the
    「還沒解鎖」 mark) — None when it isn't one (another variant: _with_variant)."""
    fam = data.get("suggest")
    if fam == "speed" and data.get("kind", "quality") == "quality" and not data.get("variant_key"):
        # 速度 (SP-628 R2): a template applied as the structure — before the Zone 5 track opens, stored
        # 「還沒解鎖」: swap LOCKED (quality_gate.row_track: on neither ladder), not counted
        body = {k: v for k, v in data.items() if k != "suggest"}
        lk = _suggest_quality(inp, "speed", data.get("day"))["locked"]
        if lk:
            from backend.engine import session_suggest as SS
            body["_variant"] = {"swap": SS.LOCKED, "swap_reason": lk["text"], "equiv": False}
        return body
    if fam not in ("aerobic", "vo2max") or data.get("kind", "quality") != "quality" or not data.get("variant_key"):
        return None
    s = _suggest_quality(inp, fam, data.get("day"))["session"]
    if s["variant_key"] != data["variant_key"]:
        return None
    body = {k: v for k, v in data.items() if k not in ("variant_key", "variant_reps", "suggest")}
    for k in ("title", "minutes", "target", "detail", "tss"):
        body.setdefault(k, s[k])
    body["kind"] = "quality"
    body["_variant"] = {k: s.get(k) for k in ("variant_key", "rung_key", "equiv", "swap", "swap_reason",
                                              "variant_reps", "variant_blocks", "source", "variant_adj")}
    return body


def _cp(inp: dict):
    """The CP in effect (plan_auto.cp_of): a written session's cp_basis (SP-473)."""
    from backend.engine.plan_auto import cp_of
    return cp_of(inp)


@router.post("/sessions")
@_stored_texts
async def add_session(data: dict = Body(...), db: AsyncSession = Depends(get_db)):
    data = _title_in(data)
    inp = await _inputs()
    data = _with_suggestion(data, inp) or _with_variant({k: v for k, v in data.items() if k != "suggest"}, inp,
                                                        None, data.get("day"))
    if data.get("steps"):
        data = await _with_steps(data, inp, {})
        await _with_route(db, data["steps"], None)
    try:
        async with _wlock():
            out = await PS.add(db, data, _today(inp), blocked=PS.blocked_map(inp), cp=_cp(inp))
            if data.get("kind") == "test" and out.get("day") and _is_xu90(data):
                # 徐國峰's 90′ is that day's LSD — the 「安排課表」 deep link / the 測試 dialog take the
                # same path as 排入測試 (SP-39, owner 2026-10-04); after the add, so a refused day
                # keeps its long run
                await _replace_long(db, out["day"])
            return _shown(out)
    except PS.PlanError as e:
        raise _err(e)


def _is_xu90(s: dict) -> bool:
    """徐國峰's 90-min test: the 測試 dialog's xu90 protocol (aet_test.is_xu, by title) or the
    template-library row lib:xu_e_drift (排入測試's template path)."""
    from backend.engine import aet_test as AT
    if AT.is_xu(s):
        return True
    row = _test_rows().get("lib:xu_e_drift") or {}
    t = row.get("title") or row.get("label")
    return bool(t) and (s.get("title") or "") == t


async def _replace_long(db: AsyncSession, day: str) -> None:
    """Delete the active long run of `day` (徐國峰's 90-min test is that day's LSD). Caller holds _wlock."""
    for s in await PS.load(db):
        if s["state"] == "active" and s["kind"] == "long" and s.get("day") == day:
            await PS.delete(db, s["uid"])


@router.post("/sessions/suggest")
@_stored_texts
async def suggest_session(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """新增課表 (SP-628): what a new session of `kind` (a 強度課: its `family`) on `day` is filled
    with — the session the automatic plan would give (engine/session_suggest.py). Nothing is stored.
    {"title", "minutes", "target", "detail", "terrain", "variant": {key, reps, blocks, adj, rung_key}
    | None, "template_key" (速度: a template applied as the structure) | None, "locked": {text, why}
    | None (VO2max before the Zone 5 track opened), "reason"}; minutes None = nothing to suggest."""
    return _shown(await _suggest_session(body, db))


async def _suggest_session(body: dict, db: AsyncSession) -> dict:
    from backend.engine import session_suggest as SS
    kind, fam, day = body.get("kind") or "easy", body.get("family"), body.get("day")
    inp = await _inputs()
    out = {"kind": kind, "family": fam, "title": None, "minutes": None, "target": None, "detail": None,
           "terrain": None, "variant": None, "template_key": None, "locked": None, "reason": ""}
    if kind == "quality":
        fam = fam if fam in PS.FAMILIES else "aerobic"
        out["family"] = fam
        tpl = None
        if fam == "speed":
            from backend.engine import user_templates as UT
            from backend.engine import workout_steps as WS
            tpl = WS.templates(user={"templates": await UT.list_all(db), "cats": await UT.custom_cats(db)},
                               warm_floor_s=_warm_floor_s())
        r = _suggest_quality(inp, fam, day, body.get("terrain"), tpl)
        if fam == "speed":
            pick = r.get("speed")
            if pick:
                from backend.engine import template_recs as TR
                row = pick["row"]
                lk = r.get("locked")
                out.update(title=row.get("title") or row.get("label"), minutes=int(round(TR.row_minutes(row))),
                           template_key=row["key"], reason=pick["reason"], detail=lk["text"] if lk else "",
                           locked=lk)
            return out
        s = r["session"]
        out.update(title=s["title"], minutes=s["minutes"], target=s["target"], detail=s["detail"],
                   terrain=s.get("terrain"), locked=r["locked"], reason=r.get("reason") or "",
                   variant={"key": s["variant_key"], "reps": s.get("variant_reps"), "blocks": s.get("variant_blocks"),
                            "adj": s.get("variant_adj"), "rung_key": s.get("rung_key")})
        return out
    if kind in ("easy", "long"):
        e = SS.easy(kind, inp, day)
        if e:
            out.update(e)
    return out


SWAP_TO = ("climb",)


def _with_swap(patch: dict, inp: dict, cur: Optional[dict]) -> dict:
    """A body that swaps the session for another of the same time (`swap_to`; SP-87, the 課表's
    「換成長爬坡有氧（同樣時間）」 on a long run — owner: 「我想要爬山，就把 LSD 改成同強度的穩定地形爬坡
    課表」): the long run keeps its day, minutes and kind (its TSS is the new structure's) and becomes engine/base_climb's 長爬坡有氧
    (title, detail, trail, structure at HR ≤ the easy cap, climb). A user edit like any other."""
    from backend.engine import base_climb as BC
    from backend.engine.hr_profile import easy_cap_measured
    from backend.i18n import _
    to = patch.get("swap_to")
    if to not in SWAP_TO:
        raise HTTPException(400, _("不支援的換課：{v!r}", v=to))
    if cur is None:
        raise HTTPException(404, _("找不到這堂課"))
    if cur.get("kind") != "long":
        raise HTTPException(400, _("只有長跑能換成長爬坡有氧"))
    th = inp.get("thresholds") or {}
    f = BC.session_fields(int(cur.get("minutes") or 0), th.get("aet"), easy_cap_measured(th))
    if f is None:
        raise HTTPException(400, _("長跑不到 {need} 分，放不下長爬坡有氧（暖身、緩和各 {wc} 分）",
                                   need=BC.MIN_MINUTES, wc=BC.WARM))
    body = {k: v for k, v in patch.items() if k != "swap_to"}
    for k in ("title", "detail", "terrain", "climb_m", "steps"):
        body.setdefault(k, f[k])
    body.setdefault("minutes", cur.get("minutes"))
    # SP-453: no TSS carried over from the long run — _with_steps takes it from the new structure (at the long
    # run's own rate, SP-437's edit_rate: same time at the same easy HR gives the same number), so the card, the
    # week's total and the editor's 預估 TSS are one number even when a step is open
    return body


@router.patch("/sessions/{uid}")
@_stored_texts
async def edit_session(uid: str, patch: dict = Body(...), db: AsyncSession = Depends(get_db)):
    patch = _title_in(patch)
    inp = await _inputs()
    if patch.get("swap_to") is not None:
        cur = next((s for s in await PS.load(db) if s["uid"] == uid), None)
        patch = _with_swap(patch, inp, cur)
    if patch.get("variant_key"):
        cur = next((s for s in await PS.load(db) if s["uid"] == uid), None)
        patch = _with_variant(patch, inp, (cur or {}).get("rung_key"), patch.get("day") or (cur or {}).get("day"))
    if patch.get("steps"):
        cur = next((s for s in await PS.load(db) if s["uid"] == uid), None)
        patch = await _with_steps(patch, inp, cur or {})
        await _with_route(db, patch["steps"], (cur or {}).get("steps"))
    try:
        async with _wlock():
            out = await PS.edit(db, uid, patch, _today(inp), blocked=PS.blocked_map(inp), cp=_cp(inp))
    except PS.PlanError as e:
        raise _err(e)
    if patch.get("day") and out.get("day"):
        await _b2b_moved(db, uid, out["day"])         # an accepted B2B day moved: the entry follows
    out["coros"] = await _sync_watch(db, [uid], inp)  # SP-358: the watch's copy follows now
    return _shown(out)


# 交換課表 (SP-359; the 課表 calendar: right-click 「交換」 then pick the other session, or drop a
# session onto another): the two trade days in one commit, each the user's own move (like a drag).
#   POST /api/v1/overview/plan/sessions/swap   {a, b}  -> {sessions, warnings, coros}
@router.post("/sessions/swap")
async def swap_sessions(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import rest_days as RD
    a, b = str((body or {}).get("a") or ""), str((body or {}).get("b") or "")
    if not a or not b:
        raise HTTPException(400, "a and b are required")
    inp = await _inputs()
    try:
        async with _wlock():
            sa, sb = await PS.swap(db, a, b, _today(inp), blocked=PS.blocked_map(inp))
    except PS.PlanError as e:
        raise _err(e)
    for s in (sa, sb):
        await _b2b_moved(db, s["uid"], s["day"])    # an accepted B2B day moved: the entry follows
    after = await PS.load(db)
    return _shown({"sessions": [sa, sb], "warnings": RD.swap_warnings(after, [sa["uid"], sb["uid"]]),
                   "coros": await _sync_watch(db, [sa["uid"], sb["uid"]], inp)})      # SP-358: both days on the watch


# ---------------------------------------------------------------------------
# tests: the editor's 測試 templates, and due tests suggested (never scheduled)
#
#   GET  /api/v1/overview/plan/test-templates?day=     CP (quick / standard / race) and AeT
#                                                      (徐國峰 90 / UA 60 / UA 40 / Evoke 60 / Friel)
#   GET  /api/v1/overview/plan/test-suggestions        the due tests + the days that suit them
#   POST /api/v1/overview/plan/test-suggestions/schedule {kind, day}  → a custom test session
# ---------------------------------------------------------------------------

def _test_templates(th: dict, prefs) -> dict:
    """The 測試 dialog's protocols, made in zh-TW (SP-905: the dialog stores their title / 目標 / 說明;
    a response shows them in its language, _shown)."""
    with _src_locale():
        return _test_templates_in(th, prefs)


def _test_templates_in(th: dict, prefs) -> dict:
    from backend.engine import aet_test as AT
    from backend.engine import cp_protocols as CPP
    cp = []
    for p in CPP.PROTOCOLS:
        s = CPP.session_for(p)
        cp.append({"protocol": p, "label": CPP.TABLE[p]["label"], **({k: s.get(k) for k in (
            "title", "minutes", "target", "detail", "source", "tss")} if s else
            {"title": "用比賽當 CP 測試", "minutes": 0, "detail": CPP.NOTE_RACE, "none": True})})
    aet = []
    for p in AT.PROTOCOLS:
        s = AT.session(th or {}, AT.start_hr(None, (th or {}).get("lthr")), AT.start_power((th or {}).get("cp")),
                       None, p, None)
        aet.append({"protocol": p, "label": AT.PROTOCOLS[p]["label"], "tip": AT.protocol_tip(p),
                    **{k: s.get(k) for k in ("title", "minutes", "target", "detail", "source", "tss")},
                    "protocol_stored": s.get("protocol")})
    from backend.engine import warmup as WU
    for row in cp + aet:
        # 每堂課前加熱身 (SP-364): the 測試 dialog adds the session as shown — with the warm-up
        if not row.get("none"):
            s = {"kind": "test", **row, "protocol": row.get("protocol_stored") or row["protocol"]}
            if WU.apply_one(s, prefs):
                row.update({k: s[k] for k in ("minutes", "target", "detail", "tss")})
    return {"cp": cp, "aet": aet}


@router.get("/test-templates")
async def test_templates():
    inp = await _inputs()
    from backend.engine import plan_prefs as PP
    return _shown(_test_templates(inp.get("thresholds") or {}, PP.load()))


SUGGEST_DAYS = 14


def suggestion_days(sg: dict, stored: list[dict], today: str, prefs, blocked: dict) -> list[dict]:
    """The days in the next two weeks that suit a suggested test: an allowed, unblocked
    day with no hard session (long / quality / test) the day before, that day or the day
    after — except 徐國峰's 90-min test, which is the weekend LSD and takes the long
    run's own day. The AeT test keeps to Mon–Fri with 課表偏好 aet_test_days = weekday."""
    from backend.i18n import _                    # (SP-810: a day's note in the request's language)
    hard = {s["day"]: s for s in stored if s["state"] == "active" and s.get("day") and s["kind"] in ("long", "quality", "test")}
    longs = {d for d, s in hard.items() if s["kind"] == "long"}
    out = []
    d0 = dt.date.fromisoformat(today)
    for i in range(SUGGEST_DAYS):
        d = d0 + dt.timedelta(days=i)
        iso = d.isoformat()
        if iso in (blocked or {}) or (prefs is not None and not prefs.allowed(d)):
            continue
        near = [x for x in ((d + dt.timedelta(days=k)).isoformat() for k in (-1, 0, 1)) if x in hard]
        if sg.get("replaces_long"):
            if d.weekday() < 5 and iso not in longs:
                continue
            near = [x for x in near if x != iso or x not in longs]
            near = [x for x in near if hard[x]["kind"] != "long" or x == iso]
            if any(hard[x]["kind"] in ("quality", "test") for x in near):
                continue
            out.append({"day": iso, "note": _("取代這天的長跑") if iso in longs else _("週末平路 90 分")})
            continue
        if sg["kind"] == "aet" and getattr(prefs, "aet_test_days", "weekday") == "weekday" and d.weekday() >= 5:
            continue
        if near:
            continue
        out.append({"day": iso, "note": ""})
    # 課表偏好 偏好的星期: the preferred weekday(s) first
    pref = prefs.pref_of("aet_test" if sg["kind"] == "aet" else "cp_test") if prefs is not None else ()
    if pref:
        for d in out:
            if dt.date.fromisoformat(d["day"]).weekday() in pref:
                d["note"] = (d["note"] + " · " if d["note"] else "") + "你偏好的日子"
        out.sort(key=lambda d: (dt.date.fromisoformat(d["day"]).weekday() not in pref, d["day"]))
    return out


def day_reason(sg: dict, stored: list[dict], today: str, prefs, blocked: dict, day: str,
               earliest: Optional[str] = None) -> str:
    """Why suggestion_days doesn't offer `day` for this test (the same rules, in words)."""
    from backend.i18n import _
    d = dt.date.fromisoformat(day)
    d0 = dt.date.fromisoformat(today)
    if day < today:
        return _("過去的日子")
    if (d - d0).days >= SUGGEST_DAYS:
        return _("超出建議的 {n} 天內", n=SUGGEST_DAYS)
    if earliest and day < earliest:
        return _("要等到 {day} 以後（重測的條件）", day=f"{int(earliest[5:7])}/{int(earliest[8:10])}")
    if day in (blocked or {}):
        return _("不排課日期／休息日")
    if prefs is not None and not prefs.allowed(d):
        return _("不是可練日（課表偏好）")
    hard = {s["day"]: s for s in stored if s["state"] == "active" and s.get("day") and s["kind"] in ("long", "quality", "test")}
    near = [hard[x] for x in ((d + dt.timedelta(days=k)).isoformat() for k in (-1, 0, 1)) if x in hard]
    if sg.get("replaces_long"):
        if d.weekday() < 5 and day not in {x for x, s in hard.items() if s["kind"] == "long"}:
            return _("徐國峰 90 分測試排在週末或長跑那天")
        near = [s for s in near if s["kind"] in ("quality", "test")]
    elif sg.get("kind") == "aet" and getattr(prefs, "aet_test_days", "weekday") == "weekday" and d.weekday() >= 5:
        return _("AeT 測試排在週一到週五（課表偏好）")
    if near:
        return _("前後一天有長跑／強度課／測試：{titles}", titles="、".join(s.get("title") or "" for s in near[:2]))
    return _("這天不適合")


async def _suggestions(db: AsyncSession, inp: dict, dismissed: Optional[dict] = None) -> list[dict]:
    """This week's due CP / AeT tests with their days. `dismissed` (the floating box's
    「不要」 / ✕, engine/suggestions.py): None = read it; {} = keep every one."""
    from backend.engine import plan_prefs as PP
    from backend.engine import suggestions as SG
    stored = await PS.load(db)
    today = _today(inp)
    prefs = PP.load()
    bl = PS.blocked_map(inp)
    if dismissed is None:
        dismissed = await _dismissed(db)
    mon = R.monday_of(today)
    out = []
    for sg in (inp.get("cur") or {}).get("test_suggestions") or []:
        from backend.engine.aet_test import is_aet_session
        # already put in by the athlete (this or a later day): no suggestion
        if any(s["kind"] == "test" and s["state"] in ("active", "done") and (s.get("day") or "") >= R.monday_of(today)
               and (is_aet_session(s) == (sg["kind"] == "aet")) for s in stored):
            continue
        if not SG.visible([{"id": f"test:{sg['kind']}:{mon}", "type": "test"}], dismissed):    # 不要 / ✕ / 稍後提醒
            continue
        out.append({**sg, "days": suggestion_days(sg, stored, today, prefs, bl),
                    "label": f"建議做一次 {'AeT' if sg['kind'] == 'aet' else 'CP'} 測試（{sg['reason']}）— 要排在哪一天？"})
    return out


@router.get("/test-suggestions")
async def test_suggestions(db: AsyncSession = Depends(get_db)):
    inp = await _inputs(db)
    return {"suggestions": await _suggestions(db, inp)}


@router.post("/test-suggestions/schedule")
@_stored_texts
async def schedule_test(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    inp = await _inputs(db)
    kind, day = body.get("kind"), body.get("day")
    sg = next((x for x in await _suggestions(db, inp) if x["kind"] == kind), None)
    if sg is None:
        raise HTTPException(400, "現在沒有這個測試的建議")
    return await _schedule_test(db, inp, sg, day)


# 排入測試 from the 課表 calendar's context menu: the template library's 測試 entries
# (engine/workout_steps.templates, group cat "test") per suggested test kind, the
# template_recs 推薦 first. protocol: how engine/cp_protocols reads the result
# (two-point = standard, one 20′ bout = quick, a 30′ time trial = race; None = 課表偏好's).
TEST_TEMPLATES = {
    "cp": ("lib:stryd_cp_3_12", "lib:stryd_9_3", "cp_standard", "cp_quick", "lib:pal_test20", "lib:pal_test10",
           "lib:pal_test3", "lib:friel_lthr30"),
    "aet": ("lib:xu_e_drift", "lib:ua_aet_drift"),
}
TEMPLATE_PROTOCOL = {"lib:stryd_cp_3_12": "standard", "lib:stryd_9_3": "standard", "cp_standard": "standard",
                     "cp_quick": "quick", "lib:pal_test20": "quick", "lib:friel_lthr30": "race",
                     "lib:xu_e_drift": "aet", "lib:ua_aet_drift": "aet"}


def _test_rows() -> dict:
    from backend.engine import workout_steps as WS
    return {r["key"]: r for g in WS.templates(warm_floor_s=_warm_floor_s())["groups"] if g.get("cat") == "test"
            for r in g.get("rows") or []}


async def test_templates_for(kind: str, day: Optional[str], db: AsyncSession) -> list[dict]:
    """[{key, title, minutes, src, url, reason, recommended}] for a test kind (cp / aet), 推薦 first."""
    from backend.engine import template_recs as TR
    rows = _test_rows()
    keys = [k for k in TEST_TEMPLATES.get(kind, ()) if k in rows]
    try:
        recs = (await steps_template_recs(kind="test", day=day, db=db))["cats"].get("test") or []
    except Exception:                         # noqa: BLE001 — the order is only a nicety
        recs = []
    why = {r["key"]: r.get("reason") or "" for r in recs}
    order = [k for k in why if k in keys] + [k for k in keys if k not in why]
    return [{"key": k, "title": rows[k].get("title") or rows[k].get("label"), "minutes": round(TR.row_minutes(rows[k])),
             "src": rows[k].get("src") or "", "url": rows[k].get("url"), "reason": why.get(k, ""),
             "recommended": k in why} for k in order]


@router.get("/test-templates/for")
async def get_test_templates_for(kind: str, day: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    if kind not in TEST_TEMPLATES:
        raise HTTPException(400, "kind must be cp or aet")
    return _shown({"kind": kind, "templates": await test_templates_for(kind, day, db)})


async def _template_session(inp: dict, key: str, kind: str) -> dict:
    """A test session from a template: its title, its structure (the user's steps), the
    minutes / target / TSS computed from them (_with_steps)."""
    if key not in TEST_TEMPLATES.get(kind, ()):
        raise HTTPException(400, "這個範本不是這種測試")
    row = _test_rows().get(key)
    if row is None:
        raise HTTPException(400, "找不到這個範本")
    body = {"kind": "test", "title": row.get("title") or row.get("label"), "source": row.get("src") or "",
            "protocol": TEMPLATE_PROTOCOL.get(key),
            "steps": {"items": row.get("full") or row.get("items") or [], "origin": "user"}, "steps_force": True}
    out = await _with_steps(body, inp, {})
    return {k: v for k, v in out.items() if v is not None}


async def _schedule_test(db: AsyncSession, inp: dict, sg: dict, day: Optional[str],
                         template: Optional[str] = None, kind: Optional[str] = None) -> dict:
    if day not in {d["day"] for d in sg["days"]}:
        raise HTTPException(400, "這天不適合排測試（太靠近長跑或強度課、不是可練日，或在不排課日期內）")
    if template:
        data = {**(await _template_session(inp, template, kind or "cp")), "day": day}
        # 徐國峰's 90′ is that week's long run; another AeT template doesn't replace it
        sg = {**sg, "replaces_long": bool(sg.get("replaces_long")) and template == "lib:xu_e_drift"}
    else:
        data = {**{k: v for k, v in sg["session"].items() if v is not None}, "day": day, "kind": "test"}
    from backend.engine import plan_prefs as PP
    from backend.engine import warmup as WU
    # 每堂課前加熱身 (SP-364): a suggested test is scheduled with the warm-up (idempotent: the week
    # plan's suggestion and a template already have it)
    WU.apply_one(data, PP.load(), ((inp.get("cur") or {}).get("tss_per_category")))
    try:
        async with _wlock():
            if sg.get("replaces_long"):
                await _replace_long(db, day)                     # 徐國峰's test is that day's LSD
            return await PS.add(db, data, _today(inp), blocked=PS.blocked_map(inp), cp=_cp(inp))
    except PS.PlanError as e:
        raise _err(e)


# ---------------------------------------------------------------------------
# the floating suggestion box (static/suggestions.js; engine/suggestions.py)
#
#   GET  /api/v1/overview/plan/suggestions                 every active, not dismissed suggestion
#   POST /api/v1/overview/plan/suggestions/accept  {id, day, test?}   排入
#   POST /api/v1/overview/plan/suggestions/dismiss {id, action: declined | dismissed | snoozed}   不要 / ✕ / 稍後提醒
#   GET  /api/v1/overview/plan/suggestions/declined-tests   the tests 「不要」 holds for good (SP-515)
#   POST /api/v1/overview/plan/suggestions/restore {key}     恢復 one of them
# ---------------------------------------------------------------------------

async def _dismissed(db: AsyncSession) -> dict:
    """The stored 「不要」 / ✕ / 排入 records, read from the DB even when this session already loaded the
    row (populate_existing: another request may have written it since — SP-509)."""
    import json
    from sqlalchemy import select
    from backend.db.models import UserSetting
    from backend.engine import suggestions as SG
    from backend.settings.repository import SettingsRepository
    repo = SettingsRepository(db)
    res = await db.execute(select(UserSetting).where(UserSetting.user_id == repo.user_id, UserSetting.key == SG.KEY)
                           .execution_options(populate_existing=True))
    row = res.scalar_one_or_none()
    v = json.loads(row.value_json) if row is not None else {}
    return v if isinstance(v, dict) else {}


# SP-509: `plan.suggestions.dismissed` is one JSON dict; every change reads it, changes one entry and writes it
# back. Two at once (several 「不要」 clicked together) collided: the second INSERT of the missing row failed
# (UNIQUE user_id + key → HTTP 500), or a write put back the dict read before the other one's write (that 「不要」
# was lost). One change at a time, per tenant; never take _wlock while holding it (a holder of _wlock may take it).
_slocks: dict = {}


def _slock() -> asyncio.Lock:
    k = _lock_key()
    lk = _slocks.get(k)
    if lk is None:
        lk = _slocks[k] = asyncio.Lock()
    return lk


async def _edit_dismissed(db: AsyncSession, change) -> dict:
    """Read the stored dict, `change(dict) -> dict`, save it when it changed — all under _slock. Returns it."""
    from backend.engine import suggestions as SG
    async with _slock():
        cur = await _dismissed(db)
        new = change(cur)
        if new != cur:
            await _save_setting(db, SG.KEY, new)
        return new


async def _save_setting(db: AsyncSession, key: str, value) -> None:
    from backend.settings.repository import SettingsRepository
    await SettingsRepository(db).set(key, value)
    await db.commit()


async def _accepted(db: AsyncSession) -> list[dict]:
    from backend.engine import b2b as B2B
    from backend.settings.repository import SettingsRepository
    v = await SettingsRepository(db).get(B2B.ACCEPTED_KEY)
    return [e for e in v if isinstance(e, dict)] if isinstance(v, list) else []


def _busy_days(stored: list[dict], week: str) -> set:
    """Days of a week a B2B can't take: a done session, or one of the user's own
    (custom / edited) long, hard or hike sessions — the generator moves its own."""
    end = (dt.date.fromisoformat(week) + dt.timedelta(days=6)).isoformat()
    return {s["day"] for s in stored if s.get("day") and week <= s["day"] <= end and (
        s["state"] == "done" or (s["state"] == "active" and (s["origin"] == "custom" or s["edited"])
                                 and s["kind"] in ("long", "quality", "test", "hike")))}


async def _all_suggestions(db: AsyncSession, inp: dict) -> list[dict]:
    """Every suggestion computed now (dismissed ones included)."""
    from backend.engine import stored_text as ST
    from backend.i18n import _
    from backend.engine import aet_test as AT
    from backend.engine import b2b as B2B
    from backend.engine import plan_prefs as PP
    from backend.engine import suggestions as SG
    stored = await PS.load(db)
    today = _today(inp)
    prefs = PP.load()
    bl = PS.blocked_map(inp)
    act = (inp.get("adapt") or {}).get("first_free") or today
    first = dt.date.fromisoformat(max(act, today))
    PR = prefs if prefs.active else None

    def pairs(sg: dict) -> list[dict]:
        return B2B.pair_options(dt.date.fromisoformat(sg["week"]), first, sg["minutes"], set(bl),
                                PR.allowed if PR is not None else None, PR.cap_weekday if PR is not None else None,
                                _busy_days(stored, sg["week"]), sg.get("long_day"))

    rows = SG.b2b_rows(inp, today, pairs)

    def sim_opts(sg: dict) -> list[dict]:
        from backend.engine import specific_phase as SP
        return SP.sim_day_options(sg, first, set(bl), PR.allowed if PR is not None else None,
                                  PR.cap_weekday if PR is not None else None, lambda w: _busy_days(stored, w))

    rows += SG.race_sim_rows(inp, sim_opts, stored)          # 賽事模擬 (engine/specific_phase.py)
    tests = await _suggestions(db, inp, dismissed={})
    rows += SG.test_rows(tests, R.monday_of(today))
    tpl = _test_templates(inp.get("thresholds") or {}, prefs)
    aet_p = AT.resolve_protocol(prefs.aet_test_protocol, prefs.cap_weekday, prefs.long_cap)

    def scheduled(kind: str, since: str) -> bool:
        return any(s["kind"] == "test" and s["state"] in ("active", "done") and (s.get("day") or "") >= since
                   and AT.is_aet_session(s) == (kind == "aet") for s in stored)

    def days_for(kind: str, earliest: Optional[str]) -> list[dict]:
        sg = {"kind": kind, "replaces_long": kind == "aet" and aet_p == "xu90"}
        return [d for d in suggestion_days(sg, stored, today, prefs, bl) if not earliest or d["day"] >= earliest]

    # 基線測試 (engine/baseline_test.py, SP-71): the fixed 12′ + 3′ CP test and the AeT test, now and
    # every 6–8 weeks — in place of this week's `test` row of the same kind, never both
    base = await _baseline_rows(inp, stored, today, tpl, aet_p, days_for)
    covered = {b["kind"] for b in base}
    SG.carry_easy_power(rows + base)                 # SP-471: the stand-in keeps the easy-power reason
    rows = [r for r in rows if not (r["type"] == "test" and r["kind"] in covered)] + base
    # SP-288: no CP test in a new runner's first weeks (week_plan's cold_start)
    no_cp = {"cp"} if (inp.get("cur") or {}).get("cold_start") else set()
    rows += SG.zone_rows(inp.get("zone") or {}, {t["kind"] for t in tests} | covered | no_cp, scheduled, days_for)
    # the session a zone retest would put in (課表偏好 CP / AeT 測試方式)
    for r in rows:
        for t in r.get("tests") or []:
            src = next((x for x in tpl["aet"] if x["protocol"] == aet_p), None) if t["key"] == "aet" else \
                next((x for x in tpl["cp"] if x["protocol"] == prefs.cp_test_protocol and not x.get("none")),
                     next((x for x in tpl["cp"] if not x.get("none")), None))
            if src:
                t["session"] = {"kind": "test", "title": src["title"], "minutes": src["minutes"],
                                "target": src.get("target"), "detail": src.get("detail"), "source": src.get("source"),
                                "tss": src.get("tss"),
                                "protocol": src.get("protocol_stored") if t["key"] == "aet" else src["protocol"]}
                # (SP-810: in the request's language — the label is a msgid, the template's title stored zh-TW)
                t["label"] = _("{label}：{title}（{m} 分）", label=_(t["label"]), title=ST.shown(src["title"]),
                               m=src["minutes"])
            t["replaces_long"] = t["key"] == "aet" and aet_p == "xu90"
    rows += await run_in_threadpool(_injury_suggestions, inp, today, set(bl), stored)
    rows += await run_in_threadpool(_altitude_suggestions, today)
    # SP-493: the 自動 課表心率區間 switched by itself — told once
    from backend.engine import plan_auto as PA
    from backend.settings.repository import SettingsRepository
    try:
        rows += SG.hr_switch_rows(await SettingsRepository(db).get(PA.HR_ZONE_KEY), today)
    except Exception:                       # noqa: BLE001 — the box must still load
        pass
    return rows


def _open_injuries(today: str) -> list[dict]:
    """The 傷病紀錄 events open today (engine/injuries.py); [] in the demo or when unreadable."""
    from backend.engine import injuries as INJ
    try:
        return [] if INJ.demo_mode() else INJ.active_on(INJ.load_events(), dt.date.fromisoformat(today))
    except Exception:                       # noqa: BLE001 — the box must still load
        return []


async def _baseline_rows(inp: dict, stored: list[dict], today: str, tpl: dict, aet_p: str, days_for) -> list[dict]:
    """基線測試 rows of the box (engine/baseline_test.py; engine/suggestions.baseline_rows). None
    without the review's tests in the inputs, and none for a kind that already has a test ahead
    in the plan (any CP test for cp: two all-out tests are not put in the same weeks)."""
    from backend.engine import aet_test as AT
    from backend.engine import baseline_test as BT
    from backend.engine import suggestions as SG
    if "tests" not in inp:
        return []
    cur = inp.get("cur") or {}
    ctx = {"days_to_a": inp.get("days_to_next_a"), "phase": cur.get("phase"), "mode": cur.get("mode"),
           "injuries": await run_in_threadpool(_open_injuries, today), "cold_start": bool(cur.get("cold_start"))}
    due = BT.due(today, BT.latest(inp.get("tests"), stored, today), ctx)
    ahead = {AT.is_aet_session(s) for s in stored if s["kind"] == "test" and s["state"] == "active"
             and (s.get("day") or "") >= today}
    due = [d for d in due if (d["kind"] == "aet") not in ahead]

    def session_of(kind: str) -> Optional[dict]:
        src = next((x for x in tpl["aet"] if x["protocol"] == aet_p), None) if kind == "aet" else \
            next((x for x in tpl["cp"] if x["protocol"] == BT.CP_PROTOCOL and not x.get("none")), None)
        if not src:
            return None
        return {"kind": "test", "title": src["title"], "minutes": src["minutes"], "target": src.get("target"),
                "detail": src.get("detail"), "source": src.get("source"), "tss": src.get("tss"),
                "protocol": src.get("protocol_stored") if kind == "aet" else src["protocol"],
                "replaces_long": kind == "aet" and aet_p == "xu90"}

    return SG.baseline_rows(due, R.monday_of(today), session_of, lambda kind, rl: days_for(kind, None))


def _altitude_suggestions(today: str) -> list[dict]:
    """高山症預防提醒 (engine/altitude.py, SP-546): 百岳 / ≥ 3,000 m trips (their GPX), 1–7 days away."""
    from backend.engine import altitude as AL
    from backend.engine import suggestions as SG
    from backend.engine.planning import Plan
    try:
        def alts():
            from backend.api.overview import _dataset
            return AL.day_altitudes(_dataset(), dt.date.fromisoformat(today))
        return SG.altitude_rows(Plan.load().events, today, lambda e: AL.event_altitude(e.id, e.days), alts)
    except Exception:                       # noqa: BLE001 — the box must still load
        return []


def _injury_suggestions(inp: dict, today: str, blocked: set, stored: list[dict]) -> list[dict]:
    """傷病紀錄 rows of the box (engine/suggestions.injury_rows) and, when the
    user turned it on, 「跟受傷前很像」 (engine/injury_exposure.alerts)."""
    from backend.engine import activity_tags as AT
    from backend.engine import injuries as INJ
    from backend.engine import suggestions as SG
    if INJ.demo_mode():
        return []
    try:
        events = INJ.load_events()
        rows = SG.injury_rows(events, today, blocked, (inp.get("cur") or {}).get("reentry"),
                              INJ.pain_marks(AT.load()), (inp.get("cur") or {}).get("injury_light"))
    except Exception:                       # noqa: BLE001 — the box must still load
        return []
    try:
        # SP-273: 「看起來好了？」 for an open injury (injuries.done_check; the runs and their marks)
        opened = [e for e in INJ.active_on(events, dt.date.fromisoformat(today)) if not INJ.is_illness(e)]
        if opened:
            from backend.api.overview import _dataset
            since = min(dt.date.fromisoformat(e["onset_date"][:10]) for e in opened) - dt.timedelta(days=28)
            rows += SG.injury_done_rows(events, INJ.foot_log(_dataset(), None, since), today)
    except Exception:                       # noqa: BLE001
        pass
    try:
        from backend.engine.wko5expr.datasource import read_setting
        if events and read_setting(INJ.SETTING_PATTERN, False) is True:
            from backend.api.overview import _dataset
            from backend.engine import injury_exposure as IE
            end = (dt.date.fromisoformat(today) + dt.timedelta(days=7)).isoformat()
            planned = [s for s in stored if s.get("state") == "active" and today <= (s.get("day") or "") < end
                       and s.get("kind") not in ("strength", "rest")]
            rows += IE.alerts(_dataset(), events, dt.date.fromisoformat(today), planned)
    except Exception:                       # noqa: BLE001
        pass
    return rows


async def _tested_fn(db: AsyncSession, inp: dict, dis: dict):
    """SP-507: `tested(kinds, since_day)` for engine/suggestions.visible — a test of these kinds done since (a done
    test session, a test the review found, a measured threshold: threshold_confidence.tested_since). None when no
    稍後提醒 is stored (nothing to check)."""
    from backend.engine import suggestions as SG
    if not any(isinstance(v, dict) and v.get("action") == SG.SNOOZED for v in (dis or {}).values()):
        return None
    stored = await PS.load(db)

    def plan():
        from backend.engine.planning import Plan
        try:
            return Plan.load()
        except Exception:                   # noqa: BLE001 — no measured thresholds to count
            return None
    pl = await run_in_threadpool(plan)
    seen: dict = {}

    def measured(since: str) -> set:
        if since not in seen:
            from backend.engine import threshold_confidence as TC
            try:
                seen[since] = TC.tested_since(pl, since) if pl is not None else set()
            except Exception:               # noqa: BLE001
                seen[since] = set()
        return seen[since]
    return lambda kinds, since: SG.tested(kinds, since, stored, inp.get("tests"), measured(since))


async def _visible(db: AsyncSession, inp: dict, rows: list[dict], dis: Optional[dict] = None,
                   snoozes: bool = True) -> list[dict]:
    """The box's rows: not 不要 / ✕ / 排入, not 稍後提醒 (SP-507: nor after it when the test was done since).
    `snoozes=False`: 稍後提醒 left out — the 課表's 排入測試 ▸ and its 排入 still offer a held test (SP-507 R1)."""
    from backend.engine import suggestions as SG
    dis = await _dismissed(db) if dis is None else dis
    if not snoozes:
        return SG.visible(rows, dis, snoozes=False)
    return SG.visible(rows, dis, tested_fn=await _tested_fn(db, inp, dis))


@router.get("/suggestions")
async def suggestions(db: AsyncSession = Depends(get_db)):
    from backend.engine import plan_auto as PA
    from backend.engine import suggestions as SG
    inp = await _inputs(db)
    await PA.check_hr_model(db, inp)          # SP-493: a switch 自動 made is recorded (and told) on any page
    rows = await _all_suggestions(db, inp)
    kept = await _edit_dismissed(db, lambda dis: SG.prune(dis, rows, _today(inp)))
    vis = await _visible(db, inp, rows, kept)
    from backend.accounts import viewing as VW
    owner_only = VW.owner_only()                # SP-947: a viewing coach can't say the student's injury is healed
    if owner_only:
        vis = [{**r, "owner_only": owner_only} if r["type"] == "injury_done" else r for r in vis]
    if VW.hides_injury():                       # SP-948: without 「看傷病紀錄」 the injury rows aren't the coach's
        rows = [r for r in rows if r["type"] not in VW.INJURY_ROWS]
        vis = [r for r in vis if r["type"] not in VW.INJURY_ROWS]
    shown = {r["id"] for r in vis}
    # SP-507 R1: the tests 稍後提醒 holds, whole — the 課表's 排入測試 ▸ still offers them (schedule.html sugCount)
    held = [r for r in SG.visible(rows, kept, snoozes=False) if r["id"] not in shown and r["type"] in SG.TEST_TYPES]
    return _shown_box({"today": _today(inp), "suggestions": vis, "count": len(vis),
                       "declined": SG.declined(rows, vis, kept), "snoozed": SG.snoozed(rows, vis, kept),
                       "snoozed_tests": held})


def _shown_box(out: dict) -> dict:
    """SP-810: the suggestion box in the request's language. Its rows come from the inputs, which are built
    in zh-TW (one cache for every language: the race simulation, the zone tests' titles, reasons and
    conditions), so the texts — 「help」 too — are shown at read time (engine/stored_text), as _shown does
    for the plan. zh-TW: as it is."""
    from backend.engine import stored_text as ST
    from backend.i18n import DEFAULT_LOCALE, current_locale
    if current_locale() == DEFAULT_LOCALE:
        return out
    return ST.shown_tree(out, keys=ST.TEXT_KEYS | {"help"})


@router.post("/suggestions/dismiss")
async def dismiss_suggestion(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """不要 (declined) / ✕ (dismissed) / 稍後提醒 (snoozed, SP-507: SNOOZE_DAYS; the row's tests are kept so a test
    done meanwhile keeps it away)."""
    from backend.engine import suggestions as SG
    sid, action = str(body.get("id") or ""), body.get("action") or "dismissed"
    if action not in ("declined", "dismissed", SG.SNOOZED):
        raise HTTPException(400, "action must be declined, dismissed or snoozed")
    if not sid:
        raise HTTPException(400, "id required")
    inp = await _inputs(db)
    week = sid.split(":")[-1] if sid.startswith(SG.WEEKLY) else None
    tests = None
    if action == SG.SNOOZED:
        row = next((r for r in await _all_suggestions(db, inp) if r["id"] == sid), None)
        if row is None:
            raise HTTPException(400, "現在沒有這個建議（可能已經排入或關掉了）")
        tests = SG.test_kinds(row)
    now = dt.datetime.now()
    stored = await _edit_dismissed(db, lambda dis: SG.record(dis, sid, action, now, week, tests))
    return {"id": sid, "action": action, "today": _today(inp),
            **({"until": stored[sid]["until"]} if action == SG.SNOOZED else {})}


@router.get("/suggestions/declined-tests")
async def declined_tests(db: AsyncSession = Depends(get_db)):
    """SP-515: the tests 「不要」 took out of the box for good (any week) — the settings page's 「不再建議的測試」."""
    from backend.engine import suggestions as SG
    return {"tests": SG.declined_tests(await _dismissed(db))}


@router.post("/suggestions/restore")
async def restore_test(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """SP-515: 恢復 {key: "test:cp"} — the box suggests that test again (when it is due)."""
    from backend.engine import suggestions as SG
    from backend.i18n import _
    key = str(body.get("key") or "")
    if key not in {t["key"] for t in SG.declined_tests(await _dismissed(db))}:
        raise HTTPException(400, _("這個測試沒有按過「不要」"))
    kept = await _edit_dismissed(db, lambda dis: SG.restore(dis, key))
    return {"key": key, "tests": SG.declined_tests(kept)}


@router.post("/suggestions/accept")
async def accept_suggestion(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    # SP-947: 「好了」 on 「看起來好了？」 writes the injury log (_accept_injury_done) — the student's own, read only
    # to a viewing coach whatever the switches (the gate lets this route through on 「改課表」). Checked out here,
    # before _stored_texts, so the refusal is in the request's language.
    from backend.accounts import viewing as VW
    if str(body.get("id") or "").split(":", 1)[0] == "injury_done":
        refused = VW.readonly()
        if refused is not None:
            from fastapi.responses import JSONResponse
            return JSONResponse(refused, status_code=403)
    return await _accept_suggestion(body, db)


@_stored_texts
async def _accept_suggestion(body: dict, db: AsyncSession):
    from backend.engine import suggestions as SG
    sid, day = str(body.get("id") or ""), body.get("day")
    tpl = body.get("template") or None          # 排入測試 ▸ a template (the calendar's context menu)
    inp = await _inputs(db)
    rows = await _all_suggestions(db, inp)
    # SP-507 R1: a 稍後提醒 does not stop 排入 (the 課表's 排入測試 ▸ offers a held test)
    sg = next((r for r in await _visible(db, inp, rows, snoozes=False) if r["id"] == sid), None)
    if sg is None:
        raise HTTPException(400, "現在沒有這個建議（可能已經排入或關掉了）")
    if sg["type"] == "b2b":
        out = await _accept_b2b(db, inp, sg, day)
    elif sg["type"] == "race_sim":
        out = await _accept_race_sim(db, inp, sg, day)
    elif sg["type"] == "test":
        tests = await _suggestions(db, inp, dismissed={})
        t = next((x for x in tests if x["kind"] == sg["kind"]), None)
        out = {"sessions": [await _schedule_test(db, inp, t, day, tpl, sg["kind"])]}
    elif sg["type"] == "zone_test":
        t = next((x for x in sg.get("tests") or [] if x["key"] == body.get("test")), None)
        if t is None or not t.get("session"):
            raise HTTPException(400, "要選一個測試")
        out = {"sessions": [await _schedule_test(db, inp, {"days": [{"day": o["day"]} for o in t["options"]],
                                                           "session": t["session"],
                                                           "replaces_long": t.get("replaces_long")}, day,
                                                 tpl, t["key"])]}
    elif sg["type"] == "baseline":
        out = {"sessions": [await _schedule_test(db, inp, {"days": [{"day": o["day"]} for o in sg["options"]],
                                                           "session": sg["session"],
                                                           "replaces_long": sg.get("replaces_long")}, day,
                                                 tpl, sg["kind"])]}
    elif sg["type"] == "injury_rest":
        out = await _accept_injury_rest(db, sg)
    elif sg["type"] == "injury_done":
        out = await _accept_injury_done(db, sg)
    else:
        raise HTTPException(400, "這個建議沒有可以排的東西")
    week = sid.split(":")[-1] if sid.startswith(SG.WEEKLY) else None
    await _edit_dismissed(db, lambda dis: SG.record(dis, sid, "accepted", dt.datetime.now(), week))
    return {"id": sid, **out}


@router.get("/test-options")
async def test_options(day: str, db: AsyncSession = Depends(get_db)):
    """排入測試 ▸ on an empty calendar day: the active test suggestions (the floating box's
    CP / AeT / zone retest items, and the ones 稍後提醒 holds — SP-507 R1), each with ok / the reason this day doesn't suit it, and
    its templates (推薦 first). Accept = POST /suggestions/accept {id, day, test?, template}."""
    from backend.engine import plan_prefs as PP
    from backend.engine import suggestions as SG
    day = _iso_day(day)
    inp = await _inputs(db)
    today = _today(inp)
    stored = await PS.load(db)
    prefs = PP.load()
    bl = PS.blocked_map(inp)
    vis = await _visible(db, inp, await _all_suggestions(db, inp), snoozes=False)    # SP-507 R1: 稍後提醒 too
    due = {t["kind"]: t for t in await _suggestions(db, inp, dismissed={})}
    out = []
    for r in vis:
        if r["type"] == "test":
            ents = [(r["kind"], None, r["title"], r.get("options") or [], bool((due.get(r["kind"]) or {}).get("replaces_long")),
                     None)]
        elif r["type"] == "baseline":
            ents = [(r["kind"], None, r["title"], r.get("options") or [], bool(r.get("replaces_long")), None)]
        elif r["type"] == "zone_test":
            ents = [(t["key"], t["key"], t.get("label") or t["key"], t.get("options") or [], bool(t.get("replaces_long")),
                     r.get("earliest")) for t in r.get("tests") or [] if t.get("session")]
        else:
            continue
        for kind, test, label, opts, rl, earliest in ents:
            ok = day in {o["day"] for o in opts}
            out.append({"id": r["id"], "type": r["type"], "kind": kind, "test": test, "label": label, "ok": ok,
                        "reason": "" if ok else day_reason({"kind": kind, "replaces_long": rl}, stored, today, prefs, bl,
                                                           day, earliest),
                        "note": next((o.get("note") or "" for o in opts if o["day"] == day), ""),
                        "templates": await test_templates_for(kind, day, db)})
    return {"day": day, "options": out}


def _b2b_generated(inp: dict, week: str) -> list[dict]:
    """The generator's accepted B2B days of `week` (long / long2, pinned, decorated, with
    the 負重訓練 pack) — what gets stored as the user's sessions."""
    from backend.engine import b2b as B2B
    for w in [inp.get("cur") or {}] + list(inp.get("weeks") or []):
        ws = (w.get("week") or {}).get("start") or w.get("start")
        if ws == week and (w.get("b2b") or {}).get("accepted"):
            return sorted((s for s in w.get("sessions") or [] if s.get("id") in ("long",) + B2B.FOLLOWERS),
                          key=lambda s: s["id"])
    return []


def _b2b_fallback(inp: dict, sg: dict, days: list[str]) -> list[dict]:
    """The two days from the suggestion alone (the generator didn't plan the week)."""
    from backend.engine import b2b as B2B
    from backend.engine.hr_profile import easy_cap_measured
    rate = float(((inp.get("cur") or {}).get("tss_per_category") or {}).get("trail") or 55.0) / 60.0
    long_s = {"id": "long", "kind": "long", "title": "LSD（山路）", "minutes": sg["minutes"][0],
              "tss": round(rate * sg["minutes"][0], 1), "detail": "", "target": "", "source": "", "terrain": None}
    ss = [long_s] + B2B.followers(long_s, {"minutes": sg["minutes"]})
    B2B.decorate(ss, {"event": {"name": sg.get("event"), "days": sg.get("event_days") or 2,
                                "kind": sg.get("event_kind")}, "weeks_out": sg.get("weeks_out")},
                 (inp.get("thresholds") or {}).get("aet"),
                 aet_measured=easy_cap_measured(inp.get("thresholds")))
    for s, d in zip(ss, days):
        s["day"] = d
    return ss


async def _accept_b2b(db: AsyncSession, inp: dict, sg: dict, day: Optional[str]) -> dict:
    from backend.engine import b2b as B2B
    from backend.engine import plan_auto as PA
    opt = next((o for o in sg.get("options") or [] if o["day"] == day), None)
    if opt is None:
        raise HTTPException(400, "這兩天不適合排 B2B（不是連續的可練日、在不排課日期內，或已經有你自己的課）")
    days = [opt["day"], opt["end"]]
    acc = [e for e in await _accepted(db) if e.get("week") != sg["week"]]
    entry = {"week": sg["week"], "days": days, "minutes": list(sg["minutes"]),
             "at": dt.datetime.now().isoformat(timespec="seconds"), "uids": []}
    await _save_setting(db, B2B.ACCEPTED_KEY, acc + [entry])
    inp2 = await _inputs(db)                        # the generator plans the week around the two days
    gen = _b2b_generated(inp2, sg["week"]) or _b2b_fallback(inp2, sg, days)
    added = []
    try:
        async with _wlock():
            for s, d in zip(gen, days):
                data = {k: s.get(k) for k in ("kind", "title", "minutes", "target", "detail", "source", "tss",
                                              "terrain") if s.get(k) is not None}
                added.append(await PS.add(db, {**data, "day": d}, _today(inp2), blocked=PS.blocked_map(inp2),
                                          cp=_cp(inp2)))
            # the week's long run is B2B day 1 now: the user's edited copy of it goes too
            end = (dt.date.fromisoformat(sg["week"]) + dt.timedelta(days=6)).isoformat()
            for s in await PS.load(db):
                if (s["state"] == "active" and s.get("gen_key") == "long" and s.get("edited")
                        and s.get("day") and sg["week"] <= s["day"] <= end):
                    await PS.delete(db, s["uid"])
            entry["uids"] = [a["uid"] for a in added]
            await _save_setting(db, B2B.ACCEPTED_KEY, acc + [entry])
            await PA.page_reconcile(db, inp2)       # a 課表待確認 proposal is waiting: don't apply it here
    except PS.PlanError as e:
        await _save_setting(db, B2B.ACCEPTED_KEY, acc)
        raise _err(e)
    return {"sessions": added, "accepted": entry}


async def _accept_race_sim(db: AsyncSession, inp: dict, sg: dict, day: Optional[str]) -> dict:
    """賽事模擬 (engine/specific_phase.py): the day (or day pair) becomes the user's
    session(s); the generator's long day (and B2B day 2) of that week is tombstoned —
    the simulation is that week's long day."""
    from backend.engine import plan_auto as PA
    opt = next((o for o in sg.get("options") or [] if o["day"] == day), None)
    if opt is None:
        raise HTTPException(400, "這天不適合排賽事模擬（不是可練日、在不排課日期內，或已經有你自己的課）")
    days = [opt["day"]] + ([opt["end"]] if sg.get("multi") and opt.get("end") else [])
    week = R.monday_of(days[0])
    end = (dt.date.fromisoformat(week) + dt.timedelta(days=6)).isoformat()
    added = []
    try:
        async with _wlock():
            for s, d in zip(sg.get("sessions") or [], days):
                data = {k: v for k, v in s.items() if v is not None}
                added.append(await PS.add(db, {**data, "day": d}, _today(inp), blocked=PS.blocked_map(inp),
                                          cp=_cp(inp)))
            for s in await PS.load(db):
                if (s["state"] == "active" and s.get("origin") == "auto" and s.get("gen_key") in ("long", "long2")
                        and s.get("day") and week <= s["day"] <= end):
                    await PS.delete(db, s["uid"])
            await PA.page_reconcile(db, inp)
    except PS.PlanError as e:
        raise _err(e)
    return {"sessions": added}


async def _b2b_cancelled(db: AsyncSession, uid: str) -> Optional[dict]:
    """A deleted B2B day cancels the accepted B2B: the other day goes too, the week is
    regenerated, and the suggestion stays declined for that week."""
    from backend.engine import b2b as B2B
    from backend.engine import suggestions as SG
    acc = await _accepted(db)
    hit = next((e for e in acc if uid in (e.get("uids") or [])), None)
    if hit is None:
        return None
    for other in hit.get("uids") or []:
        if other != uid:
            try:
                await PS.delete(db, other)
            except PS.PlanError:
                pass
    await _save_setting(db, B2B.ACCEPTED_KEY, [e for e in acc if e is not hit])
    await _edit_dismissed(db, lambda dis: SG.record(dis, f"b2b:{hit['week']}", "declined", dt.datetime.now(),
                                                    hit["week"]))
    return hit


async def _b2b_moved(db: AsyncSession, uid: str, day: str) -> None:
    """A B2B day moved by the user: the accepted entry follows (the generator plans around it)."""
    from backend.engine import b2b as B2B
    acc = await _accepted(db)
    for e in acc:
        if uid in (e.get("uids") or []):
            i = e["uids"].index(uid)
            days = list(e["days"])
            if i < len(days):
                days[i] = day
                e["days"] = days
                await _save_setting(db, B2B.ACCEPTED_KEY, acc)
            return


@router.post("/steps-preview")
async def steps_preview(body: dict = Body(...)):
    """The editor's 「目標用：自動／心率／功率」 preview: each step with its resolved target
    (engine/target_policy.py → sync/coros_workouts steps), nothing stored or sent."""
    from backend.engine import plan_prefs as PP
    from backend.engine import target_policy as TP
    from backend.i18n import _
    inp = await _inputs()
    th = inp.get("thresholds") or {}
    s = {k: body.get(k) for k in ("kind", "title", "minutes", "target", "detail", "source", "terrain", "protocol",
                                  "variant_key", "variant_reps", "variant_blocks", "variant_adj", "heat")}
    tb = body.get("target_basis")
    s["target_basis"] = tb if tb in TP.CHOSEN else None
    pol = TP.target_policy(s, PP.load(), th)
    s["basis"] = pol["basis"]
    try:
        lines = CW.step_lines(CW.session_steps({**s, "minutes": int(s.get("minutes") or 0)}, CW.Thresholds.of(th)))
    except CW.Unsupported as e:
        lines = [_("不推送：{why}", why=str(e))]
    return {"policy": pol, "lines": lines, "label": _basis_label(pol)}


# ---------------------------------------------------------------------------
# the structured editor (engine/workout_steps.py; docs/plans/workout-editor.plan.md)
#
#   POST /api/v1/overview/plan/steps/derive          {uid?, session fields} -> the stored
#        structure, or one derived from the kind / variant / text (nothing stored) + context
#        (thresholds, zones with today's numbers, 目標用 policy, the day's cap)
#   POST /api/v1/overview/plan/steps/check           {session fields, steps} -> resolved
#        targets, run order for the chart, totals / TSS 估, issues, the watch preview
#   GET  /api/v1/overview/plan/steps/templates       插入範本: library main sets, tests, strides
#   GET  /api/v1/overview/plan/steps/templates/recs  its 「推薦」 block for one session (template_recs.py)
#   GET  /api/v1/overview/plan/sessions/{uid}/coros-preview   「推到手錶會長這樣」
#   PATCH /sessions/{uid} {steps, steps_force?}: errors → 422 {"errors": [...]} unless forced
# ---------------------------------------------------------------------------

STEP_FIELDS = ("kind", "title", "minutes", "target", "detail", "source", "terrain", "protocol", "day",
               "variant_key", "variant_reps", "variant_blocks", "variant_adj", "rung_key", "heat", "target_basis",
               "climb_per_km", "distance_km", "climb_m", "swap")
_tp_cache: dict = {}


def _speeds() -> dict:
    """The athlete's easy road speed and trail EP speed (engine/equivalence.py, the same
    model as 同負荷換算) for the time of a distance step; {} when unavailable (tests
    replace this)."""
    try:
        m = (_equivalence() or {}).get("model") or {}
        tr = (m.get("modes") or {}).get("trail") or {}
        return {"v_easy": m.get("v_flat_kmh"), "v_easy_src": m.get("v_flat_source") or "",
                "ep_kmh": tr.get("ep_kmh")}
    except Exception:                       # noqa: BLE001 — speeds are optional
        return {}


def _grade_curve():
    """SP-861: the race calculator's personal grade model as the route charts' descent curve
    (user_templates.GradeCurve; the calculator's memoised fit, api/racepower._grade_models); None when
    there is nothing to fit from (Minetti + SP-639's steep-descent rule then). Tests replace this."""
    from backend.api import racepower as RP
    from backend.engine import user_templates as UT
    try:
        return UT.grade_curve(RP._grade_models())
    except Exception:                       # noqa: BLE001 — no model: the old rule
        return None


async def _with_grade(c):
    """The step context with the personal descent curve (the route paths only: the first fit of the
    day is the calculator's, off the event loop)."""
    c.grade = await run_in_threadpool(_grade_curve)
    return c


def _climb_per_km(s: dict) -> Optional[float]:
    for k in ("climb_per_km",):
        try:
            if s.get(k) is not None:
                return float(s[k])
        except (TypeError, ValueError):
            pass
    try:
        if s.get("distance_km") and s.get("climb_m") is not None:
            return float(s["climb_m"]) / float(s["distance_km"])
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return None


def _tpace() -> Optional[float]:
    """Threshold pace in s/km (thresholds.estimate_tpace: 推估), cached per dataset day; None
    when it can't be estimated (tests replace this)."""
    try:
        from backend.api.overview import _dataset
        from backend.engine import overview as O
        from backend.engine import thresholds as T
        ds = _dataset()
        today = O.day_to_date(ds.today)
        key = (*_tenancy.ds_key(ds), today)
        if key not in _tp_cache:
            v = (T.estimate_tpace(ds, today) or {}).get("value")
            _tp_cache.clear()
            _tp_cache[key] = float(v) * 60.0 if v else None
        return _tp_cache[key]
    except Exception:                       # noqa: BLE001 — pace is optional
        return None


_wh_cache: dict = {}


def _walk_hint(inp: dict) -> Optional[dict]:
    """SP-298: the numbers of 「照你輕鬆心率的爬升速度（約 N m/h），坡度超過約 X% 用走的比較省」
    (engine/walk_hint.compute at the plan's easy-run cap), cached per dataset day and cap; None
    without enough climbs or when it can't be computed (the hint is optional)."""
    try:
        from backend.api.overview import _dataset
        from backend.engine import overview as O
        from backend.engine import walk_hint as WH
        ds = _dataset()
        today = O.day_to_date(ds.today)
        cap = (inp.get("thresholds") or {}).get("aet")
        key = (*_tenancy.ds_key(ds), today, cap)
        if key not in _wh_cache:
            v = WH.compute(ds, today, cap)
            _wh_cache.clear()
            _wh_cache[key] = v
        return _wh_cache[key]
    except Exception:                       # noqa: BLE001 — a hint, never an error
        return None


TPACE_CHART = "friel-pace-zones"           # views/periodization.json: Friel pace zones (shows the estimate)


@functools.lru_cache(maxsize=1)
def tpace_link() -> Optional[str]:
    """The viewer deep link to where threshold pace is estimated and shown (the Friel
    pace-zone chart, enlarged); None when the view isn't there."""
    import json
    from pathlib import Path
    from urllib.parse import urlencode
    try:
        p = Path(__file__).resolve().parents[2] / "views" / "periodization.json"
        v = json.loads(p.read_text("utf-8"))
        for di, d in enumerate(v.get("dashboards") or []):
            for ci, c in enumerate(d.get("charts") or []):
                if c.get("id") == TPACE_CHART:
                    return "/api/v1/static/charts.html?" + urlencode({"view": v["name"], "dash": di, "chart": ci})
    except (OSError, ValueError, KeyError):
        pass
    return None


def pace_note(s: dict, thresholds: Optional[dict]) -> Optional[str]:
    """The push preview's note for a session whose stored steps have % / zone pace targets
    while there is no threshold pace (those steps reach the watch with no pace target)."""
    from backend.engine import workout_steps as WS
    if (thresholds or {}).get("tpace") or not s.get("steps"):
        return None
    try:
        return WS.no_tpace_text() if WS.needs_tpace(WS.normalize(s["steps"])) else None
    except WS.StepsError:
        return None


def _session_of(body: dict, stored: Optional[dict]) -> dict:
    s = dict(stored or {})
    for k in STEP_FIELDS:
        if k in body and body[k] is not None:
            s[k] = body[k]
    if body.get("target_basis") in ("auto", "", None) and "target_basis" in body:
        s["target_basis"] = None
    s["minutes"] = int(s.get("minutes") or 0)
    return s


async def _steps_env(s: dict, inp: dict, stored: Optional[dict] = None) -> dict:
    """The editor's / push preview's context of session `s`. `stored`: the session as stored (the TSS per
    hour its easy steps count at, SP-437: engine/session_structure.edit_rate; None = `s` itself)."""
    from backend.engine import interval_library as IL
    from backend.engine import plan_prefs as PP
    from backend.engine import target_policy as TP
    from backend.engine import workout_steps as WS
    prefs = PP.load()
    th = dict(inp.get("thresholds") or {})
    th["tpace"] = await run_in_threadpool(_tpace)
    pol = TP.target_policy(s, prefs, th)
    sp = dict(await run_in_threadpool(_speeds))
    # 越野跑 (kind hike) and trail sessions: effort distance with the session's climb
    sp["terrain"] = "trail" if s.get("kind") == "hike" or s.get("terrain") in ("trail", "hike") else "road"
    sp["climb_per_km"] = _climb_per_km(s)
    c = WS.Ctx.of(th, pol["basis"], bool(pol.get("hr_cap")), sp, walk=pol["type"] == "walk",
                  hill=pol["type"] == "hill")
    # the push target's end conditions (sync/workout_targets; 「負荷」 only where it has one)
    prov = _provider()
    c.end_conditions, c.provider_label = tuple(prov.capabilities.end_conditions), prov.label
    c.ep_power = WS.ep_power_of(prefs)       # SP-632: 課表偏好「可跑坡目標」 (the COROS preview's Effort Pace legs)
    # SP-437 (Q1 A): warm-up / cool-down / rests / easy steps at this runner's own TSS per hour
    from backend.engine import session_structure as SST
    c.easy_tph = SST.edit_rate(s, stored if stored is not None else s, th,
                               (inp.get("cur") or {}).get("tss_per_category"), prefs)
    rung = None
    if s.get("kind") == "quality":
        rung = s.get("rung_key") or getattr(IL.get(s.get("variant_key")), "rung", None)
        from backend.engine import session_suggest as SS
        if s.get("swap") == SS.LOCKED:
            # SP-628: the dialog's own Zone 5 session before the track opened (stored, or the new one the
            # dialog filled in: its body says so) — no 「這堂算進階」. A Zone 5 template inserted by hand is
            # not this one (SP-628 R2): it counts as before
            rung = None
    cap = day_cap(prefs, s.get("day")) if s.get("kind") not in ("test",) else None
    return {"ctx": c, "th": th, "policy": pol, "cap": cap, "cap_mode": getattr(prefs, "cap_mode", "soft"),
            "rung": rung if rung in IL.LIBRARY else None, "provider": prov.describe()}


def _provider():
    """The active workout provider (setting plan.push.provider; sync read like the engine's)."""
    from backend.engine.wko5expr.datasource import read_setting
    return WT.resolve(read_setting(WT.SETTING_KEY, WT.DEFAULT))


def _rpe_load_ctx() -> dict:
    from backend.engine import rpe_load as RL
    m = RL.current()
    # each level's TSS per hour in effect (default IF² × 100 or the athlete's fit, SP-57 2026-10-07)
    return {"levels": RL.levels(m), "min_range": list(RL.MIN_RANGE), "fitted": m.fitted, "n": m.n}


def _hr_scale_ctx() -> Optional[dict]:
    from backend.engine import hr_power_calib as HPC
    try:
        return HPC.describe()
    except Exception:                       # noqa: BLE001 — a hint for the mini charts, never an error
        return None


def _basis_label(pol: dict) -> str:
    """「目標用：功率（…）」 in the request's language (SP-906; the why is a stored-language text too)."""
    from backend.engine import stored_text as ST
    from backend.engine import target_policy as TP
    from backend.i18n import _
    return _("目標用：{label}（{why}）", label=_(TP.LABEL[pol["basis"]]), why=ST.shown(pol["why"]))


def _context(env: dict) -> dict:
    from backend.engine import stored_text as ST
    from backend.engine import workout_steps as WS
    from backend.i18n import _
    th, pol = env["th"], env["policy"]
    # SP-906: the editor's server texts in the request's language (the sources were made with the zh-TW inputs)
    return {"thresholds": {k: ST.shown(th.get(k)) if k.endswith("_source") else th.get(k)
                           for k in ("cp", "lthr", "aet", "tpace", "cp_source", "lthr_source", "aet_source",
                                     "thr_warn", "aet_measured")},
            "tpace_link": tpace_link(),
            # SP-954: no power meter (③, engine/power_state.py) — the editor offers no power target (a stored one
            # stays as it is); a power meter again brings the option back
            "power_meter": ((th.get("power_state") or {}).get("meter", True) is not False),
            "zones": WS.zones_table(env["ctx"]), "policy": pol,
            "basis_label": _basis_label(pol),
            "cap": env["cap"], "cap_mode": env["cap_mode"], "rung": env["rung"],
            "kinds": {k: _(v) for k, v in WS.KIND_LABEL.items()}, "types": {k: _(v) for k, v in WS.TYPE_LABEL.items()},
            # the editor's 時長類型 dropdown: the provider's end conditions + labels (SP-38)
            "provider": env.get("provider"), "load_kinds": list(WS.LOAD_KINDS), "load_range": list(WS.LOAD_RANGE),
            # 「負荷」 entered by feel (SP-57, engine/rpe_load.py): the five levels and their TSS per hour in effect
            "rpe_load": _rpe_load_ctx(),
            # SP-642: heart rate on the chart's common scale (the runner's own relation or 推估) — the
            # template menu's mini charts interpolate its points; the fit stays on the server
            "hr_scale": _hr_scale_ctx(),
            "rules": {"z5_min_rep_s": WS.Z5_MIN_REP_S, "z3_min_rep_s": WS.Z3_MIN_REP_S,
                      "z5_max_rest_s": WS.Z5_MAX_REST_S, "coros_max_steps": WS.COROS_MAX_STEPS}}


@router.post("/steps/derive")
async def steps_derive(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import workout_steps as WS
    from backend.i18n import _
    inp = await _inputs()
    stored = next((x for x in await PS.load(db) if x["uid"] == body.get("uid")), None) if body.get("uid") else None
    s = _session_of(body, stored)
    env = await _steps_env(s, inp, stored)
    if stored and stored.get("steps") and not body.get("rederive"):
        return {"steps": stored["steps"], "derived": False, "context": _context(env)}
    d = WS.derive(s, env["th"])
    return {"steps": d, "derived": True, "context": _context(env),
            "reason": "" if d else _("這種課不推到手錶，或標題看不出結構（用「＋ 步驟」自己排）")}


def _norm_or_400(steps):
    from backend.engine import workout_steps as WS
    try:
        return WS.normalize(steps)
    except WS.StepsError as e:
        raise HTTPException(400, {"errors": e.errors})


@router.post("/steps/check")
async def steps_check(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import workout_steps as WS
    inp = await _inputs()
    stored = next((x for x in await PS.load(db) if x["uid"] == body.get("uid")), None) if body.get("uid") else None
    s = _session_of(body, stored)
    st = _norm_or_400(body.get("steps"))
    env = await _steps_env(s, inp, stored)
    out = {**WS.view(st, env["ctx"], env["cap"], env["cap_mode"], env["rung"]),
           "basis_label": _basis_label(env["policy"]), "policy": env["policy"]}
    # SP-906: the 目標 the dialog writes from `summary` is stored as zh-TW (`summary_src`: the page sends it back)
    with _src_locale():
        src = WS.steps_text(st, env["ctx"])
    if src != out.get("summary"):
        out["summary_src"] = src
    # SP-274 / SP-277: the LTHR / HRmax badge for this session (never on a test session)
    from backend.engine import threshold_confidence as TC
    out["thr_warn"] = TC.session_warn(env["th"].get("thr_warn"), s, st.get("items"), out.get("resolved"),
                                      bool(env["th"].get("aet_measured")))
    if s.get("kind") == "quality":
        # the family these steps read as (SP-79: the 類型's 「步驟看起來像…」 hint)
        out["family"] = WTPL.family_of(st.get("items") or [], env["th"])
    if st.get("route") or st.get("tpl"):
        # made from a user template with a route GPX: the chart on the route's distance axis, the
        # session's own copy of the profile first (it outlives the template), else the template's
        from backend.engine import user_templates as UT
        prof = st.get("route") or await UT.profile_of(db, st["tpl"])
        out["elev"] = UT.route_elevation(st, await _with_grade(env["ctx"]), prof) if prof else None
    return out


@router.get("/steps/templates")
async def steps_templates(db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    from backend.engine import workout_steps as WS
    return _shown(WS.templates(user={"templates": await UT.list_all(db), "cats": await UT.custom_cats(db)},
                               warm_floor_s=_warm_floor_s()))


def _warm_floor_s() -> int:
    """每堂課前加熱身 (SP-364, engine/warmup.py): the inserted templates' warm-up floor, seconds."""
    from backend.engine import plan_prefs as PP
    from backend.engine.warmup import floor_min
    return floor_min(PP.load()) * 60


# ---------------------------------------------------------------------------
# the user's own templates (engine/user_templates.py; 範本 page static/templates.html, SP-36)
#
#   GET    /steps/templates/user                   {templates, cats (built-in + custom)}
#   POST   /steps/templates/user                   {name, cats, steps, target_basis?, note?}
#   POST   /steps/templates/user/copy              {key}: a built-in 插入範本 row → 我的範本
#   PATCH  /steps/templates/user/{id}              any of name / cats / steps / target_basis / note
#   DELETE /steps/templates/user/{id}
#   POST   /steps/templates/user/{id}/gpx          upload / replace the training route (multipart file)
#   DELETE /steps/templates/user/{id}/gpx
#   GET    /steps/templates/user/{id}/gpx/file     the stored file
#   GET    /steps/templates/user/{id}/gpx/segments the 坡段表: segments + climbs with pace / time (SP-639)
#   POST   /steps/templates/cats {label} · PATCH / DELETE /steps/templates/cats/{cid}
#   POST   /sessions/{uid}/save-as-template        {name, cats, steps?}: the session's structure
#          (the body's — the editor's current one —, else the stored, else derived)
# ---------------------------------------------------------------------------

def _tpl_err(e) -> HTTPException:
    return HTTPException(e.status, {"errors": e.errors} if e.status != 404 else e.errors[0])


async def _tpl_call(fn, *a, **kw):
    from backend.engine import user_templates as UT
    try:
        return await fn(*a, **kw)
    except UT.TemplateError as e:
        raise _tpl_err(e)


@router.get("/steps/templates/user")
async def user_templates_list(db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    from backend.engine import workout_steps as WS
    from backend.engine import workout_templates as WTP
    qb = WS.quality_auto_basis()            # SP-84: a 強度課's 「自動」, the same call as 插入範本's
    return {"templates": [{**t, "row": UT.row(t, qb)} for t in await UT.list_all(db)],
            "cats": WTP.cats() + await UT.custom_cats(db), "target_types": WS.target_type_list(),
            "limits": {"name": UT.NAME_MAX, "cat": UT.CAT_MAX, "cats": UT.MAX_CATS, "templates": UT.MAX_TEMPLATES}}


@router.post("/steps/templates/user")
async def user_templates_create(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    return await _tpl_call(UT.create, db, body)


def _builtin_row(key: str) -> Optional[dict]:
    from backend.engine import workout_steps as WS
    for g in WS.templates()["groups"]:
        for r in g["rows"]:
            if r["key"] == key:
                return {**r, "cat": g["cat"]}
    return None


@router.post("/steps/templates/user/copy")
async def user_templates_copy(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """「複製成我的範本」: a built-in row (read-only) becomes the user's own, to change."""
    from backend.engine import user_templates as UT
    from backend.i18n import _
    r = _builtin_row(str(body.get("key") or ""))
    if r is None:
        raise HTTPException(404, _("找不到這個範本"))
    name = str(body.get("name") or "").strip() or r["title"] or r["label"]
    data = {"name": name[:UT.NAME_MAX], "cats": body.get("cats") or [r["cat"]], "steps": {"items": r.get("full") or r["items"]},
            "target_basis": r.get("basis") if r.get("basis") in UT.BASES else None,
            "note": r.get("src") or ""}
    return await _tpl_call(UT.create, db, data, copied_from=r["key"])


@router.patch("/steps/templates/user/{tid}")
async def user_templates_update(tid: int, body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    return await _tpl_call(UT.update, db, tid, body)


@router.delete("/steps/templates/user/{tid}")
async def user_templates_delete(tid: int, db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    return await _tpl_call(UT.delete, db, tid)


@router.post("/steps/templates/user/{tid}/gpx")
async def user_templates_gpx(tid: int, file: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    from backend.engine.racepower import gpx as GPX
    data = await file.read(GPX.MAX_BYTES + 1)
    await _tpl_call(UT.get, db, tid)                   # 404 before the parse
    try:
        got = await run_in_threadpool(UT.parse_profile, data, file.filename or "")
    except UT.TemplateError as e:
        raise _tpl_err(e)
    return await _tpl_call(UT.save_gpx, db, tid, data, file.filename or "", parsed=got)


@router.delete("/steps/templates/user/{tid}/gpx")
async def user_templates_gpx_delete(tid: int, db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    return await _tpl_call(UT.delete_gpx, db, tid)


@router.get("/steps/templates/user/{tid}/gpx/segments")
async def user_templates_gpx_segments(tid: int, db: AsyncSession = Depends(get_db)):
    """SP-639: the template route's grade segments and climbs (stored at upload; recomputed for one
    uploaded before), each with the pace / time / GAP / power at the easy run and at the template's
    main-set intensity (user_templates.course_table; the athlete's speeds as the step chart's)."""
    from backend.engine import user_templates as UT
    from backend.engine import workout_steps as WS
    from backend.i18n import _
    course = await _tpl_call(UT.course_of, db, tid)
    t = await _tpl_call(UT.get, db, tid)
    env = await _steps_env({"kind": "hike", "target_basis": t.get("target_basis"), "minutes": 0}, await _inputs())
    c = await _with_grade(env["ctx"])
    levels = [("easy", _(UT.LEVEL_EASY), c.easy_frac())]
    try:
        v = WS.view(WS.normalize(t.get("steps") or {}), c, env["cap"], env["cap_mode"], env["rung"])
        main = UT.main_frac(v.get("order") or [])
    except WS.StepsError:
        main = None
    if main:
        levels.append(("main", _(UT.LEVEL_MAIN), main))
    # SP-864: the climbs walked along the route's profile, as the step chart
    return UT.course_table(course, c, levels, await UT.profile_of(db, tid))


@router.get("/steps/templates/user/{tid}/gpx/file")
async def user_templates_gpx_file(tid: int, db: AsyncSession = Depends(get_db)):
    from urllib.parse import quote

    from fastapi.responses import Response

    from backend.engine import user_templates as UT
    from backend.i18n import _
    t = await _tpl_call(UT.get, db, tid)
    data = UT.read_gpx(tid) if t.get("gpx") else None
    if data is None:
        raise HTTPException(404, _("這個範本沒有 GPX"))
    name = t["gpx"].get("filename") or "route.gpx"
    mt = "application/gpx+xml" if not name.lower().endswith(".fit") else "application/octet-stream"
    return Response(content=data, media_type=mt,
                    headers={"Content-Disposition": f"attachment; filename=\"route\"; filename*=UTF-8''{quote(name)}"})


@router.post("/steps/templates/cats")
async def user_template_cat_add(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    return await _tpl_call(UT.add_cat, db, body.get("label"))


@router.patch("/steps/templates/cats/{cid}")
async def user_template_cat_rename(cid: str, body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    return await _tpl_call(UT.rename_cat, db, cid, body.get("label"))


@router.delete("/steps/templates/cats/{cid}")
async def user_template_cat_delete(cid: str, db: AsyncSession = Depends(get_db)):
    from backend.engine import user_templates as UT
    return await _tpl_call(UT.delete_cat, db, cid)


@router.post("/sessions/{uid}/save-as-template")
async def save_as_template(uid: str, body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """儲存成範本: the editor's current structure when sent, else the stored one, else derived
    from the session's kind / text; the session's 目標用 goes with it."""
    from backend.engine import user_templates as UT
    from backend.engine import workout_steps as WS
    from backend.i18n import _
    s = next((x for x in await PS.load(db) if x["uid"] == uid), None)
    if s is None:
        raise HTTPException(404, _("找不到這堂課"))
    steps = body.get("steps") or s.get("steps")
    if not steps:
        inp = await _inputs()
        env = await _steps_env(s, inp)
        steps = WS.derive(s, env["th"])
    if not steps:
        raise HTTPException(400, {"errors": [_("這堂課看不出結構，沒辦法存成範本")]})
    data = {"name": body.get("name") or s.get("title") or "", "cats": body.get("cats") or [], "steps": steps,
            "target_basis": body.get("target_basis", s.get("target_basis")), "note": body.get("note")}
    return await _tpl_call(UT.create, db, data)


def _phase_on(inp: dict, day: Optional[str]) -> Optional[str]:
    """The training phase of `day`: its projected week's, else today's."""
    if day:
        for w in inp.get("weeks") or []:
            try:
                ws = dt.date.fromisoformat(w["start"])
            except (KeyError, TypeError, ValueError):
                continue
            if ws <= dt.date.fromisoformat(day) < ws + dt.timedelta(days=7) and w.get("phase"):
                return w["phase"]
    return (inp.get("phase") or {}).get("kind")


@router.get("/steps/templates/recs")
async def steps_template_recs(kind: str = "easy", day: Optional[str] = None, uid: Optional[str] = None,
                              minutes: Optional[float] = None, terrain: Optional[str] = None,
                              db: AsyncSession = Depends(get_db)):
    """插入範本's 「推薦」 block for one session (engine/template_recs.py): per category, the
    3 best templates with a reason, 我的範本 included (`mine`); 強度課's first is the interval
    ladder's next step (the old 間歇範本 ★ 推薦: interval_library.fit for the current rung
    and the day's cap)."""
    from backend.engine import quality_gate as QG
    from backend.engine import template_recs as TR
    from backend.engine import user_templates as UT
    from backend.engine import workout_steps as WS
    inp = await _inputs()
    s = next((x for x in await PS.load(db) if x["uid"] == uid), None) if uid else None
    day = day or (s or {}).get("day")
    ctx = _variant_ctx(inp, day)
    gate = ctx["gate"]
    # two tracks (SP-31): the session's own track picks the ladder (a Zone 5 session → the Zone 5 rung)
    from backend.engine import interval_library as IL
    track = IL.track_of((s or {}).get("rung_key") or getattr(IL.get((s or {}).get("variant_key")), "rung", None))
    rung_now = QG.rung_now(gate, track)
    key, why = TR.ladder_pick(rung_now, ctx["cap"], ctx["history"], ctx["prefs"])
    ter = terrain or (s or {}).get("terrain")
    ter = "trail" if kind == "hike" or ter in ("trail", "hike") else "road"
    # 我的範本 ranked with the built-ins (SP-36), the same menu /steps/templates gives
    tpl = WS.templates(user={"templates": await UT.list_all(db), "cats": await UT.custom_cats(db)},
                       warm_floor_s=_warm_floor_s())
    return _shown(TR.recommend(tpl, kind=kind, cap=ctx["cap"], minutes=minutes, terrain=ter,
                               phase=_phase_on(inp, day), z5_open=bool(QG.z5_track(gate)["open"]) if gate else False,
                               rung=rung_now, ladder_key=key, ladder_reason=why,
                               sport=(inp.get("cur") or {}).get("primary_sport") or "trail"))


@router.get("/sessions/{uid}/coros-preview")
async def coros_preview(uid: str, db: AsyncSession = Depends(get_db)):
    """「推到手錶會長這樣」 for a stored session: what COROS would get (nothing is sent)."""
    from backend.i18n import _
    from backend.engine import workout_steps as WS
    inp = await _inputs()
    s = next((x for x in await PS.load(db) if x["uid"] == uid), None)
    if s is None:
        raise HTTPException(404, "找不到這堂課")
    env = await _steps_env(s, inp)
    st = s.get("steps") or WS.derive(s, env["th"])
    if not st:
        return {"uid": uid, "pushed": False, "reason": _("這種課不推到手錶")}
    return {"uid": uid, "pushed": True, "derived": not s.get("steps"), "name": CW.workout_name(s) if s.get("day") else "",
            **WS.watch_preview(WS.normalize(st), env["ctx"], overview=s.get("detail") or "")}


def _same_shape(a: dict, b: dict) -> bool:
    def strip(items):
        out = []
        for x in items:
            y = {k: v for k, v in x.items() if k != "id"}
            if "items" in y:
                y["items"] = strip(y["items"])
            out.append(y)
        return out
    return strip(a.get("items") or []) == strip(b.get("items") or [])


async def _with_steps(patch: dict, inp: dict, cur: dict) -> dict:
    """A body that saves a structure: validated, the training rules checked (errors
    refused unless steps_force), and the minutes / target / TSS taken from it unless
    the body sets them. The origin stays template:<key> only while the structure is
    the session's own library variant as is."""
    from backend.engine import interval_library as IL
    from backend.engine import workout_steps as WS
    st = _norm_or_400(patch["steps"])
    s = _session_of(patch, cur)
    env = await _steps_env(s, inp, cur or None)
    v = WS.view(st, env["ctx"], env["cap"], env["cap_mode"], env["rung"])
    errs = [i["text"] for i in v["issues"] if i["level"] == "err"]
    if errs and not patch.get("steps_force"):
        raise HTTPException(422, {"errors": errs})
    var = IL.resolve(s.get("variant_key"), s.get("variant_reps"), s.get("variant_adj")) if s.get("variant_key") else None
    tpl = WS.from_variant(var, s.get("variant_blocks") or "std", s.get("target") or "") if var else None
    st["origin"] = f"template:{var.key}" if tpl and _same_shape(st, tpl) else "user"
    out = {k: v_ for k, v_ in patch.items() if k != "steps_force"}
    out["steps"] = st
    tot = v["totals"]
    # SP-437: the structure is the session — its time (when every step is timed: a lap-button / distance
    # step leaves the body's) and its TSS (the easy steps at this runner's own rate, _steps_env), not the
    # dialog's old-rate estimate; the title's 「N×M」 follows it unless the user typed a title of their own
    if tot["open"] or tot["est"]:
        out.setdefault("minutes", max(1, round(tot["sec"] / 60.0)))
    else:
        out["minutes"] = max(1, round(tot["sec"] / 60.0))
    if "target" not in patch and v["summary"]:
        out["target"] = v["summary"]
    if tot["open"]:
        out.setdefault("tss", tot["tss"])
    else:
        out["tss"] = tot["tss"]
    from backend.engine import session_structure as SST
    was = cur.get("title") or "" if cur else ""
    title = patch.get("title")
    shown = PS.display_title(was, cur.get("kind")) if cur else ""
    if cur and (title is None or title in (was, shown)) and s.get("kind") in SST.RUN_KINDS:
        base = title if title is not None else was
        new_t = SST.retitle(base, st)
        if new_t != base:
            out["title"] = new_t
    return out


async def _with_route(db: AsyncSession, st: dict, was: Optional[dict]) -> None:
    """A structure made from a user template with a route GPX keeps its own copy of the
    profile (`route`, user_templates.route_copy), so deleting the template or its GPX later
    doesn't take it off the session: the stored copy carried over while the template is the
    same (a re-save from the editor), else taken from the template now."""
    if not st.get("tpl") or st.get("route"):
        return
    if was and was.get("tpl") == st["tpl"] and was.get("route"):
        st["route"] = was["route"]
        return
    from backend.engine import user_templates as UT
    r = UT.route_copy(await UT.profile_of(db, st["tpl"]))
    if r:
        st["route"] = r


@router.get("/variants")
async def variants(uid: Optional[str] = None, day: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    """The swap drawer for a stored interval session (uid) and the editor's templates
    (interval_library.drawer / templates; interval-prescription.md §C5.4)."""
    from backend.engine import interval_library as IL
    from backend.engine import quality_gate as QG
    inp = await _inputs()
    s = next((x for x in await PS.load(db) if x["uid"] == uid), None) if uid else None
    day = day or (s or {}).get("day")
    ctx = _variant_ctx(inp, day)
    cp = (ctx["th"] or {}).get("cp")
    gate = ctx["gate"]
    track = IL.track_of((s or {}).get("rung_key") or getattr(IL.get((s or {}).get("variant_key")), "rung", None))
    rung_now = QG.rung_now(gate, track)
    out = {"day": day, "cap": ctx["cap"], "cp": cp,
           "templates": IL.templates(cp, ctx["cap"], ctx["prefs"], ctx["history"], rung_now)}
    rung = (s.get("rung_key") or getattr(IL.get(s.get("variant_key")), "rung", None)) if s and s.get("variant_key") \
        else None
    if rung in IL.LIBRARY:
        out["drawer"] = IL.drawer(rung, cp, ctx["cap"], ctx["prefs"], ctx["history"], s.get("variant_key"))
        out["session"] = {k: s.get(k) for k in ("uid", "title", "variant_key", "rung_key", "equiv", "swap", "swap_reason")}
    return _shown(out)


async def _unpush_expired(db: AsyncSession, deleted: list[dict]) -> dict:
    """Deleted expired sessions still on the watch's calendar come off it (a past-day
    push row is otherwise kept, see push_sessions). Through the active workout-sync
    provider; a login problem doesn't undo the delete, it is reported."""
    prov = await WT.active(db)
    rows = await prov.all_rows(db)
    keys = [s["uid"] for s in deleted if s["uid"] in rows]
    if not keys:
        return {"status": "none", "removed": 0}
    try:
        async with _plock():                   # one push at a time (SP-362)
            res = await prov.remove_keys(db, keys)
    except WT.SyncAuthError as e:
        return {"status": "auth", "removed": 0, "pending": len(keys), "error": str(e), "provider_label": prov.label}
    except Exception as e:                   # noqa: BLE001 — the delete itself is done
        return {"status": "failed", "removed": 0, "pending": len(keys), "error": f"{type(e).__name__}: {e}"[:300],
                "provider_label": prov.label}
    n = sum(1 for r in res or [] if (r or {}).get("status") == "removed")
    return {"status": "ok" if n == len(keys) else "partial", "removed": n, "pending": len(keys) - n,
            "provider_label": prov.label}


@router.post("/sessions/expired/delete")
async def delete_expired_sessions(body: Optional[dict] = Body(None), db: AsyncSession = Depends(get_db)):
    """{uids?}: delete the past sessions that weren't done (missed / still open on a past
    day); without uids all of them. Tombstones (never regenerated); pushed copies are
    removed from the provider's calendar."""
    uids = (body or {}).get("uids")
    if uids is not None and (not isinstance(uids, list) or len(uids) > 2000):
        raise HTTPException(400, "uids must be a list")
    inp = await _inputs()
    today = _today(inp)
    try:
        async with _wlock():
            out = await PS.delete_expired(db, today, uids)
    except PS.PlanError as e:
        raise HTTPException(400, str(e))
    coros = await _unpush_expired(db, out)
    return {"deleted": len(out), "uids": [s["uid"] for s in out], "coros": coros}


@router.delete("/sessions/{uid}")
async def delete_session(uid: str, db: AsyncSession = Depends(get_db)):
    inp = await _inputs()
    try:
        async with _wlock():
            out = await PS.delete(db, uid, today=_today(inp))
            # deleting either day of an accepted B2B cancels it (both days; declined for that week)
            if not out.get("expired") and await _b2b_cancelled(db, uid) is not None:
                out["b2b_cancelled"] = True
    except PS.PlanError as e:
        raise HTTPException(404, str(e))
    if out.get("expired"):                            # a past session never done: off the watch now
        out["coros"] = await _unpush_expired(db, [out])
        return out
    changed = [uid]
    if out.get("b2b_cancelled"):
        from backend.engine import plan_auto as PA
        inp = await _inputs(db)                       # the week without the B2B
        async with _wlock():
            res = await PA.page_reconcile(db, inp)
            changed += [c.get("uid") for c in res[1]] if res else []
    out["coros"] = await _sync_watch(db, changed, inp)  # SP-358: off the watch now, not at the next sync
    return out


@router.post("/sessions/{uid}/revert")
async def revert_session(uid: str, db: AsyncSession = Depends(get_db)):
    """還原成自動 (SP-469): an auto session the user edited, or deleted (its tombstone), becomes the
    generator's again — that day gets what the plan computes now (plan_store.revert; only this
    session changes). The watch follows like after an edit (SP-358: a pushed copy is re-sent, with
    自動推送 on a session in the push window is pushed); when it can't, the session shows 需更新."""
    inp = await _inputs(db)
    try:
        async with _wlock():
            out = await PS.revert(db, uid, inp, _today(inp))
    except PS.PlanError as e:
        raise HTTPException(400, str(e))
    out["coros"] = await _sync_watch(db, [uid], inp)
    return out


@router.post("/sessions/{uid}/link")
async def link_session(uid: str, body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """{index}: the user pairs this session with an activity (engine/plan_match.py)."""
    from backend.settings.repository import SettingsRepository
    inp = await _inputs(db)
    a = next((x for x in inp.get("activities") or [] if x.get("index") == body.get("index")), None)
    if a is None:
        raise HTTPException(404, "找不到這筆活動")
    try:
        async with _wlock():
            out = await PS.link(db, uid, a, _today(inp))
            repo = SettingsRepository(db)
            await repo.set(PS.UNLINKED_KEY, PS.link_entries(await repo.get(PS.UNLINKED_KEY) or [], a, uid))
            await db.commit()
    except PS.PlanError as e:
        raise HTTPException(400, str(e))
    return out


@router.delete("/sessions/{uid}/link")
async def unlink_session(uid: str, db: AsyncSession = Depends(get_db)):
    """Undo the pairing; the activity becomes an unplanned run and the session stays open — neither is
    auto-matched again (SP-647: the session is linked by hand)."""
    from backend.settings.repository import SettingsRepository
    inp = await _inputs(db)
    try:
        async with _wlock():
            out, a = await PS.unlink(db, uid, _today(inp))
            if a and a.get("start"):
                repo = SettingsRepository(db)
                await repo.set(PS.UNLINKED_KEY, PS.unlink_entries(await repo.get(PS.UNLINKED_KEY) or [], a, uid))
                await db.commit()
    except PS.PlanError as e:
        raise HTTPException(400, str(e))
    return out


def _resettable(stored: list[dict], today: str) -> int:
    """How many sessions 「也重置我改過的課」 would take back to the generator's (SP-469)."""
    return len(PS.reset_rows(stored, today)[1])


@router.get("/reconcile")
async def reconcile_preview(reset_edited: bool = False, db: AsyncSession = Depends(get_db)):
    """`reset_edited` (SP-469): the preview with 「也重置我改過的課」 ticked."""
    inp = await _inputs(db)
    today = _today(inp)
    async with _wlock():
        await _ensure(db, inp)
        _, changes = await PS.plan_reconcile(db, inp, apply=False, reset=reset_edited, today=today)
        n = _resettable(await PS.load(db), today)
    return _shown_changes({**_meta(inp), "changes": changes, "by_day": R.by_day(changes), "resettable": n,
                           "reset_edited": reset_edited})


def _decisions(body: Optional[dict]) -> dict:
    """{uid: move | delete} for edited sessions on a 不排課日期 (reconcile rule 6)."""
    d = (body or {}).get("decisions") or {}
    if not isinstance(d, dict) or any(v not in ("move", "delete") for v in d.values()):
        raise HTTPException(400, "decisions must be {uid: move | delete}")
    return {str(k): v for k, v in d.items()}


@router.post("/reconcile")
async def reconcile_apply(body: Optional[dict] = Body(None), db: AsyncSession = Depends(get_db)):
    """{decisions, reset_edited}: `reset_edited` (SP-469, 「也重置我改過的課」) first takes every auto
    session the user edited or deleted back to the generator's (plan_store.reset_rows); sessions
    the user added and done ones are never touched. Like every reconcile, a session whose pushed
    copy is now different shows 需更新 until the next push."""
    dec = _decisions(body)
    reset = bool((body or {}).get("reset_edited"))
    inp = await _inputs(db)
    async with _wlock():
        await _ensure(db, inp)
        _, changes = await PS.plan_reconcile(db, inp, apply=True, decisions=dec, reset=reset, today=_today(inp))
    return _shown_changes({**_meta(inp), "changes": changes, "by_day": R.by_day(changes), "reset_edited": reset})


def _in_range(ss: list[dict], a: str, b: str, blocked: Optional[dict] = None) -> list[dict]:
    """Active sessions in [a, b]; never one on a 不排課日期 (an edited session left
    there until the user decides isn't pushed, and a pushed copy is removed)."""
    return [s for s in ss if s["state"] == "active" and s.get("day") and a <= s["day"] <= b
            and s["day"] not in (blocked or {})]


@router.get("/push-coros/preview")
async def push_preview(scope: str = "week", day: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    inp = await _inputs(db)
    a, b = _range(scope, day, inp)
    today = _today(inp)
    from backend.engine import plan_auto as PA
    async with _wlock():
        await _ensure(db, inp)
        cfg = await PA.settings(db)
        if PA.hold_mode(cfg) == "risky":             # SP-2858: what waits for the user isn't pushed
            new, changes, held = PA.risky_plan(await PS.load(db), inp, cfg)
            changes = [c for c in changes if c.get("uid") not in held]
        else:
            new, changes = await PS.plan_reconcile(db, inp, apply=False)
    prov = await WT.active(db)
    rows = await prov.all_rows(db)
    bl = PS.blocked_map(inp)
    # + sessions moved out of the range whose copy is still in it (SP-358): re-sent on their new day
    todo = [_view(s, inp, rows, today, prov) for s in _with_copies(_in_range(new, a, b, bl), new, rows, a, b, today, bl)]
    pushable = [s for s in todo if s["coros"]["status"] not in ("skipped", "done")]
    will = [s for s in pushable if s["coros"]["status"] != "pushed"]
    missed = [s for s in new if PS.off_watch(s) and s["uid"] in rows]
    on_bl = [s for s in _on_blocked(new, bl, today) if s["uid"] in rows]
    old_calc = await prov.rows_by_key(db, _old_calc_keys(pushable))
    return _shown({**_meta(inp), "scope": scope, "start": a, "end": b, "sessions": todo,
            "count": len(pushable), "to_send": len(will), "unchanged": len(pushable) - len(will),
            "skipped": [s for s in todo if s["coros"]["status"] == "skipped"],
            "missed_to_remove": len(missed), "blackout_to_remove": len(on_bl),
            # the calculator's old direct push of an exported race (removed by this push)
            "calc_to_replace": len(old_calc),
            # sessions whose % / zone pace steps go out with no pace target (no threshold pace)
            "pace_notes": [{"uid": s["uid"], "title": s.get("title"), "day": s.get("day"), "text": s["coros"]["pace_note"]}
                           for s in pushable if s["coros"].get("pace_note")],
            "tpace_link": tpace_link(),
            "changes": changes, "by_day": R.by_day(changes)})


def _old_calc_keys(ss: list[dict]) -> list[str]:
    """The 賽事計算機's exported sessions among `ss` (ext_key racecalc:<event id>): a workout
    the calculator once pushed straight to the watch under that key is replaced by them."""
    return [s["ext_key"] for s in ss if str(s.get("ext_key") or "").startswith(CW.RACE_KEY_PREFIX)]


def _on_blocked(ss: list[dict], blocked: dict, today: str) -> list[dict]:
    return [s for s in ss if s["state"] == "active" and s.get("day") and s["day"] >= today and s["day"] in blocked]


def on_watch(ss: list[dict], rows: dict, today: str, blocked: dict) -> list[dict]:
    """Active sessions from today on that already have a pushed copy (a push row), wherever
    their day is now. Re-sending one replaces its copy (push_sessions removes the old entry
    first), so a session moved off its pushed day doesn't stay on the old day (SP-358)."""
    return [s for s in ss if s["state"] == "active" and s["uid"] in rows and s.get("day")
            and s["day"] >= today and s["day"] not in blocked]


def copies_in(rows: dict, a: str, b: str) -> set:
    """Keys whose pushed copy sits in [a, b]: a push of that range fixes them too, also when
    their session moved out of the range (SP-358: dragged to next week, the copy stayed)."""
    return {k for k, r in rows.items() if r.day and a <= r.day <= b}


def _with_copies(todo: list[dict], ss: list[dict], rows: dict, a: str, b: str, today: str, blocked: dict) -> list[dict]:
    have = {s["uid"] for s in todo}
    keys = copies_in(rows, a, b)
    return todo + [s for s in on_watch(ss, rows, today, blocked) if s["uid"] in keys and s["uid"] not in have]


async def _sync_watch(db: AsyncSession, uids, inp: Optional[dict] = None) -> dict:
    """SP-358: after the user changed the plan (dragged / swapped / edited / deleted a session,
    set a 不排課日期 or 休息日), the watch follows right away instead of at the next sync's run:
    a pushed copy of a changed session is re-sent on its new day (the old entry comes off) or
    removed when the session left the plan or sits on a blocked day; with 自動推送 on, a changed
    session that lands in the push window is pushed too. Nothing is called when nothing on the
    watch is affected. A failure is returned (the page shows it) and logged in the change log
    (status failed) — never raised: the plan change itself is saved."""
    from backend.engine import plan_auto as PA
    from backend.i18n import _
    cfg = await PA.settings(db)
    auto = bool(cfg["enabled"] and cfg["push"])
    prov = await WT.active(db)
    if not auto and not await prov.all_rows(db):
        return {"status": "none"}
    inp = inp or await _inputs(db)
    today = _today(inp)
    # SP-362 B3: under the push lock only; the store as it is once this push's turn comes
    from backend import applog
    t0 = time.perf_counter()
    from backend.i18n import current_locale, use_locale
    async with _plock():
        new = await PS.load(db)
        # a handler that stores texts runs in zh-TW (_stored_texts, SP-905); the push keeps the request's
        with use_locale(_REQ_LOC.get() or current_locale()):
            res = await PA.push_window(db, new, inp, today, int(cfg["push_days"] or 7),
                                       only={u for u in uids if u}, window=auto)
    # SP-379: the watch's share of an edit / drag / swap (lock wait included)
    applog.took("watch push after edit", t0, provider=prov.id, status=res.get("status"),
                sessions=len([u for u in uids if u]))
    res = {**res, "provider_label": prov.label}
    if res["status"] in ("partial", "failed"):
        await PA._add_entry(db, trigger="edit", status="failed", items=[],
                            summary=_("課表已改，但{provider}手錶沒有跟著更新", provider=prov.label), push=res)
    return res


def _auth(e: WT.SyncAuthError, prov=None):
    label = getattr(prov, "label", "COROS")
    code = "COROS_AUTH_REQUIRED" if getattr(prov, "id", "coros") == "coros" else "SYNC_AUTH_REQUIRED"
    return HTTPException(401, {"error": code, "detail": str(e), "hint": f"到設定頁重新登入 {label}"})


@router.post("/push-coros")
async def push(scope: str = "week", day: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    from backend.engine import plan_auto as PA
    inp = await _inputs(db)
    a, b = _range(scope, day, inp)
    today = _today(inp)
    async with _wlock():
        await _ensure(db, inp)
        _, changes = await PA.page_reconcile(db, inp, unless_pending=False)
    # SP-362 B3: COROS outside the writer lock; the store as it is once this push's turn comes
    async with _plock():
        new = await PS.load(db)
        live = {s["uid"] for s in new if s["state"] in ("active", "done", "missed")}
        prov = await WT.active(db)
        rows = await prov.all_rows(db)
        # pushed sessions gone from the plan (deleted / superseded / regenerated away);
        # past-day ones stay, see push_sessions. Missed ones are removed separately.
        stale = [k for k in rows if k not in live]
        bl = PS.blocked_map(inp)
        # an edited session still on a 不排課日期 (no decision yet) comes off COROS
        stale += [s["uid"] for s in _on_blocked(new, bl, today) if s["uid"] in rows]
        # a race exported from the 賽事計算機 replaces the workout the calculator once pushed
        # straight to the watch (same key, racecalc:<event id>; not in all_rows)
        stale += _old_calc_keys(_in_range(new, a, b, bl))
        missed = [s["uid"] for s in new if PS.off_watch(s) and s["uid"] in rows]
        try:
            todo = _with_copies(_in_range(new, a, b, bl), new, rows, a, b, today, bl)
            res = await prov.push_sessions(db, [PS.push_dict(s, th=inp["thresholds"]) for s in todo], inp["thresholds"],
                                           today, stale_keys=stale, missed_keys=missed)
        except WT.SyncAuthError as e:
            raise _auth(e, prov)
    return {"scope": scope, "start": a, "end": b, "changes": changes, **res}


@router.delete("/push-coros")
async def unpush(scope: str = "week", day: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    inp = await _inputs()
    a, b = _range(scope, day, inp)
    async with _plock():                       # COROS only: the push lock, not the writer lock (SP-362)
        prov = await WT.active(db)
        rows = await prov.all_rows(db)
        keys = [k for k, r in rows.items() if r.day and a <= r.day <= b]
        try:
            return {"scope": scope, "start": a, "end": b, "removed": await prov.remove_keys(db, keys)}
        except WT.SyncAuthError as e:
            raise _auth(e, prov)


# ---------------------------------------------------------------------------
# 課表偏好 (engine/plan_prefs.py) and same-load conversion (engine/equivalence.py)
#
#   GET /api/v1/overview/plan/prefs               the stored preferences (+ defaults)
#   PUT /api/v1/overview/plan/prefs               validate + save; the page then opens
#                                                 the reconcile preview (GET /reconcile)
#   GET /api/v1/overview/plan/equivalence         the athlete's time model + LOO backtest
#   POST /api/v1/overview/plan/equivalence/design {mode, minutes, climb_per_km} -> km / gain
# ---------------------------------------------------------------------------

def _prefs_body(p, dropped=()) -> dict:
    from backend.engine import plan_prefs as PP
    from backend.engine import quality_gate as QG
    # gate_options: the 間歇門檻 hover texts (the page adds "usable with your data"
    # from GET /prefs/gate, which needs the dataset)
    from backend.engine import aet_test as AT
    from backend.i18n import _
    from backend.engine import strength_moves as SM
    # aet_options: the AeT 測試方式 hover texts (duration, terrain, what is held, judging, source)
    return {"prefs": p.to_dict(), "defaults": PP.Prefs().to_dict(), "active": p.active,
            # 偏好的星期 vs the default rules (shown when the prefs are saved; 照我的偏好 = pref_keep)
            "day_conflicts": PP.day_conflicts(p),
            # stored 偏好的星期 that shared a weekday with an earlier type (drop_overlaps):
            # removed on load, shown next to their row until the athlete saves
            "pref_dropped": list(dropped),
            "gate_options": QG.option_texts(),
            # 肌力動作 (engine/strength_moves.py, SP-191): the types, their moves, the equipment
            "strength_options": SM.options(),
            "aet_options": {k: {"label": _("自動（標準：徐國峰 90 分；備案 UA 40 分）") if k == "auto"
                                else _(AT.PROTOCOLS[k]["label"]), "tip": AT.protocol_tip(k)}
                            for k in AT.PROTOCOL_CHOICES}}


@router.get("/prefs/gate")
def get_prefs_gate():
    """間歇門檻 availability per mode on the athlete's data (status.i_gate's extra.options)."""
    from backend.api.overview import _dataset, _status
    from backend.engine import overview as O
    ds = _dataset()
    st = _status(ds, O.day_to_date(ds.today))
    g = next((i.extra for i in st.indicators if i.id == "gate"), None) or {}
    return {"options": g.get("options") or {}, "mode": g.get("mode"), "resolved": g.get("resolved"),
            "state": g.get("state"), "verdict": next((i.verdict for i in st.indicators if i.id == "gate"), "")}


@router.get("/prefs")
async def get_prefs(db: AsyncSession = Depends(get_db)):
    from backend.engine import plan_prefs as PP
    from backend.settings.repository import SettingsRepository
    repo = SettingsRepository(db)
    return _prefs_body(*PP.drop_overlaps(PP.from_settings({k: await repo.get(k) for k in PP.KEY_FIELDS})))


@router.post("/prefs/conflicts")
def post_prefs_conflicts(body: dict = Body(...)):
    """偏好的星期 conflicts of an unsaved preference set (the dialog's live hints); nothing is stored."""
    from backend.engine import plan_prefs as PP
    try:
        p = PP.from_body(body)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))
    return {"day_conflicts": PP.day_conflicts(p), "overlaps": PP.overlaps(p)}


@router.put("/prefs")
async def put_prefs(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """The whole preference set (fields of plan_prefs.Prefs; missing = default). SP-964: `type_basis`
    (訓練依據 › 進階設定, never on the 課表偏好 dialog) left out = kept as stored."""
    from backend.engine import plan_prefs as PP
    from backend.settings.repository import SettingsRepository
    try:
        repo = SettingsRepository(db)
        if "type_basis" not in body:
            body = {**body, "type_basis": await repo.get("plan.prefs.type_basis")}
        p = PP.from_body(body)
        PP.check(p)
        for k, v in p.settings().items():
            await repo.set(k, v)
    except (ValueError, TypeError) as e:
        await db.rollback()
        raise HTTPException(400, str(e))
    await db.commit()
    return _prefs_body(p)


# 設定 › 訓練依據 (SP-955): the 課表偏好 fields that moved to the settings page — changed one at a time there,
# the rest of the stored preferences kept (PUT /prefs is the whole set, its missing fields the defaults)
BASIS_FIELDS = ("target_basis", "climb_target", "aet_test_protocol", "cp_test_protocol", "type_basis")


@router.patch("/prefs")
async def patch_prefs(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """Some of 目標依據 / 可跑坡目標 / AeT 測試方式 / CP 測試方式 (BASIS_FIELDS) over the stored preferences.
    A new 目標依據 re-plans and re-sends the upcoming sessions the way a new 課表心率區間 does
    (plan_auto.after_thresholds). SP-964 `type_basis` (進階設定): {type: basis | "auto" | null} merged over the
    stored ones — "auto" / null puts that type back on the overall 目標依據; a change re-plans the same way."""
    from backend.engine import plan_prefs as PP
    from backend.settings.repository import SettingsRepository
    bad = [k for k in body if k not in BASIS_FIELDS]
    if bad or not body:
        raise HTTPException(400, f"only {BASIS_FIELDS} can be patched")
    repo = SettingsRepository(db)
    try:
        cur = PP.from_settings({k: await repo.get(k) for k in PP.KEY_FIELDS})
        new = dict(body)
        if "type_basis" in new:
            if not isinstance(new["type_basis"], dict):
                raise ValueError("type_basis must be an object")
            new["type_basis"] = {**dict(cur.type_basis), **new["type_basis"]}
        p = PP.from_body({**cur.to_dict(), **new})
        PP.check(p)
        for k, v in p.settings().items():
            await repo.set(k, v)
    except (ValueError, TypeError) as e:
        await db.rollback()
        raise HTTPException(400, str(e))
    await db.commit()
    if cur.target_basis != p.target_basis or cur.type_basis != p.type_basis:
        from backend.engine import plan_auto as PA
        PA.after_thresholds()
    return _prefs_body(p)


@router.get("/basis")
async def get_basis():
    """設定 › 訓練依據 «現在用什麼練» (SP-955, engine/training_basis.py): the plan summary (phase and its week,
    this week's structure, the Zone 3 / 5 unlock and what is missing, the next test) and, per kind of session
    of 主要訓練項目, the basis target_policy gives it, its target and why. The power state is GET
    /api/v1/plan/power-state's (the same dict as the week plan's thresholds.power_state)."""
    from backend.engine import plan_prefs as PP
    from backend.engine import target_policy as TP
    from backend.engine import training_basis as TB
    inp = await _inputs()
    th = inp.get("thresholds") or {}
    prefs = PP.load()

    def build() -> dict:
        s = TB.summary(inp)
        return {**s, "target_basis": TP.pref_basis(prefs), "tpace": th.get("tpace"),
                "pace_zones": TB.pace_zones(th.get("tpace")),
                "power_state": th.get("power_state"),
                "rows": TB.rows(s["sport"], th, prefs, s.get("mp_goal_pace_s")),
                # SP-964: 進階設定 — the choosable types of 主要訓練項目, their own basis and what 自動 gives them
                "types": TB.type_rows(s["sport"], th, prefs, s.get("mp_goal_pace_s")),
                "unlock": _basis_unlock()}
    return await run_in_threadpool(build)


def _basis_unlock() -> Optional[dict]:
    """The Zone 3 / Zone 5 unlock (phase_checks.compute_unlock, the 總覽 card's): open, the head line and
    what is still missing; None when it can't tell yet."""
    from backend.api.overview import _dataset, _status
    from backend.engine import overview as O
    from backend.engine import phase_checks as PC
    try:
        ds = _dataset()
        today = O.day_to_date(ds.today)
        st = _status(ds, today)
        u = PC.compute_unlock(ds, st.plan, today, st=st)
    except Exception:                          # noqa: BLE001 — no data yet: the card leaves the line out
        return None
    if not u:
        return None
    return {z: {"open": bool((u.get(z) or {}).get("open")), "head": (u.get(z) or {}).get("head") or "",
                "missing": list((u.get(z) or {}).get("chips") or [])} for z in ("z3", "z5")}


# ---------------------------------------------------------------------------
# 不排課日期 (engine/blackouts.py)
#
#   GET  /api/v1/overview/plan/blackouts           the stored ranges
#   POST /api/v1/overview/plan/blackouts/preview   {blackouts} -> the reconcile preview
#                                                  with that list, nothing saved
#   PUT  /api/v1/overview/plan/blackouts           {blackouts, decisions} -> save, then
#                                                  reconcile with the user's move / delete
#                                                  choices for edited sessions on those days
# ---------------------------------------------------------------------------

def _bl_body(body) -> list[dict]:
    from backend.engine import blackouts as BL
    try:
        return BL.normalize((body or {}).get("blackouts"))
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e))


@router.get("/blackouts")
async def get_blackouts(db: AsyncSession = Depends(get_db)):
    from backend.engine import blackouts as BL
    from backend.settings.repository import SettingsRepository
    return {"blackouts": await SettingsRepository(db).get(BL.KEY)}


@router.post("/blackouts/preview")
async def preview_blackouts(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    cand = _bl_body(body)
    saved = await _inputs(db)
    inp = {**(await _inputs(blackouts=cand)), "covered": saved.get("covered"), "unlinked": saved.get("unlinked")}
    async with _wlock():
        await _ensure(db, saved)                  # first visit: generate with what is stored
        _, changes = await PS.plan_reconcile(db, inp, apply=False)
    return _shown_changes({**_meta(inp), "blackouts": cand, "changes": changes, "by_day": R.by_day(changes)})


@router.put("/blackouts")
async def put_blackouts(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import blackouts as BL
    from backend.settings.repository import SettingsRepository
    cand = _bl_body(body)
    dec = _decisions(body)
    try:
        await SettingsRepository(db).set(BL.KEY, cand)
    except ValueError as e:
        await db.rollback()
        raise HTTPException(400, str(e))
    await db.commit()
    inp = await _inputs(db, blackouts=cand)       # = what was just stored (same cache key)
    async with _wlock():
        await _ensure(db, inp)
        _, changes = await PS.plan_reconcile(db, inp, apply=True, decisions=dec)
    coros = await _sync_watch(db, [c.get("uid") for c in changes], inp)      # SP-358
    return _shown_changes({**_meta(inp), "blackouts": cand, "changes": changes, "by_day": R.by_day(changes),
                           "coros": coros})


# 休息日 (the 課表 calendar's context menu on an empty day): a one-day 不排課日期 of
# kind "rest" — the planner skips the day and puts the week's volume on its other
# days (engine/blackouts.lost_days). Undo = the same menu.
#   POST   /api/v1/overview/plan/rest-days        {day}
#   DELETE /api/v1/overview/plan/rest-days/{day}
REST_LABEL = "休息日"


async def _save_blackouts(db: AsyncSession, cand: list[dict], dec: Optional[dict] = None) -> dict:
    from backend.engine import blackouts as BL
    from backend.settings.repository import SettingsRepository
    try:
        await SettingsRepository(db).set(BL.KEY, cand)
    except ValueError as e:
        await db.rollback()
        raise HTTPException(400, str(e))
    await db.commit()
    inp = await _inputs(db, blackouts=cand)
    async with _wlock():
        await _ensure(db, inp)
        _, changes = await PS.plan_reconcile(db, inp, apply=True, decisions=dec or {})
    coros = await _sync_watch(db, [c.get("uid") for c in changes], inp)      # SP-358
    return _shown_changes({**_meta(inp), "blackouts": cand, "changes": changes, "by_day": R.by_day(changes),
                           "coros": coros})


def _iso_day(day) -> str:
    try:
        return dt.date.fromisoformat(str(day or "")[:10]).isoformat()
    except ValueError:
        raise HTTPException(400, "day must be YYYY-MM-DD")


@router.post("/rest-days")
async def add_rest_day(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import blackouts as BL
    from backend.i18n import _
    from backend.settings.repository import SettingsRepository
    day = _iso_day((body or {}).get("day"))
    inp = await _inputs(db)
    if day < _today(inp):
        raise HTTPException(400, _("過去的日子不能設成休息日"))
    cur = list(await SettingsRepository(db).get(BL.KEY) or [])
    if day in BL.blocked(BL.from_list(cur)):
        raise HTTPException(400, _("這天已經是不排課日期或休息日"))
    cand = BL.normalize(cur + [{"start": day, "end": day, "label": REST_LABEL, "kind": BL.REST}])
    # the user chose to rest that day: their own sessions there move to another day of the week
    stored = await PS.load(db)
    dec = {s["uid"]: "move" for s in stored if s.get("day") == day and s["state"] == "active"
           and (s.get("edited") or s.get("origin") != "auto")}
    return await _save_blackouts(db, cand, dec)


@router.delete("/rest-days/{day}")
async def remove_rest_day(day: str, db: AsyncSession = Depends(get_db)):
    from backend.engine import blackouts as BL
    from backend.i18n import _
    from backend.settings.repository import SettingsRepository
    day = _iso_day(day)
    cur = list(await SettingsRepository(db).get(BL.KEY) or [])
    keep = [r for r in cur if not (r.get("kind") == BL.REST and r.get("start") == day)]
    if len(keep) == len(cur):
        raise HTTPException(404, _("這天不是休息日"))
    return await _save_blackouts(db, BL.normalize(keep))


# 移動休息日 (SP-82; the 課表 calendar's 「休息」 chip dragged onto another day): `from` is a future
# day with nothing planned, `to` gets the rest — its active sessions move to `from` (each a user move,
# like dragging a session, so reconcile keeps them). Warnings say when a moved hard session lands
# < 2 days from another hard one.
#   POST /api/v1/overview/plan/rest-days/move   {from, to}
@router.post("/rest-days/move")
async def move_rest_day(body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    from backend.engine import rest_days as RD
    from backend.i18n import _
    frm, to = _iso_day((body or {}).get("from")), _iso_day((body or {}).get("to"))
    inp = await _inputs()
    today, blocked = _today(inp), PS.blocked_map(inp)
    if frm == to:
        raise HTTPException(400, _("休息日已經在這天"))
    if min(frm, to) < today:
        raise HTTPException(400, _("過去的日子不能移動休息日"))
    if frm in blocked or to in blocked:
        raise HTTPException(400, _("不排課日期不能移動休息日"))
    stored = await PS.load(db)
    if any(s.get("day") == frm and s["state"] in ("active", "done") for s in stored):
        raise HTTPException(400, _("{day} 有課，不是休息日", day=frm))
    go = [s for s in stored if s.get("day") == to and s["state"] == "active"]
    moved = []
    try:
        async with _wlock():
            for s in go:
                moved.append(await PS.edit(db, s["uid"], {"day": frm}, today, blocked=blocked))
    except PS.PlanError as e:
        raise _err(e)
    for s in moved:
        await _b2b_moved(db, s["uid"], frm)
    after = await PS.load(db)
    return {"from": frm, "to": to, "moved": moved, "warnings": RD.swap_warnings(after, [s["uid"] for s in moved]),
            "coros": await _sync_watch(db, [s["uid"] for s in moved], inp)}       # SP-358


async def _accept_injury_done(db: AsyncSession, sg: dict) -> dict:
    """「好了」 of an injury_done suggestion (SP-273): the event resolves today (editable later on the
    傷病紀錄 page) — the user's own confirmation, never automatic; then the plan reconciles (the
    condition's avoided sessions and the pain light are gone from today)."""
    from sqlalchemy import select
    from backend.api import injuries as IA
    from backend.db.models import InjuryEvent
    from backend.engine.localtime import today_local
    from backend.i18n import _
    e = (await db.execute(select(InjuryEvent).where(InjuryEvent.id == sg["injury_id"]))).scalar_one_or_none()
    if e is None or e.status == "resolved":
        raise HTTPException(400, "INJURY_NOT_OPEN")
    day = sg.get("date") or today_local().isoformat()
    e.status, e.resolved_date, e.updated_at = "resolved", day, dt.datetime.utcnow()
    await db.commit()
    IA._plan_changed()
    inp = await _inputs(db)
    async with _wlock():
        await _ensure(db, inp)
        _res, changes = await PS.plan_reconcile(db, inp, apply=True, decisions={})
    return {"sessions": [], "resolved": {"id": e.id, "date": day}, "changes": changes,
            "message": _("已記成好了（{day}）；日期可以在傷病紀錄改", day=day)}


async def _accept_injury_rest(db: AsyncSession, sg: dict) -> dict:
    """「設成不排課」 of an injury_rest suggestion: the days of [start, end] not
    blocked yet become 不排課日期 (label 傷停), then the plan reconciles as a
    PUT /blackouts without decisions (edited sessions are reported, not moved)."""
    from backend.engine import blackouts as BL
    from backend.settings.repository import SettingsRepository
    cur = BL.normalize(await SettingsRepository(db).get(BL.KEY) or [])
    have = set(BL.blocked(BL.from_list(cur)))
    a, b = dt.date.fromisoformat(sg["start"]), dt.date.fromisoformat(sg["end"])
    free = [a + dt.timedelta(days=i) for i in range((b - a).days + 1)
            if (a + dt.timedelta(days=i)).isoformat() not in have]
    added = [{"id": BL.new_id(), "start": lo.isoformat(), "end": hi.isoformat(), "label": "傷停"}
             for lo, hi in BL._runs(free)]
    cand = BL.normalize(cur + added)
    try:
        await SettingsRepository(db).set(BL.KEY, cand)
    except ValueError as e:
        await db.rollback()
        raise HTTPException(400, str(e))
    await db.commit()
    inp = await _inputs(db, blackouts=cand)
    async with _wlock():
        await _ensure(db, inp)
        _, changes = await PS.plan_reconcile(db, inp, apply=True, decisions={})
    return {"sessions": [], "blackouts": added, "changes": changes}


_eq_lock = threading.Lock()
_eq_cache: dict = {}


def _equivalence() -> dict:
    from backend.api.overview import _dataset
    from backend.engine import equivalence as E
    from backend.engine import overview as O
    ds = _dataset()
    today = O.day_to_date(ds.today)
    aet = (_compute_inputs().get("thresholds") or {}).get("aet")
    key = (*_tenancy.ds_key(ds), today, aet)
    with _eq_lock:
        hit = _eq_cache.get(key)
    if hit is None:
        hit = E.summary(ds, today, aet)
        with _eq_lock:
            _eq_cache.clear()
            _eq_cache[key] = hit
    return hit


@router.get("/equivalence")
async def equivalence():
    return await run_in_threadpool(_equivalence)


@router.post("/equivalence/design")
async def equivalence_design(body: dict = Body(...)):
    from backend.engine import equivalence as E
    mode = body.get("mode")
    if mode not in E.MODES:
        raise HTTPException(400, f"mode must be one of {E.MODES}")
    try:
        minutes = float(body.get("minutes"))
        density = float(body.get("climb_per_km") or 0.0)
    except (TypeError, ValueError):
        raise HTTPException(400, "minutes / climb_per_km must be numbers")
    if not (0 < minutes <= 1440 and 0 <= density <= 300):
        raise HTTPException(400, "minutes 0-1440, climb_per_km 0-300")
    s = await run_in_threadpool(_equivalence)
    m = s["model"]
    model = E.Model(v_flat_kmh=m["v_flat_kmh"], v_flat_source=m["v_flat_source"], road_n=m["road_n"],
                    modes={k: E.ModeModel(**v) for k, v in m["modes"].items()})
    return {**E.design(model, mode, minutes, density), "estimate": s["estimate"].get(mode, False)}


# ---------------------------------------------------------------------------
# 課表 page (static/schedule.html): a month / week calendar over the stored plan
#
#   GET /api/v1/overview/plan/calendar?start=&end=   sessions + activities + phases
#                                                    + week summaries + COROS state
#   GET /api/v1/overview/plan/schedule/page          the page
# ---------------------------------------------------------------------------

MAX_CAL_DAYS = 120
KIND_TARGET = {"easy": "z2", "long": "long", "hike": "long", "quality": "threshold"}


def _status_for(ds, today: dt.date):
    """overview._status, or on a stale calendar view (SP-362 B4, _STALE_OK) the tenant's newest
    computed Status while the fresh one is computed in the background (the phases and the goal
    of the view: display only). Its callers (_range_extras) read only the plan's phases and the
    goals: a cached Status differing only by the HR stamp serves them too (SP-361)."""
    from backend.api import overview as OV
    if _STALE_OK.get():
        prev = OV.status_peek()
        if prev is not None:
            return prev
    # SP-361: switched back to a 課表心率區間 used before, the inputs are cached but the Status
    # (one per tenant) is the other model's: the plan, phases and goals read from it are the same
    twin = OV.status_but_hr(ds, today)
    return twin if twin is not None else OV._status(ds, today)


def _range_extras(start: str, end: str) -> dict:
    """Completed activities and training phases in [start, end] (reads the dataset;
    tests replace this)."""
    from backend.api.overview import _dataset
    from backend.engine import overview as O
    from backend.engine import planning
    ds = _dataset()
    today = O.day_to_date(ds.today)
    a, b = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    acts = activity_rows(ds, a, b + dt.timedelta(days=1))
    st = _status_for(ds, today)
    lo, hi = min(a, today) - dt.timedelta(days=400), max(b, today) + dt.timedelta(days=400)
    # (an A 百岳 trip's phase is 行程, not 賽事: planning.phase_label, SP-504 R2)
    every = [{"kind": p.kind, "label": planning.phase_label(p, st.plan.events), "start": p.start, "end": p.end}
             for p in planning.phases(st.plan, lo, hi)]
    phases = [p for p in every if p["end"] >= start and p["start"] <= end]
    # the plan's phases from a year back on: 課表統計's period filter offers each one (an auto
    # phase's start depends on the window, so a long one is cut at a year back: a stable id)
    since = (today - dt.timedelta(days=MAX_COMPLIANCE_DAYS)).isoformat()
    plan_phases = sorted(({**p, "start": max(p["start"], since)} for p in every if p["end"] >= since),
                         key=lambda p: p["start"])
    goal_d = ((st.goals.get("targets") or {}).get("climb_per_km") or {}).get("value")
    # the plan's races in view (SP-504: the B / C ones a mark on the day; any one tags its activity)
    races = [{"id": e.id, "name": e.name, "priority": e.priority, "kind": e.kind, "start": e.start.isoformat(),
              "end": e.end.isoformat()}
             for e in sorted(st.plan.events if st.plan else (), key=lambda e: e.start) if e.end >= a and e.start <= b]
    return {"activities": acts, "phases": phases, "plan_phases": plan_phases, "races": races,
            "tph": _dataset_tph(ds, today) if _EXTRAS_TPH.get() else None, "goal_climb_per_km": goal_d}


def _dataset_tph(ds, today: dt.date) -> dict:
    """overview._tss_per_hour(ds, today): TSS / h per category over the last 180 days. Taken from
    the cached plan inputs of the same dataset and day when there are some — week_plan computed
    exactly this (tss_per_category, easy_tss = its easy_info) — else computed (SP-462: the
    session classifier over every run of 180 days on each month switch of the 課表, ≈ 190 ms on
    the demo data)."""
    from backend.engine import overview as O
    head = (*_tenancy.ds_key(ds), today)
    with _lock:
        for k in reversed(_cache.keys()):
            if k[:len(head)] != head:
                continue
            cur = (_cache.get(k) or {}).get("cur") or {}
            if cur.get("tss_per_category") is not None:
                out = dict(cur["tss_per_category"])
                if cur.get("easy_tss") is not None:
                    out["easy_info"] = cur["easy_tss"]
                return out
    return O._tss_per_hour(ds, today)


def _run_history(before: str) -> list[dict]:
    """Every run / hike before `before` (課表統計's 這週亮點, SP-403: records and last week): date,
    category, distance, climb and moving time from the dataset's metrics only (no parse; tests
    replace this)."""
    from backend.api.overview import _dataset
    from backend.engine import overview as O
    ds = _dataset()
    hi = O.date_to_day(dt.date.fromisoformat(before))
    out = []
    for w in ds.workouts:
        if w.day >= hi:
            continue
        cat = O.category(w)
        if cat in ("road", "trail", "hike"):
            m = w.metrics
            out.append({"index": w.idx, "date": O.wdate(w).isoformat(), "category": cat,
                        "distance_km": O._n(m.get("distance")), "climbing_m": O._n(m.get("climbing")),
                        "moving_s": O.moving_s(w)})
    return out


# TSS per hour of a planned session by kind: week_plan() / projection use the
# athlete's median TSS/h per category (road for long, hike, strength; the easy run's own
# rate from genuinely easy runs, overview.easy_tss_rates — SP-302) and fixed rates for the
# hard sessions (quality ≈ 70, test 75).
KIND_CATEGORY = {"easy": "easy", "long": "road", "hike": "hike", "strength": "strength"}
HARD_RATE = {"quality": 70.0, "test": 75.0}


def tss_rates(tph: Optional[dict], sessions: list[dict], fallback: float = 50.0) -> dict[str, float]:
    """TSS per hour per session kind. The generator's own rate (tss / minutes of
    the unedited auto sessions of that kind, median) wins, so an estimate for an
    edited or added session matches what the plan would have given it."""
    import statistics
    from backend.engine.overview import TSS_PER_HOUR_DEFAULT
    tph = {**TSS_PER_HOUR_DEFAULT, **(tph or {})}
    tph.setdefault("easy", tph["road"])          # a plan stored before SP-302
    out = {k: float(tph.get(KIND_CATEGORY.get(k, ""), 0.0) or HARD_RATE.get(k, fallback)) for k in PS.KINDS}
    seen: dict[str, list[float]] = {}
    for s in sessions:
        if s.get("origin") == "auto" and not s.get("edited") and (s.get("minutes") or 0) > 0 and (s.get("tss") or 0) > 0:
            seen.setdefault(s["kind"], []).append(float(s["tss"]) / s["minutes"] * 60.0)
    for k, v in seen.items():
        if k in out:
            out[k] = round(statistics.median(v), 1)
    out["heat_passive"] = 0.0          # a bath / sauna: no TSS conversion was found (heat-acclimation.md §5.4)
    out["notice"] = 0.0                # 課表待確認 reminder (engine/plan_auto.py): not training
    return out


class Rates(dict):
    """tss_rates' TSS / h per session kind, plus what a session's structure is priced with (SP-817):
    the plan inputs' thresholds `th`, the category TSS / h `tph` (session_structure.kind_rate's, the
    editor's: tss_per_category) and the 課表偏好 `prefs`. A plain dict (no plan inputs) has none: minutes
    × the rate only. JSON sees the TSS / h alone."""
    th: Optional[dict] = None
    tph: Optional[dict] = None
    prefs = None


def _with_ctx(rates: dict, th: Optional[dict], tph: Optional[dict], prefs=None) -> "Rates":
    out = Rates(rates)
    out.th, out.tph, out.prefs = th, tph, prefs
    return out


def structure_tss(s: dict, rates) -> Optional[float]:
    """SP-817 (owner 2026-10-20, SP-646 Q1-3: 「有結構就一律用結構算」): the TSS of a run session's
    structure — its stored steps, else the one workout_steps.derive reads from its text — by the
    generator's rule (session_structure.figures, SP-437: the easy steps at this runner's own TSS / h),
    the same number the structure editor shows; None without one (not a run session, no readable
    structure, a lap-button / distance step) or without the plan inputs' thresholds (a plain rates dict).
    A structure of the easy kinds that is all easy keeps the kind's TSS / h of the 課表 (`rates`, the
    generator's own), as SP-437 keeps an all-easy session's rate: its time × that rate."""
    th = getattr(rates, "th", None)
    if not th:
        return None
    from backend.engine import session_structure as SST
    if s.get("kind") not in SST.RUN_KINDS:
        return None
    try:
        f = SST.figures(s, th, getattr(rates, "tph", None), getattr(rates, "prefs", None))
    except Exception:                       # noqa: BLE001 — an unreadable structure: minutes × the rate
        return None
    if not f or not f.get("tss"):
        return None
    if s.get("kind") in SST.EASY_KINDS and f["easy_s"] >= f["sec"]:
        return round(f["sec"] / 3600.0 * rates.get(s.get("kind"), 50.0), 1)
    return float(f["tss"])


def est_tss(s: dict, rates: dict) -> float:
    """A session's planned TSS: the stored one (the generator's and the editor's rows carry their
    structure's, SP-437 / SP-453); else its structure's (structure_tss, SP-817 — a custom session added
    without one, e.g. through the API); else minutes × the kind's TSS / h."""
    if s.get("kind") in PS.NOT_LOAD:
        return 0.0
    if s.get("tss"):
        return float(s["tss"])
    st = structure_tss(s, rates)
    if st is not None:
        return st
    return (s.get("minutes") or 0) / 60.0 * rates.get(s.get("kind"), 50.0)


_INPUTS_TPH = object()      # plan_rates: the plan inputs' own TSS / h per category


def plan_rates(inp: dict, every: list[dict], tph=_INPUTS_TPH) -> dict[str, float]:
    """The 課表's TSS / h per session kind (est_tss), one rule for the calendar, the compliance
    page, the stored-plan projection (_summary) and the PMC charts' projection
    (engine/panels/plan_projection.py, SP-219): tss_rates over the sessions the 課表 shows
    (`every` without deleted / superseded rows: the generator's own rates), the dataset's TSS / h
    per category `tph` (the calendar's _range_extras; left out = the plan inputs' own, week_plan's
    tss_per_category — the same overview._tss_per_hour of the same dataset and day) and the week's
    target TSS / h for a kind with no rate of its own (a race without its own TSS). With the inputs'
    thresholds and the same TSS / h per category, so a session without a stored TSS is priced by its
    structure (structure_tss, SP-817)."""
    cur = inp.get("cur") or {}
    fallback = float(((cur.get("target") or {}).get("tss_per_hour")) or 50.0)
    shown = [s for s in every if s.get("state") not in ("deleted", "superseded")]
    cat = cur.get("tss_per_category") if tph is _INPUTS_TPH else tph
    return _with_ctx(tss_rates(cat, shown, fallback), inp.get("thresholds"), cat, inp.get("prefs"))


def session_est_tss(s: dict, ds=None, sessions: Optional[list[dict]] = None) -> float:
    """est_tss of one stored session outside the calendar (workout_review's 課表 card, SP-370),
    so the card and the calendar grade ◐ / ≠ on the same planned TSS: the stored TSS, else the
    minutes × the calendar's tss_rates (the dataset's TSS / h, `_range_extras`; the generator's own
    rates from the stored plan, `sessions` or plan_store.rate_rows). The dataset scan only runs
    for a row without a TSS. The calendar's fallback rate (the week's target TSS / h) is not read
    here (it needs the whole plan input): 50, which only a kind with no rate of its own uses (race).
    SP-817: a row without a TSS is priced by its structure (structure_tss) with the thresholds of
    this tenant's newest plan inputs already computed (_inputs_peek; never computes them here)."""
    if s.get("kind") in PS.NOT_LOAD:
        return 0.0
    if s.get("tss"):
        return float(s["tss"])
    tph = None
    if ds is not None:
        try:
            from backend.engine import overview as O
            from backend.engine.wko5expr.dataset import day_to_date
            tph = O._tss_per_hour(ds, day_to_date(ds.today))
        except Exception:                   # noqa: BLE001 — the defaults then, as tss_rates without tph
            tph = None
    rates = tss_rates(tph, PS.rate_rows() if sessions is None else sessions)
    inp = _inputs_peek()
    if inp is not None:
        rates = _with_ctx(rates, inp.get("thresholds"), tph, inp.get("prefs"))
    return est_tss(s, rates)


def _inputs_peek() -> Optional[dict]:
    """This tenant's newest stored-plan inputs already computed (_last; a demo tenant, never kept there:
    the cached inputs of its current key), or None — never computes them."""
    with _lock:
        prev = _last.get(_tenancy.current().id)
    if prev:
        return prev[1]
    try:
        key = inputs_key_now()
    except Exception:                       # noqa: BLE001 — no Dataset / settings: minutes × the rate
        return None
    with _lock:
        return _cache.get(key)


# ---- B / C races on the 課表 (SP-504) -------------------------------------------------------------
# The generator puts no session on a race day (以賽代訓): the race is a mark on the day (post_race.race_mark,
# week_plan / projection `races`) and its predicted TSS still counts in the week's 計畫 and the projected
# load. A stored race session of that day (the 賽事計算機's export, or a past row from before SP-504) is
# the race's load instead — never both.
RACE_ACT_CATS = ("road", "trail", "hike")          # an activity on a race day that is the race


def race_load(inp: dict) -> dict:
    """{(event id, day): race_mark} of the generator's weeks (this one and the projected ones)."""
    cur = inp.get("cur") or {}
    out = {}
    for m in list(cur.get("races") or ()) + [m for w in inp.get("weeks") or () for m in w.get("races") or ()]:
        out[(m.get("id"), m.get("day"))] = m
    return out


def _race_days_held(every: list[dict]) -> set:
    return {s["day"] for s in every if s.get("kind") == "race" and s.get("day")
            and s.get("state") in ("active", "done", "missed")}


def race_rows(inp: dict, every: list[dict]) -> list[dict]:
    """The generator's race marks as load-only rows (kind race, the mark's minutes / TSS; state done once an
    activity is on the day) for the week sums and the projection — not stored, not shown as cards, never
    pushed. A day a stored race session holds is left out."""
    held = _race_days_held(every)
    return [{"uid": f"race:{m.get('id')}:{m['day']}", "kind": "race", "day": m["day"],
             "week_start": R.monday_of(m["day"]), "minutes": int(m.get("minutes") or 0),
             "tss": float(m.get("tss") or 0.0), "state": "done" if m.get("done") else "active",
             "origin": "race", "edited": False, "race_mark": True}
            for m in race_load(inp).values() if m.get("day") and m["day"] not in held]


def race_marks(inp: dict, events: list[dict], every: list[dict]) -> list[dict]:
    """The calendar's `races`: the plan's events in view ({id, name, priority, start, end} of _range_extras)
    with the generator's predicted minutes / TSS (None outside the generated weeks) and `counted`: its
    load is in the week's 計畫 (no stored race session holds the day)."""
    gen = race_load(inp)
    held = _race_days_held(every)
    out = []
    for e in events or ():
        m = gen.get((e.get("id"), e.get("start"))) or {}
        out.append({**e, "day": e.get("start"), "minutes": m.get("minutes"), "tss": m.get("tss"),
                    "counted": bool(m) and e.get("start") not in held})
    return out


def tag_race_activities(acts: list[dict], marks: list[dict]) -> None:
    """`race` ({id, name, priority, kind}) on each run / hike on a race's days (SP-504): the race, not an
    unplanned activity, whatever the priority. `kind` (planning.KINDS): a 百岳 trip (baiyue) is shown as
    行程, not 比賽 (SP-504 R1)."""
    for a in acts:
        d = a.get("date") or ""
        if a.get("category") not in RACE_ACT_CATS:
            continue
        m = next((x for x in marks if (x.get("start") or "") <= d <= (x.get("end") or x.get("start") or "")), None)
        if m is not None:
            a["race"] = {"id": m.get("id"), "name": m.get("name"), "priority": m.get("priority"),
                         "kind": m.get("kind")}


def _climb_row(target: Optional[dict], ss: list[dict], aa: list[dict]) -> Optional[dict]:
    """The week's 爬升 (SP-87, engine/vert_target.py): {target, planned (the sessions' climb_m), done
    (the foot activities' climb), short (target − planned when the plan falls short), race, weeks_out,
    share, recovery, taper, capped}; None with no target and nothing planned / done."""
    from backend.engine import vert_target as VT
    planned = sum(float(s.get("climb_m") or 0.0) for s in ss)
    done = sum(float(x.get("climbing_m") or 0.0) for x in aa if x.get("category") in VT.FOOT)
    t = (target or {}).get("target")
    if t is None and not planned and not done:
        return None
    return {"target": t, "planned": round(planned), "done": round(done),
            "short": round(t - planned) if t is not None and planned < t else 0,
            "race": ((target or {}).get("race") or {}).get("name"),
            **{k: (target or {}).get(k) for k in ("weeks_out", "share", "r", "recovery", "taper", "capped")}}


def _week_rows(start: str, end: str, sessions: list[dict], acts: list[dict], phases: list[dict],
               proj: list[dict], rates: dict, today: Optional[str] = None,
               climb: Optional[dict] = None, races: Optional[list] = None,
               cur: Optional[dict] = None) -> list[dict]:
    """Per Monday in range: planned (active + done + missed, strength time excluded
    like week_plan()) vs done (the activities), the phase of the week, and the
    week's 完成度 over the days up to today (engine/compliance.py). `climb` (SP-87): the weekly
    climb targets ({monday: vert_target.plan info}; None = no 爬升 row, e.g. 主要訓練項目 路跑) →
    each row's `climb` (_climb_row). `races` (race_rows, SP-504): the B / C races' predicted load,
    counted in 計畫 like a session. `cur` (SP-542, the calendar): this week's week_plan() — its mode,
    and with it each planned week's `why` (this week's and the projected weeks' reasons for the
    volume, in the request's language: the inputs are shared by every language, i18n.relocalize)."""
    from backend.engine import compliance as C
    from backend.i18n import relocalize
    by_start = {w["start"]: w for w in proj}
    if cur and (cur.get("week") or {}).get("start"):
        by_start[cur["week"]["start"]] = cur
    out = []
    d = dt.date.fromisoformat(R.monday_of(start))
    last = dt.date.fromisoformat(end)
    while d <= last:
        a, b = d.isoformat(), (d + dt.timedelta(days=6)).isoformat()
        ss = [s for s in sessions if s.get("day") and a <= s["day"] <= b and s["state"] in ("active", "done", "missed")
              and s["kind"] not in PS.NOT_LOAD]
        cl = ss
        ss = ss + [r for r in races or () if a <= r["day"] <= b]
        mins = sum(s["minutes"] or 0 for s in ss if s["kind"] != "strength")
        tss = sum(est_tss(s, rates) for s in ss)
        aa = [x for x in acts if a <= (x.get("date") or "") <= b]
        mid = (d + dt.timedelta(days=3)).isoformat()
        ph = next((p for p in phases if p["start"] <= mid <= p["end"]), None) \
            or next((p for p in phases if p["start"] <= b and p["end"] >= a), None)
        w = by_start.get(a) or {}
        comp = None
        if today and a <= today:
            upto = min(b, today)
            # today counts once it's done (the day isn't over yet)
            sp = [s for s in ss if s["day"] < today or (s["day"] <= upto and s["state"] == "done")]
            ap = [x for x in aa if x["date"] <= upto]
            comp = C.week_compliance(sum(est_tss(s, rates) for s in sp), sum(float(x.get("tss") or 0) for x in ap),
                                     sum(s["minutes"] or 0 for s in sp if s["kind"] != "strength") / 60.0,
                                     sum(float(x.get("moving_s") or 0) for x in ap) / 3600.0) if sp else None
        out.append({"start": a, "end": b, "compliance": comp,
                    "planned_hours": mins / 60.0, "planned_tss": tss,
                    "done_hours": sum(float(x.get("moving_s") or 0) for x in aa) / 3600.0,
                    "done_tss": sum(float(x.get("tss") or 0) for x in aa),
                    "phase": ph["kind"] if ph else w.get("phase"), "phase_label": ph["label"] if ph else None,
                    "mode_label": relocalize(w.get("mode_label")), "provisional": bool(w.get("provisional")),
                    **({"why": [relocalize(x) for x in w["why"]]} if cur is not None and w.get("why") else {}),
                    **({"climb": _climb_row(climb.get(a), cl, aa)} if climb is not None else {})})
        d += dt.timedelta(days=7)
    return out


def _day_rows(start: str, end: str, sessions: list[dict], acts: list[dict], rates: dict) -> list[dict]:
    """Per day in [start, end]: planned (same sessions and strength rule as _week_rows,
    future ones included) vs done (the activities) — 課表統計's 天 / 月 buckets."""
    out = []
    d, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    while d <= last:
        a = d.isoformat()
        ss = [s for s in sessions if s.get("day") == a and s["state"] in ("active", "done", "missed")
              and s["kind"] not in PS.NOT_LOAD]
        aa = [x for x in acts if (x.get("date") or "")[:10] == a]
        out.append({"start": a, "end": a,
                    "planned_hours": sum(s["minutes"] or 0 for s in ss if s["kind"] != "strength") / 60.0,
                    "planned_tss": sum(est_tss(s, rates) for s in ss),
                    "done_hours": sum(float(x.get("moving_s") or 0) for x in aa) / 3600.0,
                    "done_tss": sum(float(x.get("tss") or 0) for x in aa)})
        d += dt.timedelta(days=1)
    return out


async def _coros_state(db: AsyncSession, views: list[dict]) -> dict:
    from sqlalchemy import select
    from backend.db.models import SyncState
    st = (await db.execute(select(SyncState).where(SyncState.athlete_id == current_athlete_id()))).scalar_one_or_none()
    authed = bool(st and st.coros_access_token)
    exp = getattr(st, "coros_token_expires", None) if st else None
    if authed and exp is not None:
        exp = exp if exp.tzinfo else exp.replace(tzinfo=dt.timezone.utc)
        authed = dt.datetime.now(dt.timezone.utc) < exp
    prov = await WT.active(db)
    rows = await prov.all_rows(db)
    last = max((r.pushed_at for r in rows.values() if r.pushed_at), default=None)
    n = lambda k: sum(1 for s in views if s["state"] == "active" and (s.get("coros") or {}).get("status") == k)
    return {"provider": prov.id, "provider_label": prov.label,
            "authenticated": authed, "last_pushed_at": last.isoformat() if last else None,
            "outdated": n("outdated"), "failed": n("failed"), "pushed": n("pushed") + n("updated"),
            "not_pushed": n("not_pushed")}


def _streak_note(every: list[dict], inp: dict) -> Optional[dict]:
    """R3 (SP-484; engine/adapt.overhard_streak): 「輕鬆跑連續偏強」 as a week note of this week, hint SC4, its
    condition = the too-hard runs' days (「知道了」 holds until another run joins the streak); None without one."""
    from backend.engine import adapt as A
    from backend.engine import hints as H
    from backend.i18n import _
    today = _today(inp)
    st = A.overhard_streak(every, (inp.get("adapt") or {}).get("reviews"), today)
    if not st:
        return None
    return {"week_start": R.monday_of(today), "level": "watch", "src": "overhard", "id": "SC4",
            "text": _("輕鬆跑連續偏強：最近 {of} 堂有 {n} 堂偏強，下一次放慢", of=st["of"], n=st["n"]),
            "fp": H.fingerprint("SC4", ",".join(st["days"]))}


def _plan_notes(inp: dict, start: str, end: str, streak: Optional[dict] = None) -> list[dict]:
    """The generator's notes for the weeks in view (課表偏好: capped weeks, CP test
    exempt, soft-cap excess; 不排課日期: hours lost, the step after it; 冷啟動: the questionnaire
    hint / 「能連續跑 30 分鐘之後才準」, SP-288; the easy power band vs the runner's own easy
    power, once — SP-449), each with its week start; `streak` (_streak_note, SP-484) first when its
    week is in view."""
    cur = inp.get("cur") or {}
    weeks = [((cur.get("week") or {}).get("start"), cur.get("notes") or [])] + \
        [(w.get("start"), w.get("notes") or []) for w in inp.get("weeks") or []]
    out, easy_power = [], False
    if streak and streak["week_start"] <= end and \
            (dt.date.fromisoformat(streak["week_start"]) + dt.timedelta(days=6)).isoformat() >= start:
        out.append(streak)
    for ws, notes in weeks:
        if not ws:
            continue
        we = (dt.date.fromisoformat(ws) + dt.timedelta(days=6)).isoformat()
        if we < start or ws > end:
            continue
        # (cold_start: a new runner's first weeks — the questionnaire / the 30-minute note, SP-288)
        out += [{"week_start": ws, **n} for n in notes if n.get("src") in ("prefs", "blackout", "cold_start")]
        # SP-449: the easy power band vs the runner's own easy power — once, not every week
        ep = next((n for n in notes if n.get("src") == "easy_power"), None)
        if ep and not easy_power:
            out.append({"week_start": ws, **ep})
            easy_power = True
    from backend.engine import hints as H
    return H.notes(out)            # SP-482: with the hint fields (engine/hints.py)


def _fresh_done_by(s: dict, acts_by: dict) -> dict:
    """A done session's stored activity, completed with today's fields (hard_s for
    rows matched before it existed); the match kind stays the stored one."""
    d = s.get("done_by")
    if s.get("state") != "done" or not isinstance(d, dict):
        return s
    a = acts_by.get(d.get("index"))
    if a is None or a.get("start") != d.get("start"):
        return s
    return {**s, "done_by": {**d, **a, "match": d.get("match")}}


def _link_options(ss: list[dict], every: list[dict], acts: list[dict], today: str) -> None:
    """`link_options` (activity indexes, closest first) on the sessions the user may
    pair by hand: open or missed up to today, or done (re-link); same week, ± 1 day."""
    used = {s["done_by"].get("index") for s in every
            if s["state"] == "done" and isinstance(s.get("done_by"), dict)}
    for s in ss:
        if s["state"] not in ("active", "missed", "done") or (s.get("day") or "9999") > today:
            continue
        mine = (s.get("done_by") or {}).get("index") if s["state"] == "done" else None
        opts = [a for a in PM.candidates(s, acts, used - {mine}) if a.get("index") != mine
                and R.monday_of(a["date"]) == s["week_start"]]
        s["link_options"] = [a["index"] for a in opts]


def _decorate(every: list[dict], acts: list[dict], rates: dict, start: str, end: str) -> list[dict]:
    """The stored sessions in [start, end] with tss_est, planned vs actual (vs) and
    compliance (engine/compliance.py) — the calendar's and the dashboard's shape."""
    from backend.engine import activity_key as AK
    from backend.engine import compliance as C
    acts_by = {x.get("index"): x for x in acts}
    AK.rebase_done_by(every, acts)                  # done_by -> this source's indexes, by start
    out = []
    for s in every:
        if s.get("day") and start <= s["day"] <= end:
            est = est_tss(s, rates)
            s = _fresh_done_by(s, acts_by)
            vs = PM.compare(s, est)
            out.append({**s, "tss_est": round(est, 1), "vs": vs,
                        "compliance": C.with_plan_check(C.session_compliance(s, est), vs),
                        # SP-453: the 賽事計算機's TSS (the editor shows it, labelled, until the structure changes)
                        **({"tss_by": "calc"} if PS.calc_tss(s) else {})})
    return out


@router.get("/calendar")
async def calendar(start: str, end: str, db: AsyncSession = Depends(get_db)):
    """Everything the 課表 calendar needs for [start, end] (≤ 120 days)."""
    try:
        a, b = dt.date.fromisoformat(start[:10]), dt.date.fromisoformat(end[:10])
    except ValueError:
        raise HTTPException(400, "start / end must be YYYY-MM-DD")
    if b < a:
        raise HTTPException(400, "end before start")
    if (b - a).days > MAX_CAL_DAYS:
        raise HTTPException(400, f"at most {MAX_CAL_DAYS} days")
    start, end = a.isoformat(), b.isoformat()
    # per-phase timing in app.log (SP-362): inputs, lock_wait, reconcile, view (sessions()),
    # extras, suggestions; applog.phases when the request ends
    tm: dict = {}
    tok = _TIMING.set(tm)
    # SP-362 B4: this request may be answered from the previous inputs after new data / a new day
    vtok = _STALE_OK.set(True)
    t0 = time.perf_counter()
    stale = None
    try:
        out = await _calendar(start, end, db, tm, t0)
        stale = (out.get("stale") or {}).get("reason")
        return _shown(out)
    finally:
        _STALE_OK.reset(vtok)
        _TIMING.reset(tok)
        from backend import applog
        applog.phases("calendar", t0, tm, days=(b - a).days + 1, **({"stale": stale} if stale else {}))


async def _calendar(start: str, end: str, db: AsyncSession, tm: dict, t0: float) -> dict:
    t = time.perf_counter()
    inp = await _inputs(db)
    t = _took("inputs", t)
    if not inp.get("stale"):
        _STALE_OK.set(False)          # fresh inputs: the rest of the view reads fresh too (calendar() resets it)
    body = await _sessions_body(db, inp, None, None, t)     # reconciles on first visit, like the week view
    # the inputs / lock / reconcile phases are in tm already: the rest of it is building the view
    t = time.perf_counter()
    tm["view"] = max(0.0, (t - t0) - sum(tm.values()))
    every = body["sessions"]
    extras = await run_in_threadpool(_range_extras, start, end)
    t = _took("extras", t)
    sug = await _suggestions(db, inp)
    _took("suggestions", t)
    tph = float(((inp["cur"].get("target") or {}).get("tss_per_hour")) or 50.0)
    rates = plan_rates(inp, every, extras.get("tph"))
    from backend.engine import compliance as C
    from backend.engine import hints as H
    ss = _decorate(every, extras["activities"], rates, start, end)
    _link_options(ss, every, extras["activities"], body["today"])
    tt = P.target_texts(inp["thresholds"] or {})
    # SP-504: the races in view (a mark on the day, its predicted load in the week's 計畫) and the
    # activity run on a race day tagged as the race
    marks = race_marks(inp, extras.get("races") or [], every)
    tag_race_activities(extras["activities"], marks)
    return {**{k: v for k, v in body.items() if k != "sessions"}, "start": start, "end": end,
            "sessions": ss, "activities": extras["activities"], "phases": extras["phases"], "races": marks,
            "week_rows": _week_rows(start, end, ss, extras["activities"], extras["phases"], inp["weeks"], rates,
                                    body["today"], climb=_climb_targets(inp), races=race_rows(inp, every),
                                    cur=inp.get("cur")),
            "compliance_levels": C.COMPLIANCE,
            # SC15 (SP-542): the week column's reasons through 提示多寡 (static/hints.js Hints.where)
            "week_why_hint": H.flag("SC15"),
            "thresholds": inp["thresholds"], "tss_per_hour": tph, "tss_rates": rates,
            "targets": {k: tt.get(v, "") for k, v in KIND_TARGET.items()},
            "kinds": PS.kind_labels(), "default_titles": PS.DEFAULT_TITLES, "family_titles": PS.FAMILY_TITLES,
            "auto_titles": PS.AUTO_TITLES,
            "prefs": inp.get("prefs"), "goal_climb_per_km": extras.get("goal_climb_per_km"),
            "plan_notes": _plan_notes(inp, start, end, _streak_note(every, inp)),
            "test_suggestions": sug,
            "test_templates": _test_templates(inp["thresholds"] or {}, None),
            # 刪除所有過期未完成: how many past sessions were never done (whole plan, not just the range)
            "expired_open": sum(1 for s in every if PS.is_expired_open(s, body["today"])),
            "coros": await _coros_state(db, every)}


def _climb_targets(inp: dict) -> Optional[dict]:
    """The weekly climb targets of the inputs (SP-87, _build_inputs → vert_target.annotate); None for
    主要訓練項目 路跑 (the 課表 shows no 爬升 row)."""
    if ((inp.get("cur") or {}).get("primary_sport") or "trail") == "road":
        return None
    return inp.get("climb_targets") or {}


@router.get("/schedule/page", include_in_schema=False)
def schedule_page():
    return render_page("schedule")


# ---------------------------------------------------------------------------
# 課表達成率 (engine/compliance.dashboard)
#
#   GET /api/v1/overview/plan/compliance?start=&end=   the due sessions of [start, end]
#       with status and %, totals, weeks (planned vs actual TSS / hours, completion),
#       the streak, per kind, and the current phase's progress
#   GET /api/v1/overview/plan/compliance/page          the page (a tab of 課表)
# ---------------------------------------------------------------------------

MAX_COMPLIANCE_DAYS = 371


def _stats_view(s: dict, inp: dict) -> dict:
    """A stored session as 課表統計 reads it: the row and its 強度課 family (SP-79, as _view)."""
    if s.get("kind") != "quality":
        return s
    th = inp["thresholds"]
    return {**s, "quality_family": WTPL.session_family(s, th, derived=WTPL.steps_family(s, th))}


@router.get("/compliance")
async def compliance(start: str, end: str, db: AsyncSession = Depends(get_db)):
    """The whole request reads each setting once (SP-968, datasource.settings_memo as SP-752's 課表輸入):
    classifying the range's activities asked the DB for the same HR account / zone model / data source
    per activity — ~2,550 sqlite connections for a 371-day range of the demo athlete. The threadpool
    work (the range extras, the history) runs in a copy of this context, so it shares the memo; the
    next request reads the settings again."""
    from backend.engine.wko5expr.datasource import settings_memo
    with settings_memo():
        return await _compliance(start, end, db)


async def _compliance(start: str, end: str, db: AsyncSession) -> dict:
    from backend.engine import compliance as C
    try:
        a, b = dt.date.fromisoformat(start[:10]), dt.date.fromisoformat(end[:10])
    except ValueError:
        raise HTTPException(400, "start / end must be YYYY-MM-DD")
    if b < a:
        raise HTTPException(400, "end before start")
    if (b - a).days > MAX_COMPLIANCE_DAYS:
        raise HTTPException(400, f"at most {MAX_COMPLIANCE_DAYS} days")
    # SP-446: the stored sessions, reconciled like the calendar (done / missed), with only what this
    # page reads of the calendar's view — not sessions(): its per-session watch-push status
    # (PS.push_dict → 課表偏好 read from the DB each time) was ~90 % of every period switch
    inp = await _inputs(db)
    rows, _ = await _reconciled(db, inp, time.perf_counter())
    every = [_stats_view(s, inp) for s in rows if s["state"] not in ("deleted", "superseded")]
    today = _today(inp)
    ph = inp.get("phase")
    # 本週 (SP-400) is always this week, whatever the period: the range takes it in too
    td = dt.date.fromisoformat(today)
    mon, sun = td - dt.timedelta(days=td.weekday()), td + dt.timedelta(days=6 - td.weekday())
    lo = min(a.isoformat(), ph["start"], mon.isoformat()) if ph else min(a.isoformat(), mon.isoformat())
    hi = max(b.isoformat(), ph["end"], sun.isoformat()) if ph else max(b.isoformat(), sun.isoformat())
    # activities: the range and the phase so far (the phase may reach into the future)
    # the plan is priced with the inputs' own TSS / h (plan_rates' default: week_plan's _tss_per_hour of
    # the same dataset and day), so the extras skip computing it again (SP-446)
    tok = _EXTRAS_TPH.set(False)
    try:
        extras = await run_in_threadpool(_range_extras, lo, min(hi, max(today, b.isoformat())))
    finally:
        _EXTRAS_TPH.reset(tok)
    rates = plan_rates(inp, every)
    allss = _decorate(every, extras["activities"], rates, lo, hi)
    start, end = a.isoformat(), b.isoformat()
    ss = [s for s in allss if start <= s["day"] <= end]
    acts = [x for x in extras["activities"] if start <= (x.get("date") or "") <= end]
    phases = [p for p in extras["phases"] if p["end"] >= start and p["start"] <= end]
    weeks = _week_rows(start, end, ss, acts, phases, inp["weeks"], rates, today)
    days = _day_rows(start, end, ss, acts, rates)
    # the plan's adjustments this week (SP-318 markers) for 課表統計's 安心句; an error -> none
    from backend.engine import plan_marks as PMK
    mk = await PMK.load_safe(db, every, today)
    try:                                    # 這週亮點 (SP-403): a failure means no highlight, never a broken page
        before = await run_in_threadpool(_run_history, mon.isoformat())
    except Exception:                       # noqa: BLE001
        before = []
    out = C.dashboard(ss, weeks, today, start, end, phase=ph, phase_sessions=allss, day_rows=days,
                      week_sessions=[s for s in allss if mon.isoformat() <= s["day"] <= sun.isoformat()],
                      all_sessions=every, marks=mk, week_acts=extras["activities"], before_acts=before)
    return _shown({**out, "phases": phases, "current_phase": ph, "kinds": PS.kind_labels(),
                   "plan_phases": extras.get("plan_phases", extras["phases"]),
                   "plan_start": min((s["day"] for s in every if s.get("day")), default=None)})


@router.get("/compliance/page", include_in_schema=False)
def compliance_page():
    return render_page("compliance")


# ---------------------------------------------------------------------------
# 每週課表存檔 (engine/plan_history.py, SP-71)
#
#   GET /api/v1/overview/plan/history?limit=   the stored weeks, newest first: what each week
#       planned when it began (frozen) and, once it is over, how it went; plus how many
#       activities the user marked 比賽 (the races a prediction can be checked against)
# ---------------------------------------------------------------------------

@router.get("/history")
async def plan_history(limit: int = 26, db: AsyncSession = Depends(get_db)):
    from backend.engine import activity_tags as AT
    from backend.engine import plan_history as PH
    races = await run_in_threadpool(lambda: sum(1 for t in AT.load() if AT.user_type(t) == "race"))
    return {"weeks": await PH.history(db, limit), "final_days": PH.FINAL_DAYS, "kinds": PS.kind_labels(),
            "marked_races": races}


@router.get("/templates/page", include_in_schema=False)
def templates_page():
    """範本 (static/templates.html, SP-36): a tab of 課表 — the user's own templates and the library."""
    return render_page("templates")
