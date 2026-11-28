"""Migration 011 — a verification must carry the sha that proves it (tms#158).

Two layers, both hermetic:

  * **static shape guards** — the migration file must add its constraint inside
    a ``pg_constraint`` guard (re-runnable), add exactly one constraint, and
    document its application path and the superseded 008 prose.

  * **the conftest mirror** — ``tests/conftest.py`` reproduces 011's CHECK on the
    sqlite shim, so every writer test in this repo is judged by the same
    invariant the live table will enforce. This file pins the mirror itself, and
    the two #157 fixtures that seed a verified row were repaired with it (they
    were seeding a row 011 makes illegal).

The migration is **not applied** by this stack. ``TMS_TEST_PG_SERVICE`` runs of
the register-migration suite (which globs ``0*.sql``) are what would execute it
against a throwaway database.
"""

import re
import sqlite3
from pathlib import Path

import pytest

MIGRATION_011 = (Path(__file__).resolve().parent.parent / "schema" /
                 "migrations" / "011-verification-requires-deployed-sha.sql")
DEFECT = "11111111-1111-4111-8111-111111111111"


def _migration_text():
    return MIGRATION_011.read_text()


def test_migration_011_exists_and_documents_its_application_path():
    text = _migration_text()
    assert "psql service=pg-superuser -f schema/migrations/" in text
    assert "Re-runnable" in text


def test_migration_011_adds_the_sha_constraint_guarded():
    text = _migration_text()
    assert re.search(
        r"CHECK \(verified_at IS NULL OR deployed_sha IS NOT NULL\)", text)
    # Guarded, so a second apply is a no-op rather than a duplicate constraint.
    assert "pg_constraint" in text
    add = text.index("ADD CONSTRAINT escaped_defects_verification_requires_sha")
    do_block = text.rindex("DO $$", 0, add)
    assert do_block < add < text.index("END\n$$;", do_block)
    assert text.count(
        "ADD CONSTRAINT escaped_defects_verification_requires_sha") == 1


def test_migration_011_restates_what_verification_means():
    """The live comment is what a future author reads instead of the code."""
    text = _migration_text()
    assert "observed RUNNING" in text
    assert "running pod" in text
    assert "defects_v" in text
    assert "not applied" not in text.lower() or "no live row is affected" in text


def test_migration_011_leaves_the_evidence_column_unconstrained_alone():
    """The constraint is one-directional: a sha without a verdict stays legal."""
    text = _migration_text()
    assert "deployed_sha IS NOT NULL" in text
    assert "CHECK (deployed_sha" not in text


def test_the_shim_rejects_a_verification_without_a_sha(test_db):
    """011's invariant, enforced by the sqlite mirror every writer test uses."""
    test_db().cursor().execute(
        """INSERT INTO escaped_defects (
               defect_id, repo, introducing_pr, introducing_commit,
               defect_class, severity, discovered_at, discovery_source,
               description, fingerprint, detector, last_seen_at, merged_at)
           VALUES (?, 'home-portal', 999, 'ce0d29b6', 'sql-syntax',
                   'critical', '2026-06-05T06:27:08+00:00', 'ci',
                   'fix: ce0d29b6', 'manual:deadbeef', 'pipeline-health',
                   '2026-06-05T06:27:08+00:00',
                   '2026-06-06T01:24:56+00:00')""",
        (DEFECT,))
    test_db().commit()

    with pytest.raises(sqlite3.IntegrityError):
        test_db().cursor().execute(
            "UPDATE escaped_defects SET verified_at = '2026-06-07T00:00:00Z' "
            "WHERE defect_id = %s", (DEFECT,))

    cur = test_db().cursor()
    cur.execute("SELECT verified_at, deployed_sha FROM escaped_defects "
                "WHERE defect_id = %s", (DEFECT,))
    assert cur.fetchone() == (None, None)
