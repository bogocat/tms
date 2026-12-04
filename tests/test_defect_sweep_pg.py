"""The sweep's write against real postgres (tms#159 part 6).

The sqlite shim proves the arms; it cannot prove the four things only postgres
can:

* the guarded ``UPDATE … RETURNING`` that matches **zero** rows — the second
  night's sweep, where a bare "UPDATE 0" postgres would happily report success
  and the record would claim a stamp it never made — including the
  ``verified_at = <the value read>`` predicate that makes a stale candidate lose
  to a re-verification;
* that ``regression_count = regression_count + 1`` really moves **one** column
  while ``recurrence_count`` and ``last_seen_at`` stay exactly as they were (the
  issue's AC1: a regression is not a recurrence);
* that ``regressed_at`` accepts a sweep-generated ISO stamp as a real
  ``TIMESTAMPTZ`` and that ``defects_v`` then derives ``regressed`` — status is
  never written, it is read off the fact;
* that the broken-detector filing is accepted by 008's CHECKs through real
  intake (``detector IS NULL`` + ``manual:`` fingerprint + ``regressed_at``
  NULL), and that a second broken night is a ``recurred`` on one row.

Same throwaway-database harness as ``test_defect_verify_pg.py`` (seeded live
rows, migrations 001→011, real ``psycopg2`` through ``$TMS_DB_CONF``). The
unified database is never touched.

    TMS_TEST_PG_SERVICE=pg-superuser pytest tests/test_defect_sweep_pg.py -v
"""

import os
import uuid

import pytest

from tests.test_defect_intake_pg import _password_for_bogocat
from tests.test_defect_register_migration import (MIGRATIONS, SERVICE_ENV,
                                                  _psql, _rows, _seed_sql)

INTEGRATION = pytest.mark.skipif(
    not os.environ.get(SERVICE_ENV),
    reason=f"set {SERVICE_ENV} to run the real-postgres sweep contract",
)

SHA = "ccb83dd54e662eed4a2c26f8b6f12d1dd72de91f"
MERGED = "2026-11-19T00:00:00+00"
VERIFIED = "2026-11-20T00:00:00+00"
SIGHTING = "2026-11-01T00:00:00+00"
DETECTOR = "pipeline-health"
FP_FIRES = "pipeline-health:junction-drift:152"
FP_CLEAR = "pipeline-health:junction-drift:153"
ID_FIRES = "11111111-1111-4111-8111-111111111111"
ID_CLEAR = "22222222-2222-4222-8222-222222222222"


def _insert(service, db, defect_id, fingerprint, *, detector=DETECTOR,
            recurrence_count=3):
    _psql(service, "-c", f"""
        INSERT INTO tms_review.escaped_defects (
            defect_id, repo, defect_class, severity, discovered_at,
            discovery_source, description, fingerprint, detector,
            recurrence_count, last_seen_at, merged_at, verified_at,
            deployed_sha)
        VALUES ('{defect_id}', 'distillery', 'silent-failure', 'ungraded',
                '{SIGHTING}', 'detector', 'a check found it', '{fingerprint}',
                '{detector}', {recurrence_count}, '{SIGHTING}', '{MERGED}',
                '{VERIFIED}', '{SHA}')
    """, dbname=db)


def _facts(service, db, defect_id):
    """The row's facts as strings, NULLs rendered explicitly.

    ``psql -t`` renders NULL as an empty string and every scalar as text, so the
    query makes both explicit: a COALESCE'd '<null>' cannot be mistaken for an
    empty value, and the assertions below read as facts rather than as psql
    formatting.
    """
    return _rows(service, db, f"""
        SELECT COALESCE(regressed_at::text, '<null>'),
               regression_count::text,
               recurrence_count::text,
               last_seen_at::text,
               status
          FROM tms_review.defects_v
         WHERE defect_id = '{defect_id}'
    """)


def _registry(detector_id=DETECTOR):
    from tms import detectors as d

    return {detector_id: d.Detector(
        id=detector_id,
        command=("check", "{fingerprint}"),
        owner_repo="tms",
        description="a declared check",
    )}


def _runner(exit_code):
    def run(argv, timeout, env):
        return exit_code, "", ""
    return run


@pytest.fixture()
def sweep_db(tmp_path, monkeypatch):
    service = os.environ.get(SERVICE_ENV)
    if not service:
        pytest.skip(f"set {SERVICE_ENV} to run the real-postgres sweep contract")

    db = f"tms_sweeptest_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    _psql(service, "-c", f'CREATE DATABASE "{db}"')
    try:
        for path in sorted(MIGRATIONS.glob("00[1-7]-*.sql")):
            _psql(service, "-f", str(path), dbname=db)
        _psql(service, "-c", _seed_sql(), dbname=db)
        for name in ("008-defect-fingerprint.sql",
                     "009-defect-intake-nullable.sql",
                     "010-defect-regression-count-semantics.sql",
                     "011-verification-requires-deployed-sha.sql"):
            _psql(service, "-f", str(MIGRATIONS / name), dbname=db)
        conf = tmp_path / "db.conf"
        conf.write_text("host=10.89.97.212 dbname=%s user=bogocat password=%s\n"
                        % (db, _password_for_bogocat()))
        monkeypatch.setenv("TMS_DB_CONF", str(conf))
        yield service, db
    finally:
        _psql(service, "-c",
              f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)', check=False)


@INTEGRATION
def test_a_firing_detector_stamps_the_regression_and_moves_no_other_column(
        sweep_db):
    from tms import defect_sweep as ds

    service, db = sweep_db
    _insert(service, db, ID_FIRES, FP_FIRES)

    before = _facts(service, db, ID_FIRES)
    assert before == [("<null>", "0", "3", "2026-11-01 00:00:00+00",
                       "verified")]

    run = ds.sweep(registry=_registry(), runner=_runner(0))
    assert run.records[0].arm == ds.REGRESSED
    assert run.records[0].written is True

    regressed_at, regressions, recurrences, seen_at, status = \
        _facts(service, db, ID_FIRES)[0]
    # A real TIMESTAMPTZ, written by the sweep from an ISO string.
    assert regressed_at.startswith("20")
    assert regressions == "1"
    # AC1 on the real database: a regression is not a recurrence.
    assert (recurrences, seen_at) == ("3", "2026-11-01 00:00:00+00")
    # Status is derived, never written: 'regressed' because regressed_at moved.
    assert status == "regressed"


@INTEGRATION
def test_a_second_night_matches_no_row_and_double_counts_nothing(sweep_db):
    from tms import defect_sweep as ds

    service, db = sweep_db
    _insert(service, db, ID_FIRES, FP_FIRES)
    assert ds.sweep(registry=_registry(), runner=_runner(0)).counts()[
        ds.REGRESSED] == 1
    first = _facts(service, db, ID_FIRES)

    # The row is no longer a candidate, so nothing is even attempted.
    second = ds.sweep(registry=_registry(), runner=_runner(0))
    assert second.candidates == 0

    # And the guarded statement itself refuses a second stamp: postgres would
    # report a bare `UPDATE 0` as success, which is the silent shape this pins.
    assert ds._stamp_regression(ID_FIRES, "2026-12-01T00:00:00+00:00",
                                VERIFIED) is False
    assert _facts(service, db, ID_FIRES) == first


@INTEGRATION
def test_a_re_verified_row_cannot_be_stamped_by_a_stale_candidate(sweep_db):
    """The ``verified_at = <value read>`` predicate, on real postgres.

    A sweep that read the row, then lost the race to a *re-verification*, still
    holds a candidate. Pinning the value it read means its write matches no row —
    the earlier shape (``verified_at IS NOT NULL``) would have stamped a
    regression over a fact that had already moved.
    """
    from tms import defect_sweep as ds

    service, db = sweep_db
    _insert(service, db, ID_FIRES, FP_FIRES)
    read_verified_at = VERIFIED

    # A later verification lands between the read and the write.
    _psql(service, "-c",
          "UPDATE tms_review.escaped_defects"
          "   SET verified_at = '2026-11-25T00:00:00+00'"
          f" WHERE defect_id = '{ID_FIRES}'", dbname=db)

    assert ds._stamp_regression(ID_FIRES, "2026-12-01T00:00:00+00:00",
                                read_verified_at) is False
    assert _facts(service, db, ID_FIRES) == [
        ("<null>", "0", "3", "2026-11-01 00:00:00+00", "verified")]

    # The value that is actually in the row does match.
    assert ds._stamp_regression(ID_FIRES, "2026-12-01T00:00:00+00:00",
                                "2026-11-25 00:00:00+00") is True


@INTEGRATION
def test_a_clear_check_leaves_the_row_verified(sweep_db):
    from tms import defect_sweep as ds

    service, db = sweep_db
    _insert(service, db, ID_CLEAR, FP_CLEAR)
    before = _facts(service, db, ID_CLEAR)

    run = ds.sweep(registry=_registry(), runner=_runner(1))

    assert (run.records[0].arm, run.records[0].written) == (ds.CLEAR, False)
    assert _facts(service, db, ID_CLEAR) == before


@INTEGRATION
def test_a_broken_detector_files_one_logic_defect_and_never_regresses(sweep_db):
    from tms import defect_sweep as ds

    service, db = sweep_db
    _insert(service, db, ID_FIRES, FP_FIRES)
    before = _facts(service, db, ID_FIRES)

    first = ds.sweep(registry=_registry(), runner=_runner(7))
    assert first.records[0].arm == ds.BROKEN
    assert first.records[0].filed is True
    assert _facts(service, db, ID_FIRES) == before, "the defect was regressed"

    filed = _rows(service, db, """
        SELECT defect_class, COALESCE(detector, '<null>'), fingerprint, status
          FROM tms_review.defects_v
         WHERE repo = 'tms'
    """)
    assert len(filed) == 1, filed
    defect_class, detector, fingerprint, status = filed[0]
    assert (defect_class, detector) == ("logic", "<null>")
    assert fingerprint.startswith("manual:")
    # Nothing can re-run a broken check, so the row is never swept or verified.
    assert status == "new"

    # The second broken night is a recurrence on that row, not a new one.
    second = ds.sweep(registry=_registry(), runner=_runner(7))
    assert second.records[0].file_outcome == "recurred"
    assert len(_rows(service, db,
                     "SELECT defect_id FROM tms_review.escaped_defects "
                     "WHERE repo = 'tms'")) == 1
    # And the defect under test is still untouched.
    assert _facts(service, db, ID_FIRES) == before
