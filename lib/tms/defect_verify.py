"""Verification — the fix observed *running* (tms#158 part 2).

``merged_at`` (#168) is a merge fact. ``verified_at`` is a different fact: the
deployed commit we are actually serving carries the merged fix. This module is
the only writer of ``verified_at`` and ``deployed_sha``, and it writes them
together — a verification without the sha that proves it is an unsupported
assertion, so migration 011 makes the pair a schema constraint
(``verified_at IS NOT NULL ⇒ deployed_sha IS NOT NULL``).

How the fact is resolved
------------------------
::

    gh pr view <fix_pr> --json state,mergedAt,mergeCommit   → merge commit
    kubectl get pods -n <ns> -o json                        → running image
    gh api repos/<slug>/commits/<tag>                       → running commit
    gh api repos/<slug>/compare/<merge>...<running>         → containment

The running side is ``defect_deploy.deploy_evidence()`` — the pod, never a
manifest — and the merge side is ``defect_merge.resolve_merge_fact()``, re-read
rather than trusted from the row: ``merged_at`` proves a merge happened, but the
merge *commit* is what containment is asked about, and the row does not store it.

Containment, not equality
-------------------------
The fix is verified when the running commit **contains** the merge commit
(``ahead`` or ``identical``). Requiring equality would un-verify a fix the
moment an unrelated commit deployed after it — the fix is still running, and
the register would be lying in the other direction.

Arms — every arm names a fact, and only one of them writes
----------------------------------------------------------
======================  =====================================================
arm                     fact / write
======================  =====================================================
``verified``            running commit contains the merge → sets
                        ``deployed_sha`` + ``verified_at``
``already-verified``    the row already holds a verification (no-op)
``not-deployed``        running commit provably *predates* the merge
                        (compare ``behind`` only) — stays ``fixed``
``no-merge``            ``merged_at IS NULL``: the merge arm owns that row
``no-detector``         ``detector IS NULL``: 008 forbids ``verified_at`` on a
                        row with no re-runnable check, so nothing may be written
``deploy-unobservable`` the cluster read proved nothing (unmapped app, moving
                        tag, kubectl down) — never "not deployed"
``merge-unresolved``    the PR's merge event cannot be re-read (gh failure,
                        closed-unmerged, absent merge commit)
``containment-unproven`` the compare API returned neither a containing nor a
                        non-containing status (``diverged`` included, see below)
======================  =====================================================

Only ``not-deployed`` is a positive statement that the deploy has not happened,
and only that arm may escalate — the bounded wait and the follow-up issue are
part 3. ``deploy-unobservable`` is the ADR-003 case: absent evidence may not
select the negative claim.

``behind`` versus ``diverged``
------------------------------
``behind`` proves the running commit predates the merge, which is the one
positive "this deploy has not happened". ``diverged`` proves only that the merge
commit is not an ancestor of what runs, and a rebase, a squash or a cherry-pick
of the same change leaves exactly that shape while carrying the fix — so it is
``containment-unproven`` with ``reason=diverged``, recorded and never escalated.

Exit status
-----------
Exit `0` means every visited row got a *decided* arm; it does not mean anything
was verified (a register whose only merged row has no detector prints
``no-detector`` and exits 0 forever, and that is honest — the counts line is the
report). Exit `1` is an undecided arm **or** a reason that proved nothing and can
change on a later read (``UNDECIDED_REASONS``: ``kubectl-failure``,
``gh-failure``, ``repo-unreadable``, ``no-running-pod``, ``workloads-disagree``):
an outage or a rollout in flight must not be success-shaped. A permanent fact
about an app — ``no-deployment-registered``, ``moving-tag``,
``tag-unresolved``, and ``container-absent`` (pods are up but none runs the
registered container, so the *registry entry* is wrong rather than a rollout) —
is decided and stays `0`.

The single write
----------------
::

    UPDATE tms_review.escaped_defects
       SET deployed_sha = %s, verified_at = %s
     WHERE defect_id = %s
       AND verified_at IS NULL
       AND merged_at IS NOT NULL
       AND detector IS NOT NULL
    RETURNING defect_id

Guarded on all three facts the write depends on, so a second run cannot rewrite
a stamp and the 008/011 CHECKs can never fire from this writer. Nothing else
moves: not ``merged_at`` (#168's write), not ``regressed_at``, not the counters,
not status (derived in ``defects_v``).

CLI: ``tms defect verify [<defect-id>|--pending] [--dry-run] [--json]``.
Exit 0 = every visited row got a decided arm; 1 = at least one undecided arm
(``merge-unresolved``/``containment-unproven`` — an outage must not be
success-shaped); 2 = usage, validation or database error.
"""

import argparse
import datetime
import json
import os
import sys
from dataclasses import dataclass

from tms import defect_deploy as _deploy
from tms import defect_merge as _merge
from tms import review_eval as _review_eval

# ── vocabulary ───────────────────────────────────────────────────

VERIFIED = "verified"
ALREADY_VERIFIED = "already-verified"
NOT_DEPLOYED = "not-deployed"
NO_MERGE = "no-merge"
NO_DETECTOR = "no-detector"
DEPLOY_UNOBSERVABLE = "deploy-unobservable"
MERGE_UNRESOLVED = "merge-unresolved"
CONTAINMENT_UNPROVEN = "containment-unproven"

#: Ordered so every report prints the same table, zeros included.
ARMS = (VERIFIED, ALREADY_VERIFIED, NOT_DEPLOYED, NO_MERGE, NO_DETECTOR,
        DEPLOY_UNOBSERVABLE, MERGE_UNRESOLVED, CONTAINMENT_UNPROVEN)

#: Arms that mean "this run could not decide" — the exit status is 1 for these
#: and 0 for every other, because a decided "not deployed" is not an error.
UNDECIDED = frozenset({MERGE_UNRESOLVED, CONTAINMENT_UNPROVEN})

#: The two states a *read* can prove.
CONTAINS = "contains"
DOES_NOT_CONTAIN = "does-not-contain"

#: The one compare status that proves the running commit *predates* the merge.
#: ``diverged`` is deliberately **not** here: it proves the merge commit is not
#: an ancestor of what runs, which is not the same fact as "this deploy did not
#: happen" — a rebase, a squash or a cherry-pick of the same change leaves a
#: running commit that diverges from the merge sha while carrying the fix. Only
#: ``behind`` may escalate to a follow-up (part 3); ``diverged`` is recorded as
#: unproven so the register cannot over-claim.
NOT_CONTAINING_STATUS = "behind"
DIVERGED_STATUS = "diverged"

#: Reasons the containment check itself could not decide.
COMPARE_UNPROVEN = "compare-unproven"

#: #168's containment check (merge commit vs the default branch) uses the same
#: word as this module's check (running commit vs the merge commit). They are
#: different reads, so the merge-fact failure is reported under its own reason.
MERGE_CONTAINMENT_UNPROVEN = "merge-containment-unproven"

#: Reasons that mean "the tooling could not answer" rather than a fact about the
#: app. An outage must not exit 0 — that is the success-shaped failure this
#: register exists to prevent. Read from the reason, not the arm: ``unmapped``
#: and ``moving-tag`` are also unobservable and must stay non-failures.
TRANSIENT_REASONS = _deploy.TRANSIENT_REASONS

#: Reasons a ``deploy-unobservable`` row is **undecided** rather than a decided
#: fact about the app. Two shapes beyond the tooling outages above:
#:
#: * ``no-running-pod`` — the app is down or a rollout is between pods, which is
#:   exactly the state a crashing app has while its fix may well be deployed;
#: * ``workloads-disagree`` — two replicas serving different commits *is* a
#:   rollout in flight; a later read resolves it.
#:
#: ``container-absent`` is deliberately **not** here. Pods are up but none runs
#: the container the registry names, so the registry entry — not a rollout — is
#: what is wrong (``defect_deploy`` says so); no amount of waiting changes that
#: read, and counting it as an outage would make a permanent config bug look
#: like a cluster incident forever.
UNDECIDED_REASONS = TRANSIENT_REASONS | frozenset({
    _deploy.NO_RUNNING_POD,
    _deploy.WORKLOADS_DISAGREE,
})

NO_FIX_PR = "merged-with-no-fix-pr"

# ── the SQL (the module's entire database surface) ───────────────

_COLUMNS = ("defect_id, repo, fix_pr, merged_at, verified_at, detector,"
            " deployed_sha")

_SELECT_ROW_SQL = f"""
    SELECT {_COLUMNS}
      FROM tms_review.escaped_defects
     WHERE defect_id = %s
"""

_SELECT_PENDING_SQL = f"""
    SELECT {_COLUMNS}
      FROM tms_review.escaped_defects
     WHERE merged_at IS NOT NULL AND verified_at IS NULL
     ORDER BY merged_at, defect_id
"""

_WRITE_SQL = """
    UPDATE tms_review.escaped_defects
       SET deployed_sha = %s, verified_at = %s
     WHERE defect_id = %s
       AND verified_at IS NULL
       AND merged_at IS NOT NULL
       AND detector IS NOT NULL
    RETURNING defect_id
"""


# ── the record ───────────────────────────────────────────────────


@dataclass(frozen=True)
class VerifyRecord:
    """What the verifier did for one row — an arm, not a boolean."""

    arm: str
    defect_id: str
    repo: str
    fix_pr: int | None = None
    merge_commit: str | None = None
    deployed_sha: str | None = None
    verified_at: str | None = None
    written: bool = False
    reason: str | None = None
    dry_run: bool = False

    def __post_init__(self):
        if self.arm not in ARMS:
            raise ValueError(f"arm must be one of {list(ARMS)}, "
                             f"got {self.arm!r}")
        object.__setattr__(self, "defect_id", str(self.defect_id))
        if self.fix_pr is not None:
            object.__setattr__(self, "fix_pr", int(self.fix_pr))

    def as_dict(self):
        return {
            "arm": self.arm,
            "defect_id": self.defect_id,
            "repo": self.repo,
            "fix_pr": self.fix_pr,
            "merge_commit": self.merge_commit,
            "deployed_sha": self.deployed_sha,
            "verified_at": self.verified_at,
            "written": self.written,
            "reason": self.reason,
            "dry_run": self.dry_run,
        }

    def __str__(self):
        parts = [self.arm, f"defect={self.defect_id}", self.repo,
                 f"fix_pr={self.fix_pr}"]
        if self.merge_commit:
            parts.append(f"merge_commit={self.merge_commit[:8]}")
        if self.deployed_sha:
            parts.append(f"deployed_sha={self.deployed_sha[:8]}")
        if self.verified_at:
            parts.append(f"verified_at={self.verified_at}")
        if self.reason:
            parts.append(f"reason={self.reason}")
        if self.written:
            parts.append("written")
        if self.dry_run:
            parts.append("(dry run — nothing written)")
        return " ".join(parts)

    @property
    def infra_failure(self):
        """True when the read proved nothing a later read would not.

        Read from the **reason**, not the arm: ``unmapped``, ``moving-tag`` and
        ``container-absent`` are also unobservable and are permanent facts about
        an app, while a gh outage can land on ``merge-unresolved`` or
        ``containment-unproven`` just as easily as on ``deploy-unobservable``.
        Only the reason separates "the tooling or a rollout could not answer"
        (:data:`UNDECIDED_REASONS`) from "this app has no deployment", and an
        outage must be counted wherever it landed.
        """
        return self.reason in UNDECIDED_REASONS


@dataclass(frozen=True)
class VerifyRun:
    """A ``--pending`` sweep: one record per candidate row, plus per-arm counts."""

    records: tuple
    dry_run: bool = False

    def counts(self):
        counts = {arm: 0 for arm in ARMS}
        for record in self.records:
            counts[record.arm] += 1
        return counts

    @property
    def undecided(self):
        return sum(1 for record in self.records if record.arm in UNDECIDED)

    @property
    def failures(self):
        """Rows whose read proved nothing a later read would not (an outage or a
        rollout in flight) — see :data:`UNDECIDED_REASONS`."""
        return sum(1 for record in self.records if record.infra_failure)

    def as_dict(self):
        return {
            "counts": self.counts(),
            "failures": self.failures,
            "records": [record.as_dict() for record in self.records],
            "dry_run": self.dry_run,
        }


# ── helpers ──────────────────────────────────────────────────────


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(value):
    """Timestamps are strings on sqlite and datetimes on postgres."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    return str(value)


def _compare_status(repo, merge_commit, running_sha, runner):
    """``(status, outage)`` — the compare answer, or the reason it is missing.

    ``_merge._gh_json`` collapses a failed call and a payload without a status
    into ``None``, which is right for the merge fact but wrong here: a gh outage
    must be counted as one (``gh-failure``), not reported as a status this
    module does not read (``compare-unproven``).
    """
    argv = ["api", f"repos/{_merge._gh_slug(repo)}/compare/"
                     f"{merge_commit}...{running_sha}"]
    returncode, stdout, _stderr = runner(argv)
    if returncode != 0:
        return None, _deploy.GH_FAILURE
    try:
        payload = json.loads(stdout)
    except (TypeError, ValueError):
        return None, None
    status = payload.get("status") if isinstance(payload, dict) else None
    return status, None


def containment(repo, merge_commit, running_sha, *, runner=None):
    """``(state, reason)`` for the compare API's answer about what is running.

    ``(CONTAINS, status)`` when the running commit contains the merge commit
    (``ahead``/``identical``, or the same sha outright); ``(DOES_NOT_CONTAIN,
    "behind")`` only when the running commit provably **predates** it;
    ``(CONTAINMENT_UNPROVEN, reason)`` for everything else — including
    ``diverged``, which proves non-ancestry but not non-deployment, and
    ``gh-failure``, which proves nothing at all.

    The reason is returned with the decided answers too, so a ``not-deployed``
    row records *which* status proved it and part 3 never has to re-ask gh.
    """
    if merge_commit == running_sha:
        return CONTAINS, "identical"
    status, outage = _compare_status(repo, merge_commit, running_sha,
                                     runner or _merge._run_gh)
    if outage:
        return CONTAINMENT_UNPROVEN, outage
    if status in _merge.CONTAINING_STATUSES:
        return CONTAINS, status
    if status == NOT_CONTAINING_STATUS:
        return DOES_NOT_CONTAIN, status
    if status == DIVERGED_STATUS:
        return CONTAINMENT_UNPROVEN, DIVERGED_STATUS
    return CONTAINMENT_UNPROVEN, COMPARE_UNPROVEN


def _read_row(defect_id):
    with _review_eval._get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_SELECT_ROW_SQL, (defect_id,))
            return cur.fetchone()


def _read_pending():
    with _review_eval._get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_SELECT_PENDING_SQL)
            return cur.fetchall()


def _stamp_verification(defect_id, deployed_sha, verified_at):
    """Write the two columns. True only if this call's UPDATE hit the row."""
    with _review_eval._get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_WRITE_SQL, (deployed_sha, verified_at, defect_id))
            row = cur.fetchone()
        conn.commit()
    return row is not None


def _merge_reason(fact):
    """#168's reason, disambiguated so two different checks do not collide."""
    reason = fact.reason or fact.arm
    if reason == _merge.CONTAINMENT_UNPROVEN:
        return MERGE_CONTAINMENT_UNPROVEN
    return reason


# ── the verification ────────────────────────────────────────────


@dataclass(frozen=True)
class DeployState:
    """The read-only half of verification: does what runs carry the fix?

    ``state`` is :data:`CONTAINS`, :data:`DOES_NOT_CONTAIN`, or one of the
    verifier's absent arms (:data:`DEPLOY_UNOBSERVABLE`,
    :data:`MERGE_UNRESOLVED`, :data:`CONTAINMENT_UNPROVEN`). Nothing is written
    and no row is read — this is the chain both the verifier (which then
    stamps) and the overdue sweep (which then decides whether to escalate) use,
    so the two cannot disagree about what the cluster and GitHub said.
    """

    state: str
    merge_commit: str | None = None
    deployed_sha: str | None = None
    reason: str | None = None

    @property
    def contains(self):
        return self.state == CONTAINS

    @property
    def decided(self):
        """True when a read proved one of the two answers."""
        return self.state in (CONTAINS, DOES_NOT_CONTAIN)


def resolve_deploy_state(repo, fix_pr, *, kubectl=None, gh=None):
    """Resolve whether the running commit carries the merge of ``fix_pr``."""
    gh = gh or _merge._run_gh
    fact = _merge.resolve_merge_fact(repo, fix_pr, runner=gh)
    if fact.arm != _merge.MERGED:
        return DeployState(MERGE_UNRESOLVED, reason=_merge_reason(fact))

    evidence = _deploy.deploy_evidence(
        repo, kubectl=kubectl or _deploy._run_kubectl, gh=gh)
    if not evidence.resolved:
        return DeployState(DEPLOY_UNOBSERVABLE,
                           merge_commit=fact.merge_commit,
                           reason=evidence.reason or evidence.arm)

    deployed_sha = evidence.deployed_sha
    state, reason = containment(repo, fact.merge_commit, deployed_sha,
                                runner=gh)
    return DeployState(state, merge_commit=fact.merge_commit,
                       deployed_sha=deployed_sha, reason=reason)


def _record_for_row(row, *, kubectl, gh, dry_run):
    (defect_id, repo, fix_pr, merged_at, verified_at, detector,
     deployed_sha) = row

    if verified_at is not None:
        # Already verified: no-op, and deliberately no cluster or gh call.
        return VerifyRecord(ALREADY_VERIFIED, defect_id, repo, fix_pr,
                            deployed_sha=_iso(deployed_sha),
                            verified_at=_iso(verified_at), dry_run=dry_run)
    if merged_at is None:
        # The row has not proved a merge, so there is nothing to verify
        # against. #168's writer owns this row.
        return VerifyRecord(NO_MERGE, defect_id, repo, fix_pr, dry_run=dry_run)
    if detector is None:
        # 008: verified_at requires a detector. A row with no re-runnable check
        # cannot be verified by construction — and reading the cluster to reach
        # a write the schema refuses would be work done to produce nothing.
        return VerifyRecord(NO_DETECTOR, defect_id, repo, fix_pr,
                            dry_run=dry_run)
    if fix_pr is None:
        return VerifyRecord(MERGE_UNRESOLVED, defect_id, repo, None,
                            reason=NO_FIX_PR, dry_run=dry_run)

    deployed = resolve_deploy_state(repo, fix_pr, kubectl=kubectl, gh=gh)
    if not deployed.decided:
        # deploy-unobservable / merge-unresolved / containment-unproven: nothing
        # proved either answer. ``diverged`` lands here on purpose — it proves
        # the merge is not an ancestor of what runs, not that the deploy did not
        # happen — so it is recorded with its reason and never escalated.
        return VerifyRecord(deployed.state, defect_id, repo, fix_pr,
                            merge_commit=deployed.merge_commit,
                            deployed_sha=deployed.deployed_sha,
                            reason=deployed.reason, dry_run=dry_run)
    if deployed.state == DOES_NOT_CONTAIN:
        return VerifyRecord(NOT_DEPLOYED, defect_id, repo, fix_pr,
                            merge_commit=deployed.merge_commit,
                            deployed_sha=deployed.deployed_sha,
                            reason=deployed.reason, dry_run=dry_run)

    fact_merge, deployed_sha = deployed.merge_commit, deployed.deployed_sha
    verified_at = _iso(_now())
    if dry_run:
        return VerifyRecord(VERIFIED, defect_id, repo, fix_pr,
                            merge_commit=fact_merge, deployed_sha=deployed_sha,
                            verified_at=verified_at, dry_run=True)
    if not _stamp_verification(defect_id, deployed_sha, verified_at):
        # Lost the race to another writer (or the row moved off `fixed`).
        # Report what the row now holds; never claim a write this call did not
        # make.
        current = _read_row(defect_id)
        if current is None or current[4] is None:
            raise RuntimeError(
                f"verification of defect {defect_id} vanished: the guarded "
                "UPDATE returned no row and verified_at is still NULL")
        return VerifyRecord(ALREADY_VERIFIED, defect_id, current[1],
                            current[2], deployed_sha=_iso(current[6]),
                            verified_at=_iso(current[4]))
    return VerifyRecord(VERIFIED, defect_id, repo, fix_pr,
                        merge_commit=fact_merge, deployed_sha=deployed_sha,
                        verified_at=verified_at, written=True)


def verify_defect(defect_id, *, kubectl=None, gh=None, dry_run=False):
    """Verify one defect against what is running. Returns a :class:`VerifyRecord`."""
    defect_id = str(defect_id).strip()
    if not defect_id:
        raise ValueError("defect_id must be a non-empty string")
    row = _read_row(defect_id)
    if row is None:
        raise ValueError(
            f"no defect {defect_id} in tms_review.escaped_defects")
    return _record_for_row(row, kubectl=kubectl or _deploy._run_kubectl,
                           gh=gh or _merge._run_gh, dry_run=dry_run)


def verify_pending(*, kubectl=None, gh=None, dry_run=False):
    """Verify every row with a merge and no verification yet."""
    kubectl = kubectl or _deploy._run_kubectl
    gh = gh or _merge._run_gh
    records = tuple(
        _record_for_row(row, kubectl=kubectl, gh=gh, dry_run=dry_run)
        for row in _read_pending())
    return VerifyRun(records, dry_run=dry_run)


# ── CLI ──────────────────────────────────────────────────────────


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="tms defect verify",
        description="Verify a merged fix against the commit actually serving "
                    "traffic, and set deployed_sha + verified_at. Writes no "
                    "other column; status stays derived. Arms: "
                    + ", ".join(ARMS) + ".",
        epilog="Exit 0 = every visited row got a decided arm; 1 = an undecided "
               "arm (merge-unresolved / containment-unproven / "
               "compare-unproven) or a read that proved nothing and can change "
               "on a later read (kubectl-failure / gh-failure / "
               "repo-unreadable / no-running-pod / workloads-disagree — an "
               "outage or a rollout in flight must not be success-shaped); "
               "2 = usage, validation or database error. Exit 0 is not "
               "progress: a no-detector row is decided forever, and "
               "container-absent is a registry fact, not a rollout.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("defect_id", nargs="?", default=None,
                        help="defect_id to verify")
    target.add_argument("--pending", action="store_true",
                        help="every row with merged_at set and verified_at NULL")
    parser.add_argument("--dry-run", action="store_true",
                        help="resolve and print the arm; write nothing")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output")
    return parser


def main(argv=None):
    """Entry point for ``tms defect verify``. Returns an exit status."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "verify":
        argv = argv[1:]
    args = _build_parser().parse_args(argv)

    try:
        if args.pending:
            run = verify_pending(dry_run=args.dry_run)
            if args.json:
                print(json.dumps(run.as_dict(), indent=2))
            else:
                for record in run.records:
                    print(record)
                counts = run.counts()
                print("counts " + " ".join(
                    f"{arm}={counts[arm]}" for arm in ARMS))
                if run.failures:
                    print(f"failures={run.failures}")
            return 1 if (run.undecided or run.failures) else 0
        record = verify_defect(str(args.defect_id), dry_run=args.dry_run)
        print(json.dumps(record.as_dict()) if args.json else record)
        return 1 if (record.arm in UNDECIDED or record.infra_failure) else 0
    except Exception as exc:  # noqa: BLE001 — the CLI's edge, by design
        if os.environ.get("TMS_DEBUG"):
            raise
        print(f"tms defect verify: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
