"""``tms defect record-merge`` — the merge-fact writer (tms#168).

Every test injects the gh boundary (``runner(argv) -> (rc, stdout, stderr)``):
no test touches the network, and the failing-runner arm is an injected
failure, never a live outage.

The trap this file exists to pin: the live row carries
``introducing_pr = fix_pr = 102`` and ``introducing_commit = <PR 102's merge
commit>``, and its description names the pre-squash head ``ce0d29b6…``
(``diverged`` from main, ``behind_by 3``). An implementation that reads any of
those as the merge fact passes on that one row and is wrong everywhere else, so
most fixtures below make them differ from the PR's real merge event.
"""

import json

import pytest

from tms import defect_merge as dm

DEFECT = "7a80e26e-7663-444e-91e7-ca45a60fc9f5"
OTHER = "11111111-1111-4111-8111-111111111111"
DONE = "22222222-2222-4222-8222-222222222222"
NOPR = "33333333-3333-4333-8333-333333333333"
SLUG = "bogocat/home-portal"
FIX_PR = 102
MERGED_AT = "2026-06-06T01:24:56Z"
MERGE_COMMIT = "e9e1cd4b067ba3baa0fa0a0bc354491e782af0f4"
PRE_SQUASH = "ce0d29b61357a93fe0134c77e76a4d56aedbac33"
OPEN_PR = {"state": "OPEN", "mergedAt": None, "mergeCommit": None}
CLOSED_PR = {"state": "CLOSED", "mergedAt": None, "mergeCommit": None}
MERGED_PR = {"state": "MERGED", "mergedAt": MERGED_AT,
             "mergeCommit": {"oid": MERGE_COMMIT}}


# ── fixtures ─────────────────────────────────────────────────────


def _insert(test_db, defect_id=DEFECT, *, repo="home-portal",
            fix_pr: int | None = FIX_PR, merged_at=None, introducing_pr=999,
            introducing_commit=PRE_SQUASH,
            discovered_at="2026-06-05T06:27:08+00:00"):
    conn = test_db()
    cur = conn.cursor()
    cur.execute(
        """INSERT INTO tms_review.escaped_defects (
               defect_id, repo, introducing_pr, introducing_commit,
               defect_class, severity, discovered_at, discovery_source,
               description, fix_pr, merged_at
           ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (defect_id, repo, introducing_pr, introducing_commit, "sql-syntax",
         "critical", discovered_at, "ci", f"fix: {PRE_SQUASH}", fix_pr,
         merged_at))
    conn.commit()


FACT_COLUMNS = ("merged_at", "verified_at", "deployed_sha", "regressed_at",
                "recurrence_count", "regression_count", "fix_pr")


def _facts(test_db, defect_id=DEFECT):
    cur = test_db().cursor()
    cur.execute("SELECT " + ", ".join(FACT_COLUMNS) +
                " FROM escaped_defects WHERE defect_id = %s", (defect_id,))
    return dict(zip(FACT_COLUMNS, cur.fetchone()))


def _fake(pr=MERGED_PR, branch="main", status="ahead", calls=None):
    """A gh runner that answers by endpoint and records every argv."""
    calls = [] if calls is None else calls

    def run(argv):
        calls.append(list(argv))
        if argv[0] == "pr" and argv[1] == "view":
            return 0, json.dumps(pr), ""
        if "/compare/" in argv[1]:
            return 0, json.dumps({"status": status}), ""
        return 0, json.dumps({"default_branch": branch}), ""

    return run, calls


def _always(result):
    def run(argv):
        return result

    return run


def _fact_columns_are_intact(facts, *, merged_at):
    assert facts == {
        "merged_at": merged_at, "verified_at": None, "deployed_sha": None,
        "regressed_at": None, "recurrence_count": 1, "regression_count": 0,
        "fix_pr": FIX_PR,
    }


# ── the write ────────────────────────────────────────────────────


def test_merged_pr_records_only_the_merge_fact(test_db):
    """AC1/AC7: the fact comes from the merge event, and merged_at is the
    only column that moves."""
    _insert(test_db)
    runner, calls = _fake()

    rec = dm.record_merge(DEFECT, runner=runner)

    assert (rec.arm, rec.written) == (dm.MERGED, True)
    assert rec.merged_at == MERGED_AT
    assert rec.merge_commit == MERGE_COMMIT
    _fact_columns_are_intact(_facts(test_db), merged_at=MERGED_AT)
    assert calls == [
        ["pr", "view", str(FIX_PR), "--repo", SLUG, "--json",
         "state,mergedAt,mergeCommit"],
        ["api", f"repos/{SLUG}"],
        ["api", f"repos/{SLUG}/compare/{MERGE_COMMIT}...main"],
    ]


def test_second_run_is_already_recorded_and_byte_identical(test_db):
    """AC2: idempotent, and an already-recorded row costs no gh call."""
    _insert(test_db)
    runner, calls = _fake()
    dm.record_merge(DEFECT, runner=runner)
    before = _facts(test_db)["merged_at"]
    n_calls = len(calls)

    again = dm.record_merge(DEFECT, runner=runner)

    assert (again.arm, again.written) == (dm.ALREADY_RECORDED, False)
    assert again.merged_at == MERGED_AT
    assert len(calls) == n_calls, "already-recorded must not call gh"
    assert _facts(test_db)["merged_at"] == before


def test_dry_run_takes_the_arm_and_writes_nothing(test_db):
    """AC6: a dry run resolves the arm and performs no write."""
    _insert(test_db)
    runner, _ = _fake()

    rec = dm.record_merge(DEFECT, runner=runner, dry_run=True)

    assert (rec.arm, rec.written, rec.dry_run) == (dm.MERGED, False, True)
    assert rec.merged_at == MERGED_AT
    _fact_columns_are_intact(_facts(test_db), merged_at=None)


# ── nothing is written unless the merge event proves it ──────────


@pytest.mark.parametrize("pr,arm", [
    (OPEN_PR, dm.UNMERGED),
    (CLOSED_PR, dm.FIX_PR_CLOSED),
])
@pytest.mark.parametrize("introducing_pr,introducing_commit",
                         [(999, PRE_SQUASH), (FIX_PR, MERGE_COMMIT)])
def test_unmerged_prs_write_nothing_and_name_the_arm(
        test_db, pr, arm, introducing_pr, introducing_commit):
    """AC3/AC7: OPEN / CLOSED-unmerged are facts, never a merge — including on
    the live row's shape, where the introducing columns coincide."""
    _insert(test_db, introducing_pr=introducing_pr,
            introducing_commit=introducing_commit)
    runner, _ = _fake(pr=pr)

    rec = dm.record_merge(DEFECT, runner=runner)

    assert (rec.arm, rec.written) == (arm, False)
    _fact_columns_are_intact(_facts(test_db), merged_at=None)


@pytest.mark.parametrize("status", ["behind", "diverged"])
def test_merge_commit_not_contained_is_unknown(test_db, status):
    """AC4: a merge commit the default branch does not contain is unproven."""
    _insert(test_db)
    runner, _ = _fake(status=status)

    rec = dm.record_merge(DEFECT, runner=runner)

    assert (rec.arm, rec.reason) == (dm.UNKNOWN, "containment-unproven")
    assert rec.written is False
    _fact_columns_are_intact(_facts(test_db), merged_at=None)


@pytest.mark.parametrize("result", [
    (1, "", "gh: HTTP 503"),
    (0, "<!doctype html>", ""),
    (0, '{"state": "MERGED"', ""),
])
def test_gh_failure_is_unknown_and_writes_nothing(test_db, result):
    """AC5: non-zero exit or unparseable JSON is `unknown`, never a merge."""
    _insert(test_db)
    rec = dm.record_merge(DEFECT, runner=_always(result))

    assert (rec.arm, rec.reason) == (dm.UNKNOWN, "gh-failure")
    assert rec.written is False
    assert rec.merged_at is None
    _fact_columns_are_intact(_facts(test_db), merged_at=None)


@pytest.mark.parametrize("pr", [
    {"state": "MERGED", "mergedAt": MERGED_AT, "mergeCommit": None},
    {"state": "MERGED", "mergedAt": None, "mergeCommit": {"oid": MERGE_COMMIT}},
    {"state": "MERGED", "mergedAt": "soon", "mergeCommit": {"oid": MERGE_COMMIT}},
    {"state": "DRAFT", "mergedAt": MERGED_AT, "mergeCommit": {"oid": MERGE_COMMIT}},
])
def test_an_absent_merge_event_is_unknown(test_db, pr):
    _insert(test_db)
    rec = dm.record_merge(DEFECT, runner=_fake(pr=pr)[0])

    assert (rec.arm, rec.written) == (dm.UNKNOWN, False)
    _fact_columns_are_intact(_facts(test_db), merged_at=None)


def test_an_unreadable_default_branch_is_unknown(test_db):
    _insert(test_db)

    def runner(argv):
        if argv[0] == "pr":
            return 0, json.dumps(MERGED_PR), ""
        return 1, "", "gh: not authenticated"

    rec = dm.record_merge(DEFECT, runner=runner)
    assert (rec.arm, rec.reason) == (dm.UNKNOWN, "gh-failure")
    _fact_columns_are_intact(_facts(test_db), merged_at=None)


# ── --pending ────────────────────────────────────────────────────


def _multi(prs):
    calls = []

    def run(argv):
        calls.append(list(argv))
        if argv[0] == "pr" and argv[1] == "view":
            return 0, json.dumps(prs[int(argv[2])]), ""
        if "/compare/" in argv[1]:
            return 0, json.dumps({"status": "ahead"}), ""
        return 0, json.dumps({"default_branch": "main"}), ""

    return run, calls


def test_pending_covers_every_named_pr_without_a_merge(test_db):
    """AC6: candidates = fix_pr IS NOT NULL AND merged_at IS NULL. A row with
    no fix PR has no event to resolve and is not visited; a recorded row is
    left byte-identical."""
    _insert(test_db, discovered_at="2026-06-05T06:27:08+00:00")
    _insert(test_db, OTHER, fix_pr=7, discovered_at="2026-06-06T00:00:00+00:00")
    _insert(test_db, DONE, fix_pr=8, merged_at="2026-01-01T00:00:00Z",
            discovered_at="2026-06-07T00:00:00+00:00")
    _insert(test_db, NOPR, fix_pr=None, discovered_at="2026-06-08T00:00:00+00:00")
    runner, calls = _multi({FIX_PR: MERGED_PR, 7: OPEN_PR})

    run = dm.record_pending(runner=runner)

    assert [r.defect_id for r in run.records] == [DEFECT, OTHER]
    assert run.counts() == {
        dm.MERGED: 1, dm.ALREADY_RECORDED: 0, dm.UNMERGED: 1,
        dm.FIX_PR_CLOSED: 0, dm.UNKNOWN: 0,
    }
    assert run.unknown == 0
    _fact_columns_are_intact(_facts(test_db), merged_at=MERGED_AT)
    assert _facts(test_db, DONE)["merged_at"] == "2026-01-01T00:00:00Z"
    assert _facts(test_db, NOPR)["merged_at"] is None


def test_sql_never_reads_the_trap_columns():
    """AC7: the writer's SQL names only the columns it needs. No `*`, no
    introducing_*, no description."""
    for sql in (dm._SELECT_ROW_SQL, dm._SELECT_PENDING_SQL, dm._WRITE_SQL):
        assert "*" not in sql
        for forbidden in ("introducing", "description"):
            assert forbidden not in sql


# ── CLI ──────────────────────────────────────────────────────────


def test_cli_json_reports_the_arm(test_db, monkeypatch, capsys):
    _insert(test_db)
    monkeypatch.setattr(dm, "_run_gh", _fake()[0])

    assert dm.main(["record-merge", DEFECT, "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert (payload["arm"], payload["written"]) == (dm.MERGED, True)
    assert payload["defect_id"] == DEFECT
    assert payload["fix_pr"] == FIX_PR
    assert payload["merged_at"] == MERGED_AT


def test_cli_dry_run_writes_nothing(test_db, monkeypatch, capsys):
    _insert(test_db)
    monkeypatch.setattr(dm, "_run_gh", _fake()[0])

    assert dm.main(["record-merge", DEFECT, "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "merged" in out and "dry run" in out
    assert _facts(test_db)["merged_at"] is None


def test_cli_pending_prints_per_arm_counts(test_db, monkeypatch, capsys):
    _insert(test_db)
    _insert(test_db, OTHER, fix_pr=7,
            discovered_at="2026-06-06T00:00:00+00:00")
    monkeypatch.setattr(dm, "_run_gh",
                        _multi({FIX_PR: MERGED_PR, 7: OPEN_PR})[0])

    assert dm.main(["record-merge", "--pending", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload["counts"]) == set(dm.ARMS)
    assert payload["counts"][dm.MERGED] == 1
    assert payload["counts"][dm.UNMERGED] == 1
    assert len(payload["records"]) == 2

    assert dm.main(["record-merge", "--pending"]) == 0
    out = capsys.readouterr().out
    # The merged row is no longer a candidate: pending is guarded on
    # merged_at IS NULL, so the second sweep visits only the open PR.
    assert ("counts merged=0 already-recorded=0 unmerged=1 "
            "fix-pr-closed=0 unknown=0") in out


def test_cli_exits_1_when_any_row_is_unknown(test_db, monkeypatch, capsys):
    """A gh outage must not be success-shaped."""
    _insert(test_db)
    monkeypatch.setattr(dm, "_run_gh", _always((1, "", "gh: down")))

    assert dm.main(["record-merge", DEFECT]) == 1
    assert dm.UNKNOWN in capsys.readouterr().out


@pytest.mark.parametrize("argv", [
    ["record-merge"],
    ["record-merge", DEFECT, "--pending"],
])
def test_cli_requires_exactly_one_of_defect_id_or_pending(argv):
    with pytest.raises(SystemExit) as exc:
        dm.main(argv)
    assert exc.value.code == 2


def test_cli_unknown_defect_is_a_usage_error(test_db, capsys):
    assert dm.main(["record-merge", "44444444-4444-4444-8444-444444444444"]) == 2
    assert "4444" in capsys.readouterr().err


def test_cli_refuses_a_row_with_no_fix_pr(test_db, capsys):
    """Out of scope by design: an explicit id with no PR has no merge event."""
    _insert(test_db, NOPR, fix_pr=None)

    assert dm.main(["record-merge", NOPR]) == 2
    assert "fix_pr" in capsys.readouterr().err
    assert _facts(test_db, NOPR)["merged_at"] is None
