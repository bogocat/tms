"""The verifier's write against real postgres (tms#158 part 2).

The sqlite shim proves the arms; it cannot prove the two things that only
postgres can:

* the guarded ``UPDATE … RETURNING`` that matches **zero** rows — the
  ``_stamp_verification`` → ``fetchone()`` → reconciliation path — when another
  writer got there first, and
* that ``TIMESTAMPTZ`` accepts the verifier-generated ISO stamp on the pair 011
  makes a constraint (``verified_at`` without ``deployed_sha`` is rejected).

Same throwaway-database harness as ``test_defect_merge_pg.py`` (seeded live
rows, migrations 001→011, real ``psycopg2`` through ``$TMS_DB_CONF``). The
unified database is never touched.

    TMS_TEST_PG_SERVICE=pg-superuser pytest tests/test_defect_verify_pg.py -v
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
FIX_PR = LIVE_ROWS[0][9]
MERGED_AT = "2026-06-06T01:24:56Z"
MERGE_COMMIT = LIVE_ROWS[0][3]
RUNNING = "ccb83dd54e662eed4a2c26f8b6f12d1dd72de91f"
LATER = "2026-06-09T12:00:00+00:00"
IMAGE = "10.89.97.201:30500/home-portal:v1.1.316"
DETECTOR = "pipeline-health"

STAMPED = """
    SELECT deployed_sha, verified_at::text, pg_typeof(verified_at)::text
      FROM tms_review.escaped_defects
     WHERE defect_id = '{0}'
""".format(LIVE_ID)

STATUS = """
    SELECT status FROM tms_review.defects_v WHERE defect_id = '{0}'
""".format(LIVE_ID)

INTEGRATION = pytest.mark.skipif(
    not os.environ.get(SERVICE_ENV),
    reason=f"set {SERVICE_ENV} to run the real-postgres verifier contract",
)


def _runner():
    """The gh boundary: PR 102's merge event, contained, running commit known."""

    def run(argv):
        if argv[0] == "pr" and argv[1] == "view":
            return 0, json.dumps({
                "state": "MERGED",
                "mergedAt": MERGED_AT,
                "mergeCommit": {"oid": MERGE_COMMIT},
            }), ""
        endpoint = argv[1]
        if "/compare/" in endpoint:
            return 0, json.dumps({"status": "ahead"}), ""
        if "/commits/" in endpoint:
            return 0, json.dumps({"sha": RUNNING}), ""
        return 0, json.dumps({"default_branch": "main"}), ""

    return run


def _kubectl(argv):
    pod = {"metadata": {"name": "home-portal-79fb84fd8b-84qqt"},
           "status": {"phase": "Running"},
           "spec": {"containers": [{"name": "home-portal", "image": IMAGE}]}}
    assert argv[0] == "get"
    return 0, json.dumps({"items": [pod]}), ""


@pytest.fixture()
def verify_db(tmp_path, monkeypatch):
    service = os.environ.get(SERVICE_ENV)
    if not service:
        pytest.skip(f"set {SERVICE_ENV} to run the real-postgres verifier contract")

    db = f"tms_verifytest_{os.getpid()}_{uuid.uuid4().hex[:8]}"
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
        # #168's write + a detector: the two facts the 011 write is guarded on.
        _psql(service, "-c",
              "UPDATE tms_review.escaped_defects"
              f"   SET merged_at = '{MERGED_AT}', detector = '{DETECTOR}'"
              f" WHERE defect_id = '{LIVE_ID}'", dbname=db)
        conf = tmp_path / "db.conf"
        conf.write_text("host=10.89.97.212 dbname=%s user=bogocat password=%s\n"
                        % (db, _password_for_bogocat()))
        monkeypatch.setenv("TMS_DB_CONF", str(conf))
        yield service, db
    finally:
        _psql(service, "-c",
              f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)', check=False)


@INTEGRATION
def test_the_write_stamps_both_columns_and_the_view_reads_verified(verify_db):
    from tms import defect_verify as dv

    service, db = verify_db
    assert _rows(service, db, STATUS) == [("fixed",)]

    assert dv._stamp_verification(LIVE_ID, RUNNING, LATER) is True

    # A verifier-generated ISO string lands as a real TIMESTAMPTZ, and the pair
    # 011 requires is written together.
    stamped = _rows(service, db, STAMPED)
    assert stamped == [(RUNNING, "2026-06-09 12:00:00+00",
                        "timestamp with time zone")]
    # Status is derived, never written: verified because verified_at moved.
    assert _rows(service, db, STATUS) == [("verified",)]


@INTEGRATION
def test_a_second_stamp_matches_no_row_and_claims_nothing(verify_db):
    from tms import defect_verify as dv

    service, db = verify_db
    assert dv._stamp_verification(LIVE_ID, RUNNING, LATER) is True
    first = _rows(service, db, STAMPED)

    # The guard (verified_at IS NULL) means the second UPDATE returns no row —
    # a bare "UPDATE 0" postgres would report as success, which is exactly the
    # silent shape this asserts against.
    assert dv._stamp_verification(LIVE_ID, "1" * 40, LATER) is False
    assert _rows(service, db, STAMPED) == first


@INTEGRATION
def test_a_stale_row_loses_the_race_and_reports_the_other_writer(verify_db):
    from tms import defect_verify as dv

    service, db = verify_db
    stale = dv._read_row(LIVE_ID)          # verified_at IS NULL, read first
    assert stale[4] is None

    # Another writer stamps between our read and our write.
    assert dv._stamp_verification(LIVE_ID, RUNNING, LATER) is True

    record = dv._record_for_row(stale, kubectl=_kubectl, gh=_runner(),
                                dry_run=False)

    # Never a claimed write, and never a crash on the empty RETURNING: the row
    # now reads already-verified with the *other* writer's stamp.
    assert (record.arm, record.written) == (dv.ALREADY_VERIFIED, False)
    assert record.verified_at.startswith("2026-06-09T12:00:00")
    assert record.deployed_sha == RUNNING
    assert _rows(service, db, STATUS) == [("verified",)]
