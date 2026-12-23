"""設定 › 進階設定 › AI 助理的金鑰 (SP-2859) in a real browser on the demo athlete's own server: the owner makes a
read and a write key (each shown once), the assistant uses them from outside the browser, the page then shows
what it did, and a revoked key is refused at once. On a phone nothing is wider than the screen. And a race moved
by the assistant moves the plan: the real re-plan runs in the server, and what waits for a yes is approved.

Run: ./e2e.sh -k sp2859 (see conftest.py)."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from backend.tests.e2e import _browser, _server
from backend.tests.e2e._browser import open_page

expect = pytest.importorskip("playwright.sync_api", reason="Playwright not installed (requirements-dev.txt)").expect

pytestmark = pytest.mark.e2e
SHOTS = os.environ.get("SP2859_SHOTS")          # a folder: also save the pictures of the ticket there


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """Its own server: keys and a race are made here."""
    root = tmp_path_factory.mktemp("sp2859-root")
    srv = _server.Server(_server.build_base(root), root / "uvicorn.log")
    yield srv
    srv.stop()


def _shot(target, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        target.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def _call(server, method, path, key, body=None):
    """The assistant's own request (no browser, no cookie): (status, answer)."""
    req = urllib.request.Request(server.url + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-TRC-Assistant-Token": key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _open(browser, server, viewport, locale="zh-TW"):
    ctx = browser.new_context(base_url=server.url, viewport=viewport, locale=locale, timezone_id="Asia/Taipei")
    ctx.set_default_timeout(60_000)
    _browser.blank_tiles(ctx, server.url)
    pg = ctx.new_page()
    pg.on("dialog", lambda d: d.accept())
    open_page(pg, _server.PAGES["settings"] + ("?lang=en" if locale == "en" else "?lang=zh-TW"))
    pg.click("#tab-advanced")
    pg.locator("#assistant").scroll_into_view_if_needed()
    expect(pg.locator("#assistant")).to_be_visible()
    return ctx, pg


def _make(pg, kind) -> str:
    pg.locator(f'.asst-key[data-kind="{kind}"] .asst-make').click()
    box = pg.locator("#asst-token")
    expect(box).to_have_value(re.compile("^trca" + kind[0] + "_"))
    return box.input_value()


def test_make_use_and_revoke_the_two_keys(e2e_browser, server):
    ctx, pg = _open(e2e_browser, server, {"width": 1200, "height": 900})
    try:
        expect(pg.locator("#asst-log")).to_contain_text("還沒有紀錄")
        read, write = _make(pg, "read"), _make(pg, "write")
        _shot(pg.locator("#assistant"), "1-made")
        day = (dt.date.today() + dt.timedelta(days=200)).isoformat()
        st, a = _call(server, "GET", "/api/assistant/day", read)
        assert st == 200 and a["date"] == dt.date.today().isoformat()
        st, a = _call(server, "POST", "/api/assistant/events", write, {"name": "合成測試賽", "date": day, "priority": "C"})
        assert st == 200, a
        eid = a["event"]["id"]
        assert _call(server, "PATCH", f"/api/assistant/events/{eid}", write, {"priority": "B"})[0] == 200
        assert _call(server, "DELETE", f"/api/assistant/events/{eid}", write)[0] == 403
        assert _call(server, "GET", "/api/v1/plan", read)[0] == 403
        ctx.close()
        ctx, pg = _open(e2e_browser, server, {"width": 1200, "height": 900})
        expect(pg.locator("#asst-made")).to_be_hidden()                          # shown once only
        rows = pg.locator("#asst-log .asst-row")
        expect(rows).to_have_count(3)
        expect(rows.nth(0)).to_contain_text("要刪除賽事 沒有成功")
        expect(rows.nth(1)).to_contain_text("改賽事「合成測試賽」：重要程度 C → B")
        expect(rows.nth(2)).to_contain_text(f"新增賽事「合成測試賽」（{day}）")
        expect(pg.locator('.asst-key[data-kind="read"] .asst-state')).to_contain_text("上次使用")
        _shot(pg.locator("#assistant"), "2-log")
        pg.locator('.asst-key[data-kind="read"] .asst-revoke').click()
        expect(pg.locator('.asst-key[data-kind="read"] .asst-state')).to_have_text("還沒產生")
        assert _call(server, "GET", "/api/assistant/day", read)[0] == 401
        assert _call(server, "PATCH", f"/api/assistant/events/{eid}", write, {"priority": "C"})[0] == 200
    finally:
        ctx.close()


def _plan(server) -> list:
    """The stored plan from today on: [(day, title, minutes)]."""
    con = sqlite3.connect(f"file:{server.base / 'wko5coach.db'}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute("SELECT day, title, minutes FROM plan_sessions WHERE state = 'active' AND kind != 'notice' "
                           "AND day >= ? ORDER BY day, title", (dt.date.today().isoformat(),)).fetchall()
    finally:
        con.close()


def test_a_race_moved_by_the_assistant_moves_the_plan(e2e_browser, server):
    ctx, pg = _open(e2e_browser, server, {"width": 1200, "height": 900})
    try:
        read, write = _make(pg, "read"), _make(pg, "write")
        open_page(pg, _server.PAGES["schedule"])
        pg.wait_for_selector("#calwrap:not(.loading)", timeout=60_000)           # the plan as it is, saved
    finally:
        ctx.close()

    def get(p):
        return _call(server, "GET", f"/api/assistant/{p}", read)[1]

    race = next(e for e in get("season")["events"] if e["id"] == "demo-50k")
    seen = {x["id"] for x in get("changes?limit=50")["recent"]}
    before = _plan(server)
    new = (dt.date.fromisoformat(race["date"]) + dt.timedelta(days=42)).isoformat()
    st, a = _call(server, "PATCH", "/api/assistant/events/demo-50k", write, {"date": new})
    assert st == 200 and a["replan"] == "started" and a["event"]["date"] == new, a
    end, ch = time.monotonic() + 90, {}
    while time.monotonic() < end:                                               # the background run
        ch = get("changes?limit=50")
        if ch["pending"] or {x["id"] for x in ch["recent"]} - seen:
            break
        time.sleep(2)
    if ch["pending"]:                                                            # a big change waits, as on the site
        assert ch["pending"]["items"] and all(i["title"] for i in ch["pending"]["items"])
        st, a = _call(server, "POST", f"/api/assistant/changes/{ch['pending']['id']}/approve", write)
        assert st == 200 and a["status"] == "applied", a
    assert _plan(server) != before
    # what is stored now is what the site plans for the new date: 重算 has nothing left to change
    with urllib.request.urlopen(f"{server.url}/api/v1/overview/plan/reconcile", timeout=120) as r:
        assert json.load(r)["changes"] == []
    season = get("season")
    assert next(e for e in season["events"] if e["id"] == "demo-50k")["date"] == new


def test_somebody_else_does_not_see_the_block(e2e_browser, server):
    """The server answers 403 to anyone but the owner (test_assistant_api_sp2859.py, sign-in mode): the page
    then shows nothing about it."""
    ctx = e2e_browser.new_context(base_url=server.url, viewport={"width": 1200, "height": 900}, locale="zh-TW")
    try:
        ctx.set_default_timeout(60_000)
        _browser.blank_tiles(ctx, server.url)
        ctx.route("**/api/v1/settings/assistant-keys", lambda r: r.fulfill(status=403, json={"detail": {"code": "OWNER_ONLY"}}))
        pg = ctx.new_page()
        with pg.expect_response("**/api/v1/settings/assistant-keys"):
            open_page(pg, _server.PAGES["settings"] + "?lang=zh-TW")
        pg.click("#tab-advanced")
        expect(pg.locator("#debugapi")).to_be_visible()                          # the tab itself is there
        expect(pg.locator("#assistant")).to_be_hidden()
        expect(pg.get_by_text("AI 助理的金鑰")).to_be_hidden()
    finally:
        ctx.close()


@pytest.mark.parametrize("locale", ["zh-TW", "en"])
def test_on_a_phone_everything_fits(e2e_browser, server, locale):
    ctx, pg = _open(e2e_browser, server, {"width": 390, "height": 844}, locale)
    try:
        _make(pg, "read")
        w = pg.evaluate("document.documentElement.clientWidth")
        for sel in ("#assistant .asst-key", "#assistant button:visible", "#asst-token", "#asst-log"):
            for b in pg.locator(sel).all():
                r = b.bounding_box()
                assert r["x"] >= 0 and r["x"] + r["width"] <= w, (sel, r)
        assert pg.evaluate("document.documentElement.scrollWidth") <= w
        _shot(pg.locator("#assistant"), f"3-phone-{locale}")
    finally:
        ctx.close()
