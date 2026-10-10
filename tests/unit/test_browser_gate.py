"""The browser tests skip without a browser by default, but a CI job that exists to run them must fail
when it cannot (PR #8 review): ``ADW_REQUIRE_BROWSER=1`` turns the skip into a failure."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _run_browser_tests(**env: str) -> subprocess.CompletedProcess[str]:
    full = {k: v for k, v in os.environ.items() if k not in ("ADW_REQUIRE_BROWSER", "ADW_TEST_CHROMIUM")}
    full.update(env, ADW_TEST_CHROMIUM=str(ROOT / "no-such-chromium"))  # launch fails deterministically
    return subprocess.run([sys.executable, "-m", "pytest", "tests/browser", "-q", "-rs", "-x", "-p", "no:cacheprovider"],
                          cwd=ROOT, env=full, capture_output=True, text=True, timeout=120)


def test_browser_tests_skip_without_a_browser_but_fail_when_one_is_required():
    relaxed = _run_browser_tests()
    assert relaxed.returncode == 0 and "skipped" in relaxed.stdout and "passed" not in relaxed.stdout
    strict = _run_browser_tests(ADW_REQUIRE_BROWSER="1")
    assert strict.returncode != 0 and "ADW_REQUIRE_BROWSER is set but" in strict.stdout
