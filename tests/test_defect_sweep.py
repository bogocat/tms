"""The nightly regression sweep (tms#159 part 3) — re-testing what was verified.

Every test injects both boundaries: the detector registry (a dict of declared
detectors) and the runner (a fake process). Nothing here touches a cluster, a
network, a real check or the live register — the sqlite shim in ``conftest.py``
carries migrations 008/011's CHECKs, so a write that would violate them in
postgres fails here too.

The traps this file pins, one per acceptance criterion:

* AC1 — a firing detector sets ``regressed_at`` and ``regression_count`` and
  leaves ``recurrence_count`` **alone**: a regression is not a recurrence, and
  the sweep must not route through intake's upsert (which bumps both).
* AC2 — a detector that does not fire leaves the row untouched and says
  ``clear``; and a second night cannot double-count the same regression.
* AC3 — a check that exits outside ``{0, 1}`` files a defect **against the
  detector** (repo ``tms``, class ``logic``, ``detector=None``) and does **not**
  mark the defect regressed. A second night recurs on that row instead of filing
  a duplicate.
* AC4 — checked / skipped-no-detector / broken are printed every run, and
  ``skipped-no-detector`` counts **every** detector-less row, ``new`` ones
  included (008 already makes verified-without-detector impossible, so counting
  only merged rows would hide the newest holes).
* AC5 — ``--dry-run`` writes nothing and files nothing.
"""

import json
from pathlib import Path

import pytest

from tms import defect_sweep as ds
from tms import detectors as d

DETECTOR = "pipeline-health"
FP = "pipeline-health:junction-drift:152"
FP2 = "pipeline-health:junction-drift:153"
FP3 = "distillery-silent-success:empty-extraction:77"
VERIFIED = "2026-11-20T06:00:00+00:00"
MERGED = "2026-11-19T06:00:00+00:00"
SHA = "ccb83dd54e662eed4a2c26f8b6f12d1dd72de91f"
BIN_TMS = Path(__file__).resolve().parent.parent / "bin" / "tms"

FACT_COLUMNS = ("regressed_at", "regression_count", "recurrence_count",
                "verified_at", "detector")


# ── fixtures ────────────────────────────────────────────────────


def _insert(test_db, defect_id, *, repo="distillery", fingerprint=FP,
            detector: str | None = DETECTOR, verified_at: str | None = VERIFIED,
            merged_at: str | None = MERGED,
            regressed_at: str | None = None, regression_count=0,
            recurrence_count=1):
    test_db().cursor().execute(
        """INSERT INTO escaped_defects (
               defect_id, repo, introducing_pr, introducing_commit,
               defect_class, severity, discovered_at, discovery_source,
               description, fix_pr, fingerprint, detector, merged_at,
               verified_at, deployed_sha, regressed_at, regression_count,
               recurrence_count)
           VALUES (?, ?, NULL, NULL, 'silent-failure', 'ungraded',
                   '2026-11-01T00:00:00+00:00', 'detector', 'a check found it',
                   7, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (defect_id, repo, fingerprint, detector, merged_at, verified_at,
         SHA if verified_at else None, regressed_at, regression_count,
         recurrence_count))
    test_db().commit()


def _facts(test_db, defect_id):
    cur = test_db().cursor()
    cur.execute("SELECT " + ", ".join(FACT_COLUMNS)
                + " FROM escaped_defects WHERE defect_id = %s", (defect_id,))
    return dict(zip(FACT_COLUMNS, cur.fetchone()))


def _defect_rows(test_db):
    """Every register row as (repo, defect_class, detector, fingerprint, description)."""
    cur = test_db().cursor()
    cur.execute("SELECT repo, defect_class, detector, fingerprint, description "
                "FROM escaped_defects ORDER BY created_at, defect_id")
    return cur.fetchall()


def _registry(*detector_ids):
    registry = {}
    for detector_id in detector_ids:
        d.register(d.Detector(
            id=detector_id,
            command=("check", "--repo", "{repo}", "--key", "{key}"),
            owner_repo="tms",
            description="test detector",
        ), registry=registry)
    return registry


def _runner(exit_code):
    """A runner whose every invocation answers ``exit_code``."""
    def run(argv, timeout, env):
        return exit_code, "", "Traceback: KeyError: 'item_id'\n"
    return run


# ── AC1 — a firing detector regresses the row, and only that ─────


def test_a_firing_detector_sets_regressed_at_and_leaves_recurrence_count_alone(
        test_db):
    _insert(test_db, "d1", recurrence_count=3, regression_count=0)

    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(0))

    assert run.counts()[ds.REGRESSED] == 1
    facts = _facts(test_db, "d1")
    assert facts["regressed_at"] is not None
    assert facts["regression_count"] == 1
    # The AC's point: a regression is not a recurrence.
    assert facts["recurrence_count"] == 3
    assert run.records[0].written is True


def test_a_second_night_cannot_double_count_the_same_regression(test_db):
    _insert(test_db, "d1")
    ds.sweep(registry=_registry(DETECTOR), runner=_runner(0))

    second = ds.sweep(registry=_registry(DETECTOR), runner=_runner(0))

    facts = _facts(test_db, "d1")
    assert facts["regression_count"] == 1
    # The row is no longer a candidate: 'regressed' is the state, and the counter
    # preserves the history (010's contract).
    assert second.candidates == 0
    assert second.counts()[ds.REGRESSED] == 0


def test_a_losing_guard_is_reported_as_a_write_this_call_did_not_make(test_db):
    """The guarded UPDATE is the whole concurrency story: two sweeps, one stamp."""
    _insert(test_db, "d1")

    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(0),
                   now="2026-11-21T00:00:00+00:00",
                   record=None)
    assert run.records[0].written is True

    # A sweep that read the row before the stamp landed still holds a stale
    # candidate; re-running its decision must not claim a second write.
    stale = ds._record_for_row(
        ("d1", "distillery", FP, DETECTOR, VERIFIED),
        registry=_registry(DETECTOR), runner=_runner(0), dry_run=False,
        now=ds._now())
    assert stale.arm == ds.REGRESSED
    assert stale.written is False
    assert stale.reason == "update-guarded"
    assert _facts(test_db, "d1")["regression_count"] == 1


# ── AC2 — a check that does not fire leaves the row untouched ────


def test_a_detector_that_does_not_fire_leaves_the_row_untouched(test_db):
    _insert(test_db, "d1")
    before = _facts(test_db, "d1")

    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(1))

    assert run.records[0].arm == ds.CLEAR
    assert run.records[0].result == d.ABSENT
    assert run.counts()[ds.CLEAR] == 1
    assert _facts(test_db, "d1") == before


def test_checked_counts_every_invocation_and_nothing_more(test_db):
    _insert(test_db, "d1", fingerprint=FP)
    _insert(test_db, "d2", fingerprint=FP2)

    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(1))

    assert run.candidates == 2
    assert run.checked == 2


# ── AC3 — a broken check files against the detector, never regresses ─


def test_a_broken_detector_files_a_defect_and_does_not_mark_regressed(test_db):
    _insert(test_db, "d1")

    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(3))

    assert run.records[0].arm == ds.BROKEN
    assert run.records[0].reason == "exit-3"
    assert run.records[0].filed is True
    assert _facts(test_db, "d1")["regressed_at"] is None
    assert _facts(test_db, "d1")["regression_count"] == 0

    filed = [row for row in _defect_rows(test_db) if row[0] == "tms"]
    assert len(filed) == 1, filed
    repo, defect_class, detector, fingerprint, description = filed[0]
    assert repo == "tms"
    assert defect_class == "logic", "a broken check is not an app silent-failure"
    assert detector is None, "nothing can re-run a broken check, itself included"
    assert fingerprint.startswith("manual:")
    assert DETECTOR in description
    assert "exit-3" in description
    assert "KeyError" in description, "the filed defect must carry the evidence"


def test_a_second_broken_night_recurs_instead_of_duplicating(test_db):
    _insert(test_db, "d1")
    ds.sweep(registry=_registry(DETECTOR), runner=_runner(3))
    second = ds.sweep(registry=_registry(DETECTOR), runner=_runner(3))

    filed = [row for row in _defect_rows(test_db) if row[0] == "tms"]
    assert len(filed) == 1, "one broken detector is one defect, not one per night"
    assert second.records[0].file_outcome == "recurred"


def test_a_timeout_is_broken_and_files_with_its_reason(test_db):
    import subprocess

    _insert(test_db, "d1")

    def runner(argv, timeout, env):
        raise subprocess.TimeoutExpired(list(argv), timeout)

    run = ds.sweep(registry=_registry(DETECTOR), runner=runner)

    assert run.records[0].arm == ds.BROKEN
    assert run.records[0].reason == "timeout"
    description = [row for row in _defect_rows(test_db) if row[0] == "tms"][0][4]
    assert "timeout" in description


# ── AC4 — the counts line, every run ─────────────────────────────


def test_summary_states_checked_skipped_no_detector_and_broken(test_db):
    # Two candidates: one fires, one is clear.
    _insert(test_db, "d1", fingerprint=FP)
    _insert(test_db, "d2", fingerprint=FP2)
    # Two detector-less rows: a *new* one and a *fixed* (merged, unverified) one.
    # Both are counted — 008 already makes verified-without-detector impossible,
    # so a detector-less row can never be re-checked however far it gets.
    _insert(test_db, "d3", repo="pi-dotfiles", fingerprint="manual:aaa",
            detector=None, verified_at=None, merged_at=None)
    _insert(test_db, "d4", repo="home-portal", fingerprint="manual:bbb",
            detector=None, verified_at=None, merged_at=MERGED)
    # A detector without a verification is the verifier's row, not this sweep's.
    _insert(test_db, "d5", fingerprint=FP3, verified_at=None)

    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(1))
    summary = run.summary()

    assert "checked=2" in summary
    assert "skipped-no-detector=2" in summary
    assert "broken=0" in summary
    assert "skipped-unverified=1" in summary
    for arm in ds.ARMS:
        assert f"{arm}=" in summary, f"{arm} vanished from the counts line"


def test_a_detector_less_new_row_is_not_hidden_by_the_merged_one(test_db):
    _insert(test_db, "d4", repo="home-portal", fingerprint="manual:bbb",
            detector=None, verified_at=None, merged_at=MERGED)
    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(1))
    assert run.skipped_no_detector == 1

    _insert(test_db, "d3", repo="pi-dotfiles", fingerprint="manual:aaa",
            detector=None, verified_at=None, merged_at=None)
    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(1))
    assert run.skipped_no_detector == 2, (
        "a detector-less 'new' row is the same coverage hole as a merged one")


def test_an_unregistered_detector_is_reported_not_counted_as_checked(test_db):
    _insert(test_db, "d1", detector="never-declared",
            fingerprint="never-declared:signal:1")

    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(1))

    assert run.records[0].arm == ds.UNREGISTERED
    assert run.records[0].reason == ds.NO_DECLARATION
    assert run.checked == 0, "nothing was invoked, so nothing was checked"
    assert "unregistered=1" in run.summary()
    assert run.incomplete == 1


def test_a_fingerprint_that_cannot_name_its_detector_is_unregistered(test_db):
    # Written by SQL outside intake (#157 rejects this shape), but possible.
    _insert(test_db, "d1", fingerprint="manual:" + "c" * 64)

    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(1))

    assert run.records[0].arm == ds.UNREGISTERED
    assert run.records[0].reason == ds.FINGERPRINT_UNNAMED


# ── AC5 — dry run ───────────────────────────────────────────────


def test_dry_run_writes_nothing_and_files_nothing(test_db):
    _insert(test_db, "d1", fingerprint=FP)      # would regress
    _insert(test_db, "d2", fingerprint=FP2)     # would be broken
    before = {row_id: _facts(test_db, row_id) for row_id in ("d1", "d2")}
    rows_before = len(_defect_rows(test_db))

    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(0),
                   dry_run=True)

    assert run.counts()[ds.REGRESSED] == 2
    assert run.dry_run is True
    assert {row_id: _facts(test_db, row_id) for row_id in ("d1", "d2")} == before
    assert len(_defect_rows(test_db)) == rows_before

    broken = ds.sweep(registry=_registry(DETECTOR), runner=_runner(4),
                      dry_run=True)
    assert broken.counts()[ds.BROKEN] == 2
    assert broken.records[0].filed is False
    assert len(_defect_rows(test_db)) == rows_before


# ── CLI ─────────────────────────────────────────────────────────


def test_cli_exit_is_zero_when_every_candidate_is_decided(test_db, capsys,
                                                          monkeypatch):
    monkeypatch.setattr(d, "REGISTRY", _registry(DETECTOR))
    assert ds.main([]) == 0
    out = capsys.readouterr().out
    assert "counts candidates=0 checked=0" in out
    assert "skipped-no-detector=0" in out


def test_cli_exit_is_one_when_a_detector_is_broken(test_db, capsys,
                                                   monkeypatch):
    _insert(test_db, "d1")
    monkeypatch.setattr(d, "REGISTRY", _registry(DETECTOR))
    monkeypatch.setattr(ds._detectors, "run_detector",
                        lambda *a, **kw: d.DetectorResult(
                            d.BROKEN, DETECTOR, ("check",), exit_code=9,
                            reason="exit-9", stderr="boom"))

    assert ds.main([]) == 1
    out = capsys.readouterr().out
    assert "broken=1" in out


def test_cli_json_carries_the_counts_and_the_records(test_db, capsys,
                                                     monkeypatch):
    _insert(test_db, "d1")
    monkeypatch.setattr(d, "REGISTRY", _registry(DETECTOR))
    monkeypatch.setattr(ds._detectors, "run_detector",
                        lambda *a, **kw: d.DetectorResult(
                            d.ABSENT, DETECTOR, ("check",), exit_code=1))

    assert ds.main(["--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"][ds.CLEAR] == 1
    assert payload["records"][0]["defect_id"] == "d1"


def test_bin_tms_routes_the_sweep_verb():
    text = BIN_TMS.read_text()
    assert "python3 -m tms.defect_sweep" in text
    assert "sweep)" in text
    assert "tms defect sweep" in text, "the verb is not in the usage text"


# ── review round 1: one broken detector is one sighting per run ──
#
# Three verified defects sharing a detector is the normal case (pipeline-health
# owns 94 rows). Each candidate must still be *invoked* — a broken result for one
# row may not be reused to claim another row was checked — but the detector is
# one broken tool, so it earns ONE filing per run. Filing it three times would
# read as three recurrences of a defect that was sighted once.


def test_three_candidates_with_one_broken_detector_file_one_defect(test_db):
    _insert(test_db, "d1", fingerprint=FP)
    _insert(test_db, "d2", fingerprint=FP2)
    _insert(test_db, "d3", fingerprint=FP3.replace("distillery-silent-success",
                                                   DETECTOR))
    calls = []

    def runner(argv, timeout, env):
        calls.append(argv)
        return 5, "", "panic: the check exploded\n"

    run = ds.sweep(registry=_registry(DETECTOR), runner=runner)

    # Every candidate was invoked and got its own broken arm ...
    assert [record.arm for record in run.records] == [ds.BROKEN] * 3
    assert len(calls) == 3, "a broken result for one row may not cover another"
    # ... but the detector is one broken tool: one sighting, not three.
    filed = [row for row in _defect_rows(test_db) if row[0] == "tms"]
    assert len(filed) == 1, filed
    cur = test_db().cursor()
    cur.execute("SELECT recurrence_count FROM escaped_defects WHERE repo = 'tms'")
    assert cur.fetchone() == (1,), "one run must not read as three recurrences"


def test_a_second_run_of_the_same_broken_detector_recurs_once(test_db):
    _insert(test_db, "d1", fingerprint=FP)
    _insert(test_db, "d2", fingerprint=FP2)

    ds.sweep(registry=_registry(DETECTOR), runner=_runner(5))
    ds.sweep(registry=_registry(DETECTOR), runner=_runner(5))

    cur = test_db().cursor()
    cur.execute("SELECT count(*), max(recurrence_count) FROM escaped_defects "
                "WHERE repo = 'tms'")
    assert cur.fetchone() == (1, 2), "one detector, two nights, one row"


def test_a_failed_filing_is_counted_once_and_exits_one(test_db, monkeypatch):
    _insert(test_db, "d1", fingerprint=FP)

    def boom(**kwargs):
        raise RuntimeError("the register is unreachable")

    monkeypatch.setattr(ds, "record_defect", boom)
    run = ds.sweep(registry=_registry(DETECTOR), runner=_runner(6))

    assert run.records[0].arm == ds.BROKEN
    assert run.records[0].filed is False
    assert "unreachable" in run.records[0].file_outcome
    # One broken candidate = one incomplete reason, not two (arm + failed filing).
    assert run.incomplete == 1


def test_the_guarded_write_pins_the_verified_at_that_was_read(test_db):
    """The WHERE clause carries the row's verified_at, not just 'IS NOT NULL'.

    Without it, a re-fix verified between the candidate read and the write would
    still be stamped regressed by the stale candidate.
    """
    _insert(test_db, "d1")

    assert ds._stamp_regression("d1", "2026-12-01T00:00:00+00:00",
                                "2026-11-20T06:00:00+00:00") is True
    # A stale candidate (an older verified_at) loses the guard.
    assert ds._stamp_regression("d1", "2026-12-02T00:00:00+00:00",
                                "2026-11-01T00:00:00+00:00") is False
    assert _facts(test_db, "d1")["regression_count"] == 1


# ── the cron entry: versioned here, installed by an operator ─────


CRON_FILE = Path(__file__).resolve().parent.parent / "scripts" / "cron" / \
    "tms-defect-sweep.cron"


def test_the_cron_entry_is_versioned_with_the_sweep_it_runs():
    text = CRON_FILE.read_text()

    assert "/usr/local/bin/tms defect sweep" in text
    assert "/var/log/tms-defect-sweep.log" in text


def test_the_cron_entry_logs_the_exit_status():
    """cron's only durable record is the log.

    Without the marker a night that exited 1 (a broken detector, an incomplete
    sweep) is indistinguishable from a clean one once the job has returned.
    """
    text = CRON_FILE.read_text()
    sweep_line = [line for line in text.splitlines()
                  if "/usr/local/bin/tms defect sweep" in line and
                  not line.lstrip().startswith("#")]
    assert len(sweep_line) == 1, "exactly one scheduled line"
    assert "exit=$?" in sweep_line[0]


def test_the_cron_entry_escapes_percent_as_cron_requires():
    """An unescaped `%` becomes a newline before the shell sees it (dist#913)."""
    text = CRON_FILE.read_text()
    scheduled = [line for line in text.splitlines()
                 if not line.lstrip().startswith("#") and line.strip()]
    date_lines = [line for line in scheduled if "date -u" in line]
    assert date_lines, "the exit marker no longer timestamps the run"
    for line in date_lines:
        assert "%" not in line.replace("\\%", ""), (
            "unescaped % in a cron line becomes a newline")


def test_the_repo_does_not_install_the_cron_entry():
    """Installing is an operator action (tms#159 gate: version the file only)."""
    text = CRON_FILE.read_text()
    assert "/etc/cron.d" in text, "the install path must be documented"
    for line in text.splitlines():
        if "/etc/cron.d" in line and not line.lstrip().startswith("#"):
            raise AssertionError(
                "the cron file may not copy itself into /etc/cron.d: "
                f"{line!r}")


def test_the_cron_entry_ends_with_a_newline():
    """A cron.d file whose last line is not newline-terminated loses that line
    (or reads as a malformed entry); the schedule silently disappears."""
    raw = CRON_FILE.read_bytes()
    assert raw.endswith(b"\n"), "the cron file must end with a trailing newline"


def test_the_cron_entry_schedules_in_local_time_not_utc():
    """The host's cron is America/New_York; the ordering depends on keeping it.

    Forcing TZ=UTC would move 05:10 UTC to ~00:10 local (EST) or ~01:10 (EDT),
    which is *before* the 06:50/07:00 jobs in one season and after them in
    neither — the point is that the file must not claim or set UTC at all.
    """
    text = CRON_FILE.read_text()
    scheduled = [line for line in text.splitlines()
                 if not line.lstrip().startswith("#") and line.strip()]

    assert any(line.startswith("10 5 * * *") for line in scheduled), (
        "the schedule moved off 05:10")
    for line in scheduled:
        assert "TZ=UTC" not in line, line
        assert "CRON_TZ" not in line, line
    assert "05:10 local" in text, (
        "the header must say the schedule is local time, not UTC")
    assert "America/New_York" in text, (
        "the header must name the host's cron timezone")
