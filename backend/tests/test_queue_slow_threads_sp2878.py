"""SP-2878 (QA): the test file of the hot-first queue (test_queue_hot_first_sp394.py) tells a slow
machine from a wrong order.

  1. with the background threads 2 s late (what a loaded machine does to them) the whole file passes;
  2. with the order 「先算最近 90 天、再補舊活動」 turned round, it fails.

Each test runs that whole file, in its own order and in one process, in a pytest of its own with a
small plugin (written to a temp folder) that delays the threads or turns the order round; nothing of
the repo is changed. The delay is put before the thread's work, with the job already marked running:
a thread that was started and does not get the CPU.
"""
from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

pytestmark = pytest.mark.needs_core       # the public mirror skips the inner tests: nothing to see there

REPO = Path(__file__).resolve().parents[2]
TARGET = "backend/tests/test_queue_hot_first_sp394.py"
DELAY_S = 2.0
TIMEOUT_S = 1200                          # a stop for a hang, never an expectation about speed

SLOW = """
import threading, time
from pathlib import Path
_run = threading.Thread.run

def run(self):
    if self.name.startswith({prefixes!r}):
        with open({mark!r}, "a") as f:
            f.write(self.name + "\\n")
        time.sleep({delay!r})
    _run(self)

threading.Thread.run = run
"""

# the classification: what is older than a year is taken for the last 90 days and the other way round
CLASSIFICATION_OLD_FIRST = """
def pytest_collection_modifyitems():
    from backend.api import activity_auto as AA
    right = AA._tier

    def wrong(w, today):
        with open({mark!r}, "a") as f:
            f.write("tier\\n")
        return {{"hot": "cold", "cold": "hot"}}.get(right(w, today), "warm")
    AA._tier = wrong
"""

# the first import: the last 90 days are left for the back-fill, the older files are parsed first
IMPORT_OLD_FIRST = """
def pytest_collection_modifyitems():
    from backend.engine.racepower import cptest as T
    from backend.engine.wko5expr import fitdataset as FD
    right = FD._deferred

    def wrong(stale, today):
        with open({mark!r}, "a") as f:
            f.write("deferred\\n")
        old = {{p for _, p in right(stale, today)}}
        info = T.object_info()
        recent = [(T._file_date(p, info), p) for p in stale if p not in old]
        return sorted((x for x in recent if x[0] is not None), key=lambda x: (x[0], str(x[1])), reverse=True)
    FD._deferred = wrong
"""


def run_file(tmp_path: Path, plugin: str, **values) -> tuple[int, list, str, list]:
    """(exit code, [(test, "passed" | "failed" | "error" | "skipped", message)], output, what the plugin
    noted) of the whole target file run with `plugin`."""
    mark, report = tmp_path / "mark.txt", tmp_path / "report.xml"
    (tmp_path / "sp2878_plugin.py").write_text(plugin.format(mark=str(mark), **values), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}   # not the outer run's (xdist)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(tmp_path), env.get("PYTHONPATH")) if p)
    got = subprocess.run([sys.executable, "-m", "pytest", TARGET, "-q", "--tb=line", "-p", "sp2878_plugin",
                          "-p", "no:cacheprovider", f"--junitxml={report}"],
                         cwd=REPO, env=env, capture_output=True, text=True, timeout=TIMEOUT_S)
    out = got.stdout + got.stderr
    assert report.exists(), out[-3000:]
    tests = []
    for case in ET.parse(report).getroot().iter("testcase"):
        state, message = "passed", ""
        for tag, name in (("failure", "failed"), ("error", "error"), ("skipped", "skipped")):
            hit = case.find(tag)
            if hit is not None:
                state, message = name, (hit.get("message") or "")[:300]
        tests.append((case.get("name"), state, message))
    noted = mark.read_text().splitlines() if mark.exists() else []
    return got.returncode, tests, out, noted


@pytest.mark.parametrize("prefixes", [
    pytest.param(("warmup-low-",), id="warm-up-thread"),
    pytest.param(("job-", "warmup-low-", "status-refresh"), id="every-background-thread"),
])
def test_sp2878_the_whole_file_passes_with_background_threads_two_seconds_late(tmp_path, prefixes):
    """驗收條件 1."""
    code, tests, out, noted = run_file(tmp_path, SLOW, prefixes=prefixes, delay=DELAY_S)
    assert noted, "no background thread was delayed: this run says nothing"
    assert tests, out[-3000:]
    assert [t for t in tests if t[1] != "passed"] == []
    assert code == 0, out[-3000:]


@pytest.mark.parametrize("plugin", [
    pytest.param(CLASSIFICATION_OLD_FIRST, id="classification"),
    pytest.param(IMPORT_OLD_FIRST, id="first-import"),
])
def test_sp2878_the_file_fails_when_older_activities_go_before_the_last_90_days(tmp_path, plugin):
    """驗收條件 2."""
    code, tests, out, noted = run_file(tmp_path, plugin)
    assert noted, "the wrong order was never used: this run says nothing"
    failed = [t for t in tests if t[1] == "failed"]
    print("red with the wrong order:", *failed, sep="\n  ")
    # red because a test's own check saw it, not because the run broke
    assert code == 1, out[-3000:]
    assert [t for t in tests if t[1] == "error"] == []
    assert any("assert" in message.lower() for _, _, message in failed), failed
