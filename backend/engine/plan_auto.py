"""
自動調整課表: after a sync that imported ≥ 1 new activity (sync/runner.py),
reconcile done / missed -> adapt (engine/adapt.py, inside
plan_store.reconcile_with_adapt) -> regenerate the upcoming weeks -> push the
next `plan.auto.push_days` days to COROS. The user only reviews: edited /
custom sessions and 不排課日期 are never changed by this (reconcile rules).

Safety
  * one run at a time: the plan writer lock (api/plan_sessions._wlock), shared
    with the page's edits / pushes; a run that finds the same data stamp as the
    last one does nothing (no change, no push). The lock covers reconcile + save
    only: the push to the watch follows under the push lock
    (api/plan_sessions._plock) from the stored plan as it is then, so the page
    never waits for COROS and an edit made meanwhile wins (SP-362 B3).
  * a push failure never breaks the sync: the run is a separate task, and the
    push error is stored in the change log.
  * big changes are held as a proposal (plan.auto.confirm_big): the stored plan
    only takes the done / missed part, the watch keeps what was pushed, and the
    user approves / rejects on the overview / 課表 page. With
    plan.auto.notify = watch a 1-minute「課表待確認」 workout is pushed too.
    plan.auto.confirm_risky (SP-2858, off by default) on top of it: only a risky change waits, and only
    the sessions it is about stay as they are — everything else is applied and pushed in the same run,
    a phase change included (engine/plan_risk.py). Without it a big change holds the whole run.
    Big (thresholds 推估):
      - a week's planned TSS + > 20 % vs the stored (= last pushed) version
        (reductions are the safe direction and apply on their own)
      - a long / quality / test removed within 14 days before an A race; within those
        14 days also any move / step-down by the self-rating rule (SP-231) or by rule D's
        太強 tier (an easy run that turned into a hard session, SP-301)
      - a phase change since the last run
      - > 3 sessions changed in the push window that are not pure reductions
  * every run that changes something writes a plan_change_log row (Traditional
    Chinese reasons) with the affected sessions before / after; 復原 restores the
    before state (pinned as the user's own, so the next run doesn't redo it)
    and re-pushes.

CP change (docs/research/zones-and-thresholds.md §3.2: power targets are %
CP, and COROS running workouts take absolute watts only): a run also starts
when the CP in effect (week_plan thresholds) differs from the one the last run
saw (state["cp"]) — api/plan.py starts one after every threshold edit
(after_thresholds). The upcoming active sessions' watt numbers (target /
detail) are recomputed (rescale_sessions; regenerated sessions get the new
text anyway), the pushed ones go out of date by fingerprint and are re-pushed
through push_window — also those already on the watch beyond the window —
and one change-log row says 「CP 220 → 226 W：未來 N 堂課的功率目標已更新並重新
推送」. With plan.auto.push off the stored plan and the log are updated, the
row says 「…，待推送」 and nothing is sent; each item says 已重新推送 / 待推送 /
只在 app. plan.auto.enabled off: nothing (the next enabled run catches up).

課表心率區間 switch (SP-493): the zones in effect (week_plan thresholds' hr_model.model) are kept in
state["hr_model"] like the CP. When the 自動 setting switches them by itself (check_hr_model, on
opening the 課表 / any page's suggestion box), the run re-plans and re-sends every session already on
the watch (their HR targets), and one change-log row says 「課表心率區間（自動）：A → B（why）：已推到
手錶的 N 堂課已重新推送」 (「…，待推送」 as for the CP). The switch itself is recorded once
(plan.hr_zone_auto, the 門檻變更紀錄) and told once in the suggestion box (suggestions.hr_switch_rows).
"""
from __future__ import annotations

import asyncio
import contextvars
import datetime as dt
import hashlib
import json
import logging
import re
from typing import Callable, Optional

from sqlalchemy import select

from backend.db.current import current_athlete_id
from backend.db.models import PlanChangeLog, PlanSession
from backend.i18n import N_, _

log = logging.getLogger(__name__)

# 推估 thresholds for "big" (labelled in the UI hover text too)
BIG_TSS_UP = 0.20           # a week's planned TSS + > 20 %
RACE_GUARD_DAYS = 14        # removing a long / quality / test this close to an A race
MAX_CHANGED = 3             # > 3 non-reducing changes in the push window
# N_ (SP-909): GET /auto sends them in the request's language (api/plan_auto.py)
BIG_TEXT = {"tss": N_("單週計畫訓練負荷（Training load）比上次推送 +20% 以上（推估）"),
            "race": N_("A 賽前 14 天內拿掉長跑／強度課／測試（推估）"),
            "rpe": N_("A 賽前 14 天內因為跑後自評延後或降階強度課（推估）"),
            "too_hard": N_("A 賽前 14 天內因為輕鬆跑跑成強度課，延後或降階強度課（推估）"),
            "phase": N_("訓練周期改變（推估）"),
            "many": N_("推送範圍內超過 3 堂課改變、而且不是單純減量（推估）")}
# a change-log item's push state (stored as written; compared below — shown translated, SP-909)
PUSHED, TO_PUSH, APP_ONLY = N_("已重新推送"), N_("待推送"), N_("只在 app")
HARD_LONG = ("long", "quality", "test")
RPE_RULE = "rpe_hard"       # engine/adapt.py: the self-rating trigger of rule D (SP-231)
OVERHARD_RULE = "overhard"  # engine/adapt.py rule D: only its 太強 tier changes sessions (SP-301)
CMP = ("day", "kind", "title", "minutes", "target", "detail", "tss", "terrain", "protocol")
# SP-437 (課表結構是唯一來源): the first run on the new rule rewrites the unedited auto sessions' minutes /
# TSS / target to their structure's (engine/session_structure.py) — a one-time relabel, not a re-plan: those
# items carry rule STRUCTURE_RULE and don't count for 「> 3 sessions changed」; state["structure_v"] marks
# the plan as converted (an older state = not yet)
STRUCTURE_V = 1
STRUCTURE_RULE = "structure"
STRUCTURE_KEYS = frozenset(("minutes", "tss", "target"))
STRUCTURE_REASON = N_("課表改用推到手錶的結構：時間、訓練負荷（Training load）、目標文字照結構寫（一次性）")
NOTICE_KIND = "notice"
REJECTED_KEEP = 20

SESSION_FACTORY: Optional[Callable] = None      # tests replace; default AsyncSessionLocal
_TASKS: set = set()       # the running / queued automatic runs, each tagged with its tenant (_track)


def _tenant_id() -> str:
    from backend import tenancy
    return tenancy.current().id


def _track(t: "asyncio.Task", tenant_id: Optional[str] = None) -> "asyncio.Task":
    """Remember a background run and whose it is (SP-374 第 2 條: busy() / wait_idle() look at
    the asking tenant's runs only)."""
    t._trc_tenant = tenant_id or _tenant_id()
    _TASKS.add(t)
    t.add_done_callback(_TASKS.discard)
    return t


def _mine(t, tenant_id: str) -> bool:
    return getattr(t, "_trc_tenant", None) in (None, tenant_id)


# ---------------------------------------------------------------------------
# pure parts
# ---------------------------------------------------------------------------

def _md(day: Optional[str]) -> str:
    if not day:
        return "—"
    d = dt.date.fromisoformat(day)
    return f"{d.month}/{d.day}"


def diff(stored: list[dict], new: list[dict], changes: list[dict], adjustments: list[dict]) -> list[dict]:
    """Per-session differences between the stored plan and the new one
    (notice rows ignored), with reconcile's / adapt's reasons."""
    why = {c["uid"]: c.get("reason") for c in changes if c.get("reason")}
    rule = {c["uid"]: c.get("adapt") for c in changes if c.get("adapt")}
    a = {s["uid"]: s for s in stored if s["kind"] != NOTICE_KIND}
    b = {s["uid"]: s for s in new if s["kind"] != NOTICE_KIND}
    out = []

    def item(action, s, before=None, reason=None):
        it = {"action": action, "uid": s["uid"], "day": s.get("day"), "kind": s.get("kind"),
              "title": s.get("title"), "minutes": s.get("minutes"), "tss": s.get("tss"),
              "reason": reason or why.get(s["uid"]) or "", "rule": rule.get(s["uid"])}
        if before is not None:
            it["before"] = before
        out.append(it)

    for uid, s in b.items():
        o = a.get(uid)
        if o is None:
            if s["state"] == "active":
                item("added", s)
            elif s["state"] == "done":
                item("done", s, reason="已完成")
            continue
        if o["state"] != s["state"]:
            if s["state"] == "done":
                item("done", s, reason="已完成")
            elif s["state"] == "missed":
                item("missed", s, reason=why.get(uid) or "沒有對應的活動")
            elif s["state"] in ("superseded", "deleted"):
                item("removed", s, before={k: o.get(k) for k in CMP})
            else:
                item("changed", s, before={"state": o["state"]})
            continue
        if s["state"] == "active":
            before = {k: o.get(k) for k in CMP if o.get(k) != s.get(k)}
            if before:
                item("changed", s, before=before)
        elif (o.get("note") or "") != (s.get("note") or ""):
            item("note", s, reason=s.get("note") or "")
    for uid, o in a.items():
        if uid not in b and o["state"] == "active":
            item("removed", o, before={k: o.get(k) for k in CMP})
    if out:
        # adaptations with no session of their own (a make-up that never got stored)
        seen = {(i.get("day"), i.get("kind")) for i in out}
        for x in adjustments:
            if x["action"] == "removed" and (x.get("day"), x.get("kind")) not in seen \
                    and not any(i["reason"] == x["reason"] for i in out):
                out.append({"action": "dropped", "uid": None, "day": x.get("day"), "kind": x.get("kind"),
                            "title": x.get("title"), "minutes": None, "tss": None, "reason": x["reason"],
                            "rule": x["rule"]})
    return sorted(out, key=lambda i: (i.get("day") or "9999", i["action"]))


def forward(items: list[dict], today: str) -> list[dict]:
    return [i for i in items if i["action"] in ("added", "removed", "changed") and (i.get("day") or "9999") >= today]


def is_reduction(i: dict) -> bool:
    if i["action"] in ("removed", "dropped"):
        return True
    if i["action"] == "added":
        return not (i.get("tss") or 0) > 0
    b = i.get("before") or {}
    up = lambda k: k in b and (i.get(k) or 0) > (b.get(k) or 0)
    return not up("tss") and not up("minutes")


def _week_tss(ss: list[dict], ws: str) -> tuple[float, int]:
    from backend.engine import plan_store as PS
    we = (dt.date.fromisoformat(ws) + dt.timedelta(days=6)).isoformat()
    xs = [s for s in ss if s.get("day") and ws <= s["day"] <= we and s["state"] in ("active", "done")
          and s["kind"] != NOTICE_KIND]
    return sum(PS.session_tss(s) for s in xs), len(xs)


def load_up(stored: list[dict], new: list[dict], ws: str) -> Optional[tuple[float, float]]:
    """(before, after) when the week's planned TSS goes up by more than BIG_TSS_UP, else None."""
    before, n0 = _week_tss(stored, ws)
    after, _n1 = _week_tss(new, ws)          # not `_`: that is the i18n function
    return (before, after) if n0 and before > 0 and after > before * (1 + BIG_TSS_UP) else None


def phase_token(phase: Optional[dict]) -> Optional[str]:
    """The phase a run compares with the last one's (classify's 「周期改變」): its kind, "maintain" for a
    base phase that is a 維持期 (SP-102 — the switch into it changes every week's sessions, so it is held
    for the user like any phase change); None without a phase."""
    if not phase:
        return None
    return "maintain" if phase.get("maintain") else phase.get("kind")


def classify(stored: list[dict], new: list[dict], items: list[dict], today: str, window_end: str,
             phase: Optional[str], last_phase: Optional[str], days_to_race: Optional[int],
             reentry_weeks: Optional[set] = None, weeks: Optional[list] = None) -> list[dict]:
    """Why this run's change is big (empty = apply on its own). Weeks of a
    停訓後恢復期 and the week right after it (`reentry_weeks`) are exempt from
    the TSS rule: Daniels' 50 → 75 → 100 % steps are planned (detraining.md
    §6.5, 推估). `weeks`: the weeks the TSS rule looks at (default: this one and the push window's
    last). Each reason also says what it is about (SP-2858, engine/plan_risk.py): `week` + `after`,
    or the session's `uid` / `day` / `kind` (`gone`: it leaves the plan or stops being a hard one)."""
    from backend.engine.reconcile import monday_of
    out = []
    fw = forward(items, today)
    if weeks is None:
        weeks = sorted({monday_of(today), monday_of(window_end)})
    for ws in weeks:
        if reentry_weeks and ws in reentry_weeks:
            continue
        up = load_up(stored, new, ws)
        if up:
            before, after = up
            out.append({"rule": "tss", "week": ws, "after": round(after, 1),
                        "text": _("{md} 那週計畫負荷 {a:.0f} → {b:.0f}（+{pct:.0f}%，> +{lim:.0f}%）",
                                  md=_md(ws), a=before, b=after, pct=(after / before - 1) * 100,
                                  lim=BIG_TSS_UP * 100)})
    if days_to_race is not None and days_to_race >= 0:
        race = (dt.date.fromisoformat(today) + dt.timedelta(days=days_to_race)).isoformat()
        start = (dt.date.fromisoformat(race) - dt.timedelta(days=RACE_GUARD_DAYS)).isoformat()
        for i in fw:
            gone = i["action"] == "removed" or (i["action"] == "changed" and (i.get("before") or {}).get("kind") in HARD_LONG
                                                and i.get("kind") not in HARD_LONG)
            k = (i.get("before") or {}).get("kind") or i.get("kind")
            if gone and k in HARD_LONG and start <= (i.get("day") or "") <= race:
                out.append({"rule": "race", "uid": i["uid"], "day": i["day"], "kind": i.get("kind"), "gone": True,
                            "text": _("A 賽前 {n} 天內拿掉 {md} {name}", n=RACE_GUARD_DAYS,
                                      md=_md(i["day"]), name=i["title"])})
            # the self-rating rule (SP-231) and rule D's 太強 (SP-301) only move / step down:
            # still the user's call this close to the A race (research §4.3: tired in a taper is common)
            elif i.get("rule") in (RPE_RULE, OVERHARD_RULE) and any(start <= (d or "") <= race for d in
                                                                     (i.get("day"), (i.get("before") or {}).get("day"))):
                out.append({"rule": "rpe" if i["rule"] == RPE_RULE else "too_hard",
                            "uid": i.get("uid"), "day": i.get("day"), "kind": i.get("kind"),
                            "text": _("A 賽前 {n} 天內：{reason}", n=RACE_GUARD_DAYS,
                                      reason=i.get("reason") or i.get("title") or "")})
    for i in [x for x in items if x["action"] == "dropped" and x.get("kind") in HARD_LONG]:
        if days_to_race is not None and 0 <= days_to_race <= RACE_GUARD_DAYS + 7:
            out.append({"rule": "race", "text": _("A 賽前取消 {md} {name}", md=_md(i["day"]), name=i["title"])})
    if last_phase and phase and last_phase != phase:
        out.append({"rule": "phase", "text": _("周期 {a} → {b}", a=last_phase, b=phase)})
    # a week generated for the first time (nothing stored yet) is not a change
    known = {s.get("week_start") for s in stored if s["kind"] != NOTICE_KIND}
    win = [i for i in fw if (i.get("day") or "9999") <= window_end
           and not (i["action"] == "added" and monday_of(i["day"]) not in known)
           and i.get("rule") != STRUCTURE_RULE]           # SP-437's one-time relabel (mark_structure)
    if len(win) > MAX_CHANGED and not all(is_reduction(i) for i in win):
        out.append({"rule": "many", "text": _("未來 {n} 堂課改變（> {max}），不全是減量", n=len(win), max=MAX_CHANGED)})
    return out


POWER_ZONE_RULE = "power_zone"
# what a switch may rewrite: the target (+ minutes / TSS) and, for a 個人化間歇 (SP-590) re-cut to the
# model's reps, the title and the detail too
POWER_ZONE_KEYS = STRUCTURE_KEYS | {"title", "detail"}


def mark_power_zone(items: list[dict], old: str, new: str) -> int:
    """SP-363: the changed items of a run after a 課表功率區間 switch whose change is the target text
    (and the minutes / TSS the structure gives): rule POWER_ZONE_RULE, the reason names the switch."""
    from backend.engine import power_zone_plan as PZP
    why = _("課表功率區間：{a} → {b}，功率目標照新的區間", a=_(PZP.TITLE.get(old, old)), b=_(PZP.TITLE.get(new, new)))
    n = 0
    for i in items:
        b = i.get("before") or {}
        if i["action"] == "changed" and "target" in b and set(b) <= POWER_ZONE_KEYS and not i.get("rule"):
            i["rule"], i["reason"] = POWER_ZONE_RULE, why
            n += 1
    return n


def mark_power_state(items: list[dict], old: Optional[str], new: str) -> int:
    """SP-950: the changed items of a run after a power-state switch whose change is the target text
    (+ minutes / TSS / title / detail): rule POWER_STATE_RULE, the reason names the switch."""
    from backend.engine import power_state as PST
    why = _("功率狀態：{a} → {b}，課表目標照新的狀態", a=_(PST.LABEL.get(old, old or "–")), b=_(PST.LABEL.get(new, new)))
    n = 0
    for i in items:
        b = i.get("before") or {}
        if i["action"] == "changed" and "target" in b and set(b) <= POWER_ZONE_KEYS and not i.get("rule"):
            i["rule"], i["reason"] = POWER_STATE_RULE, why
            n += 1
    return n


def mark_structure(items: list[dict]) -> int:
    """SP-437: the items of the first run on the structure rule that only rewrote minutes / TSS / target
    (no adapt rule): rule STRUCTURE_RULE + its reason. The number marked."""
    n = 0
    for i in items:
        b = i.get("before") or {}
        if i["action"] == "changed" and b and set(b) <= STRUCTURE_KEYS and not i.get("rule"):
            i["rule"], i["reason"] = STRUCTURE_RULE, i.get("reason") or _(STRUCTURE_REASON)
            n += 1
    return n


def fingerprint(items: list[dict]) -> str:
    key = sorted((i["action"], i.get("day") or "", i.get("kind") or "", i.get("title") or "",
                  int(i.get("minutes") or 0), round(float(i.get("tss") or 0))) for i in items)
    return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:32]


def summary(items: list[dict], held: bool = False) -> str:
    """One line in Traditional Chinese."""
    fw = [i for i in items if i["action"] in ("added", "removed", "changed", "dropped")]
    hist = [i for i in items if i["action"] in ("done", "missed")]
    parts = []
    if hist:
        nd = sum(1 for i in hist if i["action"] == "done")
        nm = len(hist) - nd
        # one msgid per combination: a page shows the stored line in its language (SP-909)
        parts.append(_("完成 {a} 堂、沒跑 {b} 堂", a=nd, b=nm) if nd and nm else
                     _("完成 {n} 堂", n=nd) if nd else _("沒跑 {n} 堂", n=nm))
    if fw:
        parts.append(_("調整 {n} 堂（待你確認）", n=len(fw)) if held else _("調整 {n} 堂", n=len(fw)))
    for i in items:
        if i["action"] == "note":
            parts.append(i["reason"])
    return "；".join(p for p in parts if p) or _("沒有變更")


# ---------------------------------------------------------------------------
# CP change -> power targets (COROS running workouts take absolute watts only)
# ---------------------------------------------------------------------------

# "180–194 W", "< 163 W", "固定功率 153 W"; not W′ / W/kg / kW
_WATTS = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)(?:(\s*[–-]\s*)(\d+(?:\.\d+)?))?(\s*W)(?![′'/A-Za-z])")


def cp_of(inp: dict) -> Optional[float]:
    """The CP the plan's power targets use (week_plan()['thresholds']['cp'])."""
    v = (inp.get("thresholds") or {}).get("cp")
    try:
        return float(v) if v else None
    except (TypeError, ValueError):
        return None


def rescale_watts(text: Optional[str], old: float, new: float) -> Optional[str]:
    """Every absolute watt number in `text` × new / old (the target is a % of CP)."""
    if not text or not old or not new:
        return text

    def one(m):
        a = f"{float(m.group(1)) * new / old:.0f}"
        if m.group(3) is None:
            return f"{a}{m.group(4)}"
        return f"{a}{m.group(2)}{float(m.group(3)) * new / old:.0f}{m.group(4)}"
    return _WATTS.sub(one, text)


def _has_power(s: dict, cp: float) -> bool:
    """The session's COROS workout has a power-target step (watts from % CP)."""
    from backend.engine import plan_store as PS
    from backend.sync import coros_workouts as CW
    try:
        steps = CW.session_steps(PS.push_dict(s), CW.Thresholds(cp=cp))
    except Exception:                       # noqa: BLE001 — not pushable: no watts on the watch
        return False
    flat = []
    for st in steps:
        flat.extend(getattr(st, "steps", None) or [st])
    return any(getattr(x, "intensity", None) and x.intensity[0] == "power" for x in flat)


def rescale_sessions(stored: list[dict], old: float, new: float, today: str) -> tuple[list[dict], list[dict]]:
    """CP old -> new: the upcoming active sessions' watt numbers (target /
    detail) recomputed from % CP. Returns (sessions, items) — one item per
    session whose text or COROS power steps change (the change log rows).
    SP-473: each row is rescaled from its own cp_basis (the CP its watts were written with:
    the page's reconcile, a move or an add may have written it with `new` already); `old`
    (plan.auto.state.cp) only for a row that has none. Every row comes out with cp_basis `new`."""
    out, items = [], []
    for s in stored:
        if s["state"] != "active" or s["kind"] == NOTICE_KIND or (s.get("day") or "") < today:
            out.append(s)
            continue
        o = _f(s.get("cp_basis")) or old
        if abs(o - new) < 0.5:
            o = new                          # written with the new CP: nothing to rescale
        t2, d2 = rescale_watts(s.get("target"), o, new), rescale_watts(s.get("detail"), o, new)
        x = {**s, "target": t2 or "", "detail": d2 or "", "cp_basis": new}
        if s.get("steps"):
            # a structure saved in the editor (engine/workout_steps.py): % CP / zone steps follow
            # the new CP by themselves; the absolute watt overrides are rescaled like the text
            from backend.engine import workout_steps as WS
            x["steps"] = WS.rescale_abs_power(s["steps"], o, new) if o != new else s["steps"]
        if t2 != s.get("target") or d2 != s.get("detail") or x.get("steps") is not s.get("steps") or \
                _has_power(x, new):
            before = {k: s.get(k) for k in ("target", "detail") if s.get(k) != x.get(k)}
            items.append({"action": "changed", "uid": s["uid"], "day": s.get("day"), "kind": s.get("kind"),
                          "title": s.get("title"), "minutes": s.get("minutes"), "tss": s.get("tss"),
                          "reason": f"CP {(old if o == new else o):.0f} → {new:.0f} W：功率目標依 % CP 重算",
                          "rule": "cp",
                          "before": before})
        out.append(x)
    return out, sorted(items, key=lambda i: i.get("day") or "9999")


def cp_summary(old: float, new: float, n: int, pushed: bool) -> str:
    if pushed:
        return _("CP {old:.0f} → {new:.0f} W：未來 {n} 堂課的功率目標已更新並重新推送", old=old, new=new, n=n)
    return _("CP {old:.0f} → {new:.0f} W：未來 {n} 堂課的功率目標已更新，待推送", old=old, new=new, n=n)


HR_ZONE_KEY = "plan.hr_zone_auto"          # SP-493: the 課表心率區間 in effect last seen (check_hr_model)


def hr_of(inp: dict) -> Optional[dict]:
    """The 課表心率區間 in effect of the inputs: {"model", "setting", "reason"} (week_plan thresholds'
    hr_model, hr_profile.plan_hr_zones), or None without one."""
    hrz = (inp.get("thresholds") or {}).get("hr_model")
    if not isinstance(hrz, dict) or not hrz.get("model"):
        return None
    return {"model": hrz["model"], "setting": hrz.get("setting") or hrz.get("requested") or hrz["model"],
            "reason": ((hrz.get("auto") or {}).get("reason") or "")}


def ps_of(inp: dict) -> Optional[str]:
    """SP-950: the power state of the inputs (week_plan thresholds' power_state: power | stale | none)."""
    ps = (inp.get("thresholds") or {}).get("power_state")
    return ps.get("state") if isinstance(ps, dict) else None


POWER_STATE_RULE = "power_state"


def ps_summary(old: str, new: str, n: int, pushed: bool) -> str:
    """The change-log row of a power-state switch (SP-950: the equipment changed, or the CP went stale /
    fresh): the sessions on the watch from today on re-sent with the new targets."""
    from backend.engine import power_state as PST
    tail = _("課表目標已更新") if not n else \
        _("已推到手錶的 {n} 堂課已重新推送", n=n) if pushed else _("已推到手錶的 {n} 堂課待重新推送", n=n)
    return _("功率狀態：{a} → {b}：{tail}", a=_(PST.LABEL.get(old, old)), b=_(PST.LABEL.get(new, new)), tail=tail)


def pz_of(inp: dict) -> Optional[str]:
    """The 課表功率區間 in effect of the inputs (week_plan thresholds' power_model.system, SP-363)."""
    pm = (inp.get("thresholds") or {}).get("power_model")
    return pm.get("system") if isinstance(pm, dict) else None


def hr_name(model: Optional[str]) -> str:
    from backend.engine import hr_profile as HP
    names = {"lthr": _("乳酸閾值"), "hrr": _("儲備心率"), "hrmax": _("最大心率")}
    return names.get(model or "", _(HP.MODEL_SHORT.get(model, str(model))))


def hr_summary(old: str, new: str, reason: str, n: int, pushed: bool) -> str:
    """The change-log row of a switch the 自動 課表心率區間 made (SP-493)."""
    # one msgid with fields (SP-909: a stored line is read back to show it in another language)
    tail = _("課表的心率目標已更新") if not n else \
        _("已推到手錶的 {n} 堂課已重新推送", n=n) if pushed else _("已推到手錶的 {n} 堂課待重新推送", n=n)
    if reason:
        return _("課表心率區間（自動）：{a} → {b}（{why}）：{tail}", a=hr_name(old), b=hr_name(new), why=reason, tail=tail)
    return _("課表心率區間（自動）：{a} → {b}：{tail}", a=hr_name(old), b=hr_name(new), tail=tail)


async def check_hr_model(db, inp: dict) -> Optional[dict]:
    """SP-493: the 課表心率區間 in effect (hr_of) against the one last seen (plan.hr_zone_auto). The first
    time: recorded, nothing said. A switch 自動 made by itself (the setting auto before and now): recorded
    as {model, setting, since, from, reason, auto: true} — the suggestion box tells it once
    (suggestions.hr_switch_rows), the 門檻變更紀錄 gets a row — and the cp_change-like run starts (it
    re-sends the sessions already on the watch; plan.auto.enabled off: they show 要重推 on the 課表 by
    their fingerprint). A model the user picked: recorded quietly (put_hr_profile logged it). Returns the
    new record when it switched, else None. Never raises (the page must load)."""
    from backend.settings.repository import SettingsRepository
    try:
        eff = hr_of(inp)
        if eff is None or inp.get("stale"):
            return None
        repo = SettingsRepository(db)
        rec = await repo.get(HR_ZONE_KEY)
        today = inp.get("today") or dt.date.today().isoformat()
        base = {"model": eff["model"], "setting": eff["setting"], "since": today, "reason": eff["reason"]}
        if not isinstance(rec, dict) or not rec.get("model"):
            await repo.set(HR_ZONE_KEY, base)
            await db.commit()
            return None
        if rec["model"] == eff["model"]:
            if rec.get("setting") != eff["setting"]:
                await repo.set(HR_ZONE_KEY, {**rec, "setting": eff["setting"]})
                await db.commit()
            return None
        auto = eff["setting"] == "auto" and rec.get("setting") == "auto"
        new = {**base, "from": rec["model"], **({"auto": True} if auto else {})}
        await repo.set(HR_ZONE_KEY, new)
        if auto:
            from backend.engine import threshold_history as TH
            hist = TH.model_history_add(await repo.get(TH.MODEL_HISTORY_KEY), dt.date.fromisoformat(today[:10]),
                                        rec["model"], eff["model"], eff["reason"])
            if hist is not None:
                await repo.set(TH.MODEL_HISTORY_KEY, hist)
        await db.commit()
        if auto and (await settings(db))["enabled"] and not busy():
            after_hr_model()
        return new if auto else None
    except Exception:                       # noqa: BLE001 — never fail the page over it
        log.warning("plan: HR zone check failed", exc_info=True)
        return None


def stamp(inp: dict) -> str:
    acts = inp.get("activities") or []
    key = [inp.get("today"), len(acts), sorted(str(a.get("index")) for a in acts),
           inp.get("last_activity")]
    if inp.get("rpe_stamp"):
        # this week's self-ratings (SP-231): one read after the activity's import is a change too
        key.append(inp["rpe_stamp"])
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()[:24]


def notice_day(stored: list[dict], acts: list[dict], today: str) -> str:
    """Today if nothing was done today yet, else the next day with an active session (else tomorrow)."""
    if not any(a.get("date") == today for a in acts):
        return today
    nxt = sorted(s["day"] for s in stored if s["state"] == "active" and s.get("day") and s["day"] > today
                 and s["kind"] not in ("strength", "heat_passive", NOTICE_KIND))
    return nxt[0] if nxt else (dt.date.fromisoformat(today) + dt.timedelta(days=1)).isoformat()


def notice_session(day: str, items: list[dict], big: list[dict]) -> dict:
    from backend.engine import reconcile as R
    fw = forward(items, day) or [i for i in items if i["action"] == "dropped"]
    lines = [f"{_md(i['day'])} {i['title']}：{i['reason'] or i['action']}" for i in fw[:3]]
    detail = "；".join([b["text"] for b in big] + lines + ["到總覽頁按同意／拒絕"])
    return {"uid": R.new_uid(), "week_start": R.monday_of(day), "gen_key": None, "day": day, "kind": NOTICE_KIND,
            "title": "⚠ 課表待確認", "minutes": 1, "target": "", "detail": detail[:200], "source": "plan_auto",
            "tss": 0.0, "origin": "custom", "edited": False, "provisional": False, "state": "active",
            "done_by": None, "note": None, "terrain": None, "distance_km": None, "climb_m": None, "protocol": None}


def history_only(stored: list[dict], new: list[dict]) -> list[dict]:
    """The stored plan with only the done / missed / note part of `new` (a held run)."""
    nb = {s["uid"]: s for s in new}
    out = []
    for s in stored:
        n = nb.get(s["uid"])
        if n is not None and n["state"] in ("done", "missed") and (n["state"] != s["state"] or n.get("note") != s.get("note")):
            out.append(n)
        else:
            out.append(s)
    have = {s["uid"] for s in stored}
    out += [s for s in new if s["uid"] not in have and s["state"] == "done"]
    return out


# ---------------------------------------------------------------------------
# storage helpers
# ---------------------------------------------------------------------------

async def settings(db) -> dict:
    from backend.settings.repository import AUTO_KEYS, SettingsRepository
    repo = SettingsRepository(db)
    out = {k.split(".")[-1]: await repo.get(k) for k in AUTO_KEYS}
    out["state"] = await repo.get("plan.auto.state") or {}
    # 推課表到手錶 only when the push provider (sync/workout_targets, plan.push.provider)
    # is connected (generalize-athlete S4): push and notify None = auto -> on /
    # "watch" when connected, off / "overview" without. Today only COROS can be
    # connected; the other providers are stubs.
    from backend.sync import runner
    from backend.sync import workout_targets as WT
    prov = await WT.active(db, current_athlete_id())
    connected = prov.enabled and prov.id == "coros" and await runner.logged_in(db, "coros", current_athlete_id())
    out["coros_logged_in"] = connected            # the auto-plan panel's flag (name kept)
    out["push_provider"] = prov.id
    if out["push"] is None:
        out["push"] = connected
    if out["notify"] is None:
        out["notify"] = "watch" if connected else "overview"
    return out


def hold_mode(cfg: dict) -> str:
    """What waits for the user: "all" (a big change holds the whole run), "risky" (SP-2858: only the
    sessions a risky change is about, engine/plan_risk.py), "off" (nothing)."""
    if not cfg.get("confirm_big"):
        return "off"
    return "risky" if cfg.get("confirm_risky") else "all"


async def _set_state(db, state: dict) -> None:
    from backend.settings.repository import SettingsRepository
    await SettingsRepository(db).set("plan.auto.state", state)
    await db.commit()


async def forget_stamp(db) -> None:
    """The next run looks at the plan again although no new activity came in."""
    state = dict((await settings(db))["state"] or {})
    state.pop("stamp", None)
    await _set_state(db, state)


_PUSHING: set = set()      # change-log row ids whose push runs in this process now (_push_after)


def entry_dict(r: PlanChangeLog) -> dict:
    j = lambda x, d: json.loads(x) if x else d
    push = j(r.push_json, None)
    if isinstance(push, dict) and push.get("status") == "pushing" and r.id not in _PUSHING:
        # its push is not running (a crash / restart mid-push, review M2): say so, not 「推送中」 forever
        push = {**push, "status": "interrupted"}
    return {"id": r.id, "uid": r.uid, "at": r.created_at.isoformat() + "Z" if r.created_at else None,
            "trigger": r.trigger, "status": r.status, "summary": r.summary, "items": j(r.items_json, []),
            "big": j(r.big_json, None),
            "push": push, "notice_uid": r.notice_uid, "ref_id": r.ref_id,
            "can_undo": r.status == "applied" and bool(j(r.before_json, []) or j(r.after_json, []))}


def _cols(kw: dict) -> dict:
    """The row's columns: items / before / after / big / push as JSON."""
    return {(f"{k}_json" if k in ("items", "before", "after", "big", "push") else k):
            (json.dumps(v, ensure_ascii=False, default=str) if k in ("items", "before", "after", "big", "push")
             and v is not None else v) for k, v in kw.items()}


def _set_entry(r: PlanChangeLog, **kw) -> None:
    for k, v in _cols(kw).items():
        setattr(r, k, v)


async def _add_entry(db, **kw) -> PlanChangeLog:
    r = PlanChangeLog(athlete_id=current_athlete_id(), created_at=dt.datetime.utcnow(), **_cols(kw))
    db.add(r)
    await db.commit()
    return r


async def entries(db, limit: int = 10) -> list[dict]:
    res = await db.execute(select(PlanChangeLog).order_by(PlanChangeLog.id.desc()).limit(limit))
    return [entry_dict(r) for r in res.scalars().all()]


async def pending(db) -> Optional[PlanChangeLog]:
    res = await db.execute(select(PlanChangeLog).where(PlanChangeLog.status == "pending")
                           .order_by(PlanChangeLog.id.desc()))
    return res.scalars().first()


async def _remove_notice(db, uid: Optional[str], errors: list, remote: Optional[list] = None) -> None:
    """Take a 課表待確認 workout off the store and the watch (explicitly: an
    automatic stale removal would keep a past-day one). `remote` (SP-362 B3): a list the
    uid goes into instead of calling the watch now — the caller holds the writer lock and
    removes it after (_remove_remote, under the push lock)."""
    if not uid:
        return
    res = await db.execute(select(PlanSession).where(PlanSession.uid == uid))
    r = res.scalar_one_or_none()
    if r is not None:
        await db.delete(r)
        await db.commit()
    if remote is not None:
        remote.append(uid)
        return
    await _remove_remote(db, [uid], errors)


async def _remove_remote(db, uids: list, errors: list) -> list:
    """The watch half of _remove_notice. Returns the uids that are off the watch now (removed,
    or nothing was there); a failed one stays pending (plan.auto.state remote)."""
    from backend.sync import workout_targets as WT
    done = []
    for uid in uids:
        try:
            prov = await WT.active(db)
            rows = await prov.rows_by_key(db, [uid])
            if rows:
                res = await prov.remove_keys(db, [uid])
                if any((x or {}).get("status") == "failed" for x in res or []):
                    raise RuntimeError(f"{uid} not removed")      # kept pending, reported below
            done.append(uid)
        except Exception as e:              # noqa: BLE001 — logged, never fatal
            errors.append(_("移除課表待確認失敗：{err}", err=f"{type(e).__name__}: {e}")[:300])
    return done


REMOTE_KEEP = 20            # 課表待確認 copies still to take off the watch, at most (plan.auto.state remote)


def _pending_remote(state: dict, new: list) -> list:
    """state["remote"] + `new`: the removals the next push phase must do (kept in the state
    under the writer lock, so a push interrupted before them still does them next time)."""
    out = list(dict.fromkeys([*(state.get("remote") or []), *new]))[-REMOTE_KEEP:]
    if out:
        state["remote"] = out
    else:
        state.pop("remote", None)
    return out


async def _forget_remote(db, done: list) -> None:
    """Drop the removals that are done from plan.auto.state (briefly under the writer lock: the
    runs write the state there; never while holding the push lock)."""
    from backend.api import plan_sessions as API
    from backend.settings.repository import SettingsRepository
    if not done:
        return
    async with API._wlock():
        state = dict(await SettingsRepository(db).get("plan.auto.state") or {})
        left = [u for u in state.get("remote") or [] if u not in done]
        if left == (state.get("remote") or []):
            return
        if left:
            state["remote"] = left
        else:
            state.pop("remote", None)
        await _set_state(db, state)


async def _resolve_pending(db, status: str, errors: list, remote: Optional[list] = None) -> Optional[PlanChangeLog]:
    p = await pending(db)
    if p is not None:
        p.status = status
        await db.commit()
        await _remove_notice(db, p.notice_uid, errors, remote)
    return p


async def _stale_notices(db, today: str, keep: Optional[str], errors: list, remote: Optional[list] = None) -> None:
    res = await db.execute(select(PlanSession).where(PlanSession.kind == NOTICE_KIND))
    for r in res.scalars().all():
        if r.uid != keep and (r.day or "") < today:
            await _remove_notice(db, r.uid, errors, remote)


async def _set_push(db, entry_id: int, push: dict) -> None:
    """Fill in a change-log row's push result once the push (outside the writer lock) is done."""
    r = await db.get(PlanChangeLog, entry_id)
    if r is not None:
        r.push_json = json.dumps(push, ensure_ascii=False, default=str)
        await db.commit()


# ---------------------------------------------------------------------------
# push
# ---------------------------------------------------------------------------

async def push_window(db, new: list[dict], inp: dict, today: str, days: int,
                      extra_uids: Optional[set] = None, only: Optional[set] = None,
                      window: bool = True) -> dict:
    """Push the active sessions in [today, today + days − 1] (later ones stay in
    the app); remove pushed sessions that left the plan / were missed. Nothing
    is sent when every session in the window is already up to date. Errors are
    returned, never raised. `extra_uids`: sessions after the window that are
    on the watch already and must be re-sent too (a CP change: their watts).
    A session whose copy on the watch sits in the window but which moved out of it
    is re-sent on its new day, so the old copy comes off (SP-358).
    `only` (the user's own change, api/plan_sessions._sync_watch): just these sessions —
    the ones in the window, and the ones already on the watch wherever they are now; the
    stale / blocked / missed clean-up is limited to them too (other copies wait for the run);
    `window` False (自動推送 off): only the copies already on the watch."""
    from backend.api import plan_sessions as API
    from backend.engine import plan_store as PS
    from backend.sync import workout_targets as WT
    end = (dt.date.fromisoformat(today) + dt.timedelta(days=max(1, days) - 1)).isoformat()
    try:
        prov = await WT.active(db)              # setting plan.push.provider (default COROS)
        rows = await prov.all_rows(db)
        bl = PS.blocked_map(inp)
        live = {s["uid"] for s in new if s["state"] in ("active", "done", "missed")}
        stale = [k for k, r in rows.items() if k not in live and (r.day is None or r.day >= today)]
        stale += [s["uid"] for s in API._on_blocked(new, bl, today) if s["uid"] in rows]
        missed = [s["uid"] for s in new if PS.off_watch(s) and s["uid"] in rows]
        if only is not None:
            # the user's own change syncs only what it touched (owner, SP-358 review): other stale /
            # missed copies are left to the automatic run and the manual push
            stale = [k for k in stale if k in only]
            missed = [k for k in missed if k in only]
        todo = [s for s in API._in_range(new, today, end, bl) if s["kind"] != NOTICE_KIND
                and window and (only is None or s["uid"] in only)]
        extra = set(extra_uids or ())
        extra |= set(only) if only is not None else API.copies_in(rows, today, end)
        have = {s["uid"] for s in todo}
        todo += [s for s in API.on_watch(new, rows, today, bl)
                 if s["uid"] in extra and s["uid"] not in have and s["kind"] != NOTICE_KIND]
        th = inp.get("thresholds") or {}
        need = [s for s in todo if prov.status_of(PS.push_dict(s, th=th), th, rows.get(s["uid"]), today)["status"]
                in ("not_pushed", "outdated", "failed")]
        if not need and not stale and not missed:
            return {"status": "unchanged", "start": today, "end": end, "sent": 0, "removed": 0}
        res = await prov.push_sessions(db, [PS.push_dict(s, th=th) for s in todo], th, today,
                                       stale_keys=stale, missed_keys=missed)
        sent = sum(1 for x in res.get("sessions") or [] if x.get("changed"))
        # a copy that didn't come off the watch is a failure too (SP-358: it used to count as nothing)
        every = (res.get("sessions") or []) + (res.get("removed") or [])
        failed = [x for x in every if x.get("status") == "failed"]
        out = {"status": "partial" if failed else "ok", "start": today, "end": end, "sent": sent,
               "removed": sum(1 for x in res.get("removed") or [] if x.get("status") == "removed"),
               "error": "；".join(str(x.get("error")) for x in failed)[:500] or None}
        # COROS accepted a calendar delete but still listed the entry (coros_workouts._remove_remote):
        # a reminder to check in the COROS app, not a failure
        check = sorted({x["check_day"] for x in every if x.get("check_day")})
        return {**out, "check_days": check} if check else out
    except Exception as e:                  # noqa: BLE001 — the push never breaks the run / the sync
        log.warning("auto plan push failed: %s", type(e).__name__)
        try:
            await db.rollback()
        except Exception:                   # noqa: BLE001
            pass
        return {"status": "failed", "start": today, "end": end, "error": f"{type(e).__name__}: {e}"[:500]}


async def _push_notice(db, s: dict, inp: dict, today: str) -> dict:
    from backend.engine import plan_store as PS
    from backend.sync import workout_targets as WT
    try:
        prov = await WT.active(db)
        res = await prov.push_sessions(db, [PS.push_dict(s, th=inp.get("thresholds"))], inp.get("thresholds") or {}, today)
        st = (res.get("sessions") or [{}])[0]
        return {"status": "ok" if st.get("status") in ("pushed", "updated") else "failed",
                "error": st.get("error"), "notice": True}
    except Exception as e:                  # noqa: BLE001
        try:
            await db.rollback()
        except Exception:                   # noqa: BLE001
            pass
        return {"status": "failed", "error": f"{type(e).__name__}: {e}"[:500], "notice": True}


# ---------------------------------------------------------------------------
# the run
# ---------------------------------------------------------------------------

def _without(ss: list[dict], uids: set) -> list[dict]:
    return [s for s in ss if s["uid"] not in uids]


def _affected(stored: list[dict], new: list[dict], items: list[dict]) -> tuple[list[dict], list[dict]]:
    uids = {i["uid"] for i in items if i.get("uid") and i["action"] in ("added", "removed", "changed")}
    return ([s for s in stored if s["uid"] in uids], [s for s in new if s["uid"] in uids])


def reentry_weeks(inp: dict) -> set:
    """Week starts in a 停訓後恢復期 (mode reentry) plus the week after it ends."""
    from backend.engine.reconcile import monday_of
    out = {w.get("start") for w in inp.get("weeks") or [] if w.get("mode") == "reentry"}
    rp = (inp.get("cur") or {}).get("reentry")
    if (inp.get("cur") or {}).get("mode") == "reentry":
        out.add(((inp.get("cur") or {}).get("week") or {}).get("start"))
    if rp and rp.get("end"):
        out.add(monday_of(rp["end"]))
        out.add(monday_of((dt.date.fromisoformat(rp["end"]) + dt.timedelta(days=7)).isoformat()))
    return {x for x in out if x}


def state_changes(inp: dict, state: dict) -> list[str]:
    """Log lines for a Zone 3 gate change (SP-31), a Zone 5 state change and a new re-entry
    block (plan rules, not sessions); updates `state` in place (keys z3, z5, z5_track, reentry)."""
    out = []
    cur = inp.get("cur") or {}
    z3 = (cur.get("quality_gate") or {}).get("z3") or {}
    z3key = f"{bool(z3.get('open'))}|{z3.get('path')}" if z3 else None
    if z3 and z3key != state.get("z3"):
        if state.get("z3") is not None or z3.get("open"):
            # the first record of a closed gate says nothing new; opening (or closing again) is logged
            out.append(z3.get("text") or (_("Zone 3：已解鎖") if z3.get("open") else _("Zone 3：未解鎖")))
        state["z3"] = z3key
    z5 = (cur.get("quality_gate") or {}).get("z5") or {}
    key = f"{z5.get('state')}|{z5.get('since')}|{z5.get('path')}" if z5 else None
    if z5 and key != state.get("z5"):
        old = (state.get("z5") or "").split("|")[0]
        from backend.engine.base_check import STATE_LABEL
        out.append(f"Zone 5：{STATE_LABEL.get(old, '—') if old else '—'} → {z5.get('text') or z5.get('label')}")
        state["z5"] = key
    # the Zone 5 track itself (SP-39, quality_gate.z5_track: measured AeT + the soft 「3 區先」):
    # unlocking and re-locking are logged; the first record of a closed track says nothing new
    zt = (cur.get("quality_gate") or {}).get("z5_gate") or {}
    if zt:
        tkey = "open" if zt.get("open") else "closed"
        if tkey != state.get("z5_track") and (state.get("z5_track") is not None or zt.get("open")):
            out.append(zt.get("text") if zt.get("open") else
                       _("Zone 5：重新上鎖（{reason}）", reason=zt.get("reason") or "") if state.get("z5_track") == "open"
                       else zt.get("text") or _("Zone 5：未解鎖"))
        state["z5_track"] = tkey
    rp = cur.get("reentry")
    rkey = f"{rp['return']}|{rp['days']}" if rp else None
    if rp and rkey != state.get("reentry"):
        out.append(_("恢復期：{text}（不排課日期，事前排好）", text=rp["text"]) if rp.get("planned") else
                   _("恢復期：{text}（從活動資料偵測）", text=rp["text"]))
        state["reentry"] = rkey
    return out


async def _log_states(db, inp: dict, state: dict, trigger: str) -> None:
    for line in state_changes(inp, state):
        await _add_entry(db, trigger=trigger, status="applied", summary=line, items=[], push=None)


def _f(v) -> Optional[float]:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


async def _log_cp(db, old: float, new: float, items: list[dict], cfg: dict, out: dict, trigger: str,
                  th: dict, today: str) -> dict:
    """The change-log row of a CP change: 「CP 220 → 226 W：未來 N 堂課的功率目標已更新
    並重新推送」, or 「…，待推送」 when plan.auto.push is off (or the run is held / the
    push failed). Per session: 已重新推送 / 待推送 (on the watch with old watts) /
    只在 app (not on the watch yet: it is sent when it enters the push window)."""
    from backend.engine import plan_store as PS
    from backend.sync import workout_targets as WT
    cur = {s["uid"]: s for s in await PS.load(db)}
    prov = WT.get(WT.DEFAULT)
    try:
        prov = await WT.active(db)
        rows = await prov.all_rows(db)
    except Exception:                       # noqa: BLE001
        rows = {}
    marked = []
    for i in items:
        s = cur.get(i["uid"])
        if i["uid"] in rows and s is not None:
            st = prov.status_of(PS.push_dict(s, th=th), th, rows[i["uid"]], today)["status"]
            label = PUSHED if st == "pushed" else TO_PUSH
        else:
            label = APP_ONLY
        marked.append({**i, "push": label})
    pending_n = sum(1 for i in marked if i["push"] == TO_PUSH)
    pushed = bool(cfg.get("push")) and out.get("status") in ("applied", "noop") and not pending_n \
        and (out.get("push") or {}).get("status") != "failed"
    push = out.get("push") if cfg.get("push") else {"status": "off"}
    await _add_entry(db, trigger="cp_change" if trigger.startswith("cp_change") else f"cp_change:{trigger}"[:40],
                     status="applied",
                     summary=cp_summary(old, new, len(marked), pushed), items=marked,
                     push={**(push or {"status": "held"}), "pending": pending_n})
    return {"old": old, "new": new, "n": len(marked), "pushed": pushed, "pending": pending_n,
            "status": PUSHED if pushed else TO_PUSH}


async def _log_hr(db, old: str, new: str, reason: str, uids: set, cfg: dict, out: dict, th: dict,
                  today: str) -> dict:
    """SP-493: the change-log row of a switch the 自動 課表心率區間 made — the sessions on the watch from
    today on, each 已重新推送 / 待推送 (as _log_cp)."""
    from backend.engine import plan_store as PS
    from backend.sync import workout_targets as WT
    cur = {s["uid"]: s for s in await PS.load(db)}
    prov = WT.get(WT.DEFAULT)
    try:
        prov = await WT.active(db)
        rows = await prov.all_rows(db)
    except Exception:                       # noqa: BLE001
        rows = {}
    marked = []
    for uid in sorted(uids):
        s = cur.get(uid)
        if uid not in rows or s is None or s.get("state") != "active" or (s.get("day") or "") < today:
            continue
        st = prov.status_of(PS.push_dict(s, th=th), th, rows[uid], today)["status"]
        marked.append({"uid": uid, "action": "changed", "day": s.get("day"), "title": s.get("title"),
                       "reason": _("心率目標換成新的區間"), "push": PUSHED if st == "pushed" else TO_PUSH})
    pending_n = sum(1 for i in marked if i["push"] == TO_PUSH)
    pushed = bool(cfg.get("push")) and not pending_n and (out.get("push") or {}).get("status") != "failed"
    push = out.get("push") if cfg.get("push") else {"status": "off"}
    await _add_entry(db, trigger="hr_model", status="applied", summary=hr_summary(old, new, reason, len(marked), pushed),
                     items=marked, push={**(push or {"status": "held"}), "pending": pending_n})
    return {"old": old, "new": new, "n": len(marked), "pushed": pushed, "pending": pending_n}


async def _log_ps(db, old: Optional[str], new: str, uids: set, cfg: dict, out: dict, th: dict,
                  today: str) -> dict:
    """SP-950: the change-log row of a power-state switch — the sessions on the watch from today on,
    each 已重新推送 / 待推送 (as _log_hr)."""
    from backend.engine import plan_store as PS
    from backend.sync import workout_targets as WT
    cur = {s["uid"]: s for s in await PS.load(db)}
    prov = WT.get(WT.DEFAULT)
    try:
        prov = await WT.active(db)
        rows = await prov.all_rows(db)
    except Exception:                       # noqa: BLE001
        rows = {}
    marked = []
    for uid in sorted(uids):
        s = cur.get(uid)
        if uid not in rows or s is None or s.get("state") != "active" or (s.get("day") or "") < today:
            continue
        st = prov.status_of(PS.push_dict(s, th=th), th, rows[uid], today)["status"]
        marked.append({"uid": uid, "action": "changed", "day": s.get("day"), "title": s.get("title"),
                       "reason": _("課表目標照新的功率狀態"), "push": PUSHED if st == "pushed" else TO_PUSH})
    pending_n = sum(1 for i in marked if i["push"] == TO_PUSH)
    pushed = bool(cfg.get("push")) and not pending_n and (out.get("push") or {}).get("status") != "failed"
    push = out.get("push") if cfg.get("push") else {"status": "off"}
    await _add_entry(db, trigger="power_state", status="applied", summary=ps_summary(old, new, len(marked), pushed),
                     items=marked, push={**(push or {"status": "held"}), "pending": pending_n})
    return {"old": old, "new": new, "n": len(marked), "pushed": pushed, "pending": pending_n}


RUN_TRIES = 3               # inputs out of date inside the lock: recompute outside twice, then inside


async def _inputs_changed(inp: dict) -> bool:
    """The inputs' key (api/plan_sessions._build_inputs `inputs_key`) differs from the key the
    stored-plan inputs have now: a 不排課日期 / 課表偏好 / B2B saved, or newer data, while they
    were computed outside the writer lock (review H1). Inputs without a key (tests replace the
    computation) are taken as current."""
    from backend.api import plan_sessions as API
    from starlette.concurrency import run_in_threadpool
    key = inp.get("inputs_key")
    if key is None:
        return False
    return await run_in_threadpool(API.inputs_key_now) != key


async def run(db, trigger: str = "sync", force: bool = False, approve_id: Optional[int] = None) -> dict:
    """One automatic run (see the module doc). `force`: ignore the data stamp
    and the big-change hold (approve, the page's 立即重算).

    SP-362 B3: the inputs are computed before the writer lock (3–4 s cold on the NAS, as GET
    /sessions does); the writer lock (api/plan_sessions._wlock) covers reconcile, save, the
    change-log row and the run's state only; the watch (COROS, 20–30 s on the NAS) follows under
    the push lock (_plock) from the stored plan as it is then (_push_after). The page's GET and
    the user's edits no longer wait for COROS; an edit saved meanwhile wins (see _plock).
    Review H1: inside the lock the inputs' key is checked again — a settings edit (不排課日期,
    課表偏好, an accepted B2B) or newer data since they were computed would otherwise be reverted
    / overtaken by an older generation. Changed: the lock is released, the inputs recomputed
    outside, and the run tries again (RUN_TRIES); the last try computes them inside the lock,
    as before B3."""
    from backend.api import plan_sessions as API
    if not force and not (await settings(db))["enabled"]:
        return {"status": "disabled"}
    inp = await API._inputs(db)
    if await _history_pending(trigger):
        return {"status": "history_pending"}
    out, job = None, None
    for attempt in range(RUN_TRIES):
        async with API._wlock():
            if await _inputs_changed(inp):
                if attempt == RUN_TRIES - 1:
                    inp = await API._inputs(db)
                    out, job = await _run(db, trigger, force, approve_id, inp)
            else:
                out, job = await _run(db, trigger, force, approve_id, inp)
        if out is not None:
            break
        log.info("auto plan run: inputs changed while computing, again (%s)", trigger)
        inp = await API._inputs(db)
    if job is None:
        return out
    return await _push_after(db, job, out)


async def _run(db, trigger: str, force: bool, approve_id: Optional[int], inp: dict) -> tuple[dict, Optional[dict]]:
    """The part under the writer lock: (result, job) — `job` is what _push_after sends to the
    watch and logs once the lock is released (None: nothing)."""
    from backend.api import plan_sessions as API
    from backend.engine import plan_store as PS
    cfg = await settings(db)
    if not cfg["enabled"] and not force:
        return {"status": "disabled"}, None
    today = API._today(inp)
    state = dict(cfg["state"] or {})
    stp = stamp(inp)
    # a new CP in effect (a test applied, a plan row edited): the power targets are
    # % CP, but COROS running workouts take absolute watts — recompute and re-push
    cp_new, cp_old = cp_of(inp), _f(state.get("cp"))
    cp_changed = bool(cp_new and cp_old and round(cp_new) != round(cp_old))
    # SP-493: the 課表心率區間 in effect switched by the 自動 setting — re-plan, re-send what is on the watch
    hr = hr_of(inp)
    hr_new, hr_old = (hr or {}).get("model"), state.get("hr_model")
    hr_changed = bool(hr_new and hr_old and hr_new != hr_old and (hr or {}).get("setting") == "auto")
    # SP-363: the 課表功率區間 switched (設定) — re-plan like a new CP: the regenerated sessions take the
    # new set, the pushed ones go out of date by fingerprint and are re-pushed (push_window)
    pz_new, pz_old = pz_of(inp), state.get("power_zone")
    pz_changed = bool(pz_new and pz_old and pz_new != pz_old)
    # SP-950: the power state (① power / ② stale / ③ none) switched — the equipment changed (put_profile's
    # run, trigger power_source: also without a baseline) or the CP went stale / fresh: re-plan, re-send
    ps_new, ps_old = ps_of(inp), state.get("power_state")
    ps_changed = bool(ps_new and ps_new != ps_old and (ps_old or trigger == "power_source"))
    if not force and state.get("stamp") == stp and not cp_changed and not hr_changed and not pz_changed \
            and not ps_changed:
        if (cp_new and cp_old is None) or (hr_new and hr_old != hr_new) or (pz_new and pz_old is None) \
                or (ps_new and ps_old is None):
            # the baselines, no event (a model the user picked: put_hr_profile's run re-plans it)
            await _set_state(db, {**state, **({"cp": cp_new} if cp_new else {}),
                                  **({"hr_model": hr_new} if hr_new else {}),
                                  **({"power_zone": pz_new} if pz_new else {}),
                                  **({"power_state": ps_new} if ps_new else {})})
        out = {"status": "noop", "reason": _("沒有新的活動")}
        if state.get("remote"):
            # 課表待確認 copies an interrupted push left on the watch (review M2): off now
            return out, {"remote_only": True, "remote": list(state["remote"]), "errors": [], "entry": None}
        return out, None
    errors: list = []
    remote: list = []              # 課表待確認 copies to take off the watch after the lock
    p = await pending(db)
    if approve_id is not None and (p is None or p.id != approve_id):
        # SP-377: a second approve that passed approve()'s check before the first one took the lock
        r = await db.get(PlanChangeLog, approve_id)
        if r is not None and r.status == "approved":
            return {"status": "already_approved", "id": approve_id}, None
        raise ValueError(_("找不到待確認的提案"))
    await _stale_notices(db, today, p.notice_uid if p is not None else None, errors, remote)
    stored = await PS.load(db)
    cp_items: list = []
    if cp_changed:
        # the stored plan first, so the regenerated / held plan and the diff start from it
        stored, cp_items = rescale_sessions(stored, cp_old, cp_new, today)
    adj: list = []
    new, changes = PS.reconcile_with_adapt(stored, inp, adjustments=adj)
    items = diff(stored, new, changes, adj)
    if pz_changed:
        mark_power_zone(items, pz_old, pz_new)    # SP-363: the targets changed because the set did
    if state.get("structure_v") != STRUCTURE_V:
        mark_structure(items)               # SP-437: the first run on the structure rule
    days = int(cfg["push_days"] or 7)
    wend = (dt.date.fromisoformat(today) + dt.timedelta(days=days - 1)).isoformat()
    phase = phase_token(inp.get("phase"))
    big = classify(stored, new, items, today, wend, phase, state.get("phase"), inp.get("days_to_next_a"),
                   reentry_weeks(inp))
    await _log_states(db, inp, state, trigger)
    fw = forward(items, today) + [i for i in items if i["action"] == "dropped"]
    fp = fingerprint(fw) if fw else None
    out: dict = {"status": "noop", "items": items}
    risky = hold_mode(cfg) == "risky"
    held = bool(big and cfg["confirm_big"] and not force and not risky)
    hr_uids = {s["uid"] for s in new if s.get("state") == "active" and (s.get("day") or "") >= today} \
        if hr_changed else set()
    if ps_changed:
        mark_power_state(items, ps_old, ps_new)
    ps_uids = {s["uid"] for s in new if s.get("state") == "active" and (s.get("day") or "") >= today} \
        if ps_changed else set()
    job: dict = {"inp": inp, "today": today, "cfg": cfg, "trigger": trigger, "errors": errors, "remote": remote,
                 "held": held, "notice": None, "entry": None, "window": False, "days": days, "items": items,
                 "cp_items": cp_items, "cp": (cp_old, cp_new) if cp_changed else None,
                 "hr": (hr_old, hr_new, (hr or {}).get("reason") or "", hr_uids) if hr_changed else None,
                 "ps": (ps_old, ps_new, ps_uids) if ps_changed else None}

    if held:
        if fp in (state.get("rejected") or []):
            await PS.save(db, history_only(stored, new))
            out = {"status": "rejected_before", "reason": _("與你拒絕過的提案相同，略過")}
        elif p is not None and p.fingerprint == fp:
            await PS.save(db, history_only(stored, new))
            out = {"status": "pending", "id": p.id}
        else:
            old = await _resolve_pending(db, "superseded", errors, remote)
            gone = {old.notice_uid} if old is not None else set()
            await PS.save(db, _without(history_only(stored, new), gone))
            notice = None
            if cfg["notify"] == "watch" and cfg["push"]:
                cur = await PS.load(db)
                notice = notice_session(notice_day(cur, inp.get("activities") or [], today), items, big)
                await PS.save(db, cur + [notice])
            before, after = _affected(stored, new, items)
            # written under the lock: a page load must find the proposal waiting (_ensure); the
            # notice's push result is filled in after the push (_push_after)
            e = await _add_entry(db, trigger=trigger, status="pending", summary=summary(items, held=True),
                                 items=items, before=before, after=after, big=big, fingerprint=fp,
                                 push={"status": "pushing" if notice else "held", "errors": errors or None},
                                 notice_uid=notice["uid"] if notice else None)
            job.update(notice=notice, entry=e.id)
            out = {"status": "pending", "id": e.id}
    elif risky:
        out = await _run_risky(db, job, stored=stored, new=new, p=p, approve=approve_id is not None, state=state,
                               phase=phase, wend=wend)
    else:
        resolved = await _resolve_pending(db, "approved" if approve_id else "superseded", errors, remote) \
            if (p is not None or approve_id) else None
        # no proposal is waiting any more: no 課表待確認 stays in the plan
        # (one still on the watch is removed by the push: it left the plan)
        new = [s for s in new if s["kind"] != NOTICE_KIND]
        await PS.save(db, new)
        ref = resolved.id if resolved is not None and approve_id else None
        if items:
            before, after = _affected(stored, new, items)
            e = await _add_entry(db, trigger=trigger, status="applied", summary=summary(items),
                                 items=items, before=before, after=after, big=big or None, fingerprint=fp,
                                 push={"status": "pushing" if cfg["push"] else "off"}, ref_id=ref)
            job["entry"] = e.id
            out = {"status": "applied", "id": e.id}
        job.update(window=bool(cfg["push"]), big=big, fp=fp, ref=ref)
    if cp_new:
        state["cp"] = cp_new
    if hr_new:
        state["hr_model"] = hr_new
    if pz_new:
        state["power_zone"] = pz_new
    if ps_new:
        state["power_state"] = ps_new
    state["stamp"] = stp
    if not held:
        # the phase baseline moves only once a plan is applied: a held phase
        # change must stay held on the next sync
        state["phase"] = phase
        state["structure_v"] = STRUCTURE_V          # SP-437: converted (mark_structure)
        if inp.get("horizon_end"):
            state["horizon"] = inp["horizon_end"]   # SP-2858: how far the stored plan goes (plan_risk._weeks)
    # the watch removals of this run and any an interrupted push left (review M2): kept in the
    # state until done, so a cancel / crash before the push phase never loses them
    job["remote"] = _pending_remote(state, remote)
    await _set_state(db, state)
    # 每週課表存檔 (engine/plan_history.py, SP-71): a sync alone, with no page opened, still records the week
    from backend.engine import plan_history as PH
    await PH.record_safe(db, inp)
    return out, job


async def _run_risky(db, job: dict, *, stored: list[dict], new: list[dict], p: Optional[PlanChangeLog],
                     approve: bool, state: dict, phase: Optional[str], wend: str) -> dict:
    """plan.auto.confirm_risky (SP-2858): save and log everything but the sessions a risky change is
    about (engine/plan_risk.py); those stay as they are, with a proposal waiting for the user. Two
    rows: `applied` (undo restores it) and `pending` (only the sessions that wait). The same change on
    the next sync keeps its proposal, brought up to date; a refused one stays out without asking
    again; `approve` lets the changes `p` asked about through — a risky one it did not show waits."""
    from backend.engine import plan_risk as RK
    from backend.engine import plan_store as PS
    inp, today, cfg, trigger, items = job["inp"], job["today"], job["cfg"], job["trigger"], job["items"]
    reasons = RK.split(stored, new, items, today, wend, inp.get("days_to_next_a"), reentry_weeks(inp),
                       state.get("horizon"))
    asked = json.loads(p.big_json or "[]") if p is not None else []
    # a proposal from before the switch covered the whole run: approving it applies all of it
    ok = [r for r in reasons if approve and (RK.known(r, asked) or not any(b.get("held") for b in asked))]
    rest = [r for r in reasons if r not in ok]
    refused = RK.keep_refused(state.get("refused") or [], today)
    ask = [r for r in rest if not RK.known(r, refused)]
    held = RK.held_uids(stored, new, items, rest, today,
                        reentry_weeks(inp) | {r["week"] for r in ok if r.get("week")})
    merged = RK.merge(stored, new, held)
    # a run that only finds sessions to keep because of a refused change shows nothing for them
    asked_uids = held if len(ask) == len(rest) else \
        RK.held_uids(stored, new, items, ask, today, reentry_weeks(inp)) & held
    turned = bool(state.get("phase") and phase and state["phase"] != phase)
    done_items = RK.with_why([i for i in items if i.get("uid") not in held], turned)
    wait_items = RK.with_why([i for i in items if i.get("uid") in asked_uids], turned)

    keep = p is not None and not approve and bool(ask) and all(RK.known(r, asked) for r in ask)
    gone: set = set()
    if p is not None and not keep:
        old = await _resolve_pending(db, "approved" if approve else "superseded", job["errors"], job["remote"])
        gone = {s["uid"] for s in merged if s["kind"] == NOTICE_KIND} | ({old.notice_uid} if old else set())
    elif p is None:
        gone = {s["uid"] for s in merged if s["kind"] == NOTICE_KIND}      # nothing waits: no 課表待確認
    merged = _without(merged, gone)
    notice = None
    if ask and not keep and cfg["notify"] == "watch" and cfg["push"]:
        notice = notice_session(notice_day(merged, inp.get("activities") or [], today), wait_items, ask)
        merged = merged + [notice]
    await PS.save(db, merged)

    out: dict = {"status": "noop", "items": items}
    big = classify(stored, merged, done_items, today, wend, phase, state.get("phase"), None, None, weeks=[]) + ok
    if done_items:
        before, after = _affected(stored, merged, done_items)
        line = summary(done_items)
        e = await _add_entry(db, trigger=trigger, status="applied",
                             summary="；".join([RK.phase_text(state["phase"], phase), line]) if turned else line,
                             items=done_items, before=before, after=after, big=big or None,
                             fingerprint=fingerprint(done_items), push={"status": "pushing" if cfg["push"] else "off"},
                             ref_id=p.id if approve and p is not None else None)
        job["entry"] = e.id
        out = {"status": "applied", "id": e.id}
    if ask:
        before, after = _affected(stored, new, wait_items)
        row = {"summary": summary(wait_items, held=True), "items": wait_items, "before": before, "after": after,
               "big": ask, "fingerprint": fingerprint(wait_items)}
        if keep:
            _set_entry(p, **row)
            await db.commit()
            job["ask_id"] = p.id
        else:
            e = await _add_entry(db, trigger=trigger, status="pending", **row, notice_uid=notice["uid"] if notice else None,
                                 push={"status": "pushing" if notice else "held", "errors": job["errors"] or None})
            job.update(ask=e.id, ask_id=e.id, notice=notice)
    if refused or state.get("refused"):
        state["refused"] = refused
    job.update(window=bool(cfg["push"]), big=big, fp=None, items=done_items,
               ref=p.id if approve and p is not None else None)
    return out


async def page_reconcile(db, inp: dict, unless_pending: bool = True) -> Optional[tuple[list[dict], list[dict]]]:
    """The reconcile a page visit / a manual push / an accepted suggestion applies by itself: never a
    change that waits for the user. "all": nothing while a proposal waits (None; `unless_pending`
    False: applied anyway — the manual push). "risky" (SP-2858): applied, but the sessions a risky
    change is about stay as they are; the next run asks. (new sessions, changes) — the caller holds
    the writer lock."""
    from backend.engine import plan_store as PS
    cfg = await settings(db)
    if hold_mode(cfg) != "risky":
        if unless_pending and await pending(db) is not None:
            return None
        return await PS.plan_reconcile(db, inp, apply=True)
    stored = await PS.load(db)
    new, changes, held = risky_plan(stored, inp, cfg)
    await PS.save(db, new)
    return new, [c for c in changes if c.get("uid") not in held]


def risky_plan(stored: list[dict], inp: dict, cfg: dict) -> tuple[list[dict], list[dict], set]:
    """(the stored plan reconciled without its risky changes, the changes, the uids that stay). Pure."""
    from backend.api import plan_sessions as API
    from backend.engine import plan_risk as RK
    from backend.engine import plan_store as PS
    adj: list = []
    new, changes = PS.reconcile_with_adapt(stored, inp, adjustments=adj)
    today = API._today(inp)
    wend = (dt.date.fromisoformat(today) + dt.timedelta(days=int(cfg["push_days"] or 7) - 1)).isoformat()
    items = diff(stored, new, changes, adj)
    re_weeks = reentry_weeks(inp)
    reasons = RK.split(stored, new, items, today, wend, inp.get("days_to_next_a"), re_weeks,
                       (cfg.get("state") or {}).get("horizon"))
    held = RK.held_uids(stored, new, items, reasons, today, re_weeks)
    return RK.merge(stored, new, held), changes, held


async def _push_after(db, job: dict, out: dict) -> dict:
    """The watch part of a run, after the writer lock (SP-362 B3): under the push lock, take the
    old 課表待確認 copies off, push the new notice or the window (from the stored plan as it is
    now: an edit saved since this run's save goes out as edited, never overwritten), then fill
    in / write the change-log row and the CP row. Push errors are logged, never raised.
    Review M2: cancelled (shutdown, the task cancelled while it waits for the push lock or
    COROS) or failing outside the push itself, the row says `interrupted` instead of staying
    `pushing`, and the removals not done stay in plan.auto.state for the next run."""
    mine = {x for x in (job.get("entry"), job.get("ask")) if x is not None}
    _PUSHING.update(mine)
    try:
        return await _push_phase(db, job, out)
    except BaseException as e:
        log.warning("auto plan push interrupted: %s", type(e).__name__)
        await asyncio.shield(_interrupted(db, job))
        raise
    finally:
        _PUSHING.difference_update(mine)


async def _interrupted(db, job: dict) -> None:
    """Best effort: the row's push status `interrupted` (the removals are in the state already)."""
    try:
        try:
            await db.rollback()
        except Exception:                   # noqa: BLE001
            pass
        for x in (job.get("entry"), job.get("ask")):
            if x is not None:
                await _set_push(db, x, {"status": "interrupted", "errors": job.get("errors") or None})
    except BaseException as e:              # noqa: BLE001 — a dying loop / a locked DB: the reader shows it
        log.warning("auto plan push: interrupted row not written: %s", type(e).__name__)


async def _push_phase(db, job: dict, out: dict) -> dict:
    from backend.api import plan_sessions as API
    from backend.engine import plan_store as PS
    errors = job["errors"]
    push: Optional[dict] = None
    asked: Optional[dict] = None            # the notice's own result when the window goes out too (SP-2858)
    done: list = []
    if job["remote"] or job.get("notice") is not None or job.get("window"):
        async with API._plock():
            try:
                done = await _remove_remote(db, job["remote"], errors)
                if job.get("notice") is not None:
                    # The notice is pushed before any approve / reject of its proposal removes it:
                    # this run queued on _plock right after releasing _wlock with no await in
                    # between, and asyncio.Lock wakes its waiters in order (review L6). Re-read
                    # from the store anyway: one already taken out of the plan is not pushed.
                    ns = next((s for s in await PS.load(db) if s["uid"] == job["notice"]["uid"]), None)
                    push = await _push_notice(db, ns, job["inp"], job["today"]) if ns is not None \
                        else {"status": "held"}
                    asked = push
                if job.get("window"):
                    push = await push_window(db, await PS.load(db), job["inp"], job["today"], job["days"],
                                             {i["uid"] for i in job["cp_items"]} | (job["hr"][3] if job.get("hr") else set())
                                             | (job["ps"][2] if job.get("ps") else set()))
            except Exception as e:          # noqa: BLE001 — the push never breaks the run / the sync
                log.warning("auto plan push failed: %s", type(e).__name__)
                push = {"status": "failed", "error": f"{type(e).__name__}: {e}"[:500]}
    await _forget_remote(db, done)
    if job.get("remote_only"):
        return out
    inp, today, cfg = job["inp"], job["today"], job["cfg"]
    if job["held"]:
        if job["entry"] is not None:
            await _set_push(db, job["entry"], {**(push or {"status": "held"}), "errors": errors or None})
    else:
        push = push or {"status": "off"}
        if errors:
            push = {**push, "errors": errors}
        if job["entry"] is not None:
            await _set_push(db, job["entry"], push)
            out = {**out, "push": push}
        # a push that only re-sends a CP change is logged by _log_cp (below), not twice (an HR-zone switch: _log_hr)
        elif push.get("status") not in ("unchanged", "off") and not job["cp_items"] and not job.get("hr") \
                and not job.get("ps"):
            e = await _add_entry(db, trigger=job["trigger"], status="applied", summary=summary(job["items"]),
                                 items=job["items"], before=[], after=[], big=job["big"] or None,
                                 fingerprint=job["fp"], push=push, ref_id=job["ref"])
            out = {"status": "applied", "id": e.id, "push": push}
        else:
            out = {"status": "noop", "push": push}
        if job.get("ask") is not None:
            await _set_push(db, job["ask"], {**(asked or {"status": "held"}), "errors": errors or None})
    if job["cp"]:
        old, new = job["cp"]
        out["cp_change"] = await _log_cp(db, old, new, job["cp_items"], cfg, out, job["trigger"],
                                         inp.get("thresholds") or {}, today)
    if job.get("hr"):
        old, new, reason, uids = job["hr"]
        out["hr_change"] = await _log_hr(db, old, new, reason, uids, cfg, out, inp.get("thresholds") or {}, today)
    if job.get("ps"):
        old, new, uids = job["ps"]
        out["power_state_change"] = await _log_ps(db, old, new, uids, cfg, out, inp.get("thresholds") or {}, today)
    if job.get("ask_id") is not None:           # SP-2858: a proposal waits, named next to what was applied
        out = {**out, "status": "pending", "id": job["ask_id"]} if out["status"] == "noop" else \
            {**out, "pending": job["ask_id"]}
    return out


async def reject(db, entry_id: int) -> dict:
    from backend.api import plan_sessions as API
    async with API._wlock():
        r = await db.get(PlanChangeLog, entry_id)
        if r is None or r.status != "pending":
            raise ValueError(_("找不到待確認的提案"))
        errors: list = []
        remote: list = []
        r.status = "rejected"
        await db.commit()
        await _remove_notice(db, r.notice_uid, errors, remote)
        cfg = await settings(db)
        state = dict(cfg["state"] or {})
        state["rejected"] = ((state.get("rejected") or []) + [r.fingerprint])[-REJECTED_KEEP:]
        no = [b for b in json.loads(r.big_json or "[]") if b.get("held")]
        if no:                                          # SP-2858: compared by what the change is
            state["refused"] = (state.get("refused") or []) + no
        remote = _pending_remote(state, remote)         # kept until done (review M2)
        await _set_state(db, state)
    if remote:
        async with API._plock():                 # the watch after the writer lock (SP-362 B3)
            done = await _remove_remote(db, remote, errors)
        await _forget_remote(db, done)
    await _add_entry(db, trigger="reject", status="rejected", summary=_("你拒絕了這次的課表調整：維持原本的課表"),
                     items=json.loads(r.items_json or "[]"), ref_id=r.id,
                     push={"status": "notice_removed", "errors": errors or None})
    return {"status": "rejected", "id": r.id}


async def approve(db, entry_id: int) -> dict:
    """Apply a pending proposal. SP-377: approving twice (a second click while the first is still
    pushing to the watch, 20–30 s) is not an error — an already approved proposal answers
    {"status": "already_approved"} and changes nothing; the check is made again under the writer
    lock (_run) so two requests that both found it pending apply it once."""
    r = await db.get(PlanChangeLog, entry_id)
    if r is not None and r.status == "approved":
        return {"status": "already_approved", "id": entry_id}
    if r is None or r.status != "pending":
        raise ValueError(_("找不到待確認的提案"))
    return await run(db, trigger="approve", force=True, approve_id=entry_id)


async def undo(db, entry_id: int) -> dict:
    """Restore the affected sessions as they were before this run (pinned:
    edited = True, so the next run keeps them), tombstone what it added, re-push."""
    from backend.api import plan_sessions as API
    from backend.engine import plan_store as PS
    async with API._wlock():
        r = await db.get(PlanChangeLog, entry_id)
        if r is None or r.status != "applied":
            raise ValueError(_("這筆紀錄不能復原"))
        before = json.loads(r.before_json or "[]")
        after = json.loads(r.after_json or "[]")
        cur = await PS.load(db)
        by = {s["uid"]: s for s in cur}
        for s in after:
            if s["uid"] not in {b["uid"] for b in before} and s["uid"] in by:
                x = by[s["uid"]]
                if x.get("note") == PS.USER_DELETED and x.get("state") == "deleted":
                    continue
                if x["origin"] == "auto":
                    x["state"] = "deleted"           # tombstone: not regenerated
                    x["note"] = "復原自動調整"
                else:
                    del by[s["uid"]]
        for b in before:
            x = by.get(b["uid"])
            if x is not None and x.get("state") == "deleted" and x.get("note") == PS.USER_DELETED:
                continue                         # an expired session the user deleted stays deleted
            by[b["uid"]] = {**b, "edited": True if b["state"] == "active" else b.get("edited"),
                            "provisional": False}
        new = list(by.values())
        await PS.save(db, new)
        r.status = "undone"
        await db.commit()
        cfg = await settings(db)
    # the watch after the writer lock, from the store as it is then (SP-362 B3)
    push = {"status": "off"}
    if cfg["push"]:
        inp = await API._inputs(db)
        async with API._plock():
            push = await push_window(db, await PS.load(db), inp, API._today(inp), int(cfg["push_days"] or 7))
    n = len({s["uid"] for s in before + after})
    e = await _add_entry(db, trigger="undo", status="restore",
                         summary=_("復原 {n} 堂課到調整前（改為你的課，自動調整不再動它們）", n=n),
                         items=json.loads(r.items_json or "[]"), before=after, after=before, ref_id=r.id,
                         push=push)
    return {"status": "undone", "id": e.id, "push": push}


# ---------------------------------------------------------------------------
# the sync hook
# ---------------------------------------------------------------------------

_APP_LOOP: Optional[asyncio.AbstractEventLoop] = None     # where a postponed run starts (_rerun)


async def _history_pending(trigger: str) -> bool:
    """SP-394 (owner 2026-10-13): a first import's back-fill is not done — its Dataset holds the
    last ~90 days only, so its CTL / ATL / TSB (the load guard, the projection) would be wrong.
    The run is postponed: it starts again once the complete Dataset is in (api/backfill.py
    when_complete -> _rerun). True: postponed."""
    global _APP_LOOP
    from backend.api import backfill as BF
    from backend.api.wko5views import _dataset
    try:
        ds = await asyncio.to_thread(contextvars.copy_context().run, _dataset)
    except Exception:                       # noqa: BLE001 — the run itself reports a missing Dataset
        return False
    if BF.coverage(ds) is None:
        return False
    _APP_LOOP = asyncio.get_running_loop()
    BF.when_complete(ds, lambda: _rerun(trigger))
    log.info("auto plan run (%s) postponed: the older activities are still being back-filled", trigger)
    return True


def _rerun(trigger: str) -> None:
    """A postponed run, from the back-fill's thread: started on the app's loop in this tenant."""
    loop = _APP_LOOP
    if loop is None or loop.is_closed():
        return
    ctx, tid = contextvars.copy_context(), _tenant_id()
    loop.call_soon_threadsafe(lambda: _track(loop.create_task(run_safe(trigger), context=ctx), tid))


async def run_safe(trigger: str) -> dict:
    """A run in its own DB session; never raises (the sync must not break)."""
    factory = SESSION_FACTORY
    if factory is None:
        from backend.db.database import AsyncSessionLocal as factory
    from backend import applog
    try:
        async with factory() as db:
            try:
                with applog.timed("auto plan run", trigger=trigger):     # SP-215
                    return await run(db, trigger=trigger)
            except Exception as e:          # noqa: BLE001
                log.warning("auto plan run failed: %s", type(e).__name__, exc_info=True)
                try:
                    await db.rollback()
                    await _add_entry(db, trigger=trigger, status="failed",
                                     summary=_("自動調整失敗：{err}", err=type(e).__name__), items=[],
                                     push={"status": "failed", "error": f"{type(e).__name__}: {e}"[:500]})
                except Exception:           # noqa: BLE001
                    pass
                return {"status": "failed", "error": type(e).__name__}
    except Exception as e:                  # noqa: BLE001
        log.warning("auto plan session failed: %s", type(e).__name__)
        return {"status": "failed", "error": type(e).__name__}


def _after_sync(source: str, result: dict) -> Optional[asyncio.Task]:
    """sync/runner.py calls this when a run ends: ≥ 1 new activity, or a COROS self-rating
    stored on an already-imported one (`rpe_filled`, SP-231) -> a background run."""
    r = result or {}
    if r.get("status") not in ("ok", "partial") or (int(r.get("downloaded") or 0) < 1
                                                    and int(r.get("rpe_filled") or 0) < 1):
        return None
    from backend import membership as MS
    if not MS.has("plan:auto") or (r.get("trigger") != "schedule" and not MS.has("plan:auto_realtime")):
        return None                       # SP-330: the free tier re-plans after the nightly sync only
    try:
        t = asyncio.get_running_loop().create_task(run_safe(f"sync:{source}"))
    except RuntimeError:
        return None
    return _track(t)


after_sync = _after_sync           # the hook sync/runner.py calls (tests replace it)


def busy(tenant_id: Optional[str] = None) -> bool:
    """An automatic run (a sync's, a threshold / settings change's) of this tenant (default: the
    current one) is running or queued. Another tenant's run does not count (SP-374 第 2 條:
    with people syncing all day, the low-priority work after a sync would otherwise wait until
    its time-out). Safe from another thread (the warm-up thread polls it, SP-362)."""
    tid = tenant_id or _tenant_id()
    return any(not t.done() and _mine(t, tid) for t in list(_TASKS))


async def wait_idle(timeout: float = 600.0) -> bool:
    """Wait for this tenant's automatic runs on this event loop to end (at most `timeout` s):
    the lower priority work after a sync (calibration, engine/calibrate.py) starts after the
    plan (SP-362). True when idle. Other tenants' runs are not waited for (SP-374)."""
    loop, me, tid = asyncio.get_running_loop(), asyncio.current_task(), _tenant_id()
    pending = [t for t in list(_TASKS) if not t.done() and t is not me and t.get_loop() is loop
               and _mine(t, tid)]
    if not pending:
        return True
    _done, left = await asyncio.wait(pending, timeout=timeout)
    return not left


def _after_thresholds() -> None:
    """api/plan.py calls this after a threshold edit (the plan / settings page, 套用估計):
    a background run that sees the new CP (cp_of vs state["cp"]) re-zones the
    upcoming power targets and re-pushes them (plan.auto.push permitting).
    From a sync endpoint (a worker thread) the task is started on the app's
    event loop; without one (scripts) nothing happens — the next sync does it."""
    _start_run("cp_change")


def _after_cp_moved() -> None:
    """check_cp found the CP in effect moved since the last run (SP-468): the same background
    run as after a threshold edit (trigger cp_change)."""
    _start_run("cp_change")


async def check_cp(db, inp: dict) -> bool:
    """SP-468: the CP in effect (cp_of: the week plan's, a plan row or the Stryd PD fit — the fit
    changes only by ≥ fitdataset.CP_HOLD_W) differs from the one the last run saw (state["cp"]),
    while no run is going: start the cp_change run (after_cp_moved) that re-zones the stored
    sessions and re-pushes them. A CP that moved by itself — a deploy that refits, an activity
    excluded, a sync without a new activity — started no run before: only a threshold edit or a
    sync that downloaded something did, so the stored sessions kept the old watts (production
    2026-10-13: CP 191 W, easy runs still 「功率 114–140 W」 from CP 175). Opening the 課表 calls
    this (api/plan_sessions._sessions_body, fresh inputs only). True when a run was started.
    plan.auto.enabled off: nothing (the next enabled run catches up, as before)."""
    if inp.get("stale"):
        return False
    new = cp_of(inp)
    if not new:
        return False
    cfg = await settings(db)
    if not cfg["enabled"]:
        return False
    old = _f((cfg["state"] or {}).get("cp"))
    if old is None or round(new) == round(old) or busy():
        return False
    after_cp_moved()
    return True


def _after_hr_model() -> None:
    """check_hr_model found the 自動 課表心率區間 switched (SP-493): a run re-plans and re-sends the
    sessions on the watch (trigger hr_model)."""
    _start_run("hr_model")


def _after_power_source() -> None:
    """api/plan.py put_profile calls this when the 一般設定 功率來源 changed (SP-950, owner 2026-10-27:
    「改裝備 → 立刻重排、重推」, every tier — the free tier's nightly-only rule is the sync hook's): a run
    re-plans with the new power state and re-sends the sessions on the watch (trigger power_source)."""
    _start_run("power_source")


def _after_settings() -> None:
    """api/calib.py calls this after a 進階設定 value the plan reads changed (the Zone 3
    unlock rule, SP-295): a background run re-plans with it, like a sync would."""
    _start_run("settings")


def _start_run(trigger: str) -> None:
    import contextvars
    # the caller's context (its tenant), also when started on the app's loop from a worker
    # thread: the run must re-plan the tenant whose threshold / setting changed (SP-374)
    ctx, tid = contextvars.copy_context(), _tenant_id()

    def start():
        _track(asyncio.get_running_loop().create_task(run_safe(trigger), context=ctx), tid)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        try:
            import anyio.from_thread
            anyio.from_thread.run_sync(start)
        except Exception:                   # noqa: BLE001 — no event loop: the next sync picks it up
            pass
        return
    start()


after_thresholds = _after_thresholds     # the hook api/plan.py calls (tests replace it)
after_settings = _after_settings         # the hook api/calib.py calls (tests replace it)
after_cp_moved = _after_cp_moved         # the hook check_cp calls (tests replace it)
after_hr_model = _after_hr_model         # the hook check_hr_model calls (tests replace it)
after_power_source = _after_power_source  # the hook api/plan.py put_profile calls (tests replace it)
