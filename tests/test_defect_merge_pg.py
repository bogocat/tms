"""``merged_at`` against real postgres — the live row and ``defects_v`` (tms#168).

The sqlite shim proves the arms; it cannot prove that the live row's
``TIMESTAMPTZ`` accepts GitHub's ``mergedAt`` string, that the four 008 ``CHECK``
constraints still hold, or that ``defects_v`` flips ``fix-proposed → fixed``
with every other fact unchanged. This module seeds the four live rows
(2026-11-18 state) into a throwaway database, applies migrations 001→010, and
runs the real ``psycopg2`` path (``TMS_DB_CONF`` points at the scratch DB).

    TMS_TEST_PG_SERVICE=pg-superuser pytest tests/test_defect_merge_pg.py -v

SKIPPED unless ``TMS_TEST_PG_SERVICE`` names a libpq service. The unified
database is never touched: each test creates and drops its own
``tms_mergetest_*`` database.
"""

import json
import os
import uuid

import pytest

from tests.test_defect_intake_pg import _password_for_bogocat
from tests.test_defect_register_migration import (LIVE_ROWS, MIGRATIONS,
                                                  SERVICE_ENV, _psql, _rows,
                                                  _seed_sql)

LIVE_ID = LIVE_ROWS[0][0]
LIVE_REPO = LIVE_ROWS[0][1]
INTRODUCING_COMMIT = LIVE_ROWS[0][3]  # the live row's trap: the merge commit
FIX_PR = LIVE_ROWS[0][9]
MERGED_AT = "2026-06-06T01:24:56Z"

SNAPSHOT = """
    SELECT md5((to_jsonb(e) - 'merged_at')::text)
      FROM tms_review.escaped_defects e
     WHERE defect_id = '{0}'
""".format(LIVE_ID)

VIEW = """
    SELECT status, merged_at::text, fix_pr, verified_at IS NULL,
           deployed_sha IS NULL, regressed_at IS NULL,
           recurrence_count, regression_count
      FROM tms_review.defects_v
     WHERE defect_id = '{0}'
""".format(LIVE_ID)

STAMP = (f"SELECT COALESCE(merged_at::text, 'NULL') "
         f"FROM tms_review.escaped_defects WHERE defect_id = '{LIVE_ID}'")

INTEGRATION = pytest.mark.skipif(
    not os.environ.get(SERVICE_ENV),
    reason=f"set {SERVICE_ENV} to run the real-postgres merge-fact contract",
)


def _runner():
    """The gh boundary: PR 102's real merge event, contained in main."""

    def run(argv):
        if argv[0] == "pr" and argv[1] == "view":
            return 0, json.dumps({
                "state": "MERGED",
                "mergedAt": MERGED_AT,
                "mergeCommit": {"oid": INTRODUCING_COMMIT},
            }), ""
        if "/compare/" in argv[1]:
            return 0, json.dumps({"status": "ahead"}), ""
        return 0, json.dumps({"default_branch": "main"}), ""

    return run


@pytest.fixture()
def merge_db(tmp_path, monkeypatch):
    service = os.environ.get(SERVICE_ENV)
    if not service:
        pytest.skip(f"set {SERVICE_ENV} to run the real-postgres merge contract")

    db = f"tms_mergetest_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    _psql(service, "-c", f'CREATE DATABASE "{db}"')
    try:
        for path in sorted(MIGRATIONS.glob("00[1-7]-*.sql")):
            _psql(service, "-f", str(path), dbname=db)
        _psql(service, "-c", _seed_sql(), dbname=db)
        for name in ("008-defect-fingerprint.sql", "009-defect-intake-nullable.sql",
                     "010-defect-regression-count-semantics.sql"):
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
def test_the_live_row_reads_fixed_and_nothing_else_moves(merge_db):
    from tms.defect_merge import ALREADY_RECORDED, MERGED, record_merge

    service, db = merge_db
    before = _rows(service, db, VIEW)
    assert before == [("fix-proposed", "", str(FIX_PR), "t", "t", "t", "1", "0")]
    snapshot = _rows(service, db, SNAPSHOT)
    assert _rows(service, db, STAMP) == [("NULL",)]

    record = record_merge(LIVE_ID, runner=_runner())

    assert (record.arm, record.written) == (MERGED, True)
    assert (record.repo, record.fix_pr) == (LIVE_REPO, FIX_PR)
    assert (record.merged_at, record.merge_commit) == (MERGED_AT,
                                                      INTRODUCING_COMMIT)
    # AC1: fixed, the true stamp, fix_pr unchanged, verification still NULL.
    assert _rows(service, db, VIEW) == [
        ("fixed", "2026-06-06 01:24:56+00", str(FIX_PR), "t", "t", "t", "1", "0")]
    # Only merged_at may move — every other column is byte-identical.
    assert _rows(service, db, SNAPSHOT) == snapshot
    written = _rows(service, db, STAMP)

    # AC2: a second run reports already-recorded and does not rewrite the stamp.
    again = record_merge(LIVE_ID, runner=_runner())

    assert (again.arm, again.written) == (ALREADY_RECORDED, False)
    assert _rows(service, db, STAMP) == written
    assert _rows(service, db, SNAPSHOT) == snapshot
