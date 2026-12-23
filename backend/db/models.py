from datetime import datetime, date
from typing import Optional
from sqlalchemy import String, Integer, Float, Boolean, DateTime, Date, Text, ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from backend.db.stable_ids import new_uid, tag_uid_default


class Base(DeclarativeBase):
    pass


class Athlete(Base):
    __tablename__ = "athletes"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    tp_athlete_id: Mapped[Optional[int]]
    data_dir: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    workouts: Mapped[list["WorkoutFile"]] = relationship(back_populates="athlete")
    settings: Mapped[list["AthleteSettings"]] = relationship(back_populates="athlete")


class AthleteSettings(Base):
    __tablename__ = "athlete_settings"
    __table_args__ = (UniqueConstraint("athlete_id", "effective_date"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    athlete_id: Mapped[int] = mapped_column(ForeignKey("athletes.id"))
    effective_date: Mapped[date] = mapped_column(Date)
    # ftp_w (COROS account zoneData.ftp, written at login until 2026-10-08): unread, so no longer
    # written or mapped; an older DB keeps the column, NULL-able and ignored
    weight_kg: Mapped[Optional[float]]
    # COROS account zoneData.lthr, written at every login (sync/coros_client._store_login): not a
    # running threshold, but the cold-start LTHR prior when no run is hard enough to estimate one
    # (engine/wko5expr/fitdataset._coros_lthr_prior)
    lthr: Mapped[Optional[int]]
    threshold_pace_s_per_km: Mapped[Optional[float]] = mapped_column(nullable=True)
    run_ftp_w: Mapped[Optional[float]] = mapped_column(nullable=True)
    initial_ctl_run: Mapped[Optional[float]] = mapped_column(nullable=True)
    initial_atl_run: Mapped[Optional[float]] = mapped_column(nullable=True)
    athlete: Mapped["Athlete"] = relationship(back_populates="settings")


class WorkoutFile(Base):
    __tablename__ = "workout_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    athlete_id: Mapped[int] = mapped_column(ForeignKey("athletes.id"))
    file_path: Mapped[str] = mapped_column(String(500), unique=True)
    file_format: Mapped[str] = mapped_column(String(10))
    workout_date: Mapped[Optional[date]] = mapped_column(Date, index=True)   # athlete-local date
    # activity start in UTC (naive, as SQLite stores it); used to match the
    # same activity across sources
    start_time_utc: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True, nullable=True)
    # set when this row is the same activity as another row from a
    # non-primary source; totals (PMC, analytics) skip such rows
    duplicate_of: Mapped[Optional[int]] = mapped_column(ForeignKey("workout_files.id"), nullable=True, index=True)
    sport: Mapped[Optional[str]] = mapped_column(String(50))
    duration_s: Mapped[Optional[float]]
    total_distance_m: Mapped[Optional[float]]
    source: Mapped[str] = mapped_column(String(20), default="local")
    tp_workout_id: Mapped[Optional[int]]
    coros_activity_id: Mapped[Optional[str]] = mapped_column(String(100), index=True)
    coros_sport_type: Mapped[Optional[int]]
    # Garmin Connect's activityId of a row synced from Garmin (sync/garmin_client.py, SP-91)
    garmin_activity_id: Mapped[Optional[str]] = mapped_column(String(40), index=True, nullable=True)
    # intervals.icu (SP-346, sync/intervals_client.py): the activity id of a row synced from it, the
    # platform it came into intervals.icu from (its Activity.source: GARMIN_CONNECT, COROS, HUAWEI …;
    # HUAWEI = not the original file) and the recording device's name (a Garmin one is attributed,
    # sync/garmin_attribution.py). NULL for every other row
    intervals_activity_id: Mapped[Optional[str]] = mapped_column(String(40), index=True, nullable=True)
    upstream_source: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    device_name: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # where the data came from, upstream included (SP-585, research/sources.py): "manual",
    # "coros-unofficial", "intervals:GARMIN_CONNECT" … — set from source + upstream_source on insert
    # / when they change (the mapper events below), filled in once for older rows (database._migrate_schema)
    source_chain: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    elevation_gain_m: Mapped[Optional[float]] = mapped_column(nullable=True)
    trail_classification: Mapped[Optional[str]] = mapped_column(String(20), default="unknown")
    classification_overridden: Mapped[Optional[bool]] = mapped_column(Boolean, default=False)
    # the watch's post-workout self-rating from the FIT session (engine/
    # activity_tags.recorded_from_session): workout_rpe as RPE 1–10, and
    # workout_feel 0–100 (0 very weak … 100 very strong). NULL = not recorded
    rpe: Mapped[Optional[float]] = mapped_column(nullable=True)
    feel: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # COROS's post-run self-rating (SP-231, engine/coros_rpe.py): sportFeelInfo.feelType of the
    # activity detail, 1 (lightest) … 5 (hardest), 0 = not filled; NULL = not read (yet / failed).
    # Mapped onto `rpe` (1→2, 2→4, 3→5, 4→7, 5→10, 推估) unless the FIT has its own RPE;
    # `rpe_source` = "coros" when `rpe` came from it (NULL: the FIT's, or none)
    coros_feel: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    rpe_source: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # COROS's own Training Load of the activity: `trainingLoad` of the activity list item the
    # sync already reads (sync/coros_client.sync_workouts; NULL = not listed / not COROS).
    # engine/coros_tl.py refits the TSS → TL conversion on it (SP-37 / SP-38)
    coros_training_load: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    imported_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    athlete: Mapped["Athlete"] = relationship(back_populates="workouts")


def _chain_on_insert(mapper, connection, target) -> None:
    """SP-585: a new row's source chain, unless the importer set one itself."""
    if target.source_chain is None:
        from backend.research.sources import chain_of
        target.source_chain = chain_of(target.source, target.upstream_source)


def _chain_on_update(mapper, connection, target) -> None:
    """SP-585: source / upstream_source changed (intervals.icu sets the upstream after the import)
    -> the chain follows, when it was the derived one (or none); an importer's own chain stays."""
    from sqlalchemy import inspect as sa_inspect
    from backend.research.sources import chain_of
    st = sa_inspect(target)
    hs, hu = st.attrs.source.history, st.attrs.upstream_source.history
    if not (hs.has_changes() or hu.has_changes()):
        if target.source_chain is None:
            target.source_chain = chain_of(target.source, target.upstream_source)
        return
    # a changed attribute without its old value (not loaded since the insert's flush) was NULL then
    old_src = hs.deleted[0] if hs.deleted else (None if hs.added else target.source)
    old_up = hu.deleted[0] if hu.deleted else (None if hu.added else target.upstream_source)
    if target.source_chain in (None, chain_of(old_src, old_up)):
        target.source_chain = chain_of(target.source, target.upstream_source)


def _listen_chain() -> None:
    from sqlalchemy import event
    event.listen(WorkoutFile, "before_insert", _chain_on_insert)
    event.listen(WorkoutFile, "before_update", _chain_on_update)


_listen_chain()


class ActivityLink(Base):
    """The user's own say on cross-source duplicates (SP-344, sync/dedup.py): `same` = these two
    workout_files rows are one activity (merged by hand), `different` = never one (split by hand).
    a_id < b_id; every regrouping obeys them."""
    __tablename__ = "activity_links"
    id: Mapped[int] = mapped_column(primary_key=True)
    athlete_id: Mapped[int] = mapped_column(ForeignKey("athletes.id"), index=True)
    a_id: Mapped[int] = mapped_column(Integer, index=True)
    b_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class FitObject(Base):
    """One stored FIT original, named by the sha256 of its bytes (SP-308, files/fitstore.py):
    the object <source folder>/objects/<sha[:2]>/<sha>.fit.gz under the tenant's fit/ folder,
    which workout_files.file_path points at. One row per content: the same FIT imported
    again (from any source) is not stored twice. `deleted`: the activity's files were
    deleted (sync/purge.py); the object file goes later (purge.cleanup_objects) and the row
    stays as the mark (a device sync can carry it, research local-first-sync.md §5.3)."""
    __tablename__ = "fit_objects"
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    size: Mapped[int] = mapped_column(Integer)                       # FIT bytes (uncompressed)
    source: Mapped[str] = mapped_column(String(20))                  # workout_files.source of the first import
    coros_activity_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    start_time: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)   # UTC (naive)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


# workout_metrics / mmp_cache (per-activity metrics and power mean-max written at import): no
# code read them, so no longer written or created (2026-10-08); an older DB keeps them, orphaned
# (data_registry.LEGACY_TABLES). pmc_cache: no code read or wrote it; dropped by
# database._migrate_schema (SP-341)


class SyncState(Base):
    __tablename__ = "sync_state"
    athlete_id: Mapped[int] = mapped_column(ForeignKey("athletes.id"), primary_key=True)
    tp_access_token: Mapped[Optional[str]] = mapped_column(Text)
    tp_refresh_token: Mapped[Optional[str]] = mapped_column(Text)
    tp_token_expires: Mapped[Optional[datetime]] = mapped_column(DateTime)
    # website-login session cookie (sealed); re-issues access tokens
    tp_web_cookie: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_sync_cursor: Mapped[Optional[str]] = mapped_column(String(50))
    coros_access_token: Mapped[Optional[str]] = mapped_column(Text)
    coros_token_expires: Mapped[Optional[datetime]] = mapped_column(DateTime)
    coros_last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    coros_email: Mapped[Optional[str]] = mapped_column(String(200))
    coros_base_url: Mapped[Optional[str]] = mapped_column(String(100))
    coros_user_id: Mapped[Optional[str]] = mapped_column(String(50))
    # 「記住密碼」 (opt-in): the password sealed with the server key (settings/secrets.py),
    # for the automatic re-login; deleted on untick / logout; never returned by an API
    coros_password_sealed: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tp_username: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    tp_password_sealed: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Garmin Connect (SP-91 trial, sync/garmin_client.py): the library's token JSON (DI token +
    # refresh token) sealed with the server key, never returned; garmin_token_expires is set only
    # when Garmin refused the token (登入已過期), None while it is good. 「記住密碼」 as COROS
    garmin_token_sealed: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    garmin_token_expires: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    garmin_email: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    garmin_password_sealed: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    garmin_last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # intervals.icu (SP-346, sync/intervals_client.py): the OAuth access token (it has no refresh token
    # and does not expire) sealed with the server key, never returned; the intervals.icu athlete id
    # the webhooks name (i<digits>); intervals_token_refused = when intervals.icu answered 401 / 403
    # (the person revoked the app there), None while it is good
    intervals_token_sealed: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    intervals_athlete_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    intervals_token_refused: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    intervals_last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class CorosPlanPush(Base):
    """A week-plan session pushed to COROS Training Hub (sync/coros_workouts.py):
    session key -> COROS program (library) id + schedule (calendar) ids. The push record of
    the workout-sync providers (sync/workout_targets): `provider` = the provider id (added
    2026-10-02, existing rows = "coros"). The unique key is still (athlete, session key):
    only one provider is active; enabling a second one needs (athlete, provider, key)."""
    __tablename__ = "coros_plan_push"
    __table_args__ = (UniqueConstraint("athlete_id", "session_key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    athlete_id: Mapped[int] = mapped_column(ForeignKey("athletes.id"), index=True)
    provider: Mapped[Optional[str]] = mapped_column(String(20), nullable=True, default="coros",
                                                    server_default="coros")
    session_key: Mapped[str] = mapped_column(String(80))        # the stored plan session's uid (plan_store.push_dict)
    week_start: Mapped[str] = mapped_column(String(10), index=True)
    session_id: Mapped[str] = mapped_column(String(40))
    day: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)   # ISO date on the calendar
    title: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    program_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    plan_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    id_in_plan: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    plan_program_id: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="pushed")  # pushed / failed
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pushed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class PlanSession(Base):
    """The stored, editable training plan (engine/plan_store.py): one row per
    planned session. Auto rows come from the generator, custom rows from the
    user; `edited` rows are never overwritten by regeneration."""
    __tablename__ = "plan_sessions"
    __table_args__ = (UniqueConstraint("athlete_id", "uid"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    athlete_id: Mapped[int] = mapped_column(ForeignKey("athletes.id"), index=True)
    uid: Mapped[str] = mapped_column(String(40))
    week_start: Mapped[str] = mapped_column(String(10), index=True)
    gen_key: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    day: Mapped[Optional[str]] = mapped_column(String(10), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(200))
    minutes: Mapped[int] = mapped_column(Integer, default=0)
    target: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tss: Mapped[Optional[float]] = mapped_column(nullable=True)
    origin: Mapped[str] = mapped_column(String(10), default="auto")      # auto / custom
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    provisional: Mapped[bool] = mapped_column(Boolean, default=False)
    state: Mapped[str] = mapped_column(String(12), default="active")    # active/done/missed/deleted/superseded
    done_by: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON activity row
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # terrain (road / trail / hike) and the designed distance / climb (課表偏好,
    # engine/equivalence.py same-load conversion); None = unspecified
    terrain: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    distance_km: Mapped[Optional[float]] = mapped_column(nullable=True)
    climb_m: Mapped[Optional[float]] = mapped_column(nullable=True)
    # CP-test protocol of a kind "test" session (engine/cp_protocols.py:
    # quick / standard / race); None = legacy row (read from the title)
    protocol: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    # the interval library (engine/interval_library.py; interval-prescription.md §C5.4): the
    # variant, the ladder step it serves, whether it counts for progression (equiv), who
    # chose it (auto / user / cap) and why; fewer reps, the warm-up level, the state
    # machine's tweak (JSON). None = not a library session (legacy rows: the title).
    variant_key: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    rung_key: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    equiv: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    swap: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    swap_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    variant_reps: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    variant_blocks: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    variant_adj: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # 目標用 (engine/target_policy.py): the user's per-session hr / power; None = 自動
    target_basis: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    # the structure the user saved in the 課表 editor (engine/workout_steps.py, JSON);
    # None = derived from the kind / variant / text when opened or pushed
    steps: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # a 強度課's family (SP-79): aerobic / vo2max / speed (有氧間歇 / VO2max 間歇 / 速度) when the user
    # picked one in the 課表 editor; None = derived from the steps (workout_templates.session_family)
    family: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    # a session written from outside the generator (賽事計算機「匯出至課表」: racecalc:<event id>):
    # one row per key, re-exporting updates it; ext_sig = the fingerprint of what was exported
    # (plan_store.ext_signature), so a later edit on the 課表 page is noticed before overwriting
    ext_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    ext_sig: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # SP-473: the CP (W) the absolute watts in target / detail / the structure's absolute power
    # steps were written with (plan_store.restamp_cp); plan_auto.rescale_sessions rescales from it.
    # None = not known (a row from before SP-473, a race export): plan.auto.state.cp is used
    cp_basis: Mapped[Optional[float]] = mapped_column(nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class PlanChangeLog(Base):
    """One automatic plan run (engine/plan_auto.py) or a user decision on one:
    what changed and why, the affected sessions before / after (for 復原), the
    COROS push outcome, and a held proposal waiting for approval. New table:
    created by init_db's create_all (the schema's migration for new tables)."""
    __tablename__ = "plan_change_log"
    __table_args__ = (Index("ux_plan_change_log_uid", "uid", unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    # SP-310 (db/stable_ids.py): the row's stable id (UUID4 hex, a device sync's key; the integer id
    # stays every API's), and when the row last changed (a status / push result moves it)
    uid: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default=new_uid)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=datetime.utcnow,
                                                           onupdate=datetime.utcnow)
    athlete_id: Mapped[int] = mapped_column(ForeignKey("athletes.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    trigger: Mapped[str] = mapped_column(String(40))          # sync:coros / sync:tp / manual / approve / undo …
    # applied / pending / approved / rejected / superseded / undone / restore / failed
    status: Mapped[str] = mapped_column(String(12), index=True)
    summary: Mapped[str] = mapped_column(Text)                # Traditional Chinese, one line
    items_json: Mapped[str] = mapped_column(Text, default="[]")      # [{action, uid, day, title, reason, rule}]
    before_json: Mapped[str] = mapped_column(Text, default="[]")     # affected stored sessions before
    after_json: Mapped[str] = mapped_column(Text, default="[]")      # … and after
    big_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)   # why it was held
    fingerprint: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    push_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # {status, error, sent, removed}
    notice_uid: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    ref_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # the entry an undo / approve acts on


class PlanWeekSnapshot(Base):
    """每週課表存檔 (engine/plan_history.py, SP-71): one row per training week — what the stored
    plan held when the week began (a compact summary, frozen: plan_sessions is rewritten by every
    reconcile, so it is no record of what was planned at the time) and, once the week is over,
    how it went (planned vs done). Kept so that later it can be judged whether training by the
    app's plan works (docs/research/plan-backtest-feasibility.md §5.1). A summary on purpose:
    about 1 kB a week. New table: created by init_db's create_all."""
    __tablename__ = "plan_week_snapshots"
    __table_args__ = (UniqueConstraint("athlete_id", "week_start"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    athlete_id: Mapped[int] = mapped_column(Integer, default=1, index=True)
    week_start: Mapped[str] = mapped_column(String(10), index=True)      # the Monday, ISO
    plan_json: Mapped[str] = mapped_column(Text)                         # plan_history.plan_summary
    result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)   # plan_history.result_summary
    final: Mapped[bool] = mapped_column(Boolean, default=False)          # the result no longer changes
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ActivityTag(Base):
    """The user's activity metadata (engine/activity_tags.py): activity type
    (比賽 / 練跑 / 爬山 / 百岳跟團 / 測試 / 其他), effort (全力 / 有拼但有休息 /
    一般 / 輕鬆) and a note — like WKO5's workout metadata. Only USER values
    are stored; the auto values are computed by the engine at read time, so
    re-classification can never clobber a user mark. `*_overridden` says
    which field the user set (False + NULL = use the auto value).

    Keyed by the activity's local start minute ('YYYY-MM-DDTHH:MM', as
    Dataset entry.start), not by a workout_files row: the race-power engine
    reads the WKO5 / COROS / TP datasets, and most WKO5 activities have no
    workout_files row. `file` (the dataset's entry.file, e.g. a .wko4 name)
    is matched first when present; `workout_id` links a workout_files row on
    the rows set through the SPA-era PATCH /api/v1/workouts/{id}/activity
    (removed 2026-10-12, SP-48); nothing sets it any more."""
    __tablename__ = "activity_tags"
    __table_args__ = (UniqueConstraint("athlete_id", "start_local"),
                      Index("ux_activity_tags_uid", "uid", unique=True))
    id: Mapped[int] = mapped_column(primary_key=True)
    # SP-310 (db/stable_ids.py): the stable id, a UUID5 of (athlete_id, start_local) — the same
    # activity marked on two devices gets the same one; written on insert, never changed
    uid: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default=tag_uid_default)
    athlete_id: Mapped[int] = mapped_column(Integer, default=1, index=True)
    start_local: Mapped[str] = mapped_column(String(16), index=True)
    source: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    file: Mapped[Optional[str]] = mapped_column(String(300), nullable=True, index=True)
    workout_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    distance_km: Mapped[Optional[float]] = mapped_column(nullable=True)
    label: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    activity_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    activity_type_overridden: Mapped[bool] = mapped_column(Boolean, default=False)
    effort: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    effort_overridden: Mapped[bool] = mapped_column(Boolean, default=False)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # bad activity files (engine/bad_activity.py): "keep" = 這筆是正常的，不要排除,
    # "exclude" = 手動排除, NULL = the auto rule
    exclusion: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # 活動編輯 page (2026-10-02): the user's title (NULL = the original title)
    # and free-form tags (a JSON list of strings, NULL = none)
    name: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    tags_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # 疼痛 (engine/injuries.py, docs/plans/injury-tracking.plan.md §1.1): NULL = 沒填,
    # 0 = 沒痛, 1 = 痠, 2 = 痛, 3 = 痛到中斷; the body area (injuries.AREAS key or a
    # user-added area) and the injury_events row the mark is attached to
    pain: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    pain_area: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    # SP-271: optional 0–10 「跑的時候最痛幾分」 next to the one-tap mark (NULL = not given; cleared
    # with the mark). Added by database._migrate_schema.
    pain_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    injury_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    # SP-674: the season-plan event this race was (Event.id; engine/race_activities.py), set on the
    # activity page; NULL = not linked (the plan's automatic match applies). Setting it marks a race.
    race_event: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class InjuryEvent(Base):
    """One injury (傷病紀錄, engine/injuries.py): a period with an onset, an
    area, a severity defined by the training impact (輕 照練 / 中 減量或改練 /
    重 停跑) and an end. Local only: never synced, shared or sent to the AI
    coach. No FK to an activity: the onset activity is the activity_tags key
    (start minute) plus the dataset file, as activity_tags. New table:
    created by init_db's create_all."""
    __tablename__ = "injury_events"
    __table_args__ = (Index("ux_injury_events_uid", "uid", unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    uid: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default=new_uid)   # SP-310, UUID4 hex
    athlete_id: Mapped[int] = mapped_column(Integer, default=1, index=True)
    area: Mapped[str] = mapped_column(String(40), default="unknown")
    side: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    kind: Mapped[str] = mapped_column(String(10), default="overuse")
    severity: Mapped[str] = mapped_column(String(10), default="mild")
    pain_max: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    onset_date: Mapped[str] = mapped_column(String(10), index=True)
    onset_key: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    onset_file: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="draft")
    resolved_date: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    days_missed: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    pause_quality: Mapped[bool] = mapped_column(Boolean, default=False)
    recurrence_of: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # SP-117: 生病 in the same log — category "injury" | "illness"; illness "cold" (輕微感冒) |
    # "fever" (發燒或全身症狀); onset = the first day of symptoms, resolved_date = the first
    # symptom-free day. Added to existing DBs by database._migrate_schema (default 'injury').
    category: Mapped[str] = mapped_column(String(10), default="injury", server_default="injury")
    illness: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    # SP-269 傷別 (optional): achilles | plantar_fascia | itb | pfp | other (injuries.CONDITIONS);
    # NULL = not chosen (the general return-to-run rules). Added by database._migrate_schema.
    condition: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    # SP-272: the day the user pressed 「可以開始走跑」 (ISO date; NULL = not pressed) — after a red
    # pain light the walk-run stages start from it (or from a ≥ 30-min walk marked 沒痛／痠)
    walkrun_from: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class EventGpx(Base):
    """The GPX stored with a season-plan event (engine/event_gpx.py, which reads
    and writes it with plain sqlite3 and the same DDL). The file itself is
    <HOME>/event_gpx/<event_id>.gz; events live in plan.json, so event_id is
    the plan's event id (no FK). New table: created by init_db's create_all."""
    __tablename__ = "event_gpx"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    filename: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    sha1: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    bytes_raw: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    bytes_gz: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    km: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    gain_m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    loss_m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    z_min: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    z_max: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    day_splits_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)   # [km, …] the user's day ends
    camp_km_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)      # camp / hut waypoints' km
    uploaded_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    source_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)       # SP-537: {kind: cairn, gpx_id, url, name}


class CourseSurface(Base):
    """A course file's surface profile from OpenStreetMap and the user's corrections (SP-543,
    engine/course_surface.py, plain sqlite3 with the same DDL). sha1 = the course file's (the
    race calculator's course_id, event_gpx.sha1). New table: created by init_db's create_all."""
    __tablename__ = "course_surface"
    id: Mapped[int] = mapped_column(primary_key=True)
    sha1: Mapped[str] = mapped_column(String(40), unique=True)
    profile_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)     # the OSM lookup (km segments)
    overrides_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)   # {segment index: group}
    manual_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)      # a typed-in split
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class RaceCalc(Base):
    """The race calculator's saved inputs + last result per season-plan event
    (engine/race_calc_store.py, plain sqlite3 with the same DDL). New table:
    created by init_db's create_all (additive). saved_at: the server's local time (shown on the
    page); updated_at: UTC like the other tables (SP-310), both written by race_calc_store.save."""
    __tablename__ = "race_calc"
    __table_args__ = (Index("ux_race_calc_uid", "uid", unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    inputs_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    saved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    uid: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default=new_uid)   # SP-310, UUID4 hex
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True, default=datetime.utcnow,
                                                           onupdate=datetime.utcnow)


class WorkoutTemplateUser(Base):
    """The user's own 課表範本 (engine/user_templates.py, 範本 page; SP-36): a step structure
    (engine/workout_steps.py, relative targets resolved when applied), several categories
    (built-in ids easy / quality / test / trail, custom ones c<id>), the 目標用 it was made
    for, and an optional training-route GPX (the file: <HOME>/template_gpx/<id>.gz; its
    elevation profile cached here). New table: created by init_db's create_all."""
    __tablename__ = "workout_templates_user"
    __table_args__ = (Index("ux_workout_templates_user_uid", "uid", unique=True),)
    id: Mapped[int] = mapped_column(primary_key=True)
    uid: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, default=new_uid)   # SP-310, UUID4 hex
    name: Mapped[str] = mapped_column(String(80))
    cats_json: Mapped[str] = mapped_column(Text, default="[]")
    target_basis: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)   # hr / power; None = 自動
    steps_json: Mapped[str] = mapped_column(Text)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    copied_from: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)   # the built-in row key
    gpx_filename: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    gpx_sha1: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    gpx_km: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    gpx_gain_m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    gpx_loss_m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    gpx_profile_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)   # {"km": [...], "z": [...]}
    # SP-639: the course's grade segments and climbs (user_templates.parse_profile; recomputed on read
    # when missing or made under other climb thresholds)
    gpx_course_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class TrainingRoute(Base):
    """The user's training routes (SP-640, engine/route_library.py; 課表 › 路線, static/routelib.html):
    an uploaded GPX / FIT course, apart from the templates — picked when a structure is put on a day.
    The file: <HOME>/route_gpx/<id>.gz (per tenant); its profile and 坡段表 (SP-639's segments + climbs)
    cached here. `from_tpl`: the template whose GPX (SP-36) was moved here, so it moves once. New
    table: created by init_db's create_all (and route_library._ensure on an older DB)."""
    __tablename__ = "training_routes"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    filename: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    sha1: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    km: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    gain_m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    loss_m: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    profile_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)    # {"km": [...], "z": [...]}
    course_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)     # user_templates._course_rows
    from_tpl: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class TrainingRouteMoved(Base):
    """Templates whose GPX was already moved to training_routes (SP-640): a moved route the user
    deleted is not brought back."""
    __tablename__ = "training_routes_moved"
    tpl_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    route_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class WorkoutTemplateCat(Base):
    """A category the user added to the 範本 page (SP-36), id c<id> in a template's cats."""
    __tablename__ = "workout_template_cats"
    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class UserSetting(Base):
    """Per-user key/value settings (backend/settings/repository.py)."""
    __tablename__ = "user_settings"
    __table_args__ = (UniqueConstraint("user_id", "key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    key: Mapped[str] = mapped_column(String(100))
    value_json: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class SyncFailure(Base):
    """One activity a sync listed but could not fetch (SP-362, sync/failures.py): its download /
    import failed (kind "failed": retried by id by the next syncs, at most failures.MAX_ATTEMPTS
    times or failures.MAX_AGE_DAYS days, then kept for 設定 › 進階設定 「重試」) or it has no FIT
    file at all (kind "no_file": a manual entry, never retried). The sync cursor no longer waits
    for these. `source` = coros | tp (sync/runner.SOURCES); `provider_id` = COROS labelId / TP
    workoutId. Deleted when the activity is imported, and with the source's files (purge)."""
    __tablename__ = "sync_failures"
    __table_args__ = (UniqueConstraint("athlete_id", "source", "provider_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    athlete_id: Mapped[int] = mapped_column(ForeignKey("athletes.id"), index=True)
    source: Mapped[str] = mapped_column(String(20))
    provider_id: Mapped[str] = mapped_column(String(64))
    sport_type: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)     # COROS sportType
    workout_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    kind: Mapped[str] = mapped_column(String(10), default="failed")              # failed | no_file
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    first_at: Mapped[datetime] = mapped_column(DateTime)                         # UTC, naive
    last_at: Mapped[datetime] = mapped_column(DateTime)


class DebugToken(Base):
    """A debug API token (SP-371, backend/debug_auth.py): only the SHA-256 of the token is
    stored (it is shown once, when made); bound to the tenant that made it. New table:
    created by init_db's create_all."""
    __tablename__ = "debug_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True)
    name: Mapped[str] = mapped_column(String(40))
    prefix: Mapped[str] = mapped_column(String(16))           # the first characters, to tell tokens apart
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    scopes_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    ips_json: Mapped[str] = mapped_column(Text, default="[]")  # the source IPs seen (the 新 IP hint)
    new_ip_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class DebugAudit(Base):
    """One call of the debug API (SP-371): when, which token, which endpoint and parameters,
    the source IP, the answer's status and size. The newest debug_auth.AUDIT_KEEP rows are kept."""
    __tablename__ = "debug_audit"
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    token_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    token_name: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    method: Mapped[str] = mapped_column(String(8), default="GET")
    path: Mapped[str] = mapped_column(String(200))
    query: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    status: Mapped[int] = mapped_column(Integer)
    bytes: Mapped[int] = mapped_column(Integer, default=0)
    ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    new_ip: Mapped[bool] = mapped_column(Boolean, default=False)


class DebugAuthFailure(Base):
    """Failed debug API authentications (SP-371), aggregated: one row per tenant, hour, source IP and
    code (TOKEN_MISSING / INVALID / REVOKED / EXPIRED) with a count, so a flood of bad tokens adds
    counts instead of rows. The newest debug_auth.FAIL_ROWS_KEEP rows are kept."""
    __tablename__ = "debug_auth_failures"
    __table_args__ = (UniqueConstraint("tenant_id", "hour", "ip", "code"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(80), index=True)
    hour: Mapped[datetime] = mapped_column(DateTime, index=True)
    ip: Mapped[str] = mapped_column(String(64))
    code: Mapped[str] = mapped_column(String(20))
    count: Mapped[int] = mapped_column(Integer, default=1)
    last_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class WeightMeasurement(Base):
    """One body-weight measurement sent in through the weight API (SP-472, api/weight.py): the iOS
    Shortcut or Health Auto Export reading Apple Health. Every one is kept, with where it came from;
    receiving one recomputes nothing. The nightly apply (api/weight.apply) decides whether the day's
    last one becomes a dated entry of plan.json's weights (engine/weight_sync.choose) and marks the
    rows it looked at: status new | applied | skipped | superseded, `note` = why skipped. A second
    copy of the same sample (same source and time) updates the row instead of adding one. New table:
    created by init_db's create_all."""
    __tablename__ = "weight_measurements"
    __table_args__ = (UniqueConstraint("source", "measured_at"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    measured_at: Mapped[datetime] = mapped_column(DateTime, index=True)      # UTC (naive)
    day: Mapped[date] = mapped_column(Date, index=True)                       # the athlete's local date
    kg: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(24))          # shortcut | health_auto_export
    device: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)  # the sample's own source name
    received_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    status: Mapped[str] = mapped_column(String(12), default="new")
    note: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    applied_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class WeightToken(Base):
    """A token of the weight API (SP-472, backend/weight_auth.py): it can only send body-weight
    measurements (scope weight:write). Only the SHA-256 is stored (shown once, when made); revoked
    rows stay for the list. Bound to the tenant whose DB holds it. New table: create_all."""
    __tablename__ = "weight_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(40))
    prefix: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AssistantKey(Base):
    """A key of the assistant API (SP-2859, backend/assistant_auth.py): `kind` read | write, one live key
    of each. Only the SHA-256 is stored (shown once, when made); revoked rows stay so the log can say which
    key it was. The owner's tenant only. New table: create_all."""
    __tablename__ = "assistant_keys"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))
    prefix: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class AssistantLog(Base):
    """What a write key did (SP-2859): one row per call that reached a write endpoint — which key, the
    action (approve | reject | undo | event_add | event_edit | event_delete), on what, before / after, the
    answer's status. The newest assistant_auth.LOG_KEEP rows are kept. New table: create_all."""
    __tablename__ = "assistant_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    key_id: Mapped[int] = mapped_column(Integer)
    key_prefix: Mapped[str] = mapped_column(String(16))
    action: Mapped[str] = mapped_column(String(16))
    ref: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)      # the change's id / the event's id
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[int] = mapped_column(Integer)


class Change(Base):
    """One change of a synced user row (SP-312 trial, db/changelog.py; docs/research/local-first-sync.md
    §5.1, §9): a column of a user_settings key or an activity_tags row, set on a device (pushed through
    POST /api/v1/sync/changes) or by the server itself (a write through the app's own pages while the
    trial switch is on). `seq` is the server's own counter (AUTOINCREMENT: never handed out twice, even
    after rows are deleted); a device only remembers the last (seq, cid) it pulled. `ts` is when the
    value was set (UTC, naive; a device's clock is clamped to the server's), the last-writer-wins key
    together with `device_id`. `applied` = it won and was written to the row (a change that lost is
    kept, unapplied, so a retried push is recognised by `cid`). New table: created by init_db's
    create_all."""
    __tablename__ = "changes"
    __table_args__ = (Index("ix_changes_target", "tbl", "row_id", "col", "item"),
                      {"sqlite_autoincrement": True})
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cid: Mapped[str] = mapped_column(String(36), unique=True)       # the change's own id (the device's)
    ts: Mapped[datetime] = mapped_column(DateTime)                  # when it was set (UTC)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    tbl: Mapped[str] = mapped_column(String(40))                    # user_settings | activity_tags
    row_id: Mapped[str] = mapped_column(String(100))                # the setting key / the tag's uid
    col: Mapped[str] = mapped_column(String(40))                    # value | a tag column | tags
    op: Mapped[str] = mapped_column(String(8), default="set")       # set | add | remove (tags)
    item: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)   # tags: the tag (lower case)
    value_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    device_id: Mapped[str] = mapped_column(String(64))              # the device's id; "server" = the app
    schema_version: Mapped[int] = mapped_column(Integer)
    applied: Mapped[bool] = mapped_column(Boolean, default=True)
