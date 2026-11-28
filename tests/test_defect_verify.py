"""The verifier — a merged fix must be *running* before it is verified (tms#158).

Every test injects both boundaries (kubectl, gh); none touches a cluster, the
network, or the live register. The sqlite shim in ``conftest.py`` now carries
migration 011's CHECK, so "verified without a sha" is rejected by the same
invariant here as in postgres.

The traps this file pins:

* the live row (``7a80e26e…``) is ``fixed`` with ``detector IS NULL`` — 008
  forbids verifying it, and the verifier must say so instead of reading the
  cluster to reach a write the schema refuses;
* a row merged but **not** deployed may not be verified, and must not be
  reported as an outage either;
* an unreadable cluster (palimpsest's unpublished tag, ``:latest``,
  kubectl down) is not "not deployed" (ADR-003).
"""

import json
import re
from pathlib import Path

import pytest

from tms import defect_merge as dm
from tms import defect_verify as dv

DEFECT = "7a80e26e-7663-444e-91e7-ca45a60fc9f5"
OTHER = "11111111-1111-4111-8111-111111111111"
SLUG = "bogocat/home-portal"
FIX_PR = 102
MERGED_AT = "2026-06-06T01:24:56Z"
MERGE_COMMIT = "e9e1cd4b067ba3baa0fa0a0bc354491e782af0f4"
RUNNING = "ccb83dd54e662eed4a2c26f8b6f12d1dd72de91f"
OLDER = "297ca3b00578c81501f713e449320fb1dcda8439"
IMAGE = "10.89.97.201:30500/home-portal:v1.1.316"
MERGED_PR = {"state": "MERGED", "mergedAt": MERGED_AT,
             "mergeCommit": {"oid": MERGE_COMMIT}}
MIGRATION_011 = (Path(__file__).resolve().parent.parent / "schema" /
                 "migrations" / "011-verification-requires-deployed-sha.sql")
FACT_COLUMNS = ("merged_at", "verified_at", "deployed_sha", "regressed_at",
                "recurrence_count", "regression_count", "fix_pr", "detector")


# ── fixtures ────────────────────────────────────────────────────


def _insert(test_db, defect_id=DEFECT, *, repo="home-portal",
            fix_pr=FIX_PR, merged_at: str | None = MERGED_AT,
            verified_at: str | None = None, deployed_sha: str | None = None,
            detector: str | None = "pipeline-health"):
    test_db().cursor().execute(
        """INSERT INTO escaped_defects (
               defect_id, repo, introducing_pr, introducing_commit,
               defect_class, severity, discovered_at, discovery_source,
               description, fix_pr, merged_at, verified_at, deployed_sha,
               detector)
           VALUES (?, ?, 999, 'ce0d29b61357a93fe0134c77e76a4d56aedbac33',
                   'sql-syntax', 'critical', '2026-06-05T06:27:08+00:00',
                   'ci', 'fix: ce0d29b6', ?, ?, ?, ?, ?)""",
        (defect_id, repo, fix_pr, merged_at, verified_at, deployed_sha,
         detector))
    test_db().commit()


def _facts(test_db, defect_id=DEFECT):
    cur = test_db().cursor()
    cur.execute("SELECT " + ", ".join(FACT_COLUMNS)
                + " FROM escaped_defects WHERE defect_id = %s", (defect_id,))
    return dict(zip(FACT_COLUMNS, cur.fetchone()))


def _pod(name="home-portal-79fb84fd8b-84qqt", container="home-portal",
         image=IMAGE, phase="Running"):
    return {"metadata": {"name": name}, "status": {"phase": phase},
            "spec": {"containers": [{"name": container, "image": image}]}}


def kubectl(pods_by_ns, calls=None):
    calls = [] if calls is None else calls

    def run(argv):
        calls.append(list(argv))
        assert argv[0] == "get", f"non-read-only kubectl verb: {argv}"
        ns = argv[argv.index("-n") + 1]
        if isinstance(pods_by_ns.get(ns), int):
            return pods_by_ns[ns], "", "boom"
        return 0, json.dumps({"items": pods_by_ns.get(ns, [])}), ""

    return run, calls


def gh(*, pr=MERGED_PR, tags=None, statuses=None, pr_fails=False, calls=None):
    """One gh boundary answering every endpoint the verifier uses.

    A compare against the default branch answers ``ahead`` (that is #168's
    containment check); a compare against a running commit answers ``ahead``
    unless ``statuses`` overrides it — the live fleet's running commit is
    normally a descendant of the fix's merge commit.
    """
    tags = {"v1.1.316": RUNNING} if tags is None else tags
    statuses = {} if statuses is None else statuses
    calls = [] if calls is None else calls

    def run(argv):
        calls.append(list(argv))
        if argv[0] == "pr":
            if pr_fails:
                return 1, "", "gh: could not resolve"
            return 0, json.dumps(pr), ""
        endpoint = argv[1]
        if "/compare/" in endpoint:
            refs = endpoint.rsplit("/compare/", 1)[1]
            status = statuses.get(refs)
            if status is None:
                status = "ahead"
            return 0, json.dumps({"status": status}), ""
        if "/commits/" in endpoint:
            sha = tags.get(endpoint.rsplit("/commits/", 1)[1])
            if sha is None:
                return 1, "", "gh: No commit found (HTTP 422)"
            return 0, json.dumps({"sha": sha}), ""
        return 0, json.dumps({"default_branch": "main"}), ""

    return run, calls


def _verify(kube=None, gh_run=None, *, defect_id=DEFECT, dry_run=False):
    kube = kube or kubectl({"home-portal": [_pod()]})[0]
    gh_run = gh_run or gh()[0]
    return dv.verify_defect(defect_id, kubectl=kube, gh=gh_run, dry_run=dry_run)


# ── the write ───────────────────────────────────────────────────


def test_verified_writes_the_sha_and_the_stamp_and_nothing_else(test_db):
    """AC1/AC4: deployed_sha is the commit serving traffic; nothing else moves."""
    _insert(test_db)
    kube, kube_calls = kubectl({"home-portal": [_pod()]})
    gh_run, gh_calls = gh()

    rec = _verify(kube, gh_run)

    assert (rec.arm, rec.written) == (dv.VERIFIED, True)
    assert rec.deployed_sha == RUNNING
    assert rec.merge_commit == MERGE_COMMIT
    assert _facts(test_db) == {
        "merged_at": MERGED_AT, "verified_at": rec.verified_at,
        "deployed_sha": RUNNING, "regressed_at": None,
        "recurrence_count": 1, "regression_count": 0, "fix_pr": FIX_PR,
        "detector": "pipeline-health",
    }
    # merge fact, running image, image tag → commit; no compare needed for an
    # exact match (RUNNING is the commit the tag resolves to, not the merge).
    assert ["api", f"repos/{SLUG}/compare/{MERGE_COMMIT}...main"] in gh_calls
    assert ["api", f"repos/{SLUG}/compare/{MERGE_COMMIT}...{RUNNING}"] in gh_calls
    assert kube_calls == [["get", "pods", "-n", "home-portal", "-o", "json"]]


def test_the_running_commit_may_be_a_later_commit_that_contains_the_merge(test_db):
    """Containment, not equality: a deploy after the fix still runs the fix."""
    _insert(test_db)
    gh_run, _ = gh(statuses={f"{MERGE_COMMIT}...{RUNNING}": "ahead"})

    rec = _verify(gh_run=gh_run)

    assert (rec.arm, rec.deployed_sha) == (dv.VERIFIED, RUNNING)
    assert _facts(test_db)["deployed_sha"] == RUNNING


def test_a_failed_containment_check_writes_nothing(test_db):
    """ADR-003: an unproven compare is not 'deployed' and not 'not deployed'."""
    _insert(test_db)
    gh_run, _ = gh(statuses={f"{MERGE_COMMIT}...{RUNNING}": "unknown"})

    rec = _verify(gh_run=gh_run)

    assert (rec.arm, rec.written) == (dv.CONTAINMENT_UNPROVEN, False)
    assert _facts(test_db)["verified_at"] is None


def test_dry_run_takes_the_arm_and_writes_nothing(test_db):
    _insert(test_db)

    rec = _verify(dry_run=True)

    assert (rec.arm, rec.dry_run, rec.written) == (dv.VERIFIED, True, False)
    assert _facts(test_db)["verified_at"] is None


# ── the arms that must not write ────────────────────────────────


def test_a_merged_but_undeployed_fix_stays_fixed(test_db):
    """AC2's first half: merged, running commit predates it → no verification."""
    _insert(test_db)
    kube = kubectl({"home-portal": [
        _pod(image="10.89.97.201:30500/home-portal:v1.0.1")]})[0]
    gh_run, _ = gh(tags={"v1.0.1": OLDER},
                   statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"})

    rec = _verify(kube, gh_run)

    assert (rec.arm, rec.written) == (dv.NOT_DEPLOYED, False)
    assert rec.deployed_sha == OLDER
    assert _facts(test_db) == {
        "merged_at": MERGED_AT, "verified_at": None, "deployed_sha": None,
        "regressed_at": None, "recurrence_count": 1, "regression_count": 0,
        "fix_pr": FIX_PR, "detector": "pipeline-health",
    }


def test_the_live_rows_shape_is_not_verifiable_without_a_detector(test_db):
    """008: verified_at requires a detector. The live row has none — say so."""
    _insert(test_db, detector=None)
    kube, kube_calls = kubectl({"home-portal": [_pod()]})
    gh_run, gh_calls = gh()

    rec = _verify(kube, gh_run)

    assert (rec.arm, rec.written) == (dv.NO_DETECTOR, False)
    assert (kube_calls, gh_calls) == ([], [])
    assert _facts(test_db)["verified_at"] is None


def test_a_row_with_no_merge_is_left_to_the_merge_writer(test_db):
    _insert(test_db, merged_at=None)
    kube, kube_calls = kubectl({"home-portal": [_pod()]})
    gh_run, gh_calls = gh()

    rec = _verify(kube, gh_run)

    assert rec.arm == dv.NO_MERGE
    assert (kube_calls, gh_calls) == ([], [])


def test_an_unmapped_app_is_unobservable_not_undeployed(test_db):
    """distillery has no K8s deployment: the manual verb is its only path."""
    _insert(test_db, repo="distillery")
    kube, kube_calls = kubectl({})
    gh_run, gh_calls = gh()

    rec = _verify(kube, gh_run)

    assert (rec.arm, rec.reason) == (dv.DEPLOY_UNOBSERVABLE,
                                     "no-deployment-registered")
    assert kube_calls == [], "an unmapped repo must not touch the cluster"
    assert f"repos/bogocat/distillery/compare/{MERGE_COMMIT}...{RUNNING}" \
        not in [c[1] for c in gh_calls]


def test_a_moving_tag_leaves_the_row_unproven(test_db):
    _insert(test_db, repo="garmin-doctor")
    kube = kubectl({"garmin-doctor": [
        _pod("garmin-doctor-api-747dbd7c9d-hv9w8", "garmin-doctor-api",
             "10.89.97.201:30500/garmin-doctor-api:latest")]})[0]

    rec = _verify(kube, gh(pr={**MERGED_PR, "mergeCommit": {"oid": MERGE_COMMIT}})[0])

    assert (rec.arm, rec.reason) == (dv.DEPLOY_UNOBSERVABLE, "moving-tag")


def test_a_kubectl_outage_is_unobservable(test_db):
    _insert(test_db)
    kube = kubectl({"home-portal": 1})[0]

    rec = _verify(kube)

    assert (rec.arm, rec.reason) == (dv.DEPLOY_UNOBSERVABLE, "kubectl-failure")
    assert rec.written is False


def test_a_gh_outage_cannot_resolve_the_merge_commit(test_db):
    _insert(test_db)
    kube, kube_calls = kubectl({"home-portal": [_pod()]})

    rec = _verify(kube, gh(pr_fails=True)[0])

    assert (rec.arm, rec.reason) == (dv.MERGE_UNRESOLVED, "gh-failure")
    assert kube_calls == []
    assert _facts(test_db)["verified_at"] is None


def test_a_verified_row_is_not_rewritten(test_db):
    _insert(test_db, verified_at="2026-06-07T00:00:00+00:00",
            deployed_sha=RUNNING)
    kube, kube_calls = kubectl({})
    gh_run, gh_calls = gh()

    rec = _verify(kube, gh_run)

    assert rec.arm == dv.ALREADY_VERIFIED
    assert rec.verified_at == "2026-06-07T00:00:00+00:00"
    assert (kube_calls, gh_calls) == ([], [])


def test_the_shim_rejects_a_verification_without_a_sha(test_db):
    """011: the invariant the verifier's write depends on, enforced by the DB."""
    import sqlite3

    _insert(test_db)
    with pytest.raises(sqlite3.IntegrityError):
        test_db().cursor().execute(
            "UPDATE escaped_defects SET verified_at = '2026-06-07T00:00:00Z' "
            "WHERE defect_id = %s", (DEFECT,))
    assert _facts(test_db)["verified_at"] is None


# ── the sweep + CLI ─────────────────────────────────────────────


def test_pending_sweep_verifies_what_it_can_and_reports_the_rest(test_db):
    _insert(test_db)
    _insert(test_db, OTHER, detector=None)

    run = dv.verify_pending(
        kubectl=kubectl({"home-portal": [_pod()]})[0], gh=gh()[0])

    assert run.counts()[dv.VERIFIED] == 1
    assert run.counts()[dv.NO_DETECTOR] == 1
    assert run.undecided == 0
    assert sum(run.counts().values()) == 2


def test_cli_exit_zero_when_decided_and_one_when_undecided(test_db, monkeypatch,
                                                          capsys):
    _insert(test_db)
    monkeypatch.setattr(dv._deploy, "_run_kubectl",
                        kubectl({"home-portal": [_pod()]})[0])
    monkeypatch.setattr(dv._merge, "_run_gh", gh(statuses={
        f"{MERGE_COMMIT}...{RUNNING}": "unknown"})[0])

    assert dv.main(["verify", DEFECT, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["arm"] == dv.CONTAINMENT_UNPROVEN

    monkeypatch.setattr(dv._merge, "_run_gh", gh()[0])
    assert dv.main(["verify", DEFECT]) == 0
    assert capsys.readouterr().out.startswith("verified defect=")


def test_cli_reports_a_missing_row_without_a_traceback(capsys):
    assert dv.main(["verify", "00000000-0000-4000-8000-000000000000"]) == 2
    assert "no defect" in capsys.readouterr().err


# ── migration 011 shape guards (hermetic) ───────────────────────


def test_migration_011_exists_and_documents_its_application_path():
    text = MIGRATION_011.read_text()
    assert "psql service=pg-superuser -f schema/migrations/" in text
    assert "Re-runnable" in text


def test_migration_011_adds_the_sha_constraint_guarded():
    text = MIGRATION_011.read_text()
    assert re.search(
        r"CHECK \(verified_at IS NULL OR deployed_sha IS NOT NULL\)", text)
    # Guarded, so a second apply is a no-op rather than a duplicate constraint.
    assert "pg_constraint" in text
    add = text.index("ADD CONSTRAINT escaped_defects_verification_requires_sha")
    do_block = text.rindex("DO $$", 0, add)
    assert do_block < add < text.index("END\n$$;", do_block)
    assert text.count("ADD CONSTRAINT escaped_defects_verification_requires_sha") == 1


def test_migration_011_restates_what_verification_means():
    """The live comment is what a future author reads instead of the code."""
    text = MIGRATION_011.read_text()
    assert "observed RUNNING" in text
    assert "running pod" in text
    assert "defects_v" in text


def test_the_merge_fact_writer_still_owns_merged_at():
    """#168 is untouched by this PR: the verifier never writes merged_at."""
    text = (Path(dv.__file__)).read_text()
    assert "merged_at = " not in text.replace("merged_at IS NOT NULL", "")
    assert dm.MERGED == "merged"
