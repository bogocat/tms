"""The merge fact — ``merged_at`` written from the PR's merge event (tms#168).

``tms_review.defects_v`` derives ``fixed`` from ``merged_at IS NOT NULL``, and
until this module nothing in the fleet wrote that column: a defect whose fix
genuinely merged read ``fix-proposed`` forever (ADR-003 Rule 3 — a vocabulary
arm no code path can reach is a schema bug, not a data gap). This is the writer.

The rule
--------
The fact comes from the PR's **merge event** and nowhere else::

    gh pr view <fix_pr> --repo <slug> --json state,mergedAt,mergeCommit
    gh api repos/<slug>                       # default_branch
    gh api repos/<slug>/compare/<merge>...<branch>

A named ``fix_pr`` is never a merge. Neither are the register's
``introducing_*`` columns nor the pre-squash head named in a description: on
the first live row they happen to coincide with the merge (``introducing_pr =
fix_pr = 102``, ``introducing_commit = <PR 102's merge commit>``), which is
exactly why this module's SQL selects a column list that does not contain them.
Containment is checked against ``mergeCommit.oid``, not the PR's fix commit: a
squash-merged PR's head is ``diverged`` from the default branch while its merge
commit is ``ahead`` of it.

Arms — each names the fact the row holds, and none is a status write
--------------------------------------------------------------------
===================  ==========================================================
arm                  fact
===================  ==========================================================
``merged``           wrote ``merged_at`` from an observed, contained merge
``already-recorded`` ``merged_at`` was already set — no-op, no gh call
``unmerged``         ``state=OPEN``; nothing is written
``fix-pr-closed``    ``state=CLOSED`` without merging; deliberately not a merge
``unknown``          gh failure / missing PR / absent merge event / containment
                     unproven. **Silence never reads as merged.**
===================  ==========================================================

Status is derived: ``fix-proposed → fixed`` is a consequence of the evidence
moving, in the existing view. This module touches ``merged_at`` only — never
``verified_at``, ``deployed_sha``, ``regressed_at``, the counters, or status.
Verification of a *deployed* fix is #158; the nightly sweep is #159.

The single write
----------------
::

    UPDATE tms_review.escaped_defects SET merged_at = %s
     WHERE defect_id = %s AND merged_at IS NULL AND fix_pr IS NOT NULL
    RETURNING defect_id

Guarded on ``merged_at IS NULL``, so a second run cannot rewrite a stamp, and
the arm is only ``merged`` when that statement returned a row. The stamp is
GitHub's ``mergedAt`` string verbatim (validated as ISO 8601, not reformatted),
so re-reading a row cannot change it.

CLI: ``tms defect record-merge [<defect-id>|--pending] [--dry-run] [--json]``.
Exit 0 = every visited row got a decided arm; 1 = at least one ``unknown`` (a
gh outage must not be success-shaped); 2 = usage, validation or database error.
"""

import argparse
import datetime
import json
import os
import subprocess
import sys
from dataclasses import dataclass

from tms import review_eval as _review_eval
from tms.wrap_on_terminal import REPO_TO_GH

# ── vocabulary ───────────────────────────────────────────────────

MERGED = "merged"
ALREADY_RECORDED = "already-recorded"
UNMERGED = "unmerged"
FIX_PR_CLOSED = "fix-pr-closed"
UNKNOWN = "unknown"

#: Ordered so every report prints the same table, zeros included. "Nothing
#: happened" must never be ambiguous.
ARMS = (MERGED, ALREADY_RECORDED, UNMERGED, FIX_PR_CLOSED, UNKNOWN)

GH_FAILURE = "gh-failure"
MERGE_EVENT_ABSENT = "merge-event-absent"
CONTAINMENT_UNPROVEN = "containment-unproven"

#: Compare statuses that prove the merge commit is contained in the default
#: branch head. ``behind``/``diverged`` do not, and neither does ``unknown``.
CONTAINING_STATUSES = frozenset({"ahead", "identical"})

# ── the SQL (the module's entire database surface) ───────────────

_SELECT_ROW_SQL = """
    SELECT defect_id, repo, fix_pr, merged_at
      FROM tms_review.escaped_defects
     WHERE defect_id = %s
"""

_SELECT_PENDING_SQL = """
    SELECT defect_id, repo, fix_pr, merged_at
      FROM tms_review.escaped_defects
     WHERE fix_pr IS NOT NULL AND merged_at IS NULL
     ORDER BY discovered_at, defect_id
"""

_WRITE_SQL = """
    UPDATE tms_review.escaped_defects
       SET merged_at = %s
     WHERE defect_id = %s
       AND merged_at IS NULL
       AND fix_pr IS NOT NULL
    RETURNING defect_id
"""

# ── the record ───────────────────────────────────────────────────


@dataclass(frozen=True)
class MergeRecord:
    """What the writer did for one row — an arm, not a boolean."""

    arm: str
    defect_id: str
    repo: str
    fix_pr: int | None
    merged_at: str | None = None
    merge_commit: str | None = None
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
            "merged_at": self.merged_at,
            "merge_commit": self.merge_commit,
            "written": self.written,
            "reason": self.reason,
            "dry_run": self.dry_run,
        }

    def __str__(self):
        parts = [self.arm, f"defect={self.defect_id}", self.repo,
                 f"fix_pr={self.fix_pr}"]
        if self.merged_at:
            parts.append(f"merged_at={self.merged_at}")
        if self.merge_commit:
            parts.append(f"merge_commit={self.merge_commit}")
        if self.reason:
            parts.append(f"reason={self.reason}")
        if self.written:
            parts.append("written")
        if self.dry_run:
            parts.append("(dry run — nothing written)")
        return " ".join(parts)


@dataclass(frozen=True)
class MergeRun:
    """A ``--pending`` sweep: one record per candidate row, plus per-arm counts."""

    records: tuple
    dry_run: bool = False

    def counts(self):
        counts = {arm: 0 for arm in ARMS}
        for record in self.records:
            counts[record.arm] += 1
        return counts

    @property
    def unknown(self):
        return self.counts()[UNKNOWN]

    def as_dict(self):
        return {
            "counts": self.counts(),
            "records": [record.as_dict() for record in self.records],
            "dry_run": self.dry_run,
        }


@dataclass(frozen=True)
class MergeFact:
    """The fact a PR's merge event proves, before anything is written."""

    arm: str
    merged_at: str | None = None
    merge_commit: str | None = None
    reason: str | None = None


# ── the gh boundary (injected in tests) ──────────────────────────


def _run_gh(argv, timeout=30):
    """Run ``gh <argv>``, return ``(returncode, stdout, stderr)``.

    Never raises for a failed call: a non-zero exit is a fact the caller turns
    into the ``unknown`` arm, not an exception a cron has to catch.
    """
    try:
        proc = subprocess.run(["gh", *argv], capture_output=True, text=True,
                              timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def _gh_json(runner, argv):
    """Return the parsed JSON object, or ``None`` on failure/unparseable."""
    returncode, stdout, _stderr = runner(list(argv))
    if returncode != 0:
        return None
    try:
        payload = json.loads(stdout)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _gh_slug(repo):
    """Map the register's repo short name to its ``org/repo`` (rms →
    openrms, subtitleai → subtitlesv2 — a prefix would be wrong)."""
    return REPO_TO_GH.get(repo) or f"bogocat/{repo}"


def _iso_timestamp(value):
    """``mergedAt`` verbatim when it is ISO 8601, else ``None``.

    Verbatim on purpose: GitHub's string is what gets stored, so a re-read is
    byte-identical and a second run cannot rewrite the stamp.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value


def resolve_merge_fact(repo, fix_pr, *, runner=None):
    """Resolve one row's merge fact from the PR's merge event.

    Returns a :class:`MergeFact` whose arm is ``merged``, ``unmerged``,
    ``fix-pr-closed`` or ``unknown``. Reads nothing from the row beyond the
    repo and the named PR: there is no other evidence a merge happened.
    """
    runner = runner or _run_gh
    slug = _gh_slug(repo)

    pr = _gh_json(runner, ["pr", "view", str(int(fix_pr)), "--repo", slug,
                           "--json", "state,mergedAt,mergeCommit"])
    if pr is None:
        return MergeFact(UNKNOWN, reason=GH_FAILURE)

    state = str(pr.get("state") or "").upper()
    if state == "OPEN":
        return MergeFact(UNMERGED)
    if state == "CLOSED":
        return MergeFact(FIX_PR_CLOSED)
    if state != "MERGED":
        return MergeFact(UNKNOWN, reason=MERGE_EVENT_ABSENT)

    merged_at = _iso_timestamp(pr.get("mergedAt"))
    commit = pr.get("mergeCommit")
    merge_commit = commit.get("oid") if isinstance(commit, dict) else None
    if merged_at is None or not merge_commit:
        return MergeFact(UNKNOWN, reason=MERGE_EVENT_ABSENT)

    repo_info = _gh_json(runner, ["api", f"repos/{slug}"])
    default_branch = (repo_info or {}).get("default_branch")
    if not default_branch:
        return MergeFact(UNKNOWN, reason=GH_FAILURE)

    compared = _gh_json(
        runner, ["api", f"repos/{slug}/compare/{merge_commit}...{default_branch}"])
    if (compared or {}).get("status") not in CONTAINING_STATUSES:
        return MergeFact(UNKNOWN, reason=CONTAINMENT_UNPROVEN)

    return MergeFact(MERGED, merged_at=merged_at, merge_commit=merge_commit)


# ── persistence ──────────────────────────────────────────────────


def _iso(value):
    """Timestamps are strings on sqlite and datetimes on postgres."""
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    return str(value)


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


def _stamp_merge(defect_id, merged_at):
    """Write the one column. True only if this call's UPDATE hit the row."""
    with _review_eval._get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_WRITE_SQL, (merged_at, defect_id))
            row = cur.fetchone()
        conn.commit()
    return row is not None


def _record_for_row(row, *, runner, dry_run):
    defect_id, repo, fix_pr, merged_at = row

    if merged_at is not None:
        # Already recorded: a no-op, and deliberately no gh call.
        return MergeRecord(ALREADY_RECORDED, defect_id, repo, fix_pr,
                           merged_at=_iso(merged_at), dry_run=dry_run)
    if fix_pr is None:
        raise ValueError(
            f"defect {defect_id} has no fix_pr — there is no PR whose merge "
            "event could be resolved. An unobserved merge is never guessed.")

    fact = resolve_merge_fact(repo, fix_pr, runner=runner)
    if fact.arm != MERGED:
        return MergeRecord(fact.arm, defect_id, repo, fix_pr,
                           reason=fact.reason, dry_run=dry_run)
    if dry_run:
        return MergeRecord(MERGED, defect_id, repo, fix_pr,
                           merged_at=fact.merged_at,
                           merge_commit=fact.merge_commit, dry_run=True)
    if not _stamp_merge(defect_id, fact.merged_at):
        # Lost the race to another writer. Report what the row now holds;
        # never claim this call wrote a stamp it did not.
        current = _read_row(defect_id)
        if current is None or current[3] is None:
            raise RuntimeError(
                f"merge stamp for defect {defect_id} vanished: the guarded "
                "UPDATE returned no row and merged_at is still NULL")
        return MergeRecord(ALREADY_RECORDED, defect_id, current[1], current[2],
                           merged_at=_iso(current[3]),
                           merge_commit=fact.merge_commit)
    return MergeRecord(MERGED, defect_id, repo, fix_pr, merged_at=fact.merged_at,
                       merge_commit=fact.merge_commit, written=True)


def record_merge(defect_id, *, runner=None, dry_run=False):
    """Record the merge fact for one defect. Returns a :class:`MergeRecord`.

    Raises ``ValueError`` when the id names no row, or a row with no
    ``fix_pr``: there is nothing to resolve, and this writer never invents one.
    """
    defect_id = str(defect_id).strip()
    if not defect_id:
        raise ValueError("defect_id must be a non-empty string")
    row = _read_row(defect_id)
    if row is None:
        raise ValueError(
            f"no defect {defect_id} in tms_review.escaped_defects")
    return _record_for_row(row, runner=runner, dry_run=dry_run)


def record_pending(*, runner=None, dry_run=False):
    """Resolve every row with a named fix PR and no recorded merge."""
    records = tuple(
        _record_for_row(row, runner=runner or _run_gh, dry_run=dry_run)
        for row in _read_pending())
    return MergeRun(records, dry_run=dry_run)


# ── CLI ──────────────────────────────────────────────────────────


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="tms defect record-merge",
        description="Record merged_at from a fix PR's observed merge event. "
                    "Never infers a merge from fix_pr, and writes no other "
                    "column. Arms: " + ", ".join(ARMS) + ".",
        epilog="Exit 0 = every visited row got a decided arm; 1 = at least one "
               "`unknown` (gh failure, missing PR, unproven containment — "
               "nothing written); 2 = usage, validation or database error.",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("defect_id", nargs="?", default=None,
                        help="defect_id to record the merge fact for")
    target.add_argument("--pending", action="store_true",
                        help="every row with fix_pr set and merged_at NULL")
    parser.add_argument("--dry-run", action="store_true",
                        help="resolve and print the arm; write nothing")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output")
    return parser


def _print_run(run, *, as_json):
    if as_json:
        print(json.dumps(run.as_dict(), indent=2))
        return
    for record in run.records:
        print(record)
    counts = run.counts()
    print("counts " + " ".join(f"{arm}={counts[arm]}" for arm in ARMS))


def main(argv=None):
    """Entry point for ``tms defect record-merge``. Returns an exit status."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "record-merge":
        argv = argv[1:]
    args = _build_parser().parse_args(argv)

    try:
        if args.pending:
            run = record_pending(dry_run=args.dry_run)
            _print_run(run, as_json=args.json)
            return 1 if run.unknown else 0
        record = record_merge(str(args.defect_id), dry_run=args.dry_run)
        print(json.dumps(record.as_dict()) if args.json else record)
        return 1 if record.arm == UNKNOWN else 0
    except Exception as exc:  # noqa: BLE001 — the CLI's edge, by design
        if os.environ.get("TMS_DEBUG"):
            raise
        print(f"tms defect record-merge: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
