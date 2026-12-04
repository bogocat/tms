"""The bounded wait — a merged fix that never arrives gets a follow-up (tms#158).

Both boundaries are injected (kubectl, gh) and the clock is injected too
(``now=``), so a window is a fact about a fixture rather than about the day the
suite runs. The register rows are seeded through the sqlite shim and the sweep
writes **no** database column at all — the follow-up issue is the record.

Traps this file pins:

* the three outcome arms — ``within-window`` (no reads: the clock answered),
  ``not-deployed`` (a positive absence, so it escalates), ``deploy-unobservable``
  (nothing proved, so it must **not** escalate — ADR-003);
* ``deploy-observed`` with no stamp: the fix *is* running, so a stalled verifier
  must not be mistaken for a stalled deploy;
* dedupe: a second sweep finds its own follow-up by the defect id in the title
  and files nothing;
* a failed filing is an undecided run (exit 1), never silence.
"""

import datetime
import json

import pytest

from tms import defect_overdue as dov

# ── the fixtures ────────────────────────────────────────────────

DEFECT = "7a80e26e-7663-444e-91e7-ca45a60fc9f5"
OTHER = "11111111-1111-4111-8111-111111111111"
NOW = datetime.datetime(2026, 11, 28, tzinfo=datetime.timezone.utc)
MERGED_LONG_AGO = "2026-11-20T00:00:00+00:00"      # 8 days before NOW
MERGED_YESTERDAY = "2026-11-27T00:00:00+00:00"     # 1 day
MERGE_COMMIT = "e9e1cd4b067ba3baa0fa0a0bc354491e782af0f4"
RUNNING = "ccb83dd54e662eed4a2c26f8b6f12d1dd72de91f"
OLDER = "297ca3b00578c81501f713e449320fb1dcda8439"
IMAGE = "10.89.97.201:30500/home-portal:v1.1.316"
OLD_IMAGE = "10.89.97.201:30500/home-portal:v1.0.1"
MERGED_PR = {"state": "MERGED", "mergedAt": "2026-11-20T00:00:00Z",
             "mergeCommit": {"oid": MERGE_COMMIT}}
ISSUE_URL = "https://github.com/bogocat/home-portal/issues/4242"


def _insert(test_db, defect_id=DEFECT, *, repo="home-portal",
            fix_pr: int | None = 102,
            merged_at: str | None = MERGED_LONG_AGO,
            verified_at: str | None = None,
            deployed_sha: str | None = None,
            detector: str | None = "pipeline-health"):
    test_db().cursor().execute(
        """INSERT INTO escaped_defects (
               defect_id, repo, introducing_pr, introducing_commit,
               defect_class, severity, discovered_at, discovery_source,
               description, fingerprint, detector, last_seen_at,
               fix_pr, merged_at, verified_at, deployed_sha)
           VALUES (?, ?, NULL, NULL, 'sql-syntax', 'critical',
                   '2026-11-19T00:00:00+00:00', 'ci', 'fix', ?, ?,
                   '2026-11-19T00:00:00+00:00', ?, ?, ?, ?)""",
        (defect_id, repo, "pipeline-health:sql-syntax:" + defect_id[:8],
         detector, fix_pr, merged_at, verified_at, deployed_sha))
    test_db().commit()


def _pod(image=IMAGE, name="home-portal-79fb84fd8b-84qqt", phase="Running"):
    return {"metadata": {"name": name}, "status": {"phase": phase},
            "spec": {"containers": [{"name": "home-portal", "image": image}]}}


def kubectl(pods_by_ns, calls=None):
    calls = [] if calls is None else calls

    def run(argv):
        calls.append(list(argv))
        ns = argv[argv.index("-n") + 1]
        if pods_by_ns.get(ns) == "fail":
            return 1, "", "The connection to the server was refused"
        return 0, json.dumps({"items": pods_by_ns.get(ns, [])}), ""

    return run, calls


def gh(*, pr=MERGED_PR, tags=None, statuses=None, issues=(), filed=ISSUE_URL,
       create_fails=False, list_fails=False, list_garbage=False, calls=None):
    """Answer every endpoint: the merge event, the repo, compare, issues."""
    tags = {"v1.1.316": RUNNING} if tags is None else tags
    statuses = {} if statuses is None else statuses
    calls = [] if calls is None else calls
    issues = list(issues)

    def run(argv):
        calls.append(list(argv))
        if argv[0] == "issue" and argv[1] == "list":
            if list_fails:
                return 1, "", "gh: Server Error (HTTP 502)"
            if list_garbage:
                return 0, "not json at all", ""
            return 0, json.dumps(issues), ""
        if argv[0] == "issue" and argv[1] == "create":
            if create_fails:
                return 1, "", "gh: HTTP 422"
            return 0, filed + "\n", ""
        if argv[0] == "pr":
            return 0, json.dumps(pr), ""
        endpoint = argv[1]
        if "/compare/" in endpoint:
            refs = endpoint.rsplit("/compare/", 1)[1]
            return 0, json.dumps({"status": statuses.get(refs, "ahead")}), ""
        if "/commits/" in endpoint:
            sha = tags.get(endpoint.rsplit("/commits/", 1)[1])
            if sha is None:
                return 1, "", "gh: No commit found (HTTP 422)"
            return 0, json.dumps({"sha": sha}), ""
        return 0, json.dumps({"default_branch": "main"}), ""

    return run, calls


def _undeployed():
    """A cluster still serving the pre-fix commit, and a gh that says so."""
    kube, _ = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})
    gh_run, gh_calls = gh(tags={"v1.0.1": OLDER},
                          statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"})
    return kube, gh_run, gh_calls


def _sweep(test_db, *, kube=None, gh_run=None, window_days=7, dry_run=False):
    kube = kubectl({"home-portal": [_pod()]})[0] if kube is None else kube
    return dov.sweep(window_days=window_days, kubectl=kube,
                    gh=gh_run or gh()[0], dry_run=dry_run, now=NOW)


# ── the clock arms ──────────────────────────────────────────────


def test_a_young_merge_is_within_window_and_reads_nothing(test_db):
    """ArgoCD Image Updater legitimately takes minutes: do not even look."""
    _insert(test_db, merged_at=MERGED_YESTERDAY)
    kube, kube_calls = kubectl({"home-portal": [_pod()]})
    gh_run, gh_calls = gh()

    run = _sweep(test_db, kube=kube, gh_run=gh_run)

    record = run.records[0]
    assert (record.arm, record.action, record.age_days) == \
        (dov.WITHIN_WINDOW, dov.NONE, 1)
    assert (kube_calls, gh_calls) == ([], [])


def test_the_window_boundary_fires_at_exactly_n_days(test_db):
    _insert(test_db, merged_at="2026-11-21T00:00:00+00:00")   # exactly 7 days
    kube, gh_run, _ = _undeployed()

    run = _sweep(test_db, kube=kube, gh_run=gh_run, window_days=7)

    assert run.records[0].arm == dov.NOT_DEPLOYED
    assert run.records[0].age_days == 7


def test_a_zero_window_fires_immediately(test_db):
    _insert(test_db, merged_at=MERGED_YESTERDAY)
    kube, gh_run, _ = _undeployed()

    run = _sweep(test_db, kube=kube, gh_run=gh_run, window_days=0)

    assert run.records[0].arm == dov.NOT_DEPLOYED


def test_a_negative_window_is_rejected(test_db):
    with pytest.raises(ValueError, match="non-negative int"):
        dov.sweep(window_days=-1)


# ── the escalation ──────────────────────────────────────────────


def test_an_undeployed_fix_files_a_follow_up_naming_app_and_sha(test_db):
    """AC2: the follow-up names the app and the expected sha."""
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})[0]
    gh_run, gh_calls = gh(tags={"v1.0.1": OLDER},
                          statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"})

    run = _sweep(test_db, kube=kube, gh_run=gh_run)

    record = run.records[0]
    assert (record.arm, record.action) == (dov.NOT_DEPLOYED, dov.FILED)
    assert record.issue_number == 4242
    assert record.issue_url == ISSUE_URL
    assert record.merge_commit == MERGE_COMMIT
    assert record.deployed_sha == OLDER

    create = [call for call in gh_calls
              if call[:2] == ["issue", "create"]][0]
    assert create[:4] == ["issue", "create", "--repo", "bogocat/home-portal"]
    title, body = create[create.index("--title") + 1], create[create.index(
        "--body") + 1]
    assert "home-portal" in title and MERGE_COMMIT[:8] in title
    assert DEFECT in title, "the defect id in the title is the dedupe key"
    for expected in (MERGE_COMMIT, OLDER, "8 days", "7 days", DEFECT,
                     f"tms defect verify {DEFECT}"):
        assert expected in body
    # ``behind`` is the compare status that proved the absence; the record keeps
    # it so the JSON can say which fact escalated.
    assert record.reason == "behind"


def test_a_retitled_follow_up_is_still_found(test_db):
    """Dedupe matches the body too: the generated title carries a stale age.

    An operator tidying the title ("deploy overdue: home-portal") must not
    re-arm escalation — the cost is a duplicate issue per sweep.
    """
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})[0]
    gh_run, gh_calls = gh(
        tags={"v1.0.1": OLDER},
        statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"},
        issues=[{"number": 4242,
                 "title": "deploy overdue: home-portal",
                 "body": f"register row: tms_review.defects_v where "
                         f"defect_id = '{DEFECT}'",
                 "url": ISSUE_URL}])

    record = _sweep(test_db, kube=kube, gh_run=gh_run).records[0]

    assert (record.arm, record.action) == (dov.NOT_DEPLOYED, dov.ALREADY_FILED)
    assert record.issue_number == 4242
    assert ["issue", "create"] not in [call[:2] for call in gh_calls]


def test_a_rollout_in_flight_is_a_failure_not_a_pass(test_db):
    """Two replicas on different commits is a rollout, not a decided arm.

    The sweep is the thing a cron calls; only the exit code travels. A
    mid-rollout read proves nothing about the deploy, so it must not report a
    healthy sweep (ADR-003 + the success-shaped failure class).
    """
    _insert(test_db)
    kube = kubectl({"home-portal": [
        _pod(),
        _pod(image=OLD_IMAGE, name="home-portal-5d4c7b9f6d-2xkzp")]})[0]
    gh_run, gh_calls = gh(tags={"v1.1.316": RUNNING, "v1.0.1": OLDER})

    run = _sweep(test_db, kube=kube, gh_run=gh_run)
    record = run.records[0]

    assert (record.arm, record.action) == (dov.DEPLOY_UNOBSERVABLE, dov.NONE)
    assert record.reason == "workloads-disagree"
    assert (run.failures, run.undecided) == (1, 0)
    assert ["issue", "list"] not in [call[:2] for call in gh_calls]
    assert ["issue", "create"] not in [call[:2] for call in gh_calls]


def test_no_running_pod_is_a_failure_not_a_pass(test_db):
    """A crashing app is not a decided fact; the fix may well be deployed."""
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(phase="Pending")]})[0]

    run = _sweep(test_db, kube=kube, gh_run=gh()[0])
    record = run.records[0]

    assert (record.arm, record.action) == (dov.DEPLOY_UNOBSERVABLE, dov.NONE)
    assert record.reason == "no-running-pod"
    assert (run.failures, run.undecided) == (1, 0)


def test_a_missing_app_container_stays_a_decided_fact(test_db):
    """Pods up but no registered container: a registry fact that waiting fixes not."""
    _insert(test_db)
    pod = _pod()
    pod["spec"]["containers"][0]["name"] = "sidecar"
    kube = kubectl({"home-portal": [pod]})[0]

    run = _sweep(test_db, kube=kube, gh_run=gh()[0])

    assert run.records[0].reason == "container-absent"
    assert run.failures == 0


def test_a_second_sweep_finds_its_own_follow_up_and_files_nothing(test_db):
    """No database marker: dedupe is the issue title, so a sweep is idempotent."""
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})[0]
    gh_run, gh_calls = gh(
        tags={"v1.0.1": OLDER},
        statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"},
        issues=[{"number": 4242, "title":
                 f"deploy overdue: home-portal … (defect {DEFECT})",
                 "url": ISSUE_URL}])

    record = _sweep(test_db, kube=kube, gh_run=gh_run).records[0]

    assert (record.arm, record.action) == (dov.NOT_DEPLOYED, dov.ALREADY_FILED)
    assert record.issue_number == 4242
    assert ["issue", "create"] not in [call[:2] for call in gh_calls]


def test_dry_run_reports_the_would_be_follow_up_and_files_nothing(test_db):
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})[0]
    gh_run, gh_calls = gh(tags={"v1.0.1": OLDER},
                          statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"})

    record = _sweep(test_db, kube=kube, gh_run=gh_run, dry_run=True).records[0]

    assert record.action == dov.WOULD_FILE
    assert ["issue", "create"] not in [call[:2] for call in gh_calls]


def test_a_failed_filing_is_undecided_and_not_silence(test_db):
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})[0]
    gh_run, _ = gh(tags={"v1.0.1": OLDER},
                   statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"},
                   create_fails=True)

    run = _sweep(test_db, kube=kube, gh_run=gh_run)

    assert run.records[0].action == dov.FAILED
    assert run.undecided == 1


def test_an_unchecked_dedupe_read_files_nothing_and_exits_one(test_db,
                                                              monkeypatch):
    """A gh outage must not read as "no existing follow-up" (duplicates)."""
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})[0]
    gh_run, gh_calls = gh(tags={"v1.0.1": OLDER},
                          statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"},
                          list_fails=True)

    run = _sweep(test_db, kube=kube, gh_run=gh_run)

    record = run.records[0]
    assert (record.arm, record.action) == (dov.NOT_DEPLOYED,
                                           dov.DEDUPE_UNCHECKED)
    assert record.reason == dov.GH_FAILURE
    assert ["issue", "create"] not in [call[:2] for call in gh_calls]
    assert run.undecided == 1

    monkeypatch.setattr(dov._deploy, "_run_kubectl", kube)
    monkeypatch.setattr(dov._merge, "_run_gh", gh_run)
    assert dov.main(["overdue"]) == 1


def test_an_unparseable_dedupe_list_is_not_an_absence(test_db):
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})[0]
    gh_run, gh_calls = gh(tags={"v1.0.1": OLDER},
                          statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"},
                          list_garbage=True)

    record = _sweep(test_db, kube=kube, gh_run=gh_run).records[0]

    assert record.action == dov.DEDUPE_UNCHECKED
    assert record.reason == dov.GH_UNPARSEABLE
    assert ["issue", "create"] not in [call[:2] for call in gh_calls]


def test_a_truncated_scan_cannot_prove_absence(test_db):
    """A full page of unrelated issues proves "found", never "absent"."""
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})[0]
    full_page = [{"number": n, "title": f"unrelated {n}", "url": "u"}
                 for n in range(dov._FOLLOW_UP_SCAN_LIMIT)]
    gh_run, gh_calls = gh(tags={"v1.0.1": OLDER},
                          statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"},
                          issues=full_page)

    record = _sweep(test_db, kube=kube, gh_run=gh_run).records[0]

    assert record.action == dov.DEDUPE_UNCHECKED
    assert record.reason == dov.SCAN_TRUNCATED
    assert ["issue", "create"] not in [call[:2] for call in gh_calls]
    # The scan limit has to exceed the fleet's measured app repos (210 / 593),
    # because a follow-up that falls off the list is filed again every run.
    assert dov._FOLLOW_UP_SCAN_LIMIT >= 1000
    listed = [call for call in gh_calls if call[:2] == ["issue", "list"]][0]
    assert listed[listed.index("--limit") + 1] == str(dov._FOLLOW_UP_SCAN_LIMIT)
    assert listed[listed.index("--state") + 1] == "all"


def test_a_created_issue_without_a_number_is_filed_not_failed(test_db):
    """A created issue gh reports without a numeric tail is still created."""
    _insert(test_db)
    kube = kubectl({"home-portal": [_pod(image=OLD_IMAGE)]})[0]
    odd_url = "https://github.com/bogocat/home-portal/issues/not-a-number"
    gh_run, _ = gh(tags={"v1.0.1": OLDER},
                   statuses={f"{MERGE_COMMIT}...{OLDER}": "behind"},
                   filed=odd_url)

    record = _sweep(test_db, kube=kube, gh_run=gh_run).records[0]

    assert (record.action, record.issue_number) == (dov.FILED, None)
    assert record.issue_url == odd_url


# ── the arms that must not escalate ────────────────────────────


def test_an_unreadable_cluster_does_not_escalate_but_is_a_failure(test_db):
    """ADR-003: a kubectl outage is not a deploy that failed — but it exits 1.

    ``deploy-unobservable`` is also the arm for a permanent absence (an unmapped
    app, a moving tag), so the split has to be on the reason: an outage is a
    transient read failure, and a sweep that exited 0 through it would be the
    success-shaped failure this register exists to prevent.
    """
    _insert(test_db)
    kube, _ = kubectl({"home-portal": "fail"})
    gh_run, gh_calls = gh()

    run = _sweep(test_db, kube=kube, gh_run=gh_run)
    record = run.records[0]

    assert (record.arm, record.action) == (dov.DEPLOY_UNOBSERVABLE, dov.NONE)
    assert record.reason == "kubectl-failure"
    assert run.failures == 1
    assert run.undecided == 0
    # A machine reader must not have to re-derive the failure from reasons.
    payload = run.as_dict()
    assert (payload["failures"], payload["undecided"]) == (1, 0)


def test_an_unmapped_app_does_not_escalate(test_db):
    _insert(test_db, repo="distillery")

    record = _sweep(test_db, kube=kubectl({})[0]).records[0]

    assert (record.arm, record.action) == (dov.DEPLOY_UNOBSERVABLE, dov.NONE)
    assert record.reason == "no-deployment-registered"


def test_a_running_fix_without_a_stamp_is_the_verifiers_problem(test_db):
    """The deploy happened; a stalled verifier must not look like a stalled deploy."""
    _insert(test_db)
    gh_run, gh_calls = gh()

    record = _sweep(test_db, gh_run=gh_run).records[0]

    assert (record.arm, record.action) == (dov.DEPLOY_OBSERVED, dov.NONE)
    assert record.reason == "unstamped"
    assert ["issue", "create"] not in [call[:2] for call in gh_calls]


def test_an_unproven_containment_is_undecided_and_does_not_escalate(test_db):
    _insert(test_db)
    gh_run, _ = gh(statuses={f"{MERGE_COMMIT}...{RUNNING}": "unknown"})

    run = _sweep(test_db, gh_run=gh_run)

    assert run.records[0].arm == dov.CONTAINMENT_UNPROVEN
    assert run.undecided == 1


def test_a_gh_outage_resolving_the_merge_is_undecided(test_db):
    _insert(test_db)

    def failing(argv):
        return 1, "", "gh: could not resolve"

    run = _sweep(test_db, gh_run=failing)

    assert run.records[0].arm == dov.MERGE_UNRESOLVED
    assert run.undecided == 1


def test_a_merged_row_with_no_fix_pr_is_reported_not_guessed(test_db):
    _insert(test_db, fix_pr=None)
    kube, kube_calls = kubectl({"home-portal": [_pod()]})

    run = _sweep(test_db, kube=kube)

    assert (run.records[0].arm, run.records[0].reason) == \
        (dov.MERGE_UNRESOLVED, dov.NO_FIX_PR)
    assert kube_calls == []


# ── what the sweep visits ──────────────────────────────────────


def test_verified_and_unmerged_rows_are_not_candidates(test_db):
    _insert(test_db)
    _insert(test_db, OTHER, verified_at="2026-11-21T00:00:00+00:00",
            deployed_sha=RUNNING)
    _insert(test_db, "22222222-2222-4222-8222-222222222222", merged_at=None)

    run = _sweep(test_db)

    assert [record.defect_id for record in run.records] == [DEFECT]


def test_a_detector_less_row_is_not_watched(test_db):
    """It can never verify (008), so it can never be late (see the docstring)."""
    _insert(test_db, detector=None)
    kube, kube_calls = kubectl({"home-portal": [_pod()]})

    run = _sweep(test_db, kube=kube)

    assert run.records == ()
    assert kube_calls == []


def test_every_arm_and_action_is_counted_including_zeros(test_db):
    _insert(test_db)
    _insert(test_db, OTHER, merged_at=MERGED_YESTERDAY)
    kube, gh_run, _ = _undeployed()

    run = _sweep(test_db, kube=kube, gh_run=gh_run)

    counts, actions = run.counts(), run.action_counts()
    assert set(counts) == set(dov.ARMS) and set(actions) == set(dov.ACTIONS)
    assert counts[dov.NOT_DEPLOYED] == 1 and counts[dov.WITHIN_WINDOW] == 1
    assert counts[dov.CONTAINMENT_UNPROVEN] == 0


def test_age_days_accepts_a_datetime_or_an_iso_string():
    naive = datetime.datetime(2026, 11, 20, 0, 0)
    assert dov.age_days(naive, now=NOW) == 8
    assert dov.age_days("2026-11-20T00:00:00Z", now=NOW) == 8
    assert dov.age_days(NOW, now=NOW) == 0


# ── CLI ────────────────────────────────────────────────────────


def test_cli_json_output_and_exit_codes(test_db, monkeypatch, capsys):
    _insert(test_db)
    monkeypatch.setattr(dov._deploy, "_run_kubectl",
                        kubectl({"home-portal": [_pod()]})[0])
    monkeypatch.setattr(dov._merge, "_run_gh", gh()[0])

    assert dov.main(["overdue", "--window-days", "0", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["window_days"] == 0
    assert payload["records"][0]["arm"] == dov.DEPLOY_OBSERVED

    monkeypatch.setattr(dov._merge, "_run_gh", lambda argv: (1, "", "nope"))
    assert dov.main(["overdue", "--window-days", "0"]) == 1
    assert "merge-unresolved" in capsys.readouterr().out


def test_cli_rejects_a_negative_window(test_db, capsys):
    assert dov.main(["overdue", "--window-days", "-1"]) == 2
    assert "non-negative int" in capsys.readouterr().err
