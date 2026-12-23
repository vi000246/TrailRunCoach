"""
Threshold confidence — is the LTHR in effect believable, is the max HR, and
which one is likely wrong (SP-64; docs/research/zones-and-thresholds.md §2.6).

LTHR anchors the HR zones, the easy-run cap, the Zone 3 / Zone 5 gates and the
race hrTSS; HRmax (and the resting HR) anchor the COROS %HRR / %HRmax 課表心率區間
(engine/hr_profile.py). Each can be wrong on its own: an LTHR estimated on hot,
sub-threshold runs; an HRmax taken from the watch account or one optical spike.
This module only REPORTS — it never writes a threshold. The suggestions it makes
join the 測試 indicator's box (status.i_testing → zone_events suggestion objects,
engine/suggestions.zone_rows) with a 「安排課表」 deep link (quality_gate.schedule_action).

Signals (level: error > strong > weak > hint; hint never lowers the confidence),
in the order of docs/research/zones-and-thresholds.md §2.6:

  LTHR
  1 source        not a test (自動估算 / 手錶匯入 / WKO5 預設) → low from the start
                  (watch LTHR mean error 9–11 bpm, COROS 8.9 — Lu 2025)
  2 premise       an applied estimate whose CP (the CP on the estimate's day) differs
                  from today's CP by > 5 % (推估) → strong
  3 consistency   an easy-run cap of any model ≥ LTHR → error; LTHR outside 80–98 % HRmax
                  or 73–95 % HRR → strong; outside 85–95 % / 80–94 % → weak (推估) —
                  Davis's 90 % range / Nuuttila 2025 (LT2 90.6 ± 2.5 % HRmax, 87.0 ± 3.4 % HRR).
                  Attributed by the diagnosis below (the HRmax may be the wrong one).
  4 long efforts  the best 60-min mean HR, or 0.95 × the best 20-min mean HR, above
                  LTHR (TrainingPeaks threshold notifications) in a cool run → strong, up;
                  in a hot / unknown-temperature run → hint only. Spikes filtered.
  5 race too low  a 40–60 min race whose mean HR is < 95 % LTHR → weak, down (推估)
  6 CP band       cool road runs, 30-s power 97–103 % CP for ≥ 10 min (≥ 3 such stretches):
                  median HR − LTHR > 5 bpm → weak, either way (推估; the cross-check of
                  Micheli 2025 — never a formula)
  7 events        ≥ 4 weeks off, the first cool spell, CP change > 5 % since the LTHR
                  date → weak. A wrist → chest-strap switch is not detectable: the FIT
                  files read here carry no HR-sensor type (left out).
  8 age           the LTHR test is > 8 weeks old (Friel: retest every 4–8 weeks) → hint

  HRmax
  source          watch account / 推估 from runs / age formula → weak and low by the source
                  alone (the account's value is often a formula or a spike; hr_profile.max_hr
                  resolution order). SP-493 R1 (owner 2026-10-14): a watch-account value the runs
                  of the last 90 days came close to (a 10-s hold ≥ the value − 5 bpm, 推估) is
                  believable — no longer a low source (medium), and the 120-s check below is
                  skipped (a near-max held 10 s is not a spike). Which max HR is in effect and how
                  far it is believed (hr_profile.max_hr order):
                    1 設定 (a test / race / lab → test; typed → manual)   high / medium
                    2 the watch account, seen in the last 90 days       medium  (自動 may pick 儲備心率)
                      the watch account, not seen                       low
                    3 runs of 365 days (5-s hold)                       low     (a floor)
                    4 age formula — also when 3 is > 10 bpm under it
                      and the runs hold no hard effort (SP-294)         low
  plausibility    the highest HR HELD ≥ 120 s across the runs of 365 days, optical spikes
                  and cadence lock removed by the shared cleaning (engine/hr_quality.clean): stored HRmax > that + 8 bpm → strong, down (推估); the
                  candidate is that sustained value (never applied by itself). Stored
                  HRmax < the highest 60-s hold − 3 bpm → strong, up (推估).
  rest HR         outside 30–90 bpm → strong; from the watch → hint

Diagnosis (which value is wrong): LTHR evidence = signals 4–6 (direction) and its
support (a 40–60 min race at ≥ 95 % LTHR, a CP-band median within 5 bpm, a 60-min
mean within 5 bpm below); HRmax evidence = the plausibility check. LTHR contradicted
and HRmax not → 「LTHR 測試」; HRmax contradicted and LTHR not → 「最大心率測試」;
both → both; an inconsistency with no evidence either way → both (undetermined).

Confidence: low = a low source or any error / strong signal; medium = a manual
source or a weak signal; high = otherwise. Workout targets in HR show a warning
badge when the LTHR (or, under the %HRR / %HRmax model, the HRmax) is low.

Every threshold whose source is not named above is 推估.
"""
from __future__ import annotations

import datetime as dt
import math
import re
import statistics
from typing import Optional

import numpy as np

from backend.i18n import DEFAULT_LOCALE, M_, N_, _, current_locale

# ---- named constants -------------------------------------------------------
# 3 consistency: Davis's 90 % range / Nuuttila 2025 (PMC12354492) — strong outside the
# individual range, weak outside about ±2 SD of the mean (推估)
LTHR_HRMAX_RANGE = (0.80, 0.98)
LTHR_HRR_RANGE = (0.73, 0.95)
LTHR_HRMAX_TYPICAL = (0.85, 0.95)       # 推估
LTHR_HRR_TYPICAL = (0.80, 0.94)         # 推估
# 2 / 7 premise and CP change
CP_CHANGE = 0.05                        # 推估 (Friel: retest when CP moves; 5 % = the CP-test note's line)
# 4 long efforts (TrainingPeaks threshold notifications: 60-min peak, or 95 % of the 20-min peak)
PEAK20_FACTOR = 0.95
EFFORT_DAYS = 120                       # 推估: the LTHR evidence window
# 5 race
RACE_MIN_S, RACE_MAX_S = 40 * 60, 60 * 60
RACE_LOW = 0.95                         # 推估
RACE_SUPPORT_HI = 1.03                  # 推估: a race at 95–103 % LTHR supports it
RACE_WORDS = re.compile(r"賽|馬拉松|race|marathon|半馬|10\s*[kK]|5\s*[kK]", re.I)
# 6 CP band
CPBAND = (0.97, 1.03)                   # 推估
CPBAND_MIN_S = 600
CPBAND_SETTLE_S = 120                   # 推估: HR still rising during the first 2 min
CPBAND_DIFF_BPM = 5.0                   # 推估
CPBAND_MIN_N = 3                        # 推估
SUPPORT_BPM = 5.0                       # 推估: a 60-min mean within 5 bpm below LTHR supports it
# 7 events / 8 age
BREAK_DAYS = 28                         # ≥ 4 weeks (detraining.md)
COOL_ACTIVE_DAYS = 60                   # zone_events.SEASON_ACTIVE_DAYS
# SP-526: the same 56 days for everyone — the coaches' mode and median (Friel, TrainingPeaks, McMillan,
# RunnersConnect: every 4–8 weeks; range 28–180, coach-consensus-sp518/E-personalized.md §2); was fitted
# per athlete to 8–24 weeks (threshold_calib, SP-69), which no LTHR coach supports
TEST_AGE_DAYS = 56
SRC_TEST_AGE = N_("教練共識：8 週")
# HRmax plausibility (all 推估)
HRMAX_DAYS = 365
HOLD_LONG_S, HOLD_SHORT_S = 120, 60
PEAK_HOLD_S = 5                         # a test's peak: held ≥ 5 s
PEAK_MEAN_S = 10                        # SP-493 R2: the best 10-s mean (s10; thresholds.MHR_MEAN_S, the same peak)
# the spike / range / gap / cadence-lock numbers: engine/hr_quality.py (SP-265, the one place)
HRMAX_GAP_BPM = 8.0
HRMAX_LOW_BPM = 3.0
HRMAX_OUTLIER_BPM = 5.0                 # hrmax_check's candidate: a lone top run is dropped (estimate_mhr no longer does, SP-493 R2)
HRMAX_MIN_RUNS = 3
RHR_RANGE = (30.0, 90.0)
# test conditions
TEST_MAX_C = 25.0                       # 台灣教練 / Friel's 30-min test: < 25 °C
HOT_LOOKBACK_DAYS = 14
HARD_GAP_H = 48
TAPER_DAYS = 10                         # i_testing: no test within 10 days of the A race
# test results
TT30_S, TT30_SKIP_S = 30 * 60, 10 * 60  # Friel: LTHR = mean HR of minutes 10–30
TT30_HR_COVER = 0.8
RESULT_DAYS = 60

LEVELS = ("error", "strong", "weak", "hint")
CONF_LABEL = {"high": N_("高"), "medium": N_("中"), "low": N_("低")}
LOW_LTHR_SOURCES = ("estimate", "watch", "default", "prior")      # prior: 0.90 × max HR (SP-289)
MID_SOURCES = ("manual", "wko5")
LOW_HRMAX_SOURCES = ("watch", "estimate", "age")                   # age: Tanaka 208 − 0.7 × age (SP-289)
# SP-493 R1 (owner 2026-10-14:「近 90 天跑步有接近它的心率就算可信」): a watch-account max HR is believable
# when a run of the last WATCH_SEEN_DAYS had a best PEAK_MEAN_S (10-s) mean ≥ value − WATCH_SEEN_BPM
# (SP-493 R2, owner 2026-10-20 Q4: the 10-s mean, was 「held 10 s」 — every second ≥ it, too hard).
# 5 bpm (推估): a retested HRmax differs by about 3 bpm (test–retest within 48 h: technical error 2.85 bpm,
# CV 1.5 % — a search summary, the study not read in full; HERITAGE: day-to-day variation of the maximal
# values is small), a field effort that is not an all-out test usually stops a few bpm short of it, and
# the wrist sensor is least accurate at high intensity (Gillinov 2017) — about 2 × the retest error;
# beyond it the run no longer says the value was reached.
# The same 5 bpm as HRMAX_OUTLIER_BPM / SUPPORT_BPM. A 10-s mean after the shared cleaning: not a spike.
WATCH_SEEN_DAYS = 90
WATCH_SEEN_BPM = 5.0
WATCH_SEEN = "watch_seen"               # the confidence source kind of such a value (not low)

TT30_TITLE = re.compile(r"(30\s*[′'分].*(閾值心率|LTHR))|(LTHR.*30\s*[′'分])|閾值心率測試|LTHR\s*(測試|test)", re.I)
HRMAX_TITLE = re.compile(r"最大心率測試|max(imum)?\s*h(eart\s*)?r(ate)?\s*test|hrmax\s*test", re.I)

SRC_RANGE = N_("Nuuttila 2025：休閒跑者 LT2 = 90.6 ± 2.5% 最大心率、87.0 ± 3.4% 儲備心率；Davis 90% 範圍 80–98%／73–95%")
SRC_TP = N_("TrainingPeaks 閾值通知：60 分鐘峰值心率，或 20 分鐘峰值 × 95%，高於現值就建議調高")
SRC_WATCH = N_("手錶 LTHR 平均誤差 9–11 bpm（COROS 8.9；Lu 2025）")
SRC_MICHELI = N_("CP 心率與 MLSS 心率平均差 0.6 bpm，但個人誤差 −16～+17 bpm（Micheli 2025）：只當交叉檢查")
SRC_FRIEL = N_("Friel：每 4–8 週測一次；30 分鐘獨跑測試的第 10–30 分平均心率＝LTHR（McGehee 2005 驗證：SEE 8 bpm）")
SRC_SEEN = N_("最大心率重測的差異約 3 bpm（48 小時內重測：誤差 2.85 bpm、CV 1.5%），一般跑步不是全力測試、"
              "腕式心率在高強度也比較不準（Gillinov 2017）：近 90 天跑步 10 秒平均心率的最高值離它 5 bpm 以內，"
              "就當作真的跑到過（5 bpm 是推估）")
SRC_HRMAX = N_("撐 120 秒的最高心率（濾掉 3 秒內跳 ≥ 15 bpm 的尖峰和步頻鎖定）；8 bpm 是推估。腕式對胸帶 rc 0.67–0.92 vs 0.996（Gillinov 2017）")


def _f(v) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) or math.isinf(x) else x


def signal(sid: str, target: str, level: str, text: str, direction: Optional[str] = None,
           estimate: bool = True, source: str = "", evidence: Optional[dict] = None) -> dict:
    assert level in LEVELS, level
    return {"id": sid, "target": target, "level": level, "direction": direction, "text": text,
            "estimate": estimate, "source": source, "evidence": evidence or {}}


# ---------------------------------------------------------------------------
# per-run HR: the 1-s grid, spikes and cadence lock removed (pure)
# ---------------------------------------------------------------------------

def clean_hr(t, hr, cadence_spm=None, speed_kmh=None) -> Optional[tuple]:
    """(grid seconds, HR) on a 1-s grid with NaN where the HR is not to be trusted:
    the shared cleaning (engine/hr_quality.clean, SP-265) — gaps > 5 s, out of
    range, spikes (a rise ≥ 15 bpm within 3 s that comes back within 30 s), the
    plateau of a moving up-step (one that doesn't come back; after a stop it is
    a real restart, kept — needs `speed_kmh`) and cadence lock. None without HR."""
    from backend.engine import hr_quality as HQ
    return HQ.clean(t, hr, cadence_spm, speed_kmh=speed_kmh)


def held_peak(y: np.ndarray, hold_s: int) -> Optional[float]:
    """The highest HR held for ≥ `hold_s` seconds (hr_quality.held_peak)."""
    from backend.engine import hr_quality as HQ
    return HQ.held_peak(y, hold_s)


def best_mean(y: np.ndarray, win_s: int, cover: float = 0.9) -> Optional[float]:
    """The best rolling `win_s`-second mean HR (windows ≥ `cover` valid)."""
    if y is None or len(y) < win_s:
        return None
    fin = np.isfinite(y)
    cs = np.concatenate([[0.0], np.cumsum(np.where(fin, y, 0.0))])
    cn = np.concatenate([[0], np.cumsum(fin.astype(int))])
    s = cs[win_s:] - cs[:-win_s]
    c = cn[win_s:] - cn[:-win_s]
    ok = c >= cover * win_s
    if not ok.any():
        return None
    return float((s[ok] / c[ok]).max())


def cp_band_stretches(g: np.ndarray, y: np.ndarray, t, power, cp: Optional[float]) -> list[dict]:
    """[{"start_s", "dur_s", "hr_med", "pct_cp"}] of the stretches where the 30-s power
    stays at 97–103 % CP for ≥ 10 min; HR median after the first 2 min."""
    if power is None or not cp or g is None:
        return []
    from backend.engine.session_stimulus import _grid, _roll, runs_of
    p1 = _grid(np.asarray(t, float), power, g)
    if p1 is None:
        return []
    p30 = _roll(p1, 30)
    m = np.isfinite(p30) & (p30 >= CPBAND[0] * cp) & (p30 <= CPBAND[1] * cp)
    out = []
    for a, b in runs_of(m, 10):
        if b - a < CPBAND_MIN_S:
            continue
        h = y[a + CPBAND_SETTLE_S:b]
        h = h[np.isfinite(h)]
        if h.size < (b - a - CPBAND_SETTLE_S) * 0.8:
            continue
        out.append({"start_s": float(a), "dur_s": float(b - a), "hr_med": float(np.median(h)),
                    "pct_cp": round(float(np.nanmean(p1[a:b])) / cp, 3)})
    return out


def run_summary(t, hr, power=None, cadence_spm=None, cp: Optional[float] = None,
                speed_kmh=None) -> Optional[dict]:
    """One run's HR evidence: held peaks (5 / 60 / 120 s), the best 10-s mean (s10, SP-493 R2), the
    best 20- / 60-min mean HR, the mean HR, the duration, the CP-band stretches."""
    from backend.engine import hr_quality as HQ
    c = clean_hr(t, hr, cadence_spm, speed_kmh)
    if c is None:
        return None
    g, y = c
    fin = y[np.isfinite(y)]
    if fin.size < 60:
        return None
    return {"s5": held_peak(y, PEAK_HOLD_S), "s10": HQ.rolling_mean_peak(y, PEAK_MEAN_S),
            "s60": held_peak(y, HOLD_SHORT_S), "s120": held_peak(y, HOLD_LONG_S),
            "hr20": best_mean(y, 20 * 60), "hr60": best_mean(y, 60 * 60), "avg_hr": float(fin.mean()),
            "dur_s": float(len(g)), "cp_band": cp_band_stretches(g, y, t, power, cp), "cp": cp}


# ---------------------------------------------------------------------------
# the signals (pure: `runs` = [{"date", "s60", "s120", "hr20", "hr60", "avg_hr", "dur_s",
# "cp_band", "race", "temp": "cool" | "hot" | None}])
# ---------------------------------------------------------------------------

def _src_label(kind: Optional[str]) -> str:
    return {"test": _("測試"), "manual": _("手動輸入"), "estimate": _("自動估算"), "watch": _("手錶帳號"),
            "default": _("出廠預設值"), "wko5": _("對照資料夾設定"), "prior": _("最大心率的 90 %（推估）"),
            "age": _("年齡公式（推估）")}.get(kind or "", kind or "–")


def source_signals(lthr: dict) -> list[dict]:
    k = lthr.get("source_kind")
    if k in LOW_LTHR_SOURCES:
        return [signal("source", "lthr", "strong" if k == "default" else "weak",
                       _("LTHR 來源是{src}，不是測試：一開始就是低信心", src=_src_label(k)),
                       estimate=False, source=_(SRC_WATCH))]
    return []


def premise_signal(lthr: dict, cp_now: Optional[float]) -> list[dict]:
    """2: an applied estimate made at another CP."""
    cp0 = _f(lthr.get("cp_at_date"))
    if lthr.get("source_kind") != "estimate" or not cp0 or not cp_now:
        return []
    d = cp_now / cp0 - 1.0
    if abs(d) <= CP_CHANGE:
        return []
    return [signal("premise", "lthr", "strong",
                   _("LTHR 是 {date} 的自動估算，當時 CP {cp0:.0f} W、現在 {cp1:.0f} W（{d:+.0%}）：估算的前提已失效（推估 > 5%）",
                     date=lthr.get("date") or "–", cp0=cp0, cp1=cp_now, d=d),
                   "up" if d > 0 else "down", evidence={"cp_then": cp0, "cp_now": cp_now})]


def consistency_signals(lthr: Optional[float], mhr: Optional[float], rhr: Optional[float],
                        easy_caps: dict) -> list[dict]:
    """3: easy caps ≥ LTHR (error), LTHR as % HRmax / % HRR (strong / weak). Target "pair":
    the diagnosis decides which value they count against."""
    out = []
    if not lthr:
        return out
    for model, cap in sorted((easy_caps or {}).items()):
        if cap is not None and cap >= lthr:
            out.append(signal("easy_cap", "pair", "error",
                              _("{model} 的輕鬆跑上限 {cap:.0f} bpm ≥ LTHR {lthr:.0f}：生理上不可能",
                                model=model, cap=cap, lthr=lthr), estimate=False,
                              evidence={"model": model, "cap": cap}))
    if mhr:
        r = lthr / mhr
        lv = None
        if not LTHR_HRMAX_RANGE[0] <= r <= LTHR_HRMAX_RANGE[1]:
            lv = "strong"
        elif not LTHR_HRMAX_TYPICAL[0] <= r <= LTHR_HRMAX_TYPICAL[1]:
            lv = "weak"
        if lv:
            out.append(signal("pct_hrmax", "pair", lv,
                              _("LTHR {lthr:.0f} ＝ 最大心率 {mhr:.0f} 的 {r:.0%}（一般 85–95%，個人範圍 80–98%）",
                                lthr=lthr, mhr=mhr, r=r),
                              "up" if r < 0.9 else "down", source=_(SRC_RANGE), evidence={"ratio": round(r, 3)}))
        if rhr and mhr - rhr > 0:
            q = (lthr - rhr) / (mhr - rhr)
            lv = None
            if not LTHR_HRR_RANGE[0] <= q <= LTHR_HRR_RANGE[1]:
                lv = "strong"
            elif not LTHR_HRR_TYPICAL[0] <= q <= LTHR_HRR_TYPICAL[1]:
                lv = "weak"
            if lv:
                out.append(signal("pct_hrr", "pair", lv,
                                  _("LTHR 是儲備心率的 {q:.0%}（一般 80–94%，個人範圍 73–95%）", q=q),
                                  "up" if q < 0.87 else "down", source=_(SRC_RANGE), evidence={"ratio": round(q, 3)}))
    return out


EST_LOW_EFFORT = N_("比通常的範圍低 {d} bpm：跑步可能不夠用力")
EST_LOW_EFFORT_NO_BAND = N_("跑步可能不夠用力，這個估算可能偏低")


def lthr_typical_band(mhr: Optional[dict], rhr: Optional[dict]) -> Optional[dict]:
    """SP-749 R1: where an LTHR usually sits for this runner, in bpm — the typical ranges of
    consistency_signals on the runner's own max HR (85–95 %) and, with a resting HR, HR reserve
    (80–94 %), the stretch both agree on: {lo, hi, basis: "mhr_rhr" | "mhr"}. lo is rounded up and hi
    down, so a whole-bpm estimate below lo is exactly one estimate_low_effort flags. The settings card
    draws it as the number line's green stretch. None without a max HR of the runner's own (none, or
    only the age formula), or when the two ranges do not overlap."""
    mv = _f((mhr or {}).get("value"))
    if not mv or (mhr or {}).get("source_kind") == "age":
        return None
    lo, hi = LTHR_HRMAX_TYPICAL[0] * mv, LTHR_HRMAX_TYPICAL[1] * mv
    rv = _f((rhr or {}).get("value"))
    basis = "mhr"
    if rv and mv - rv > 0:
        lo = max(lo, rv + LTHR_HRR_TYPICAL[0] * (mv - rv))
        hi = min(hi, rv + LTHR_HRR_TYPICAL[1] * (mv - rv))
        basis = "mhr_rhr"
    lo, hi = math.ceil(lo - 1e-9), math.floor(hi + 1e-9)
    return {"lo": lo, "hi": hi, "basis": basis} if lo <= hi else None


def estimate_effort_warning(value, mhr: Optional[dict], rhr: Optional[dict]) -> Optional[dict]:
    """SP-749: the automatic LTHR estimate (thresholds.estimate) counts runs whose best 30 min reached
    95 % of the CP in effect. With that CP too low (an old test, an underestimating fit) steady easy
    runs pass and the median is the top of Z2, not the threshold — and the CP cannot tell, it is the
    premise. The HR can, the same way for everyone: an estimate below the usual share of the runner's
    own max HR / HR reserve (the typical ranges of consistency_signals: < 85 % HRmax or < 80 % HRR)
    says the runs were not hard enough. {text, gap, signals, test} — the settings card then shows the
    one-line warning (how many bpm under lthr_typical_band) and the test instead of 「套用」; the
    signals (the two shares) go in its tooltip — or None. No max HR, or only the age formula's: None."""
    sigs = estimate_low_effort(value, mhr, rhr)
    if not sigs:
        return None
    band = lthr_typical_band(mhr, rhr)
    gap = max(1, round(band["lo"] - float(value))) if band else None
    return {"text": _(EST_LOW_EFFORT, d=gap) if gap else _(EST_LOW_EFFORT_NO_BAND), "gap": gap,
            "signals": [s["text"] for s in sigs], "test": schedule_link("tt30")}


def estimate_low_effort(value, mhr: Optional[dict], rhr: Optional[dict]) -> list[dict]:
    """The rule of estimate_effort_warning (SP-749), without the card's texts: the consistency_signals
    pointing up (the estimate < 85 % of the runner's own max HR or < 80 % of the HR reserve); [] when it
    is believable, or without a max HR of the runner's own (none, or only the age formula). Also what
    the Dataset's daily LTHR leaves out (fitdataset._drop_low_effort_lthr, SP-874), on each grid day
    against the max / resting HR of that day."""
    v, mv = _f(value), _f((mhr or {}).get("value"))
    if not v or not mv or (mhr or {}).get("source_kind") == "age":
        return []
    return [s for s in consistency_signals(v, mv, _f((rhr or {}).get("value")), {})
            if s.get("direction") == "up"]


def effort_signals(lthr: float, runs: list[dict]) -> tuple[list[dict], dict]:
    """4–6 on the runs of the evidence window: (signals, support) where support says what
    corroborates the LTHR ({"race": [...], "cp_band": {...}, "hr60": ...})."""
    out, support = [], {}
    # 4 long efforts above LTHR
    best = None
    for r in runs:
        for key, val in (("hr60", _f(r.get("hr60"))), ("hr20", None if r.get("hr20") is None
                                                       else PEAK20_FACTOR * float(r["hr20"]))):
            if val is not None and round(val) > lthr and (best is None or val > best[1]):
                best = (r, val, key)
    if best:
        r, val, key = best
        cool = r.get("temp") == "cool"
        what = _("60 分鐘平均心率") if key == "hr60" else _("20 分鐘峰值心率 × 95%")
        out.append(signal("long_effort", "lthr", "strong" if cool else "hint",
                          _("{date} {what} {v:.0f} bpm > LTHR {lthr:.0f}：撐得住比閾值高的心率，LTHR 可能設低了",
                            date=r["date"], what=what, v=val, lthr=lthr)
                          + ("" if cool else _("（熱天或不知道氣溫：只當提示）")),
                          "up", estimate=False, source=_(SRC_TP),
                          evidence={"date": r["date"], "value": round(val, 1), "kind": key, "temp": r.get("temp")}))
    cool_60 = [float(r["hr60"]) for r in runs if r.get("temp") == "cool" and _f(r.get("hr60"))]
    if cool_60 and lthr - SUPPORT_BPM <= max(cool_60) <= lthr:
        support["hr60"] = round(max(cool_60), 1)
    # 5 races of 40–60 min
    races = [r for r in runs if r.get("race") and RACE_MIN_S <= (r.get("dur_s") or 0) <= RACE_MAX_S
             and _f(r.get("avg_hr"))]
    low = [r for r in races if r["avg_hr"] < RACE_LOW * lthr]
    ok = [r for r in races if RACE_LOW * lthr <= r["avg_hr"] <= RACE_SUPPORT_HI * lthr]
    if low and not ok:
        r = min(low, key=lambda x: x["avg_hr"])
        out.append(signal("race_low", "lthr", "weak",
                          _("{date} 的 40–60 分鐘比賽平均心率 {hr:.0f} < 95% LTHR（{lo:.0f}）：LTHR 可能設高了（推估）",
                            date=r["date"], hr=r["avg_hr"], lo=RACE_LOW * lthr), "down",
                          evidence={"date": r["date"], "avg_hr": round(r["avg_hr"], 1)}))
    if ok:
        support["race"] = [{"date": r["date"], "avg_hr": round(r["avg_hr"], 1)} for r in ok]
    # 6 CP band, cool runs only
    st = [s["hr_med"] for r in runs if r.get("temp") == "cool" for s in (r.get("cp_band") or [])]
    if len(st) >= CPBAND_MIN_N:
        med = statistics.median(st)
        diff = med - lthr
        ev = {"n": len(st), "median": round(med, 1), "diff": round(diff, 1)}
        if abs(diff) > CPBAND_DIFF_BPM:
            out.append(signal("cp_band", "lthr", "weak",
                              _("涼天、97–103% CP 撐 ≥ 10 分的 {n} 段，心率中位數 {med:.0f}，和 LTHR 差 {d:+.0f} bpm（推估 > 5）",
                                n=len(st), med=med, d=diff), "up" if diff > 0 else "down",
                              source=_(SRC_MICHELI), evidence=ev))
        else:
            support["cp_band"] = ev
    return out, support


def event_signals(lthr: dict, today: dt.date, cp_now: Optional[float], brk: Optional[dict] = None,
                  cool: Optional[dict] = None) -> list[dict]:
    """7 events since the LTHR date, 8 its age."""
    out = []
    d0 = lthr.get("date")
    if brk and (brk.get("days") or 0) >= BREAK_DAYS and brk.get("return") and (not d0 or brk["return"] > d0) \
            and brk["return"] <= today.isoformat():
        out.append(signal("break", "lthr", "weak", _("停跑 {n} 天後還沒重測 LTHR", n=brk["days"]),
                          estimate=False, source=_("停訓：Coyle 1986、Houmard 1992")))
    if cool and cool.get("start") and (not d0 or cool["start"] > d0) and \
            (today - dt.date.fromisoformat(cool["start"])).days <= COOL_ACTIVE_DAYS:
        out.append(signal("cool_season", "lthr", "weak",
                          _("{date} 起天氣轉涼，LTHR 是夏天定的", date=cool["start"])))
    cp0 = _f(lthr.get("cp_at_date"))
    if lthr.get("source_kind") != "estimate" and cp0 and cp_now and abs(cp_now / cp0 - 1.0) > CP_CHANGE:
        out.append(signal("cp_change", "lthr", "weak",
                          _("LTHR 定下以後 CP 變了 {d:+.0%}（{cp0:.0f} → {cp1:.0f} W）", d=cp_now / cp0 - 1.0,
                            cp0=cp0, cp1=cp_now), "up" if cp_now > cp0 else "down"))
    if lthr.get("source_kind") == "test" and d0:
        age = (today - dt.date.fromisoformat(d0[:10])).days
        limit = TEST_AGE_DAYS                   # SP-526: the coaches' 56 days, not fitted per athlete
        if age > limit:
            out.append(signal("age", "lthr", "hint",
                              _("上次 LTHR 測試是 {n} 天前（超過 {d:.0f} 天，{basis}；Friel：每 4–8 週一次）",
                                n=age, d=limit, basis=_(SRC_TEST_AGE)),
                              estimate=False, source=_(SRC_FRIEL)))
    return out


def watch_seen(mhr: dict, runs: list[dict], today: Optional[dt.date]) -> Optional[dict]:
    """SP-493 R1: the run of the last WATCH_SEEN_DAYS that came closest to a watch-account max HR, when
    its best 10-s mean (s10, SP-493 R2) was ≥ the value − WATCH_SEEN_BPM (the 60-s hold when a row has
    no s10; it is never higher): {"value", "date", "gap", "days"}; None otherwise or for any other source."""
    v = _f(mhr.get("value"))
    if not v or mhr.get("source_kind") != "watch" or today is None:
        return None
    lo, hi = (today - dt.timedelta(days=WATCH_SEEN_DAYS)).isoformat(), today.isoformat()
    best = None
    for r in runs:
        d = str(r.get("date") or "")
        x = max((y for y in (_f(r.get("s10")), _f(r.get("s60"))) if y), default=None)
        if x and lo < d <= hi and (best is None or x > best[0]):
            best = (x, d)
    if best is None or best[0] < v - WATCH_SEEN_BPM:
        return None
    return {"value": round(best[0]), "date": best[1], "gap": round(v - best[0]), "days": WATCH_SEEN_DAYS}


def hrmax_check(mhr: dict, runs: list[dict], today: Optional[dt.date] = None) -> tuple[list[dict], Optional[dict]]:
    """(signals, candidate) for the stored HRmax vs the sustained peaks of `runs`. With `today`, a
    watch-account value the last 90 days came close to (watch_seen) says so in its source signal and
    skips the 120-s check; an age-formula value (SP-294) skips it too — easy runs far below an age
    formula are not a spike, they are why the formula is used."""
    out = []
    v = _f(mhr.get("value"))
    k = mhr.get("source_kind")
    seen = watch_seen(mhr, runs, today)
    if v and seen:
        out.append(signal("source", "hrmax", "weak",
                          _("最大心率 {v:.0f} 來自手錶帳號；近 {days} 天 {date} 的跑步 10 秒平均最高 {s}（差 {d} bpm，"
                            "≤ {lim:.0f} 算接近，推估），當作可信", v=v, days=seen["days"], date=seen["date"],
                            s=seen["value"], d=max(seen["gap"], 0), lim=WATCH_SEEN_BPM),
                          source=_(SRC_SEEN), evidence=seen))
    elif v and k in LOW_HRMAX_SOURCES:
        out.append(signal("source", "hrmax", "weak",
                          _("最大心率來自{src}，不是測試", src=_src_label(k)), estimate=False))
    s120 = sorted(((r["s120"], r["date"]) for r in runs if _f(r.get("s120"))), reverse=True)
    s60 = sorted(((r["s60"], r["date"]) for r in runs if _f(r.get("s60"))), reverse=True)
    if len(s120) < HRMAX_MIN_RUNS or not v:
        return out, None

    def top(xs):
        if len(xs) >= 2 and xs[0][0] - xs[1][0] > HRMAX_OUTLIER_BPM:
            return xs[1]
        return xs[0]
    t120, t60 = top(s120), top(s60) if s60 else (None, None)
    cand = {"value": round(t120[0]), "date": t120[1], "hold_s": HOLD_LONG_S,
            "s60": None if t60[0] is None else round(t60[0]),
            "top": [[d, round(x)] for x, d in s120[:5]], "estimate": True}
    if v - t120[0] > HRMAX_GAP_BPM and not seen and k != "age":
        out.append(signal("sustained", "hrmax", "strong",
                          _("最大心率 {v:.0f}，但 365 天內撐 120 秒的最高心率只有 {s:.0f}（{date}）：差 {d:.0f} bpm > 8（推估），"
                            "高的數字多半是尖峰", v=v, s=t120[0], date=t120[1], d=v - t120[0]),
                          "down", source=_(SRC_HRMAX), evidence=cand))
    elif t60[0] is not None and t60[0] - v > HRMAX_LOW_BPM:
        cand = {**cand, "value": round(t60[0]), "date": t60[1], "hold_s": HOLD_SHORT_S}
        out.append(signal("sustained", "hrmax", "strong",
                          _("撐 60 秒的心率到過 {s:.0f}（{date}），比最大心率 {v:.0f} 還高：最大心率設低了（推估）",
                            s=t60[0], date=t60[1], v=v), "up", source=_(SRC_HRMAX), evidence=cand))
    return out, cand


def rhr_check(rhr: dict) -> list[dict]:
    v = _f(rhr.get("value"))
    if not v:
        return []
    if not RHR_RANGE[0] <= v <= RHR_RANGE[1]:
        return [signal("range", "rhr", "strong", _("靜息心率 {v:.0f} 不太合理（30–90）", v=v))]
    if rhr.get("source_kind") == "watch":
        return [signal("source", "rhr", "hint", _("靜息心率來自手錶帳號"), estimate=False)]
    return []


def confidence(source_kind: Optional[str], signals: list[dict], low_sources=LOW_LTHR_SOURCES) -> str:
    lv = {s["level"] for s in signals}
    if lv & {"error", "strong"} or source_kind in low_sources:
        return "low"
    if "weak" in lv or source_kind in MID_SOURCES:
        return "medium"
    return "high"


def diagnose(lthr_sigs: list[dict], pair_sigs: list[dict], hrmax_sigs: list[dict], support: dict,
             hrmax_source: Optional[str]) -> dict:
    """Which value is likely wrong: {"outlier": lthr | hrmax | both | undetermined | None,
    "tests": [...], "text"}."""
    lthr_bad = [s for s in lthr_sigs if s["id"] in ("long_effort", "race_low", "cp_band", "premise")
                and s["level"] in ("strong", "weak")]
    hr_bad = [s for s in hrmax_sigs if s["id"] == "sustained"]
    inconsistent = [s for s in pair_sigs if s["level"] in ("error", "strong", "weak")]
    lthr_ok = bool(support)
    hr_ok = not hr_bad and hrmax_source == "test"
    if lthr_bad and hr_bad:
        out = "both"
    elif hr_bad:
        out = "hrmax"
    elif lthr_bad:
        out = "lthr"
    elif inconsistent:
        out = "hrmax" if lthr_ok and not hr_ok else "lthr" if hr_ok and not lthr_ok else "undetermined"
    else:
        out = None
    tests = {"hrmax": ["hrmax"], "lthr": ["tt30"], "both": ["hrmax", "tt30"], "undetermined": ["hrmax", "tt30"],
             None: []}[out]
    sup = []
    if support.get("race"):
        sup.append(_("比賽 {n} 次平均心率在 95–103% LTHR", n=len(support["race"])))
    if support.get("cp_band"):
        sup.append(_("CP 附近 {n} 段心率中位數 {m:.0f}", n=support["cp_band"]["n"], m=support["cp_band"]["median"]))
    if support.get("hr60") is not None:
        sup.append(_("涼天 60 分鐘最高平均心率 {v:.0f}", v=support["hr60"]))
    text = {
        "hrmax": _("最可能錯的是最大心率") + (_("（LTHR 有獨立證據：{s}）", s=_("；").join(sup)) if sup else ""),
        "lthr": _("最可能錯的是 LTHR"),
        "both": _("LTHR 和最大心率都有問題"),
        "undetermined": _("LTHR 和最大心率互相矛盾，資料分不出是哪一個錯"),
        None: "",
    }[out]
    return {"outlier": out, "tests": tests, "text": text, "support": support}


TEST_TITLE = {"hrmax": N_("最大心率測試"), "tt30": N_("LTHR 測試（30 分鐘獨跑）")}


def test_title(tests: list) -> str:
    """「建議：做最大心率測試」 in the request's language (the suggestion box builds it again at read time:
    the inputs keep the zh-TW one, SP-810)."""
    names = re.sub(r"(?<=[^\x00-\x7f])(?=[A-Za-z])|(?<=[A-Za-z)])(?=[^\x00-\x7f（）])", " ",
                   _("和").join(_(TEST_TITLE[t]) for t in tests))
    # the space before a Latin name is Chinese typography; English has its own after the colon
    pad = " " if names[:1].isascii() and current_locale() == DEFAULT_LOCALE else ""
    return _("建議：做{tests}", tests=pad + names)


def test_conditions(test: str, hot: Optional[bool], kind: Optional[str], days_to_a: Optional[int],
                    today: dt.date) -> dict:
    """{"notes": [str], "earliest": iso | None, "wait_cool": bool}: < 25 °C for the LTHR test
    (hot → 「等天氣轉涼」, still schedulable), no hard session in the 48 h before, not in the
    taper / race week (earliest = the day after the A race)."""
    notes, earliest = [], None
    if test == "tt30" and hot:
        notes.append(_("最近氣溫 ≥ 25 °C：等天氣轉涼再做比較準（還是可以先排）"))
    notes.append(_("前 {h} 小時不要有長跑、強度課或比賽", h=HARD_GAP_H))
    if (kind in ("taper", "event")) or (days_to_a is not None and 0 <= days_to_a < TAPER_DAYS):
        notes.append(_("減量期／比賽週不測，賽後再測"))
        if days_to_a is not None and days_to_a >= 0:
            earliest = (today + dt.timedelta(days=days_to_a + 1)).isoformat()
    return {"notes": notes, "earliest": earliest, "wait_cool": bool(test == "tt30" and hot)}


def assess(lthr: dict, mhr: dict, rhr: dict, today: dt.date, runs: list[dict], easy_caps: dict,
           cp_now: Optional[float] = None, brk: Optional[dict] = None, cool: Optional[dict] = None,
           hot: Optional[bool] = None, kind: Optional[str] = None, days_to_a: Optional[int] = None,
           hr_model: str = "lthr", tested: Optional[set] = None) -> dict:
    """The whole check on plain inputs (pure; module doc). `lthr` = {"value", "source_kind",
    "date", "cp_at_date", "label"}; `mhr` / `rhr` = {"value", "source_kind", "label"}; `runs`
    as effort_signals; `tested` = tests done since the signals (no suggestion for them)."""
    lv = _f(lthr.get("value"))
    ev_from = (today - dt.timedelta(days=EFFORT_DAYS)).isoformat()
    recent = [r for r in runs if r.get("date", "") >= ev_from]
    lsig = source_signals(lthr) + premise_signal(lthr, cp_now)
    support: dict = {}
    if lv:
        es, support = effort_signals(lv, recent)
        lsig += es
    lsig += event_signals(lthr, today, cp_now, brk, cool)
    pair = consistency_signals(lv, _f(mhr.get("value")), _f(rhr.get("value")), easy_caps)
    hsig, cand = hrmax_check(mhr, runs, today)
    seen = watch_seen(mhr, runs, today)
    if seen:
        mhr = {**mhr, "seen": seen}
    rsig = rhr_check(rhr)
    dg = diagnose(lsig, pair, hsig, support, mhr.get("source_kind"))
    # the consistency signals count against the value the diagnosis blames
    for s in pair:
        to = {"hrmax": ["hrmax"], "lthr": ["lthr"]}.get(dg["outlier"], ["lthr", "hrmax"])
        for t in to:
            (lsig if t == "lthr" else hsig).append({**s, "target": t})
    lconf = confidence(lthr.get("source_kind"), lsig)
    hconf = confidence(WATCH_SEEN if seen else mhr.get("source_kind"), hsig, LOW_HRMAX_SOURCES) \
        if mhr.get("value") else "low"
    # suggestions: the diagnosis, else a low-confidence value (a low source alone → low priority)
    tests = list(dg["tests"])
    if not tests:
        if lconf != "high" and lv:
            tests.append("tt30")
        if hconf == "low" and mhr.get("value"):
            tests.insert(0, "hrmax")
    tests = [t for t in tests if t not in (tested or set())]
    rconf = confidence(rhr.get("source_kind"), rsig, ()) if rhr.get("value") else None
    auto = auto_pick(lthr, lconf, lsig, mhr, hconf, rhr, rconf, today)
    eff = auto["model"] if hr_model == "auto" else hr_model
    if lthr.get("test_from") and today.isoformat() < lthr["test_from"]:
        # SP-289 (owner 2026-10-06): a new runner is suggested the LTHR test only from week 5 (week 2
        # with ≥ 3 h a week and a race result reported) — cold_start.lthr_test_from
        tests = [t for t in tests if t != "tt30"]
    firm = any(s["level"] in ("error", "strong") for s in lsig + hsig if s["id"] != "source") or \
        bool(dg["outlier"] and dg["outlier"] != "undetermined")
    sugs = []
    if tests:
        reasons = [s["text"] for s in lsig + hsig if s["level"] != "hint"][:4]
        conds = {t: test_conditions(t, hot, kind, days_to_a, today) for t in tests}
        earliest = max((c["earliest"] for c in conds.values() if c["earliest"]), default=None)
        title = test_title(tests)
        # SP-493: the one LTHR reminder (the box, 稍後提醒) says first which zones the 課表 uses and what a test
        # changes (the box shows the first lines of a row's reason)
        note = [zone_note(eff, hr_model == "auto")] if "tt30" in tests else []
        sugs.append({"id": "thr_check:" + "+".join(tests), "kind": "test_suggestion", "tests": tests,
                     "title": title, "text": _("；").join(note + ([dg["text"]] if dg["text"] else []) + reasons),
                     "earliest": earliest, "detected": today.isoformat(),
                     # M_() (SP-810): the inputs keep it in zh-TW; the suggestion box shows it in the request's
                     # language (engine/stored_text: the test's name re-rendered, the notes read back one by one)
                     "conditions": [M_("{test}：{how}", test=M_(TEST_TITLE[t]), how=_("；").join(conds[t]["notes"]))
                                    for t in tests],
                     "wait_cool": any(c["wait_cool"] for c in conds.values()),
                     "caveat": _(SRC_HRMAX) if "hrmax" in tests else _(SRC_FRIEL), "estimate": True,
                     "source": _(SRC_FRIEL), "evidence": {"diagnosis": dg["outlier"]},
                     "links": [schedule_link(t, earliest) for t in tests],
                     **({} if firm else {"priority": "low"})})
    warn = {"lthr": lthr_warn(lthr.get("source_kind"), lconf, lsig),
            "hrmax": {"low": hconf == "low" and eff in ("hrr", "hrmax"),
                      "text": _("最大心率可信度低：儲備心率／最大心率區間的目標可能不準，測準之前建議改用乳酸閾區間")},
            # SP-809: the 自動 pick too — rewarn() re-applies the warning under another setting
            "model": eff, "setting": hr_model, "auto": auto["model"]}
    return {"lthr": {**lthr, "confidence": lconf, "signals": lsig},
            "hrmax": {**mhr, "confidence": hconf, "signals": hsig, "candidate": cand},
            "rhr": {**rhr, "confidence": rconf, "signals": rsig},
            "diagnosis": dg, "suggestions": sugs, "warn": warn, "auto": auto}


# ---------------------------------------------------------------------------
# 自動 課表心率區間 (SP-493; owner 2026-10-14): which zone model the numbers support
# ---------------------------------------------------------------------------

AUTO_TRUSTED_SOURCES = ("test", "manual", "wko5")    # dated LTHRs a person measured / entered
AUTO_WHY = {
    "lthr_test": N_("LTHR {v:.0f} 是 {date} 的測試（半年內）"),
    "lthr_manual": N_("LTHR {v:.0f} 是你填的（{date}，半年內）"),
    "lthr_estimate": N_("LTHR {v:.0f} 是自動估算，跑步資料沒有跟它矛盾的地方"),
    "hrr": N_("{lthr}；最大心率 {mhr:.0f}、靜息心率 {rhr:.0f} 可信"),
    # SP-493 R1: a watch-account max HR believed because a recent run came close to it
    "hrr_seen": N_("{lthr}；最大心率 {mhr:.0f}（手錶，{date} 的跑步 10 秒平均最高 {s}）、靜息心率 {rhr:.0f} 可信"),
    "hrmax": N_("{lthr}；{why}"),
    "lthr_only": N_("{lthr}；沒有最大心率，只能用乳酸閾值區間"),
}
AUTO_NO_LTHR = {
    "none": N_("沒有 LTHR"),
    "old": N_("LTHR 的測試超過半年（{date}）"),
    "low": N_("LTHR 可信度低"),
    "estimate": N_("LTHR 是自動估算、有跟它矛盾的資料"),
    "source": N_("LTHR 沒有測過（{src}）"),
}


# SP-806: why a max HR is 低, in one short sentence for the 自動 reason — its full source (the age
# formula's long one, SP-294) is on the 最大心率 row of the same card, so the reason never repeats it
MHR_LOW_WHY = {
    "age": N_("最大心率 {v:.0f} 是年齡公式推估"),
    "estimate": N_("最大心率 {v:.0f} 是跑步紀錄推估"),
    "watch": N_("最大心率 {v:.0f} 來自手錶，近 {days} 天沒有跑步 10 秒平均到 {lo:.0f} 以上"),
    "other": N_("最大心率 {v:.0f} 跟跑步紀錄對不上"),
}


def _mhr_low_why(mhr: dict, mv: float) -> str:
    """MHR_LOW_WHY for a 低 max HR: by its source when that alone makes it 低 (LOW_HRMAX_SOURCES; a
    watch value the last WATCH_SEEN_DAYS came close to is not), else the runs' evidence against it."""
    kind = mhr.get("source_kind")
    if kind == "watch" and mhr.get("seen"):
        kind = "other"
    return _(MHR_LOW_WHY.get(kind, MHR_LOW_WHY["other"]), v=mv, days=WATCH_SEEN_DAYS, lo=mv - WATCH_SEEN_BPM)


def auto_pick(lthr: dict, lconf: str, lsig: list[dict], mhr: dict, hconf: str, rhr: dict,
              rconf: Optional[str], today: dt.date) -> dict:
    """The 自動 課表心率區間 (pure): {"model": lthr | hrr | hrmax, "why": code, "reason": text}.

    1. LTHR reliable → lthr: a test or a value you entered (AUTO_TRUSTED_SOURCES) dated within
       hr_profile.AUTO_LTHR_DAYS whose confidence is not low; or an automatic estimate with no
       signal against it but its source (confidence() keeps every estimate low by its source alone,
       so 「自動估算可信度高」 = nothing else against it).
    2. else a max HR and a resting HR whose confidence is not low → hrr (a watch-account max HR is not
       low once a run of the last 90 days came within 5 bpm of it — watch_seen, SP-493 R1);
    3. else a max HR → hrmax; without one, lthr (the zones fall back to LTHR anyway)."""
    from backend.engine import hr_profile as HP
    lv = _f(lthr.get("value"))
    kind = lthr.get("source_kind")
    date = str(lthr.get("date") or "")[:10]
    age = None
    try:
        age = (today - dt.date.fromisoformat(date)).days if date else None
    except ValueError:
        age = None
    if lv and kind in AUTO_TRUSTED_SOURCES and age is not None and age <= HP.AUTO_LTHR_DAYS and lconf != "low":
        why = "lthr_test" if kind == "test" else "lthr_manual"
        return {"model": "lthr", "why": why, "reason": _(AUTO_WHY[why], v=lv, date=date)}
    others = [s for s in lsig if s.get("id") != "source" and s.get("level") in ("error", "strong", "weak")]
    if lv and kind == "estimate" and not others:
        return {"model": "lthr", "why": "lthr_estimate", "reason": _(AUTO_WHY["lthr_estimate"], v=lv)}
    if not lv:
        no = _(AUTO_NO_LTHR["none"])
    elif kind in AUTO_TRUSTED_SOURCES and age is not None and age > HP.AUTO_LTHR_DAYS:
        no = _(AUTO_NO_LTHR["old"], date=date)
    elif kind == "estimate":
        no = _(AUTO_NO_LTHR["estimate"])
    elif kind in LOW_LTHR_SOURCES:
        no = _(AUTO_NO_LTHR["source"], src=_src_label(kind))
    else:
        no = _(AUTO_NO_LTHR["low"])
    mv, rv = _f(mhr.get("value")), _f(rhr.get("value"))
    if mv and hconf != "low" and rv and rconf not in (None, "low") and mv - rv >= 40:
        seen = mhr.get("seen")
        if seen:
            return {"model": "hrr", "why": "hrr", "reason": _(AUTO_WHY["hrr_seen"], lthr=no, mhr=mv, rhr=rv,
                                                                date=seen["date"], s=seen["value"])}
        return {"model": "hrr", "why": "hrr", "reason": _(AUTO_WHY["hrr"], lthr=no, mhr=mv, rhr=rv)}
    if mv:
        if hconf == "low":
            why = _mhr_low_why(mhr, mv)
        elif not rv:
            why = _("沒有靜息心率")
        else:
            why = _("靜息心率 {v:.0f} 不太可信", v=rv)
        return {"model": "hrmax", "why": "hrmax", "reason": _(AUTO_WHY["hrmax"], lthr=no, why=why)}
    return {"model": "lthr", "why": "lthr_only", "reason": _(AUTO_WHY["lthr_only"], lthr=no)}


def auto_choice(ds, plan, today: dt.date) -> Optional[dict]:
    """auto_pick on the Dataset (check's numbers, its memo); None when the check fails."""
    try:
        return check(ds, plan, today).get("auto")
    except Exception:                       # noqa: BLE001 — the caller falls back to the LTHR model
        return None


ZONE_NOW = N_("課表目前用{model}區間")
ZONE_TEST_EFFECT = {
    "lthr": N_("測完套用後，課表的心率目標、訓練負荷（Training load）和活動判讀都用新的 LTHR"),
    "other": N_("課表的心率目標不靠 LTHR；測完套用後，訓練負荷（Training load）、活動判讀、比賽計算機的換算會變準，"
                "LTHR 可信後「自動」區間也會改用乳酸閾值區間"),
    "locked": N_("課表的心率目標不靠 LTHR；測完套用後，訓練負荷（Training load）、活動判讀、比賽計算機的換算會變準"),
}


def zone_note(model: str, auto: bool) -> str:
    """The 「目前用哪種區間、測了會怎樣」 line of the LTHR test suggestion (SP-493)."""
    from backend.engine import hr_profile as HP
    name = {"lthr": _("乳酸閾值"), "hrr": _("儲備心率"), "hrmax": _("最大心率")}.get(model, _(HP.MODEL_SHORT.get(model, model)))
    now = _(ZONE_NOW, model=name) + (_("（自動）") if auto else "")
    eff = _(ZONE_TEST_EFFECT["lthr" if model == "lthr" else "other" if auto else "locked"])
    return now + _("；") + eff


# ---------------------------------------------------------------------------
# 「安排課表」 deep links (SP-39: quality_gate.schedule_action)
# ---------------------------------------------------------------------------

TEST_TEMPLATE = {"tt30": ("lib:friel_lthr30", "race"), "hrmax": ("lib:maxhr_hill", None)}


def schedule_link(test: str, day: Optional[str] = None) -> dict:
    from backend.engine.quality_gate import schedule_action
    key, proto = TEST_TEMPLATE[test]
    a = schedule_action("template", key, proto)
    if day:
        a["href"] += f"&day={day}"
    return {**a, "test": test, "label": _("安排課表：{test}", test=_(TEST_TITLE[test]))}


# ---------------------------------------------------------------------------
# test results (pure): Friel's 30-min TT and the max-HR test
# ---------------------------------------------------------------------------

def tt30_result(t, hr, power=None, speed=None, cp: Optional[float] = None) -> Optional[dict]:
    """The 30-min all-out block (the best 30-min mean power, else speed, else HR):
    {"lthr" = mean HR of its minutes 10–30, "hr30", "power", "vs_cp", "start_s"}."""
    c = clean_hr(t, hr, None, speed)
    if c is None:
        return None
    g, y = c
    if len(g) < TT30_S:
        return None
    from backend.engine.session_stimulus import _grid
    tt = np.asarray([np.nan if v is None else v for v in t], float)
    p1 = _grid(tt, power, g) if power is not None else None
    v1 = _grid(tt, speed, g) if speed is not None else None
    key = p1 if p1 is not None and np.isfinite(p1).sum() > TT30_S * 0.8 else \
        v1 if v1 is not None and np.isfinite(v1).sum() > TT30_S * 0.8 else y
    fin = np.isfinite(key)
    cs = np.concatenate([[0.0], np.cumsum(np.where(fin, key, 0.0))])
    cn = np.concatenate([[0], np.cumsum(fin.astype(int))])
    s = cs[TT30_S:] - cs[:-TT30_S]
    n = cn[TT30_S:] - cn[:-TT30_S]
    ok = n >= 0.8 * TT30_S
    if not ok.any():
        return None
    i = int(np.argmax(np.where(ok, s / np.maximum(n, 1), -np.inf)))
    last = y[i + TT30_SKIP_S:i + TT30_S]
    lf = last[np.isfinite(last)]
    if lf.size < TT30_HR_COVER * (TT30_S - TT30_SKIP_S):
        return None
    whole = y[i:i + TT30_S]
    pw = float(np.nanmean(p1[i:i + TT30_S])) if p1 is not None and np.isfinite(p1[i:i + TT30_S]).any() else None
    return {"lthr": round(float(lf.mean())), "hr30": round(float(np.nanmean(whole)), 1), "start_s": float(i),
            "power": None if pw is None else round(pw), "vs_cp": None if pw is None or not cp else round(pw / cp - 1, 3)}


def hrmax_result(t, hr, cadence_spm=None, speed_kmh=None) -> Optional[dict]:
    """The filtered peak: the highest HR held ≥ 5 s (and the best 10-s mean, s10 — SP-493 R2, the same
    peak as estimate_mhr / watch_seen) after spikes / cadence lock."""
    from backend.engine import hr_quality as HQ
    c = clean_hr(t, hr, cadence_spm, speed_kmh)
    if c is None:
        return None
    s5, s10 = held_peak(c[1], PEAK_HOLD_S), HQ.rolling_mean_peak(c[1], PEAK_MEAN_S)
    if s5 is None:
        return None
    return {"value": round(s5), "s10": None if s10 is None else round(s10)}


def result_apply(kind: str, r: dict, date: str) -> Optional[dict]:
    """POST /api/v1/plan/thresholds/apply-estimate body (never sent by the app itself)."""
    if kind == "tt30" and r.get("lthr"):
        return {"lthr": r["lthr"], "date": date, "lthr_method": "friel30",
                "note": _("Friel 30 分鐘測試 {date}：第 10–30 分平均心率", date=date)}
    if kind == "hrmax" and r.get("value"):
        return {"mhr": r["value"], "date": date, "mhr_method": "test",
                "note": _("最大心率測試 {date}：撐 ≥ 5 秒的最高心率（濾掉尖峰）", date=date)}
    return None


def test_kind(titles: list[str]) -> Optional[str]:
    for t in titles:
        if not t:
            continue
        if HRMAX_TITLE.search(t):
            return "hrmax"
        if TT30_TITLE.search(t):
            return "tt30"
    return None


# ---------------------------------------------------------------------------
# the dataset side
# ---------------------------------------------------------------------------

RUN_KEY = "thr_conf_run_v3"      # v2 (SP-265): the shared HR cleaning (hr_quality.clean, with speed);
                                 # v3 (SP-493 R2): s10 is the best 10-s mean


def _ch(ds, w, name):
    try:
        return ds.channel(w.idx, name)
    except Exception:                       # noqa: BLE001
        return None


def _cad_spm(ds, w):
    c = _ch(ds, w, "cadence")
    if c is None:
        return None
    return [None if v is None else float(v) * 2.0 for v in c]      # strides → steps (workout_review)


def _summary(ds, w, pon: bool = True) -> Optional[dict]:
    """run_summary of one run; `pon` False (SP-952: not judged by power — its date's CP stale, no power
    meter, watch power): no power and no CP, so no CP-band evidence from it."""
    cp = None
    if pon:
        try:
            cp = _f(ds.cp(w))
        except Exception:                   # noqa: BLE001
            cp = None
    road = "runningtrail" not in (w.tags or [])
    return run_summary(_ch(ds, w, "elapsedtime"), _ch(ds, w, "heartrate"),
                       _ch(ds, w, "power") if road and pon else None, _cad_spm(ds, w), cp, _ch(ds, w, "speed"))


def _temp_class(h: Optional[dict]) -> Optional[str]:
    if not h or h.get("src") == "season":
        return None
    from backend.engine import zone_events as ZE
    t, hd = _f(h.get("temp_c")), _f(h.get("hadley"))
    if t is None and hd is None:
        return None
    if ZE._cool(t if t is not None else 0.0, hd):
        return "cool"
    return "hot"


def _race(ds, w, title: str) -> bool:
    from backend.engine import workout_review as WR
    iso = WR._wdate(w).isoformat()
    plan = getattr(ds, "plan", None)
    if any(e.date == iso and e.kind in ("race", "road") for e in getattr(plan, "events", None) or []):
        return True
    return bool(RACE_WORDS.search(title or ""))


def gather_runs(ds, today: dt.date, acts: Optional[list] = None) -> list[dict]:
    """effort_signals' rows for the runs of the last 365 days (cached per run)."""
    from backend.engine import workout_review as WR
    from backend.engine import zone_events as ZE
    from backend.engine.wko5expr.dataset import date_to_day
    tday = math.floor(date_to_day(today))
    runs = [w for w in ds.workouts if w.sport == "run" and tday - HRMAX_DAYS < math.floor(w.day) <= tday]
    if acts is None:
        try:
            from backend.engine import heat_data as HD
            acts = HD.exposures()[0]
        except Exception:                   # noqa: BLE001
            acts = []
    try:
        heat = ZE.run_heat(ds, runs, acts)
    except Exception:                       # noqa: BLE001
        heat = {}
    out = []
    for w in runs:
        cached = getattr(ds, "cached_series", None)
        try:
            from backend.engine import power_state as PST
            pon = PST.activity_power(ds, w, today)
        except Exception:                   # noqa: BLE001
            pon = True
        if not cached:
            s = _summary(ds, w, pon)
        elif pon:
            s = cached(RUN_KEY, w, lambda w=w: _summary(ds, w))
        else:                               # SP-952: a run not judged by power keys its own row
            s = cached(RUN_KEY, w, lambda w=w: _summary(ds, w, False), extra={"power_on": False})
        if not s:
            continue
        title = WR._title(w)
        out.append({**s, "date": WR._wdate(w).isoformat(), "idx": w.idx, "race": _race(ds, w, title),
                    "temp": _temp_class(heat.get(w.idx)), "title": title})
    if hasattr(ds, "flush_series"):
        ds.flush_series()
    return out


def recent_hot(runs: list[dict], today: dt.date) -> Optional[bool]:
    """Were the road runs of the last 14 days mostly hot? None without temperatures."""
    lo = (today - dt.timedelta(days=HOT_LOOKBACK_DAYS)).isoformat()
    xs = [r["temp"] for r in runs if r.get("date", "") >= lo and r.get("temp")]
    if not xs:
        return None
    return sum(1 for x in xs if x == "hot") > len(xs) / 2.0


def _test_from(ds, today: dt.date) -> dict:
    """{"test_from": ISO} — the first day a new runner is suggested the LTHR test (SP-289,
    cold_start.lthr_test_from); {} for a runner with history (no limit) or on any error."""
    try:
        from backend.engine import cold_start as CS
        d = CS.lthr_test_from(ds, today)
    except Exception:                       # noqa: BLE001 — the check never fails on it
        d = None
    return {"test_from": d} if d else {}


def lthr_info(ds, plan, today: dt.date) -> dict:
    return {**_lthr_info(ds, plan, today), **_test_from(ds, today)}


def _lthr_info(ds, plan, today: dt.date) -> dict:
    from backend.engine import hr_profile as HP
    from backend.engine.planning import threshold_row
    r = threshold_row(plan, "lthr", today) if plan is not None else None
    if r is not None:
        m = r["method"]
        kind = "estimate" if m == "estimate" else "test" if m in ("friel30", "lab", "race") else "manual"
        cp0 = plan.threshold_on("cp", dt.date.fromisoformat(r["date"]))
        return {"value": r["value"], "source_kind": kind, "date": r["date"], "label": r["label"],
                "method": m, "cp_at_date": cp0}
    # SP-289: the 0.90 × max-HR prior — the dataset's (fitdataset.lthr_prior, in effect until a real
    # LTHR) or, before any run, hr_profile.lthr_prior; a low source from the start
    pri = getattr(ds, "lthr_prior", None)
    iso = today.isoformat()
    if isinstance(pri, dict) and pri.get("from", "") <= iso < (pri.get("until") or "9999-12-31"):
        return {"value": _f(pri.get("value")), "source_kind": "prior", "date": None,
                "label": _(HP.LTHR_PRIOR_SOURCE), "cp_at_date": None}
    hist = (getattr(getattr(ds, "athlete", None), "settings", None) or {}).get("runthr") or []
    if not hist:
        try:
            p0 = HP.lthr_prior(ds, today)
        except Exception:                   # noqa: BLE001
            p0 = None
        if p0:
            return {"value": p0["value"], "source_kind": "prior", "date": None,
                    "label": _(HP.LTHR_PRIOR_SOURCE), "cp_at_date": None}
        return {"value": None, "source_kind": None, "date": None, "label": None}
    d, v = max(((d, v) for d, v in hist if d <= today), default=hist[0])
    default = all(x == dt.date(1980, 1, 1) for x, _v in hist)
    return {"value": _f(v), "source_kind": "default" if default else "wko5",
            "date": None if default else d.isoformat(), "label": _("對照資料夾設定"), "cp_at_date": None}


def mhr_info(ds, today: dt.date, acc=None) -> dict:
    from backend.engine import hr_profile as HP
    m = HP.max_hr(ds, today, acc)
    kind = {"coros": "watch", "estimate": "estimate", "age": "age"}.get(m.get("kind"))
    if m.get("kind") == "manual":
        meth = m.get("method")
        kind = "test" if meth in ("test", "race", "lab") else "estimate" if meth == "estimate" else "manual"
    return {"value": m.get("value"), "source_kind": kind, "label": m.get("source")}


def rhr_info(ds, today: dt.date, acc=None) -> dict:
    from backend.engine import hr_profile as HP
    r = HP.rest_hr(ds, today, acc)
    return {"value": r.get("value"), "source_kind": {"coros": "watch", "manual": "manual"}.get(r.get("kind")),
            "label": r.get("source")}


def easy_caps(lthr: Optional[float], mhr: Optional[float], rhr: Optional[float], acc=None,
              aet: Optional[float] = None) -> dict:
    """The easy-run cap (Z2 top) of each 課表心率區間 model the data allows, + a measured AeT."""
    from backend.engine import hr_profile as HP
    out = {}
    for m in HP.PLAN_MODELS:
        z = HP.zone_rows(m, lthr, mhr, rhr, acc)
        if "rows" in z:
            out[_(HP.MODEL_SHORT[m])] = float(HP.band(z["rows"], 2, 2)[1])
    if aet:
        out[_("實測 AeT")] = float(aet)
    return out


def tested_since(plan, since: str) -> set:
    from backend.engine import zone_events as ZE
    out = ZE.tested_since(plan, since)
    for t in getattr(plan, "thresholds", None) or []:
        if (t.date or "")[:10] >= since and t.mhr is not None and getattr(t, "mhr_method", None) in ("test", "race", "lab"):
            out.add("hrmax")
    return out


def test_results(ds, plan, today: dt.date, days: int = RESULT_DAYS) -> list[dict]:
    """The latest LTHR 30-min / max-HR test activities of the last `days`: a planned test
    session done by the activity, or the activity's title, says which (never a guess
    from the data). Each: {kind, date, idx, result, apply, applied}."""
    from backend.engine import workout_review as WR
    from backend.engine.wko5expr.dataset import date_to_day
    tday = math.floor(date_to_day(today))
    sess = WR._plan_test_sessions(ds)
    found: dict = {}
    for w in sorted(ds.workouts, key=lambda x: x.day):
        if w.sport != "run" or not (tday - days < math.floor(w.day) <= tday):
            continue
        iso = WR._wdate(w).isoformat()
        titles = [s.get("title") or "" for s in sess if WR._done_by_this(s, w, iso)] + [WR._title(w)]
        k = test_kind(titles)
        if not k:
            continue
        t, hr = _ch(ds, w, "elapsedtime"), _ch(ds, w, "heartrate")
        if k == "tt30":
            cp = None
            try:
                cp = _f(ds.cp(w))
            except Exception:               # noqa: BLE001
                pass
            r = tt30_result(t, hr, _ch(ds, w, "power"), _ch(ds, w, "speed"), cp)
        else:
            r = hrmax_result(t, hr, _cad_spm(ds, w), _ch(ds, w, "speed"))
        if not r:
            found[k] = {"kind": k, "date": iso, "idx": w.idx, "result": None, "apply": None, "applied": False,
                        "reason": _("資料不足，算不出結果（心率斷掉或不到 30 分鐘）")}
            continue
        field_ = "lthr" if k == "tt30" else "mhr"
        applied = any(getattr(x, field_, None) is not None and (x.date or "")[:10] >= iso
                      for x in getattr(plan, "thresholds", None) or [])
        found[k] = {"kind": k, "date": iso, "idx": w.idx, "result": r, "applied": applied,
                    "apply": None if applied else result_apply(k, r, iso)}
    return list(found.values())


def _cp_now(ds, plan, today: dt.date) -> Optional[float]:
    """The plan's CP on `today`, else the dataset's CP of the latest run. SP-952: None when power is
    not in effect today (power_state.day_power: no power meter, or the CP stale) — no CP evidence
    (premise, cp_change) for or against the LTHR then."""
    try:
        from backend.engine import power_state as PST
        if not PST.day_power(ds, today, today):
            return None
    except Exception:                       # noqa: BLE001 — can't tell: as before
        pass
    cp_now = plan.threshold_on("cp", today) if plan is not None else None
    if cp_now is None:
        rs = [w for w in ds.workouts if w.sport == "run"]
        try:
            cp_now = _f(ds.cp(rs[-1])) if rs else None
        except Exception:                   # noqa: BLE001
            cp_now = None
    return cp_now


# The signals that are EVIDENCE against the LTHR (not its source, its age, a break or the
# season): they invalidate a measured LTHR for the Zone 5 gate's UA path (quality_gate.lthr_invalid;
# owner 2026-10-05). A hot / unknown-temperature long effort is only a hint and doesn't count.
EVIDENCE_IDS = ("long_effort", "race_low", "cp_band", "cp_change")


def lthr_evidence(ds, plan, today: dt.date, runs: Optional[list] = None) -> list[dict]:
    """The evidence signals (EVIDENCE_IDS, level weak or above) against the LTHR in effect from
    the runs AFTER its date (within EFFORT_DAYS): 4 a long effort above it in a cool run, 5 a
    40–60-min race < 95 % of it, 6 the CP-band cross-check; 7 the CP changed > 5 % since its
    date. A dateless LTHR reads the whole window. `runs`: gather_runs' rows (default: gathered)."""
    lt = lthr_info(ds, plan, today)
    lv = _f(lt.get("value"))
    if not lv or lt.get("source_kind") == "default":
        return []
    since = str(lt.get("date") or "")[:10]
    lo = (today - dt.timedelta(days=EFFORT_DAYS)).isoformat()
    rows = gather_runs(ds, today) if runs is None else runs
    rs = [r for r in rows if r.get("date", "") >= lo and (not since or r.get("date", "") > since)]
    sigs, _support = effort_signals(lv, rs)
    sigs += [s for s in event_signals(lt, today, _cp_now(ds, plan, today)) if s["id"] == "cp_change"]
    return [s for s in sigs if s["id"] in EVIDENCE_IDS and s["level"] in ("error", "strong", "weak")]


def check(ds, plan, today: dt.date, brk: Optional[dict] = None, cool: Optional[dict] = None,
          kind: Optional[str] = None, days_to_a: Optional[int] = None, acts: Optional[list] = None) -> dict:
    """assess() on the dataset: the thresholds in effect, the runs, the test results."""
    memo = getattr(ds, "memo", None)
    import json
    from backend.engine import hr_profile as HP
    # the 課表心率區間 and the watch account (HP.stamp) too: a model switch keeps the Dataset (SP-361)
    mk = ("threshold_confidence", today.isoformat(), json.dumps(
        [t.__dict__ for t in getattr(plan, "thresholds", None) or []], sort_keys=True, default=str),
        len(getattr(ds, "workouts", []) or []), kind, days_to_a, HP.stamp(),
        current_locale())       # its texts are in the request's language (SP-493: an English page got Chinese)
    if isinstance(memo, dict) and mk in memo:
        return memo[mk]
    acc = HP.account()
    lt = lthr_info(ds, plan, today)
    mh, rh = mhr_info(ds, today, acc), rhr_info(ds, today, acc)
    runs = gather_runs(ds, today, acts)
    cp_now = _cp_now(ds, plan, today)
    aet = None
    from backend.engine.planning import threshold_row
    ar = threshold_row(plan, "aethr", today) if plan is not None else None
    if ar and ar["measured"]:
        aet = ar["value"]
    caps = easy_caps(_f(lt.get("value")), _f(mh.get("value")), _f(rh.get("value")), acc, aet)
    since = lt.get("date") or "0000"
    out = assess(lt, mh, rh, today, runs, caps, cp_now, brk, cool, recent_hot(runs, today), kind, days_to_a,
                 HP.plan_model(), tested_since(plan, max(since, (today - dt.timedelta(days=14)).isoformat())))
    out["test_results"] = test_results(ds, plan, today)
    out["easy_caps"] = caps
    out["cp_now"] = cp_now
    if isinstance(memo, dict):
        memo[mk] = out
    return out


def lthr_warn(source_kind: Optional[str], conf: str, sigs: list[dict]) -> dict:
    """The editor's LTHR badge (SP-277; lthr-low-confidence-testing.md §1.1, §6.1 第 4 點):
    {"low", "text" (why + how it goes away), "note"}. Only the source as the reason (an
    estimate / the watch / WKO5's default, nothing else against it) → the actionable text: easy
    runs can go by the talk test, a 30-minute test makes it go away. Other reasons: the first
    one, then the same way out. A manual LTHR stays medium (no badge) but carries the small
    「手動輸入，沒有驗證」 note (owner 2026-10-06)."""
    out = {"low": conf == "low", "text": "", "note": _("手動輸入，沒有驗證") if source_kind == "manual" else ""}
    if conf != "low":
        return out
    reasons = [s for s in sigs if s.get("level") != "hint"]
    if source_kind in LOW_LTHR_SOURCES and all(s.get("id") == "source" for s in reasons):
        out["text"] = (_("LTHR 是估算的；輕鬆跑可以改用講話測試的配速，做一次 30 分鐘測試後這個提醒會消失")
                       if source_kind == "estimate" else
                       _("LTHR 來自{src}，沒有測過；輕鬆跑可以改用講話測試的配速，做一次 30 分鐘測試後這個提醒會消失",
                         src=_src_label(source_kind)))
    else:
        out["text"] = _("LTHR 可信度低：心率目標可能不準（{why}）；做一次 30 分鐘 LTHR 測試並套用後，這個提醒會消失",
                        why=(reasons[0]["text"] if reasons else sigs[0]["text"] if sigs else ""))
    return out


EDITOR_BADGE = False     # SP-493 (owner 2026-10-14): the LTHR / max-HR reminder is the box's one row only


def rewarn(chk: Optional[dict], setting: str) -> Optional[dict]:
    """SP-809: check()'s `warn` under another 課表心率區間 setting (auto | lthr | hrr | hrmax), from what
    the check kept — the max HR's confidence and the 自動 pick, neither depends on the setting. For the
    overview status shown stale after a model switch (api/overview._stale_status). None when it
    cannot be told (no warn, or a 自動 setting without the pick: a status kept before SP-809)."""
    w = (chk or {}).get("warn")
    if not isinstance(w, dict):
        return None
    eff = w.get("auto") if setting == "auto" else setting
    if eff not in ("lthr", "hrr", "hrmax"):
        return None
    hconf = ((chk or {}).get("hrmax") or {}).get("confidence")
    return {**w, "hrmax": {**(w.get("hrmax") or {}), "low": hconf == "low" and eff in ("hrr", "hrmax")},
            "model": eff, "setting": setting}


def warn_of(chk: Optional[dict]) -> Optional[dict]:
    """The badge data for HR-target templates / sessions (workout_editor.js), or None: a low
    LTHR / max HR, or a manual LTHR's 「手動輸入，沒有驗證」 note. SP-493: none any more
    (EDITOR_BADGE) — 「LTHR 不準／要重測」 is said once, in the suggestion box (稍後提醒 there)."""
    if not chk or not EDITOR_BADGE:
        return None
    w = chk.get("warn") or {}
    lt = w.get("lthr") or {}
    if not (lt.get("low") or lt.get("note") or (w.get("hrmax") or {}).get("low")):
        return None
    return w


# the test sessions (SP-274 / SP-277; lthr-low-confidence-testing.md §6.1 第 5 點): 90-minute, UA,
# Evoke, Friel 30-min, max-HR — they don't depend on LTHR or they are the LTHR test, so no warning
TEST_SESSION_TITLE = re.compile(r"飄移測試|LTHR\s*測試|閾值心率測試|CP\s*測試|最大心率測試|"
                                r"max(imum)?\s*h(eart\s*)?r(ate)?\s*test|hrmax\s*test", re.I)


def is_test_session(s: Optional[dict]) -> bool:
    """A test session: kind test (the 測試 kind: CP / AeT tests and the test templates — Friel 30′,
    max HR), or a test's title on another kind."""
    s = s or {}
    return s.get("kind") == "test" or bool(TEST_SESSION_TITLE.search(str(s.get("title") or "")))


def _items(items: Optional[list]) -> list:
    out = []
    for it in items or ():
        out += _items(it.get("items")) if it.get("kind") == "repeat" else [it]
    return out


def lthr_step(item: dict, resolved_type: Optional[str] = None, aet_measured: bool = False) -> bool:
    """Is this step's HR target worked out from LTHR (SP-277)? Not when it doesn't resolve to HR
    (`resolved_type`: workout_steps.view's type; None = the step's own target type), not a bpm
    range typed in (hr / abs), not the easy-run cap when that cap is a measured AeT (an
    「輕鬆」 step or the AeT zone). Zones / % LTHR / an interval band on HR / the easy-run cap
    without a measured AeT (0.89 × LTHR or the Z2 top): yes."""
    tg = item.get("target") or {}
    ty = resolved_type or tg.get("type")
    if ty != "hr":
        return False
    if tg.get("type") == "hr" and tg.get("mode") == "abs":
        return False
    easy = (tg.get("type") == "auto" and tg.get("intent") == "easy") or \
        (tg.get("type") == "hr" and tg.get("mode") == "zone" and tg.get("zone") == "aet")
    return not (easy and aet_measured)


def session_warn(warn: Optional[dict], s: Optional[dict], items: Optional[list] = None,
                 resolved: Optional[dict] = None, aet_measured: bool = False) -> Optional[dict]:
    """warn_of's badge for one session in the editor (POST /steps/check), or None: never on a
    test session (90-minute / UA / Evoke / Friel 30′ / max HR); otherwise only when a step's HR
    target is worked out from LTHR (lthr_step; `resolved` = workout_steps.view's by-id dict)."""
    if not warn or not EDITOR_BADGE or is_test_session(s):
        return None
    res = resolved or {}
    if not any(lthr_step(it, (res.get(it.get("id")) or {}).get("type") if resolved is not None else None,
                         aet_measured) for it in _items(items)):
        return None
    return warn
