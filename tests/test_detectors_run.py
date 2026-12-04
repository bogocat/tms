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


# ── review round 1: the REAL default runner ──────────────────────
#
# Every test above injects a runner, which means none of them exercised
# `_run` — the process boundary that a nightly cron actually depends on. A
# check's bytes, a missing binary, a hang and a non-zero exit are exactly the
# cases that must not take the whole sweep down with them, so these spawn real
# processes (no database, no network) and read the contract off the result.


def _sh(script):
    return ("/bin/sh", "-c", script)


def _real(detector, **kwargs):
    kwargs.setdefault("repo", "r")
    kwargs.setdefault("fingerprint", FP)
    kwargs.setdefault("env", {"PATH": "/usr/bin:/bin"})
    return d.run_detector(detector, **kwargs)


def test_the_default_runner_replaces_undecodable_output_instead_of_dying():
    """A check's output is bytes; 0xFF is not UTF-8 and must not raise."""
    result = _real(_detector(_sh(r"printf '\377\376 ok'")))

    assert result.result == d.PRESENT
    assert "ok" in result.stdout
    assert "\ufffd" in result.stdout, "undecodable bytes are replaced, not dropped"


def test_the_default_runner_reports_a_missing_command_as_broken():
    result = _real(_detector(("/nonexistent/tms-check",)))

    assert (result.result, result.reason) == (d.BROKEN, d.REASON_SPAWN_FAILURE)
    assert result.exit_code is None


def test_the_default_runner_times_out_as_broken():
    result = _real(_detector(_sh("sleep 5"), timeout=1))

    assert (result.result, result.reason) == (d.BROKEN, d.REASON_TIMEOUT)


def test_the_default_runner_does_not_raise_on_a_non_zero_exit():
    """check=False: a failing check is an answer, not an exception."""
    result = _real(_detector(_sh("exit 3")))

    assert (result.result, result.reason, result.exit_code) == (
        d.BROKEN, "exit-3", 3)


def test_the_default_runner_passes_the_expanded_argv_and_the_environment():
    detector = _detector((
        "/bin/sh", "-c",
        'printf "%s|%s|%s" "$1" "$TMS_TEST_MARKER" "$PYTHONPATH"', "sh",
        "{key}"))
    env = {"PATH": "/usr/bin:/bin", "TMS_TEST_MARKER": "from-caller"}

    result = _real(detector, env=env)

    key, marker, pythonpath = result.stdout.split("|")
    assert key == "152"
    assert marker == "from-caller"
    assert pythonpath.split(os.pathsep)[0] == d.lib_root()


def test_the_default_runner_gives_the_child_an_empty_stdin():
    """With DEVNULL, a child that reads stdin sees EOF instead of blocking.

    Under cron the inherited stdin is /dev/null anyway, but an interactive
    `tms defect sweep` would hand a check the operator's terminal — and a check
    that waits on stdin would hold the nightly run open until it returns.
    """
    result = _real(_detector(_sh('read -r line; echo "got:[$line]"')))

    assert result.result == d.PRESENT
    assert "got:[]" in result.stdout
