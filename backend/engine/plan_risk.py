"""
「只問有風險的」 (SP-2858, plan.auto.confirm_risky): which part of an automatic run waits for the
user, and which part goes ahead. Pure functions over the stored / new sessions; the run itself is
engine/plan_auto._run.

With plan.auto.confirm_big alone a big change holds the whole run. With confirm_risky on top:

  * a phase change and 「> 3 sessions changed」 are not a reason to ask any more: they apply;
  * risky (asked, thresholds 推估):
      tss      a week's planned load + > 20 % vs the stored version — every week, not only the push
               window's: the rest of the plan applies on its own, so a later week's increase would
               otherwise never be asked about. A later week that was planned only in part (the plan
               ends with the phase, api/plan_sessions.horizon_of) is not compared: filling it up when
               the plan is extended is not an increase
      race     within 14 days before an A race a long / quality / test is removed, postponed, or
               stepped down (> STEP_DOWN less load or time)
      rpe, too_hard   the adapt rules that move / step down a hard session, in those 14 days
  * only the sessions the risk is about stay as they are (held_uids): the session itself for the race
    rules, the week's changed sessions for tss — a week is one load decision. A change that can't stand
    next to a session that stays (the same day, or two hard sessions back to back) stays too, and a
    week whose load would now go over the limit because of what stays is kept whole. What is left
    never contains a risky change;
  * an asked change is compared by what it is (same), not by the exact numbers: minutes that differ
    a little on the next sync are the same question, for the waiting proposal and for a refused one.
"""
from __future__ import annotations

import datetime as dt
from typing import Iterable, Optional

from backend.i18n import N_, _

RISKY = ("tss", "race", "rpe", "too_hard")
STEP_DOWN = 0.10            # 推估: a hard session this much shorter / lighter before an A race is a step down
SAME_LOAD = 0.10            # 推估: the week's new load up to this much above the asked one = the same change
REFUSED_KEEP = 20
# relabels of the targets, not a decision about the training: never a step down
RELABEL = ("structure", "power_zone", "power_state", "cp")
PLAN_WHY = N_("依最新的活動重新排課")
PHASE_WHY = N_("換訓練周期，重新排課")


def _race_window(today: str, days_to_race: Optional[int]) -> Optional[tuple[str, str]]:
    from backend.engine.plan_auto import RACE_GUARD_DAYS
    if days_to_race is None or days_to_race < 0:
        return None
    race = dt.date.fromisoformat(today) + dt.timedelta(days=days_to_race)
    return (race - dt.timedelta(days=RACE_GUARD_DAYS)).isoformat(), race.isoformat()


def _less(i: dict, key: str) -> bool:
    b = i.get("before") or {}
    return key in b and (b[key] or 0) > 0 and (i.get(key) or 0) < (b[key] or 0) * (1 - STEP_DOWN)


def _race_moves(fw: list[dict], today: str, days_to_race: Optional[int]) -> list[dict]:
    """A hard session postponed or stepped down before an A race by any rule (classify only asks for a
    removed one, and for the two adapt rules)."""
    from backend.engine import plan_auto as PA
    win = _race_window(today, days_to_race)
    out = []
    for i in fw if win else []:
        b = i.get("before") or {}
        if i["action"] != "changed" or i.get("kind") not in PA.HARD_LONG or i.get("rule") in RELABEL \
                or i.get("rule") in (PA.RPE_RULE, PA.OVERHARD_RULE) or b.get("kind", i["kind"]) not in PA.HARD_LONG:
            continue
        old = b.get("day") or i["day"]
        if not (win[0] <= old <= win[1] or win[0] <= i["day"] <= win[1]):
            continue
        if i["day"] > old:
            text = _("A 賽前 {n} 天內把 {md} {name} 延到 {to}", n=PA.RACE_GUARD_DAYS, md=PA._md(old),
                     name=i["title"], to=PA._md(i["day"]))
        elif _less(i, "tss") or _less(i, "minutes"):
            text = _("A 賽前 {n} 天內減輕 {md} {name}", n=PA.RACE_GUARD_DAYS, md=PA._md(i["day"]), name=i["title"])
        else:
            continue
        out.append({"rule": "race", "text": text, "uid": i["uid"], "day": i["day"], "kind": i["kind"]})
    return out


def _weeks(stored: list[dict], today: str, window_end: str, planned_to: Optional[str]) -> list[str]:
    """The weeks whose load is compared: the push window's, and the later ones the stored plan had in full —
    up to `planned_to`, the last day it was planned to (None, not known: all but its last week)."""
    from backend.engine.reconcile import monday_of
    near = {monday_of(today), monday_of(window_end)}
    later = sorted({s["week_start"] for s in stored if s.get("day") and s["day"] > window_end
                    and s["state"] == "active" and s.get("week_start")} - near)
    if planned_to is None:
        return sorted(near | set(later[:-1]))
    return sorted(near | {w for w in later if (dt.date.fromisoformat(w) + dt.timedelta(days=6)).isoformat() <= planned_to})


def split(stored: list[dict], new: list[dict], items: list[dict], today: str, window_end: str,
          days_to_race: Optional[int], reentry: Optional[set] = None, planned_to: Optional[str] = None) -> list[dict]:
    """The risky reasons of a run, each with what it is about: `week` + `after` (tss) or `uid`.
    `planned_to`: the last day the stored plan was planned to (plan.auto.state horizon)."""
    from backend.engine import plan_auto as PA
    weeks = _weeks(stored, today, window_end, planned_to)
    big = PA.classify(stored, new, items, today, window_end, None, None, days_to_race, reentry, weeks=weeks)
    # a reason about a session the plan never had (an adapt drop of one not stored yet) can't be held
    out = [b for b in big if b["rule"] in RISKY and (b.get("uid") or b.get("week"))]
    seen = {b.get("uid") for b in out}
    out += [b for b in _race_moves(PA.forward(items, today), today, days_to_race) if b["uid"] not in seen]
    return [{**b, "held": True} for b in out]


def _holdable(stored: list[dict], items: list[dict], today: str) -> set:
    """The sessions whose change can wait: a forward change of an active one, or an added one."""
    from backend.engine import plan_auto as PA
    a = {s["uid"]: s for s in stored}
    return {i["uid"] for i in PA.forward(items, today)
            if i.get("uid") and (i["uid"] not in a or a[i["uid"]]["state"] == "active")}


def merge(stored: list[dict], new: list[dict], held: set) -> list[dict]:
    """`new` with the `held` sessions as they are stored (an added one: not there)."""
    old = {s["uid"]: s for s in stored}
    out = [old.get(s["uid"]) if s["uid"] in held else s for s in new]
    have = {s["uid"] for s in new}
    out += [s for s in stored if s["uid"] in held and s["uid"] not in have]
    return [s for s in out if s is not None]


def _clashes(stored: list[dict], merged: list[dict], held: set, movable: set, today: str) -> set:
    """Changes that can't stand next to a session that stays: the same day, or a hard session the
    day before / after a hard one, where the stored plan did not have it so."""
    from backend.engine.plan_auto import HARD_LONG
    from backend.engine.reconcile import SIDE_KINDS
    old = {s["uid"]: s for s in stored}
    live = [s for s in merged if s["state"] == "active" and s.get("day") and s["day"] >= today
            and s["kind"] not in SIDE_KINDS]
    kept = [s for s in live if s["uid"] in held]
    out = set()
    for m in live:
        was = old.get(m["uid"])
        hard = m["kind"] in HARD_LONG
        if m["uid"] in held or m["uid"] not in movable or \
                (was is not None and was.get("day") == m["day"] and (was["kind"] in HARD_LONG) == hard):
            continue
        d = dt.date.fromisoformat(m["day"])
        for k in kept:
            gap = abs((dt.date.fromisoformat(k["day"]) - d).days)
            if gap == 0 or (gap == 1 and hard and k["kind"] in HARD_LONG):
                out.add(m["uid"])
    return out


def held_uids(stored: list[dict], new: list[dict], items: list[dict], reasons: Iterable[dict], today: str,
              free_weeks: Optional[set] = None) -> set:
    """The sessions that stay as they are for `reasons` (module doc). `free_weeks`: weeks whose load may
    go up (a planned re-entry step, or the user approved it)."""
    from backend.engine import plan_auto as PA
    reasons = list(reasons)
    movable = _holdable(stored, items, today)
    week = {s["uid"]: s.get("week_start") for s in new + stored}
    weeks = {r["week"] for r in reasons if r.get("week")}
    held = {r["uid"] for r in reasons if r.get("uid")} & movable
    while reasons:
        held |= {u for u in movable if week.get(u) in weeks}
        merged = merge(stored, new, held)
        more = _clashes(stored, merged, held, movable, today) - held
        if more:                             # first: else a session and the one that replaces it both count below
            held |= more
            continue
        over = {w for w in {week.get(u) for u in held} - weeks - (free_weeks or set())
                if w and PA.load_up(stored, merged, w)}
        if not over:
            break
        weeks |= over
    return held


def same(a: dict, b: dict) -> bool:
    """`a` is the change `b` asked about (a waiting, approved or refused one)."""
    if a.get("rule") != b.get("rule") or not b.get("held"):
        return False
    if a["rule"] == "tss":
        return a.get("week") == b.get("week") and (a.get("after") or 0) <= (b.get("after") or 0) * (1 + SAME_LOAD)
    if a.get("uid") != b.get("uid"):
        return False
    # removed: the same whatever comes in its place; moved / stepped down: to the same day and kind
    return a.get("gone") == b.get("gone") and (bool(a.get("gone")) or (a.get("day"), a.get("kind")) ==
                                               (b.get("day"), b.get("kind")))


def known(r: dict, asked: Iterable[dict]) -> bool:
    return any(same(r, x) for x in asked)


def keep_refused(refused: list[dict], today: str) -> list[dict]:
    """The refused changes that can still come up (their week / day is not over)."""
    from backend.engine.reconcile import monday_of
    return [r for r in refused if (r.get("week") or monday_of(r.get("day") or today)) >= monday_of(today)][-REFUSED_KEEP:]


def with_why(items: list[dict], phase_changed: bool) -> list[dict]:
    """The items with a reason each: a plain re-plan has none of its own (the change log must say why)."""
    why = _(PHASE_WHY) if phase_changed else _(PLAN_WHY)
    return [{**i, "reason": why} if i["action"] in ("added", "changed", "removed") and not i.get("reason") else i
            for i in items]


def phase_text(old: Optional[str], new: Optional[str]) -> str:
    """「換期：專項期 → 減量期」 for the change-log line of a run with a new phase."""
    from backend.engine.planning import MAINTAIN_LABEL
    from backend.engine.workout_review import PHASE_LABEL
    name = lambda k: _(MAINTAIN_LABEL if k == "maintain" else PHASE_LABEL.get(k, k or "—"))
    a, b = name(old), name(new)
    return _("換期：{a} → {b}", a=a, b=b) if a != b else _("換訓練周期")
