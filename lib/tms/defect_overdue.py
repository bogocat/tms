"""Bounded wait — a merged fix that never arrives is itself a defect (tms#158 part 3).

A verification (#158 part 2) is a positive fact: the running commit contains the
merge. Its absence is *not* a fact — ArgoCD Image Updater legitimately takes a
few minutes, and a stalled updater looks exactly like a slow one from inside a
single read. So this module waits a documented window, then acts on the one arm
that is a positive statement of absence: the running commit provably
**predates** the merge commit (``compare`` says ``behind``). ``diverged`` is
*not* that arm — it proves non-ancestry only, so it stays
``containment-unproven`` and escalates nothing.

Why the window is a week
------------------------
``DEFAULT_WINDOW_DAYS = 7``. The legitimate path is ~3 minutes (image push →
Image Updater → rollout), so anything under a day is noise; a stalled updater or
a failed ``Build-and-Push`` should still be caught inside a sprint, so a
fortnight would be too slow. Seven days gives a week of retries and one weekly
sweep's worth of slack. It is a CLI flag (``--window-days``), because the right
number depends on how often this runs, not on this module.

Arms — three outcomes, plus the two outage arms shared with the verifier
-----------------------------------------------------------------------
======================  =====================================================
arm                     fact / action
======================  =====================================================
``within-window``       merged less than N days ago — nothing to decide yet
                        (no cluster read: the clock already answered)
``not-deployed``        past the window and the running commit provably
                        predates the merge (``reason=behind``) → file a follow-up
``deploy-unobservable`` past the window but the cluster proved nothing
                        (unmapped app, moving tag) → no follow-up: an unreadable
                        deployment is not a failed one. ``reason``
                        ``kubectl-failure``/``gh-failure``/``repo-unreadable`` is
                        an **outage**, and ``no-running-pod``/``workloads-disagree``
                        is a rollout in flight or a crashing app; those exit 1
                        (``defect_verify.UNDECIDED_REASONS``). ``container-absent``
                        and the rest of the permanent reasons stay non-failures
``deploy-observed``     what runs does contain the merge, but the row carries no
                        stamp. The sweep does nothing about it — the stamp is
                        the verifier's write, not this module's — and reports it
                        so a stalled *verifier* cannot hide here. It converges
                        only when ``tms defect verify`` runs
``merge-unresolved``    the merge event cannot be re-read → undecided
``containment-unproven`` the compare API decided neither way → undecided
======================  =====================================================

Dedupe is on GitHub, not in the register
----------------------------------------

The sweep watches only rows that **can** be verified: ``merged_at`` set,
``verified_at`` NULL, and a ``detector``. A detector-less row is permanently
unverifiable (008), so sweeping it would print the same "unstamped" line every
run forever — it belongs to #159's detector work, not to this escalator.
AC4 of #158 says the verification path may write nothing but ``deployed_sha`` /
``verified_at``, so this sweep writes **no** database column at all — not even a
"follow-up filed" marker. Instead the follow-up is filed in the app's own repo
with the defect id in its title, and a second run finds it by listing the repo's
issues and matching the id in the title **or the body** — the generated title
carries a time-stamped age, so an operator who tidies it would otherwise re-arm
escalation and get a duplicate per sweep. A follow-up that cannot be found is a
duplicate waiting to happen, so the search is a plain ``issue list`` rather than
a full-text query whose index we do not control.

The dedupe read has **three** outcomes, not two: found, proven absent, and
*could not check* (gh failed, the list was unparseable, or the scan came back
full and so cannot prove absence). "Could not check" is
``action=dedupe-unchecked`` — exit 1 and **nothing is filed**, because a daily
sweep that treats an outage as "no existing issue" duplicates every overdue row
while reporting success.

The scan asks for the repo's most recent 1000 issues (home-portal carried 210 and
distillery 593 when this was written). A scan that returns the full limit is
*could not check* for the same reason: a truncated list can prove "found", never
"absent".

``--state all`` is deliberate, and it is the final-close contract: once an
operator closes a follow-up, escalation for that row ends. Reopening the issue
(or filing one by hand) resumes it. The sweep does not reopen, comment on or
re-notify — that is a notification subsystem, which #158 rules out.

The issue names the app and both shas: what merged (the expected commit), what is
running, how long ago the merge landed, and the register row. Filing is
``gh issue create --repo <app> --title/--body`` — argv, not a shell, so the body
cannot be command-substituted.

CLI: ``tms defect overdue [--window-days N] [--dry-run] [--json]``.
Exit 0 = every visited row got a decided arm; 1 = an undecided arm, a failed
filing, an unchecked dedupe, or a read that proved nothing and can change on a
later read (``kubectl-failure`` / ``gh-failure`` / ``repo-unreadable`` /
``no-running-pod`` / ``workloads-disagree`` — an outage or a rollout in flight
must not be success-shaped); 2 = usage, validation or DB error.
"""

import argparse
import datetime
import json
import os
import sys
from dataclasses import dataclass

from tms import defect_deploy as _deploy
from tms import defect_merge as _merge
from tms import defect_verify as _verify
from tms import review_eval as _review_eval

# ── vocabulary ───────────────────────────────────────────────────

WITHIN_WINDOW = "within-window"
NOT_DEPLOYED = _verify.NOT_DEPLOYED
DEPLOY_UNOBSERVABLE = _verify.DEPLOY_UNOBSERVABLE
DEPLOY_OBSERVED = "deploy-observed"
MERGE_UNRESOLVED = _verify.MERGE_UNRESOLVED
CONTAINMENT_UNPROVEN = _verify.CONTAINMENT_UNPROVEN

#: Ordered so every report prints the same table, zeros included.
ARMS = (WITHIN_WINDOW, NOT_DEPLOYED, DEPLOY_UNOBSERVABLE, DEPLOY_OBSERVED,
        MERGE_UNRESOLVED, CONTAINMENT_UNPROVEN)

#: Arms that mean "this run could not decide" — exit status 1.
UNDECIDED = frozenset({MERGE_UNRESOLVED, CONTAINMENT_UNPROVEN})

#: What happened to the follow-up. ``overdue`` with ``action=none`` is not a
#: thing: the arm exists because something was to be done about it.
NONE = "none"
FILED = "filed"
ALREADY_FILED = "already-filed"
WOULD_FILE = "would-file"
FAILED = "failed"
#: The dedupe read could not answer (gh outage, unparseable list, truncated
#: scan). Nothing was filed — filing here would duplicate every overdue row for
#: as long as the outage lasts, and report it as success.
DEDUPE_UNCHECKED = "dedupe-unchecked"

ACTIONS = (NONE, FILED, ALREADY_FILED, WOULD_FILE, FAILED, DEDUPE_UNCHECKED)

#: Outcomes of the follow-up dedupe read. Three, not two: "no existing issue"
#: and "I could not look" are different facts (ADR-003).
FOUND = "found"
ABSENT = "absent"
COULD_NOT_CHECK = "could-not-check"

#: Reasons a dedupe read could not answer. Printed so an operator can tell an
#: outage from a repo that has outgrown the scan.
GH_FAILURE = "gh-failure"
GH_UNPARSEABLE = "gh-unparseable"
SCAN_TRUNCATED = "scan-truncated"

#: Read failures that mean "the tooling or a rollout could not answer", as
#: opposed to a fact about an app (unmapped, moving tag). Those exit 1; these
#: facts do not. The set is the verifier's, aliased rather than restated: a sweep
#: and a verify run must agree that a pod mid-rollout proved nothing, and a
#: second copy of the list is how the two drift apart.
UNDECIDED_REASONS = _verify.UNDECIDED_REASONS

#: A week. See the module docstring for why, and pass ``--window-days`` to
#: override it — the right number depends on the sweep's cadence.
DEFAULT_WINDOW_DAYS = 7

#: How many issues of the app repo to scan for an existing follow-up.
#: Measured: home-portal carried 210 and distillery 593 open+closed issues when
#: this was written, so 200 was already below the real answer — a follow-up that
#: fell off the list would be filed again every run. 1000 is one request for
#: every app repo in the fleet; a scan that returns exactly this many is treated
#: as truncated (see find_follow_up), so the bound fails closed rather than
#: silently duplicating.
_FOLLOW_UP_SCAN_LIMIT = 1000

NO_FIX_PR = "merged-with-no-fix-pr"

_SELECT_PENDING_SQL = """
    SELECT defect_id, repo, fix_pr, merged_at, verified_at, detector
      FROM tms_review.escaped_defects
     WHERE merged_at IS NOT NULL
       AND verified_at IS NULL
       AND detector IS NOT NULL
     ORDER BY merged_at, defect_id
"""


# ── the record ───────────────────────────────────────────────────


@dataclass(frozen=True)
class OverdueRecord:
    """One merged-but-unverified row, and what the sweep did about it."""

    arm: str
    defect_id: str
    repo: str
    fix_pr: int | None = None
    merge_commit: str | None = None
    deployed_sha: str | None = None
    age_days: int | None = None
    action: str = NONE
    issue_number: int | None = None
    issue_url: str | None = None
    reason: str | None = None
    dry_run: bool = False

    def __post_init__(self):
        if self.arm not in ARMS:
            raise ValueError(f"arm must be one of {list(ARMS)}, "
                             f"got {self.arm!r}")
        if self.action not in ACTIONS:
            raise ValueError(f"action must be one of {list(ACTIONS)}, "
                             f"got {self.action!r}")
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
            "age_days": self.age_days,
            "action": self.action,
            "issue_number": self.issue_number,
            "issue_url": self.issue_url,
            "reason": self.reason,
            "dry_run": self.dry_run,
        }

    def __str__(self):
        parts = [self.arm, f"defect={self.defect_id}", self.repo,
                 f"fix_pr={self.fix_pr}"]
        if self.age_days is not None:
            parts.append(f"age={self.age_days}d")
        if self.merge_commit:
            parts.append(f"expected_sha={self.merge_commit[:8]}")
        if self.deployed_sha:
            parts.append(f"running_sha={self.deployed_sha[:8]}")
        if self.reason:
            parts.append(f"reason={self.reason}")
        parts.append(f"action={self.action}")
        if self.issue_number:
            parts.append(f"issue=#{self.issue_number}")
        if self.dry_run:
            parts.append("(dry run — nothing filed)")
        return " ".join(parts)

    @property
    def infra_failure(self):
        """True when the read proved nothing a later read would not.

        Separate from :attr:`OverdueRun.undecided` because the arm is the same
        ``deploy-unobservable`` for a permanent absence (distillery has no
        deployment) as for an outage — only the reason separates them, and only
        an outage or a rollout in flight may exit non-zero.
        :data:`UNDECIDED_REASONS` is the verifier's set, so a no-running-pod or
        split-replica read cannot be a pass here while it is a failure there.
        """
        return (self.arm == DEPLOY_UNOBSERVABLE
                and self.reason in UNDECIDED_REASONS)


@dataclass(frozen=True)
class OverdueRun:
    """A sweep: one record per candidate row, plus per-arm and per-action counts."""

    records: tuple
    window_days: int = DEFAULT_WINDOW_DAYS
    dry_run: bool = False

    def counts(self):
        counts = {arm: 0 for arm in ARMS}
        for record in self.records:
            counts[record.arm] += 1
        return counts

    def action_counts(self):
        counts = {action: 0 for action in ACTIONS}
        for record in self.records:
            counts[record.action] += 1
        return counts

    @property
    def undecided(self):
        """Rows this run could not settle: no arm decided them, or no filing."""
        return (sum(1 for r in self.records if r.arm in UNDECIDED)
                + sum(1 for r in self.records
                      if r.action in (FAILED, DEDUPE_UNCHECKED)))

    @property
    def failures(self):
        """Rows whose *read* failed for a transient reason (kubectl/gh outage).

        Separate from :attr:`undecided` because the arm is the same
        ``deploy-unobservable`` for a permanent absence (distillery has no
        deployment) as for an outage — only the reason separates them, and only
        an outage may exit non-zero.
        """
        return sum(1 for r in self.records if r.infra_failure)

    def as_dict(self):
        return {
            "window_days": self.window_days,
            "counts": self.counts(),
            "actions": self.action_counts(),
            "failures": self.failures,
            "undecided": self.undecided,
            "records": [record.as_dict() for record in self.records],
            "dry_run": self.dry_run,
        }


# ── helpers ──────────────────────────────────────────────────────


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _as_datetime(value):
    """``merged_at`` is a datetime on postgres and a string on sqlite."""
    if isinstance(value, datetime.datetime):
        moment = value
    else:
        moment = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment


def age_days(merged_at, *, now=None):
    """Whole days the merge fact has been sitting unverified (truncating)."""
    return max(0, ((now or _now()) - _as_datetime(merged_at)).days)


def follow_up_title(repo, defect_id, merge_commit, deployed_sha, age):
    """Names the app, the expected sha, and the row (which is also the dedupe key)."""
    expected = (merge_commit or "?")[:8]
    running = (deployed_sha or "?")[:8]
    return (f"deploy overdue: {repo} serves {running}, fix {expected} "
            f"merged {age}d ago (defect {defect_id})")


def follow_up_body(repo, defect_id, merge_commit, deployed_sha, age,
                   window_days):
    """The filing body: what merged, what runs, and what to check."""
    return "\n".join([
        f"The fix for defect {defect_id} merged {age} days ago, and the commit "
        f"serving {repo} does not contain it.",
        "",
        f"- expected (merged) commit: {merge_commit}",
        f"- running commit: {deployed_sha}",
        f"- window before this fires: {window_days} days",
        f"- register row: tms_review.defects_v where defect_id = '{defect_id}'",
        "",
        "A green PR is not a deploy. Check that the Build-and-Push job "
        "succeeded and that a new pod actually rolled (ArgoCD Image Updater can "
        "stall after the manifest moves), then run:",
        "",
        f"    tms defect verify {defect_id}",
        "",
        "Close this issue once the running commit contains the fix and the row "
        "reads verified. Filed automatically by tms defect overdue.",
    ])


def _gh_slug(repo):
    return _merge._gh_slug(repo)


def find_follow_up(repo, defect_id, *, runner=None):
    """``(state, issue, reason)`` — found / proven absent / could not check.

    Matched on the defect id in the issue **title or body**, by listing the
    repo's issues: a follow-up that cannot be found is a duplicate waiting to
    happen, so this does not depend on a full-text index we do not control. The
    body is matched as well as the title because the generated title carries a
    time-stamped age — an operator tidying it (the obvious edit) would otherwise
    silently re-arm escalation and earn a duplicate issue per sweep.

    The list endpoint returns a JSON **array**, which is why this parses the
    runner's stdout directly instead of going through
    ``defect_merge._gh_json`` (that helper is for the object endpoints).

    A non-zero exit, an unparseable payload, or a scan that came back full are
    all **could not check**: none of them proves there is no follow-up, and only
    a proof of absence may file a new issue.
    """
    returncode, stdout, _stderr = (runner or _merge._run_gh)([
        "issue", "list", "--repo", _gh_slug(repo), "--state", "all",
        "--limit", str(_FOLLOW_UP_SCAN_LIMIT), "--json",
        "number,title,body,url"])
    if returncode != 0:
        return COULD_NOT_CHECK, None, GH_FAILURE
    try:
        issues = json.loads(stdout)
    except (TypeError, ValueError):
        return COULD_NOT_CHECK, None, GH_UNPARSEABLE
    if not isinstance(issues, list):
        return COULD_NOT_CHECK, None, GH_UNPARSEABLE
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        if (defect_id in str(issue.get("title"))
                or defect_id in str(issue.get("body"))):
            return FOUND, issue, None
    if len(issues) >= _FOLLOW_UP_SCAN_LIMIT:
        # A full page can prove "found", never "absent".
        return COULD_NOT_CHECK, None, SCAN_TRUNCATED
    return ABSENT, None, None


def file_follow_up(repo, title, body, *, runner=None):
    """``(number, url, filed)`` for the filed issue, or ``(None, None, False)``.

    ``filed`` is the fact: a gh failure or an empty response means nothing was
    created (``action=failed``, exit 1 — silence from the filer must not look
    like "nothing was overdue"). A created issue whose URL has no numeric tail
    is still a created issue: it is reported with its URL and no number, because
    calling it a failure would file a duplicate on the next run.
    """
    returncode, stdout, _stderr = (runner or _merge._run_gh)(
        ["issue", "create", "--repo", _gh_slug(repo), "--title", title,
         "--body", body])
    url = stdout.strip().splitlines()[-1].strip() if stdout.strip() else ""
    if returncode != 0 or not url:
        return None, None, False
    tail = url.rsplit("/", 1)[-1]
    return (int(tail) if tail.isdigit() else None), url, True


# ── the sweep ────────────────────────────────────────────────────


def _record_for_row(row, *, window_days, kubectl, gh, dry_run, now):
    defect_id, repo, fix_pr, merged_at, verified_at, detector = row
    age = age_days(merged_at, now=now)

    if age < window_days:
        # The clock answered; no cluster or gh read is needed to know that a
        # deploy two hours old is not late.
        return OverdueRecord(WITHIN_WINDOW, defect_id, repo, fix_pr,
                             age_days=age, dry_run=dry_run)
    if fix_pr is None:
        return OverdueRecord(MERGE_UNRESOLVED, defect_id, repo, None,
                             age_days=age, reason=NO_FIX_PR, dry_run=dry_run)

    state = _verify.resolve_deploy_state(repo, fix_pr, kubectl=kubectl, gh=gh)
    if state.state == _verify.CONTAINS:
        return OverdueRecord(DEPLOY_OBSERVED, defect_id, repo, fix_pr,
                             merge_commit=state.merge_commit,
                             deployed_sha=state.deployed_sha, age_days=age,
                             reason="unstamped", dry_run=dry_run)
    if state.state != _verify.DOES_NOT_CONTAIN:
        # deploy-unobservable / merge-unresolved / containment-unproven: the
        # read proved nothing, so there is nothing to escalate.
        return OverdueRecord(state.state, defect_id, repo, fix_pr,
                             merge_commit=state.merge_commit,
                             deployed_sha=state.deployed_sha, age_days=age,
                             reason=state.reason, dry_run=dry_run)

    title = follow_up_title(repo, defect_id, state.merge_commit,
                            state.deployed_sha, age)
    found, existing, dedupe_reason = find_follow_up(repo, defect_id, runner=gh)
    if found == FOUND:
        return OverdueRecord(NOT_DEPLOYED, defect_id, repo, fix_pr,
                             merge_commit=state.merge_commit,
                             deployed_sha=state.deployed_sha, age_days=age,
                             action=ALREADY_FILED,
                             issue_number=(existing or {}).get("number"),
                             issue_url=(existing or {}).get("url"),
                             reason=state.reason, dry_run=dry_run)
    if found == COULD_NOT_CHECK:
        # Not "no follow-up": nothing may be filed from a read that failed.
        return OverdueRecord(NOT_DEPLOYED, defect_id, repo, fix_pr,
                             merge_commit=state.merge_commit,
                             deployed_sha=state.deployed_sha, age_days=age,
                             action=DEDUPE_UNCHECKED, reason=dedupe_reason,
                             dry_run=dry_run)
    if dry_run:
        return OverdueRecord(NOT_DEPLOYED, defect_id, repo, fix_pr,
                             merge_commit=state.merge_commit,
                             deployed_sha=state.deployed_sha, age_days=age,
                             action=WOULD_FILE, reason=state.reason,
                             dry_run=True)

    body = follow_up_body(repo, defect_id, state.merge_commit,
                          state.deployed_sha, age, window_days)
    number, url, filed = file_follow_up(repo, title, body, runner=gh)
    return OverdueRecord(
        NOT_DEPLOYED, defect_id, repo, fix_pr,
        merge_commit=state.merge_commit, deployed_sha=state.deployed_sha,
        age_days=age, action=FILED if filed else FAILED,
        issue_number=number, issue_url=url, reason=state.reason)


def sweep(*, window_days=DEFAULT_WINDOW_DAYS, kubectl=None, gh=None,
          dry_run=False, now=None):
    """Sweep every merged-but-unverified row. Returns an :class:`OverdueRun`."""
    if not isinstance(window_days, int) or window_days < 0:
        raise ValueError(f"window_days must be a non-negative int, "
                         f"got {window_days!r}")
    now = now or _now()
    kubectl = kubectl or _deploy._run_kubectl
    gh = gh or _merge._run_gh

    with _review_eval._get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_SELECT_PENDING_SQL)
            rows = cur.fetchall()

    records = tuple(
        _record_for_row(row, window_days=window_days, kubectl=kubectl, gh=gh,
                        dry_run=dry_run, now=now)
        for row in rows)
    return OverdueRun(records, window_days=window_days, dry_run=dry_run)


# ── CLI ──────────────────────────────────────────────────────────


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="tms defect overdue",
        description="File a follow-up for a merged fix that is still not the "
                    "commit serving traffic after a bounded wait. Writes no "
                    "database column; the follow-up is the record.",
        epilog="Exit 0 = every visited row got a decided arm; 1 = an undecided "
               "arm, a failed filing, an unchecked dedupe, or a read that "
               "proved nothing and can change on a later read (kubectl-failure "
               "/ gh-failure / repo-unreadable / no-running-pod / "
               "workloads-disagree — an outage or a rollout in flight must "
               "not be success-shaped); 2 = usage, validation or database "
               "error. "
               f"Default window: {DEFAULT_WINDOW_DAYS} days.",
    )
    parser.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS,
                        help=f"days a fix may sit merged-but-unverified before "
                             f"a follow-up fires (default: "
                             f"{DEFAULT_WINDOW_DAYS})")
    parser.add_argument("--dry-run", action="store_true",
                        help="resolve and print the arms; file nothing")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output")
    return parser


def main(argv=None):
    """Entry point for ``tms defect overdue``. Returns an exit status."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "overdue":
        argv = argv[1:]
    args = _build_parser().parse_args(argv)

    try:
        run = sweep(window_days=args.window_days, dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 — the CLI's edge, by design
        if os.environ.get("TMS_DEBUG"):
            raise
        print(f"tms defect overdue: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(run.as_dict(), indent=2))
    else:
        for record in run.records:
            print(record)
        counts, actions = run.counts(), run.action_counts()
        print("counts " + " ".join(f"{arm}={counts[arm]}" for arm in ARMS))
        print("actions " + " ".join(
            f"{action}={actions[action]}" for action in ACTIONS))
        if run.failures:
            print(f"failures={run.failures}")
    return 1 if (run.undecided or run.failures) else 0


if __name__ == "__main__":
    sys.exit(main())
