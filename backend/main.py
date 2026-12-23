import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware

from backend.db.database import init_db
from backend.engine.core_stub import CoreNotIncluded, core_included
from backend.i18n import UserError
from backend.i18n.pages import STATIC as PAGES_DIR, render_page
from backend.request_context import RequestContextMiddleware
from backend.api import workouts, sync, auth
from backend.api import wko5views
from backend.api import achievements as achievements_api
from backend.api import overview as overview_api
from backend.api import plan as plan_api
from backend.api import racepower as racepower_api
from backend.api import pace as pace_api
from backend.api import plan_sessions as plan_sessions_api
from backend.api import plan_auto as plan_auto_api
from backend.api import routes as routes_api
from backend.api import route_library as route_library_api
from backend.api import activity_compare as activity_compare_api
from backend.api import race_manager as race_manager_api
from backend.api import injuries as injuries_api
from backend.api import archive as archive_api
from backend.api import backup as backup_api
from backend.api import calib as calib_api
from backend.api import region as region_api
from backend.api import calendar_feed as calendar_api
from backend.api import debug as debug_api
from backend.api import ai as ai_api
from backend.api import account as account_api
from backend.api import account_email as account_email_api
from backend.api import link as link_api
from backend.api import coach as coach_api
from backend.api import coach_board as coach_board_api
from backend.api import viewing as viewing_api
from backend.api import pwa as pwa_api
from backend.api import weight as weight_api
from backend.api import assistant as assistant_api
from backend.api import manual as manual_api
from backend.api import intervals as intervals_api
from backend.api import about as about_api
from backend.api import methods as methods_api
from backend.api import admin as admin_api
from backend.api import change_sync as change_sync_api
from backend.api import billing as billing_api
from backend.api import intro as intro_api
from backend.api import xp as xp_api


# pages the demo never serves: the WKO5 comparison, the settings, the injury log and the sign-in page
DEMO_HIDDEN_PAGES = {"compare", "settings", "injuries", "login", "admin", "coach_board"}

# the charts / activities / settings API (wko5views, routes, injuries) and its old prefix (308)
API_PREFIX = "/api/v1/app"
OLD_API_PREFIX = "/api/v1/wko5"
# page files renamed by SP-498: old file stem -> new one (/api/v1/static/<stem>.html answers 308)
OLD_PAGE_NAMES = {"wko5_viewer": "charts"}

# the removed React SPA's routes that have a static page (bookmarks keep working)
OLD_SPA_PATHS = {
    "/overview": "/api/v1/overview/page",
    "/activities": "/api/v1/app/activities/page",
    "/achievements": "/api/v1/achievements/page",
    "/sync": "/api/v1/app/settings",
    "/config": "/api/v1/app/settings",
}


async def _ensure_athlete() -> None:
    """The install's athlete row, created on first start (db/current.py): pointing
    at the WKO5 athlete folder when there is one, else empty (a COROS / TP-only
    runner). Replaces POST /api/v1/athletes/bootstrap, removed with the React SPA
    that was its only caller (2026-10-04)."""
    from backend.settings.paths import athlete_dir
    from backend.db.database import AsyncSessionLocal
    from backend.db.current import ensure_athlete
    data_dir = ""
    try:
        d = athlete_dir()
        if any(d.glob("*.wko5athlete")):
            data_dir = str(d)
    except OSError:
        pass
    async with AsyncSessionLocal() as db:
        if await ensure_athlete(db, data_dir):
            await db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio
    from backend.sync import scheduler
    demo = bool(getattr(app.state, "demo", False))
    # exceptions and performance to stderr + <data folder>/logs/app.log (SP-215, backend/applog.py)
    from backend import applog
    applog.setup()
    from backend import env_names
    env_names.warn_old_names()         # WKO5COACH_* still set: say their TRC_* names once (SP-498)
    if demo:
        from backend.demo import instance as DI
        DI.startup_checks()          # refuses to start next to the owner's data (§3.1)
    await init_db()
    await _ensure_athlete()
    # multi-user mode (SP-384): the one server key from the env, accounts.db with the owner as
    # user 1 pointing at this folder in place (idempotent; nothing is moved)
    from backend import accounts
    if accounts.enabled():
        from backend.accounts import store as account_store
        from backend.settings import secrets as _secrets
        _secrets.require_server_key()
        account_store.migrate_owner()
    # Google sign-in (SP-58): the mode is decided here, once, and frozen (accounts/login.py). A
    # half-done set of sign-in settings raises LoginConfigError: the app does not start
    from backend.accounts import login as _login
    if _login.decide() == _login.OWNER_MODE and accounts.enabled():
        import logging
        logging.getLogger(__name__).warning(
            "multi-user mode without the sign-in settings: sign-in is off, every request is the owner "
            "(as before SP-58)")
    # 賽事大小 (SP-111): planning.event_size reads the race calculator and the personal climb
    # divisor; the engine stays pure (and its tests) until the app installs them
    from backend.engine import planning as _planning
    _planning.install_size_inputs()
    # 資料來源: an old 自動 / unset setting becomes the source it picked, before
    # the synchronous readers (chart Dataset, CP scan) look at it
    try:
        from backend.sync import primary as P
        await P.migrate()
    except Exception as e:               # noqa: BLE001 — readers fall back to COROS
        import logging
        logging.getLogger(__name__).warning("data source migration failed: %s", type(e).__name__)
    # Sync endpoints run in AnyIO's worker threads (40 by default). While a
    # Dataset builds, every chart request of a page waits in one (single
    # flight, wko5views._dataset); with 40 the static files and the other
    # pages queued behind them. Waiting threads cost nothing, so allow more.
    import anyio.to_thread
    anyio.to_thread.current_default_thread_limiter().total_tokens = int(os.getenv("WKO5COACH_THREADS", "200"))
    # build the active data source's Dataset now, not on the first page load
    # (FIT parsing in a process pool, fitcache.py); WKO5COACH_NO_WARMUP=1 disables. After a
    # deploy, the users active in the last 7 days (signed in or synced) are warmed up too, one at
    # a time behind the owner (the job queue, SP-338 第 3 條, SP-394); everyone else on their first
    # visit, the overview status and the charts showing the previous values marked 更新中 meanwhile
    # the public mirror (SP-500) has no calculation core: nothing to build
    if core_included():
        await wko5views.warm_up_startup(demo)
    # daily auto-sync (sync.schedule.daily_time); WKO5COACH_NO_SCHEDULER=1 disables
    if demo:
        # no sync in the demo; its janitor (expired sandboxes) and weekly data rebuild instead
        task = asyncio.create_task(DI.loop())
    else:
        task = None if os.getenv("WKO5COACH_NO_SCHEDULER") else asyncio.create_task(scheduler.loop())
    try:
        yield
    finally:
        # quitting: the rain backfill (api/rain_backfill.py, SP-299) stops before its next call
        from backend.api import rain_backfill
        rain_backfill.STOP.set()
        # …and the charts' background renders (SP-336): queued ones dropped, running ones not waited for
        if core_included():
            from backend.engine.wko5expr import render_cache
            render_cache.shutdown_refresh()
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


async def _user_error(request, exc: UserError):
    """UserError (backend/i18n): {"detail": {"code", "message" (translated), "params"}}."""
    return JSONResponse(status_code=exc.status, content={"detail": exc.detail()})


async def _core_not_included(request, exc: CoreNotIncluded):
    """The public mirror (SP-500, backend/engine/core_stub.py): a request that needs the
    calculation core answers 503 with the UserError shape, so the pages show the message."""
    from backend.i18n import _
    from backend.engine.core_stub import MESSAGE
    return JSONResponse(status_code=503, content={"detail": {
        "code": "CORE_NOT_INCLUDED", "message": _(MESSAGE), "params": {"what": exc.what}}})


def build_app(demo: bool | None = None) -> FastAPI:
    """The app. demo=True: the demo instance (auth-and-demo plan §3): no sync /
    connect / upload / backup routers, the demo landing at /demo, and the
    tenant middleware enforcing the demo rules. Default: WKO5COACH_MODE."""
    from backend import tenancy
    from backend.tenancy_mw import TenancyMiddleware
    from backend.api import session as session_api
    if demo is None:
        demo = tenancy.demo_mode()
    app = FastAPI(title="TrailRunCoach", lifespan=lifespan)

    _cors_origins = os.getenv(
        "CORS_ORIGINS",
        "http://localhost:8000",
    ).split(",")

    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # the request's language (and later its tenant) in contextvars: backend/request_context.py
    app.add_middleware(RequestContextMiddleware)


    app.add_exception_handler(UserError, _user_error)
    app.add_exception_handler(CoreNotIncluded, _core_not_included)

    owner_only = {id(r) for r in (sync.router, auth.router,
                                  plan_auto_api.router, injuries_api.router, backup_api.router, calib_api.router,
                                  archive_api.router,
                                  calendar_api.router, calendar_api.feed_router,
                                  debug_api.router, debug_api.admin_router, weight_api.router,
                                  assistant_api.router, assistant_api.keys_router,
                                  intervals_api.router, change_sync_api.router, billing_api.router,
                                  xp_api.router, xp_api.page_router, ai_api.router)}
    routers = [
        workouts.router,
        sync.router, auth.router,        # owner only (sync, connect)
        wko5views.router, achievements_api.router,
        plan_api.router, plan_auto_api.router, plan_sessions_api.router, overview_api.router,
        racepower_api.router,
        # 腳程試算 (SP-805): /share/pace (before /share/<id>, which would take "pace" as an id) and
        # /api/v1/pace/me; never in the demo (like the share pages)
        pace_api.router,
        racepower_api.share_router,      # /share/<id>: the only path meant to skip the tunnel's password
        routes_api.router, routes_api.workout_router,
        route_library_api.router,        # 課表 › 路線: uploaded routes + 我的路段, picked per day (SP-640)
        activity_compare_api.router,     # 任選兩次活動比較 (SP-625)
        race_manager_api.router,         # 賽事管理: every race, one race's day, two overlaid (SP-675)
        injuries_api.router,             # 傷病紀錄 (hidden in the demo)
        backup_api.router,               # 備份 (settings page)
        archive_api.router,              # 運動紀錄保留期限、下載全部 FIT (settings page, SP-317)
        calib_api.router,                # 每人校正 (settings page, 進階設定)
        region_api.router,               # 地區 tw | intl (static/region.js)
        calendar_api.router,             # 課表訂閱 address (settings page; owner only)
        calendar_api.feed_router,        # /share/calendar/<token>.ics: public, token-only (owner only)
        session_api.router,              # GET /api/v1/session (the shell), POST /api/v1/demo/reset
        # debug API for AI agents (SP-371, docs/debug-api.md): Bearer token only, 404 unless turned on;
        # its settings block (設定 › 進階). Owner only: the demo never mounts either
        debug_api.router, debug_api.admin_router,
        # 體重同步 (SP-472): POST …/weight/measurements takes a weight-only token (iOS Shortcut / Health
        # Auto Export), the rest is the 設定頁's; never in the demo
        weight_api.router,
        # the owner's AI assistant (SP-2859, docs/assistant-api.md): /api/assistant/* takes its read / write key
        # only; the keys are made on the settings page. Owner only: the demo never mounts either
        assistant_api.router, assistant_api.keys_router,
        # intervals.icu (SP-346): the OAuth callback and the webhook (its own secret, no session);
        # never in the demo
        intervals_api.router,
        # Google sign-in, the terms, sign-out (SP-58): 404 unless sign-in is on (accounts/login.py)
        account_api.router,
        # signing up and in with an e-mail address (SP-610): 404 unless sign-in is on; never in the demo
        account_email_api.router,
        # linked services (SP-329, 疊石 Cairn): the user's links and the service-to-service routes;
        # 404 unless sign-in is on; never in the demo
        link_api.router,
        # coaches and their students (SP-789): 404 unless sign-in is on; never in the demo
        coach_api.router,
        # 教練看板 (SP-790): the coach's read-only summary of each student; the same rules as coach_api
        coach_board_api.router,
        # 代看 a student and what the student lets their coach change (SP-791, SP-792): 404 unless sign-in
        # is on; never in the demo
        viewing_api.router,
        # /sw.js and /manifest.webmanifest: the offline copy and 加到主畫面 (SP-314); not in the demo
        pwa_api.router,
        # 操作手冊 (SP-558): public, signed in or not, also in the demo (accounts/login.PUBLIC_PREFIXES)
        manual_api.router,
        # 關於 (SP-495): version, sources, licences, trademarks; public like the manual, also in the demo
        about_api.router,
        # 方法 (SP-973): one card per calculation model; public like 關於, also in the demo
        methods_api.router,
        # the change-log sync trial (SP-312, db/changelog.py): 404 unless TRC_CHANGE_SYNC=1; no page
        # calls it; never in the demo
        change_sync_api.router,
        # 方案與訂閱 (SP-328): the plans page, Polar's checkout / portal and its webhook (its own
        # signature, no session); 404 unless sign-in is on; never in the demo
        billing_api.router,
        # 管理 (SP-351): site settings and users, admin scopes only; never in the demo
        admin_api.router,
        # 介紹頁's examples and small calculator (SP-637): public, the built-in fictional runner only
        intro_api.router,
        # TrailRunCoach × 疊石 Cairn (SP-763 / 764 / 765): the Cairn card, its counts, a Cairn link brought
        # here; never in the demo (no account to remember 「不用了」 on)
        xp_api.router,
        # /cairn/route/<gpxId> (SP-1018): Cairn's 「在 Trig 看賽事天氣」 → that race's weather; never in the demo
        xp_api.page_router,
        # AI 問答 (SP-785 / SP-786, backend/ai): the owner's key, the owner only; never in the demo
        ai_api.router,
    ]
    for r in routers:
        # the demo never mounts sync / connect / auto-plan / backup / injuries (§3.1 item 4),
        # nor the public share pages or the 課表訂閱 feed (it creates no shares), nor sign-in
        if demo and (id(r) in owner_only or r is racepower_api.share_router or r is pace_api.router
                     or r is account_api.router
                     or r is account_email_api.router or r is link_api.router or r is coach_api.router
                     or r is coach_board_api.router
                     or r is viewing_api.router
                     or r is pwa_api.router
                     or r is admin_api.router):
            continue
        app.include_router(r)
    # the tenant of each request (and the demo's rules): outermost, so every route sees it
    app.add_middleware(TenancyMiddleware)
    # slow requests, 5xx and unhandled exceptions (with traceback) to the app log (SP-215);
    # outside the tenant middleware so its time counts too
    from backend.applog import RequestLogMiddleware
    app.add_middleware(RequestLogMiddleware)
    app.state.demo = demo

    @app.get("/api/v1/static/{name}.html", include_in_schema=False)
    def _static_page(name: str, request: Request):
        """A page opened by its file name (compare.html): rendered like the routed pages
        (language, inlined catalog), not served raw by the mount below."""
        if name in OLD_PAGE_NAMES:       # renamed page (SP-498): links made before the rename
            target = f"/api/v1/static/{OLD_PAGE_NAMES[name]}.html"
            return RedirectResponse(target + ("?" + request.url.query if request.url.query else ""),
                                    status_code=308)
        if not name.replace("_", "").isalnum() or not (PAGES_DIR / f"{name}.html").is_file():
            raise HTTPException(404, "page not found")
        if demo and name in DEMO_HIDDEN_PAGES:
            raise HTTPException(404, "page not found")
        if name in ("pricing", "plans"):  # SP-846: the plan table (and pricing's prices, buttons) per request
            from backend.billing import plan_table as _PT
            if name == "pricing":
                return _PT.pricing_page()
            return render_page(name, fill={"plan_rows": _PT.rows_html(name)})
        return render_page(name)


    # shared page assets (shell.js: the app-wide navigation every page includes)
    class _RevalidatingStatic(StaticFiles):
        """Page scripts / styles: the browser must revalidate on every load (ETag → 304 when
        unchanged), so a deploy is never hidden behind a heuristically cached old shell.js."""

        def file_response(self, *args, **kwargs):
            resp = super().file_response(*args, **kwargs)
            resp.headers["Cache-Control"] = "no-cache"
            return resp

    # the API's old prefix (before SP-498 / SP-494): bookmarks, installed home-screen apps and
    # shared links get a 308 to the same path under /api/v1/app (method and body kept). Keep it
    # at least one release after the rename
    @app.api_route(OLD_API_PREFIX + "/{rest:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    def _old_api_prefix(rest: str, request: Request):
        target = API_PREFIX + "/" + rest
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(target, status_code=308)

    app.mount("/api/v1/static", _RevalidatingStatic(directory=str(Path(__file__).parent / "static")), name="pages-static")

    if demo:
        @app.get("/demo", include_in_schema=False)
        def _demo_landing():
            return render_page("demo")

        @app.get("/", include_in_schema=False)
        def _demo_home():
            return RedirectResponse("/demo")

        @app.get("/robots.txt", include_in_schema=False)
        def _robots():
            from fastapi.responses import PlainTextResponse
            return PlainTextResponse("User-agent: *\nAllow: /demo$\nDisallow: /\n")

        @app.get("/healthz", include_in_schema=False)
        def _healthz():
            return {"ok": True}
    else:
        @app.get("/", include_in_schema=False)
        def _home():
            # 介紹頁 (SP-622): signed out in sign-in mode, "/" is the product's introduction (a public path,
            # login.PUBLIC_PATHS); signed in — and the owner's app without sign-in — the overview, as before
            from backend.accounts import login as _login
            if _login.required() and _login.current_user() is None:
                from backend.api import intro as intro_api
                return intro_api.page()
            return RedirectResponse("/api/v1/overview/page")

        # monitoring: public in sign-in mode too (SP-58, deploy/commercial.md §4); says which
        # mode the process froze at start-up (signin | owner), the deploy's smoke test reads it
        @app.get("/healthz", include_in_schema=False)
        def _healthz_owner():
            from backend.accounts import login as _login
            return {"ok": True, "mode": _login.mode() or _login.OWNER_MODE}

        # bookmarks of the removed React SPA (frontend/, 2026-10-04) → their static page;
        # its pages without one (/running, /trail, /ai) are gone and 404
        def _to(target: str):
            return lambda: RedirectResponse(target)

        for old, target in OLD_SPA_PATHS.items():
            app.add_api_route(old, _to(target), methods=["GET"], include_in_schema=False)
        app.add_api_route("/activities/{workout_id}", _to(OLD_SPA_PATHS["/activities"]),
                          methods=["GET"], include_in_schema=False)
    return app


app = build_app()
