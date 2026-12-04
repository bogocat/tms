"""The detector invocation half (tms#159 part 2) — exit status in, three answers out.

A verified defect is only falsifiable if the check that found it can be re-run,
and the *meaning* of the re-run is the whole contract: ``0`` = the condition is
present (the defect is back), ``1`` = absent (checked, clear), anything else =
the check itself is broken. This file pins that mapping and nothing else.

The traps pinned here:

* **present and absent are distinct facts**, asserted in both directions.
  Inverting the two would turn every healthy fix into a regression.
* a check that exits 2, is killed by a signal, times out, or cannot be spawned is
  **broken** — never "absent". A check that could not answer has not told us the
  bug is gone, and folding that into "absent" is a clean-looking sweep over
  defects nothing re-checked (ADR-003: absence of evidence may not select the
  negative claim).
* the runner supplies this package's ``lib/`` on ``PYTHONPATH`` itself. tms#122:
  cron inherited no nvm bin dir and review dispatch died silently for 10 days —
  a scheduled check that cannot import its module is the same shape.
* the declared timeout reaches the runner, so a hang becomes one broken result
  inside a nightly run instead of an open job with no output.
"""

import os
import subprocess

import pytest

from tms import detectors as d

FP = "pipeline-health:junction-drift:152"


def _detector(command, *, detector_id="pipeline-health", timeout=30):
    return d.Detector(
        id=detector_id,
        command=tuple(command),
        owner_repo="tms",
        description="a check, declared not improvised",
        timeout=timeout,
    )


def _runner(returncode=0, stdout="", stderr="", calls=None):
    def run(argv, timeout, env):
        if calls is not None:
            calls.append({"argv": list(argv), "timeout": timeout,
                          "env": dict(env)})
        return returncode, stdout, stderr

    return run


# ── the result contract ──────────────────────────────────────────


def test_exit_0_is_present_exit_1_is_absent_and_exit_2_is_broken():
    detector = _detector(["check", "{fingerprint}"])

    present = d.run_detector(detector, repo="distillery", fingerprint=FP,
                             runner=_runner(0, stdout="152 still has no junctions\n"))
    absent = d.run_detector(detector, repo="distillery", fingerprint=FP,
                            runner=_runner(1))
    broken = d.run_detector(detector, repo="distillery", fingerprint=FP,
                            runner=_runner(2, stderr="Traceback: KeyError\n"))

    assert present.result == d.PRESENT
    assert absent.result == d.ABSENT
    assert broken.result == d.BROKEN

    # A broken check is distinguishable from a healthy "absent" — that is the
    # whole reason the third arm exists.
    assert broken.reason == "exit-2"
    assert "KeyError" in broken.stderr
    assert broken.exit_code == 2


def test_present_and_absent_are_not_the_same_answer():
    detector = _detector(["check", "{key}"])
    assert (d.run_detector(detector, repo="r", fingerprint=FP,
                           runner=_runner(0)).result
            != d.run_detector(detector, repo="r", fingerprint=FP,
                              runner=_runner(1)).result)


def test_a_timeout_is_broken_not_absent():
    detector = _detector(["check", "{key}"], timeout=5)

    def runner(argv, timeout, env):
        raise subprocess.TimeoutExpired(list(argv), timeout)

    result = d.run_detector(detector, repo="r", fingerprint=FP, runner=runner)

    assert result.result == d.BROKEN
    assert result.reason == "timeout"
    assert result.exit_code is None


def test_a_command_that_cannot_be_spawned_is_broken_not_absent():
    detector = _detector(["/nonexistent/check", "{key}"])

    def runner(argv, timeout, env):
        raise FileNotFoundError(2, "No such file or directory")

    result = d.run_detector(detector, repo="r", fingerprint=FP, runner=runner)

    assert result.result == d.BROKEN
    assert result.reason == "spawn-failure"
    assert "No such file" in result.stderr


def test_a_killed_check_is_broken_not_absent():
    detector = _detector(["check", "{key}"])
    result = d.run_detector(detector, repo="r", fingerprint=FP,
                            runner=_runner(-15))
    assert result.result == d.BROKEN
    assert result.reason == "signal-15"


def test_the_result_carries_the_argv_that_was_actually_run():
    detector = _detector(["check", "--key", "{key}"])
    result = d.run_detector(detector, repo="r", fingerprint=FP,
                            runner=_runner(1))
    assert result.argv == ("check", "--key", "152")
    assert result.detector == "pipeline-health"


# ── environment and timeout ──────────────────────────────────────


def test_the_runner_gets_the_lib_root_on_pythonpath():
    """tms#122: a schedule that cannot import the module is a silent check."""
    calls = []
    d.run_detector(_detector(["python3", "-m", "tms.producers.pipeline_health",
                              "{fingerprint}"]),
                   repo="distillery", fingerprint=FP,
                   runner=_runner(0, calls=calls),
                   env={"PATH": "/usr/bin:/bin"})

    pythonpath = calls[0]["env"]["PYTHONPATH"].split(os.pathsep)
    assert pythonpath[0] == d.lib_root(), pythonpath
    assert any(entry.endswith("/lib") for entry in pythonpath), pythonpath
    assert calls[0]["env"]["PATH"] == "/usr/bin:/bin"


def test_an_existing_pythonpath_is_kept_and_not_duplicated():
    calls = []
    lib = d.lib_root()
    d.run_detector(_detector(["check", "{key}"]), repo="r", fingerprint=FP,
                   runner=_runner(0, calls=calls),
                   env={"PYTHONPATH": os.pathsep.join([lib, "/elsewhere"])})

    pythonpath = calls[0]["env"]["PYTHONPATH"].split(os.pathsep)
    assert pythonpath == [lib, "/elsewhere"], pythonpath


def test_the_declared_timeout_reaches_the_runner():
    calls = []
    d.run_detector(_detector(["check", "{key}"], timeout=7),
                   repo="r", fingerprint=FP, runner=_runner(0, calls=calls))
    assert calls[0]["timeout"] == 7
