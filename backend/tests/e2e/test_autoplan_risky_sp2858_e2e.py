"""「只問有風險的」(SP-2858) in a real browser on the demo athlete: turned on in 課表偏好, and then a week
that grows by more than 20 % is the only thing that waits — its sessions stay, the next week's change is
already in the plan — until 同意 is pressed on the 課表 page. Real server, real clicks; the only thing set
by hand is the stored plan (two weeks made lighter in the server's own demo database), so that planning
again makes one of them grow too fast.

Run: ./e2e.sh -k sp2858 (see conftest.py)."""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
from pathlib import Path

import pytest

from backend.tests.e2e import _browser, _server
from backend.tests.e2e._browser import open_page

expect = pytest.importorskip("playwright.sync_api", reason="Playwright not installed (requirements-dev.txt)").expect

pytestmark = pytest.mark.e2e
AUTO = "/api/v1/overview/plan/auto"
SHOTS = os.environ.get("SP2858_SHOTS")          # a folder: also save the pictures of the ticket there


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """Its own server: the settings and the plan are changed here."""
    root = tmp_path_factory.mktemp("sp2858-root")
    srv = _server.Server(_server.build_base(root), root / "uvicorn.log")
    yield srv
    srv.stop()


@pytest.fixture
def page(e2e_browser, server):
    ctx = e2e_browser.new_context(base_url=server.url, viewport={"width": 1400, "height": 900},
                                  locale="zh-TW", timezone_id="Asia/Taipei")
    ctx.set_default_timeout(30_000)
    _browser.blank_tiles(ctx, server.url)
    pg = ctx.new_page()
    pg.on("dialog", lambda d: d.accept())
    yield pg
    ctx.close()


def _ready(page):
    open_page(page, _server.PAGES["schedule"])
    page.wait_for_selector("#calwrap:not(.loading)", timeout=60_000)


def _auto_tab(page):
    page.click("#pf-btn")
    page.click("#pf-tab-auto")
    expect(page.locator("#pf-p-auto")).to_be_visible()


def _shot(target, name):
    if SHOTS:
        Path(SHOTS).mkdir(parents=True, exist_ok=True)
        target.screenshot(path=str(Path(SHOTS) / f"{name}.png"))


def _rows(server, sql, *args):
    con = sqlite3.connect(str(server.base / "wko5coach.db"), timeout=30)
    try:
        out = con.execute(sql, args).fetchall()
        con.commit()
        return out
    finally:
        con.close()


def _lighter(server, week, share):
    """The stored auto sessions of a week with `share` of their load; {uid: minutes then}."""
    rows = _rows(server, "SELECT uid, minutes FROM plan_sessions WHERE week_start = ? AND origin = 'auto' "
                         "AND state = 'active' AND edited = 0 AND kind = 'easy' "
                         "AND tss IS NOT NULL AND minutes > 0", week)
    assert rows, week
    _rows(server, "UPDATE plan_sessions SET minutes = CAST(minutes * ? AS INTEGER), tss = tss * ? "
                  f"WHERE uid IN ({','.join('?' * len(rows))})", share, share, *[u for u, _m in rows])
    return dict(_minutes(server, week, [u for u, _m in rows]))


def _minutes(server, week, uids):
    got = dict(_rows(server, "SELECT uid, minutes FROM plan_sessions WHERE week_start = ?", week))
    return {u: got.get(u) for u in uids}


def test_only_the_risky_week_waits_until_it_is_approved(page, server):
    _ready(page)
    _auto_tab(page)
    big, risky = page.locator("#ap-cb"), page.locator("#ap-cr")
    expect(risky).not_to_be_checked()                       # off for everybody unless turned on
    big.uncheck()
    expect(page.locator("#ap-cr-row")).to_be_hidden()       # nothing waits at all: nothing to narrow
    big.check()
    expect(page.locator("#ap-cr-row")).to_be_visible()
    risky.check()
    _shot(page.locator("#pf"), "1-setting")
    page.click("#pf-save")
    page.wait_for_function(f"async () => (await (await fetch('{AUTO}')).json()).settings.confirm_risky === true")
    page.request.post(f"{AUTO}/run")                        # the plan as it is now: nothing left to change

    monday = dt.date.today() - dt.timedelta(days=dt.date.today().weekday())
    w1, w2 = ((monday + dt.timedelta(weeks=n)).isoformat() for n in (1, 2))
    fast = _lighter(server, w1, 0.5)                        # planned again: twice the load
    fine = _lighter(server, w2, 0.92)                       # planned again: + 9 %
    res = page.request.post(f"{AUTO}/run")
    if res.status == 429:                                   # SP-714: a cool-down per person
        page.wait_for_timeout(1000 * (int(res.headers.get("retry-after") or 60) + 1))
        res = page.request.post(f"{AUTO}/run")
    assert res.ok, res.text()
    p = page.request.get(AUTO).json()["pending"]
    # (the demo also has a real one: its 50K is near, and planning again swaps a long run of w2 for an easy one)
    assert p and {x.get("week") for x in p["big"] if x["rule"] == "tss"} == {w1}, p["big"]
    assert set(fast) <= {i["uid"] for i in p["items"]}
    assert {x["rule"] for x in p["big"]} <= {"tss", "race"}
    assert _minutes(server, w1, fast) == fast               # stays
    assert _minutes(server, w2, fine) != fine               # already in the plan

    _ready(page)
    box = page.locator("#autoplan .ap-pend")
    expect(box).to_contain_text("這幾堂維持原本的課；其他的調整已經套用")
    expect(box).to_contain_text("> +20%")
    box.scroll_into_view_if_needed()
    _shot(page, "2-waiting")
    box.locator("[data-approve]").click()
    expect(page.locator("#autoplan .ap-pend")).to_have_count(0, timeout=60_000)
    after = _minutes(server, w1, fast)
    assert all(after[u] is None or after[u] > m for u, m in fast.items()) and after != fast
    assert page.request.get(AUTO).json()["pending"] is None
    page.wait_for_selector("#calwrap:not(.loading)", timeout=60_000)
    log = page.locator("#autoplan details")
    log.locator("summary").first.click()                    # 自動調整紀錄: what changed, and why
    expect(log).to_contain_text("依最新的活動重新排課")
    expect(log.locator("[data-undo]").first).to_be_visible()
    _shot(page, "3-approved")
