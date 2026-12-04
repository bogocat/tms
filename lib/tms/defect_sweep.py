"""The nightly regression sweep (tms#159 part 3) — re-test what was verified.

`verified_at` is otherwise a permanent claim: the fix was running on the day it
was verified and the register can never say otherwise. This sweep re-runs the
`detector` named on each verified, not-yet-regressed defect and, when the check
fires again, stamps `regressed_at` so `defects_v` derives `status = regressed` —
which is what "reopening a defect" means here. No GitHub issue is reopened or
commented on: the register's own status is the reopening, and a notification
subsystem is #158's explicit non-goal.

The candidate set
-----------------

::

    detector IS NOT NULL AND verified_at IS NOT NULL AND regressed_at IS NULL

`detector` is required because there is nothing to re-run without one;
`verified_at` is required because a bug that was never verified cannot *re*-gress
(there is no passing check to falsify — those rows belong to the verifier); and
`regressed_at` is excluded because a currently-regressed row is already counted
once, so re-checking it nightly would bump the counter every night.

Six arms, each naming a fact
----------------------------

==========================  ==============================================
arm                         fact / write
==========================  ==============================================
``regressed``               the detector fired again → sets
                            ``regressed_at``, bumps ``regression_count``
``clear``                   the detector ran and the condition is gone →
                            nothing written; this is the checked-and-clear
                            report that must not be silent
``broken``                  the check could not answer (crash, timeout,
                            signal, unspawnable) → files a defect **against
                            the detector**; the defect is untouched
``unregistered``            the row names a detector nobody declared, or a
                            fingerprint that cannot name one → nothing is
                            run and nothing is written
``skipped-no-detector``     ``detector IS NULL`` → not a sweep candidate
``skipped-unverified``      a detector exists but ``verified_at IS NULL`` →
                            the verifier's row, not this sweep's
==========================  ==============================================

Zero rows in a column is not the same as a decision, so every arm is printed
every run, zeros included. ``checked`` counts the rows whose detector was
actually invoked (``regressed + clear + broken``); a run whose candidates are
all ``unregistered`` reports ``checked=0`` rather than looking like a pass.

Why skipping is loud (the point of the issue)
---------------------------------------------
Silence would read as "nothing regressed" when it means "nothing was checked" —
the `unsupported-assertion` shape this whole track exists to kill. The two skip
counts are therefore reported unconditionally, with the reason, and
``skipped-no-detector`` counts **every** detector-less row in the register (not
just merged ones): 008 already makes ``verified_at`` + no detector impossible, so
the rows that can never be re-checked are exactly the detector-less ones, and a
producer that omits its detector silently removes the row from the register's
coverage. Counting only the merged subset would hide the newest holes.

The one write, and the write it is not
--------------------------------------
::

    UPDATE tms_review.escaped_defects
       SET regressed_at = %s, regression_count = regression_count + 1
     WHERE defect_id = %s
       AND detector IS NOT NULL
       AND verified_at IS NOT NULL
       AND verified_at = %s          -- the value this run read
       AND merged_at IS NOT NULL
       AND regressed_at IS NULL
    RETURNING defect_id

Guarded on every fact the write depends on, so no 008 CHECK can fire from this
writer, and two concurrent sweeps cannot double-count one regression — the
second one's guarded UPDATE returns no row and the record says so
(``written=False``) instead of claiming a stamp it did not make.

The ``verified_at = %s`` guard is not belt-and-braces: without it the statement
would only prove that *some* verification exists. A re-fix verified between the
candidate read and the write would leave the stale candidate able to stamp a
regression over a fresher fact. Pinning the value that was read makes the write
conditional on the row being the one this sweep decided about, which is what
"guarded on the facts the write depends on" has to mean to be true.

Deliberately **not** ``defects.record_defect()``: that is *intake*'s contract,
and its verified-row arm bumps ``recurrence_count`` as well (a fresh sighting of
a known bug). A regression is not a recurrence — separate columns, separate
meanings (the issue's AC1) — so the sweep writes only the two regression columns.
``regression_count`` moves at detection, which is what migration 010 pins: the
re-fix writer clears ``regressed_at`` later and must not touch the counter, so
one regression is counted once.

A broken detector is filed, not absorbed
----------------------------------------
The filing goes through intake with ``detector=None`` (nothing can re-run a
broken check — including itself) and an explicit ``manual:<sha256>`` fingerprint
keyed on **the detector id only**, so the second night's filing is a
``recurred`` on the same row rather than a duplicate. ``defect_class='logic'``:
this is a broken check contract in the repo that owns the detector
(``Detector.owner_repo``), not an observed silent success in an app.

**One broken detector is one sighting per run.** N verified defects normally
share a detector (pipeline-health owns 94 rows), and each candidate is still
*invoked* — a broken result for one row may not be reused to claim another row
was checked. But the detector is one broken tool, so the filing is memoised by
detector id within the run: three broken candidates produce one
``inserted``/``recurred``, not ``recurrence_count = 3``. Night over night that
reads as what it is — the check is *still* broken — because intake bumps the row
once per run.

The filed description is written at first sight and never rewritten (intake's
rule: the row records what was found, and when). ``last_seen_at`` is what
carries freshness, so a detector that failed differently three nights running
keeps its original wording and a current sighting stamp — read ``last_seen_at``
for "still broken", not the description text.

Exit status
-----------
`0` = every candidate got a decided arm. A **found regression is success** (the
sweep did its job; the finding is the output, the same way intake's ``recurred``
is a successful intake). `1` = a broken or unregistered candidate, or a filing
that failed — an incomplete sweep must not be success-shaped. `2` = usage,
validation or database error.

CLI: ``tms defect sweep [--dry-run] [--json]``.
"""

import argparse
import datetime
import hashlib
import json
import os
import sys
from dataclasses import dataclass

from tms import detectors as _detectors
from tms import review_eval as _review_eval
from tms.defects import RECURRED, record_defect

# ── vocabulary ───────────────────────────────────────────────────

REGRESSED = "regressed"
CLEAR = "clear"
BROKEN = "broken"
UNREGISTERED = "unregistered"
SKIPPED_NO_DETECTOR = "skipped-no-detector"
SKIPPED_UNVERIFIED = "skipped-unverified"

#: Ordered so every report prints the same table, zeros included.
ARMS = (REGRESSED, CLEAR, BROKEN, UNREGISTERED, SKIPPED_NO_DETECTOR,
        SKIPPED_UNVERIFIED)

#: Arms meaning "the detector was actually invoked" — the numerator of
#: ``checked``. ``broken`` is included: the check ran, it just could not answer.
INVOKED = frozenset({REGRESSED, CLEAR, BROKEN})

#: Arms that make the run incomplete. Deliberately **not** ``regressed``: finding
#: a regression is the sweep working, and conflating "it worked" with "it broke"
#: is how a broken sweep hides.
INCOMPLETE = frozenset({BROKEN, UNREGISTERED})

#: Why a candidate could not be run. Printed (and, for ``broken``, filed).
NO_DECLARATION = "no-declaration"
FINGERPRINT_UNNAMED = "fingerprint-unnamed"

#: The defect class a broken detector is filed under: a broken check contract.
#: Not ``silent-failure`` — that class is for observed app/pipeline defects, and
#: this is a bug in the tool that observes.
BROKEN_CLASS = "logic"

#: How much of a check's stderr the filed description carries. A traceback's
#: first lines name the failure; 500 characters keeps the row readable in a
#: table while still being evidence rather than "it broke".
_STDERR_LIMIT = 500

_CANDIDATE_COLUMNS = "defect_id, repo, fingerprint, detector, verified_at"

_SELECT_CANDIDATES_SQL = f"""
    SELECT {_CANDIDATE_COLUMNS}
      FROM tms_review.escaped_defects
     WHERE detector IS NOT NULL
       AND verified_at IS NOT NULL
       AND regressed_at IS NULL
     ORDER BY repo, defect_id
"""

#: Every detector-less row, new ones included: 008 makes verified-without-detector
#: impossible, so "can never be re-checked" is exactly "has no detector".
_COUNT_NO_DETECTOR_SQL = """
    SELECT count(*)
      FROM tms_review.escaped_defects
     WHERE detector IS NULL
"""

_COUNT_UNVERIFIED_SQL = """
    SELECT count(*)
      FROM tms_review.escaped_defects
     WHERE detector IS NOT NULL
       AND verified_at IS NULL
"""

_WRITE_SQL = """
    UPDATE tms_review.escaped_defects
       SET regressed_at = %s, regression_count = regression_count + 1
     WHERE defect_id = %s
       AND detector IS NOT NULL
       AND verified_at IS NOT NULL
       AND verified_at = %s
       AND merged_at IS NOT NULL
       AND regressed_at IS NULL
    RETURNING defect_id
"""


# ── the record ───────────────────────────────────────────────────


@dataclass(frozen=True)
class SweepRecord:
    """What the sweep did about one candidate row — an arm, not a boolean."""

    arm: str
    defect_id: str
    repo: str
    fingerprint: str | None = None
    detector: str | None = None
    result: str | None = None
    reason: str | None = None
    written: bool = False
    filed: bool = False
    file_outcome: str | None = None
    dry_run: bool = False

    def __post_init__(self):
        if self.arm not in ARMS:
            raise ValueError(f"arm must be one of {list(ARMS)}, "
                             f"got {self.arm!r}")
        object.__setattr__(self, "defect_id", str(self.defect_id))

    @property
    def invoked(self):
        return self.arm in INVOKED

    @property
    def incomplete(self):
        return self.arm in INCOMPLETE

    def as_dict(self):
        return {
            "arm": self.arm,
            "defect_id": self.defect_id,
            "repo": self.repo,
            "fingerprint": self.fingerprint,
            "detector": self.detector,
            "result": self.result,
            "reason": self.reason,
            "written": self.written,
            "filed": self.filed,
            "file_outcome": self.file_outcome,
            "dry_run": self.dry_run,
        }

    def __str__(self):
        parts = [self.arm, f"defect={self.defect_id}", self.repo,
                 f"detector={self.detector or '-'}"]
        if self.fingerprint:
            parts.append(f"fingerprint={self.fingerprint}")
        if self.result:
            parts.append(f"result={self.result}")
        if self.reason:
            parts.append(f"reason={self.reason}")
        if self.written:
            parts.append("written")
        if self.file_outcome:
            parts.append(f"filed={self.file_outcome}")
        if self.dry_run:
            parts.append("(dry run — nothing written)")
        return " ".join(parts)


@dataclass(frozen=True)
class SweepRun:
    """One sweep: a record per candidate, plus the two skip counts.

    The skip counts are not derived from ``records`` because they are not
    decisions about a candidate — they are the coverage holes the run must state
    every night (the issue's AC4).
    """

    records: tuple
    skipped_no_detector: int = 0
    skipped_unverified: int = 0
    dry_run: bool = False

    def counts(self):
        counts = {arm: 0 for arm in ARMS}
        for record in self.records:
            counts[record.arm] += 1
        counts[SKIPPED_NO_DETECTOR] = self.skipped_no_detector
        counts[SKIPPED_UNVERIFIED] = self.skipped_unverified
        return counts

    @property
    def candidates(self):
        return len(self.records)

    @property
    def checked(self):
        """Candidates whose detector was actually invoked."""
        return sum(1 for record in self.records if record.invoked)

    @property
    def incomplete(self):
        """Candidates this run could not settle — one count per candidate.

        A broken check whose filing *also* failed is one incomplete reason, not
        two: the arm already fails the run, and ``file_outcome`` carries the
        filing failure. Counting both would make one bad night look like two.
        """
        return sum(1 for record in self.records if record.arm in INCOMPLETE)

    def summary(self):
        """The one line the cron log and the operator both read.

        Every arm is present, zeros included: a column that vanishes when it is
        zero is how "nothing was checked" starts reading like "nothing
        regressed".
        """
        counts = self.counts()
        return " ".join(
            ["counts",
             f"candidates={self.candidates}",
             f"checked={self.checked}"]
            + [f"{arm}={counts[arm]}" for arm in ARMS])

    def as_dict(self):
        return {
            "counts": self.counts(),
            "candidates": self.candidates,
            "checked": self.checked,
            "incomplete": self.incomplete,
            "records": [record.as_dict() for record in self.records],
            "dry_run": self.dry_run,
        }


# ── helpers ──────────────────────────────────────────────────────


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(value):
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    return str(value)


def broken_fingerprint(detector_id):
    """The register identity for "this detector's contract is broken".

    ``manual:<sha256>`` with ``detector=None``: nothing can re-run a broken check
    — including the sweep — so the row must not claim a detector it cannot trust.
    The hash is over the detector id **only**, never a timestamp or a checked
    defect, so last night's filing and tonight's are one row (intake reports
    ``recurred``) instead of one row per night per affected defect.
    """
    digest = hashlib.sha256(
        f"{BROKEN_CLASS}:{detector_id}".encode("utf-8")).hexdigest()
    return f"manual:{digest}"


def broken_description(result):
    """What was actually wrong with the check: its reason and its stderr."""
    detail = (result.stderr or result.stdout or "").strip()
    if len(detail) > _STDERR_LIMIT:
        detail = detail[:_STDERR_LIMIT] + "…"
    reason = result.reason or f"exit-{result.exit_code}"
    text = (f"detector '{result.detector}' cannot answer: {reason}. The sweep "
            "re-runs this check for verified defects, so every one of them is "
            "unsweepable while this is broken.")
    if detail:
        text += f" Output: {detail}"
    return text


def file_broken_detector(detector, result, *, record=None):
    """File (or re-sight) a defect against a broken detector. Returns the outcome."""
    record = record or record_defect
    return record(
        repo=detector.owner_repo,
        defect_class=BROKEN_CLASS,
        fingerprint=broken_fingerprint(detector.id),
        description=broken_description(result),
        detector=None,
    )


def _read(sql):
    with _review_eval._get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()


def _count(sql):
    rows = _read(sql)
    return int(rows[0][0]) if rows else 0


def _stamp_regression(defect_id, regressed_at, verified_at):
    """Write the two regression columns. True only if this call's UPDATE hit.

    Guarded on the ``verified_at`` this run read, so a row re-verified between
    the candidate read and this write cannot be stamped regressed by a stale
    decision.
    """
    with _review_eval._get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_WRITE_SQL, (regressed_at, defect_id, verified_at))
            row = cur.fetchone()
        conn.commit()
    return row is not None


# ── the decision for one row ────────────────────────────────────


def _record_for_row(row, *, registry, runner, dry_run, now, record=None,
                    filings=None):
    defect_id, repo, fingerprint, detector_id, verified_at = row
    filings = {} if filings is None else filings

    detector = _detectors.resolve(detector_id, registry=registry)
    if detector is None:
        # Nobody declared this id, so there is no command to invoke. Not a pass,
        # not a failure of the defect: the register names a check the fleet does
        # not implement (yet).
        return SweepRecord(UNREGISTERED, defect_id, repo, fingerprint,
                           detector_id, reason=NO_DECLARATION,
                           dry_run=dry_run)

    try:
        result = _detectors.run_detector(detector, repo=repo,
                                         fingerprint=fingerprint,
                                         runner=runner)
    except ValueError as exc:
        # The row's identity cannot name a detector (a manual: fingerprint, or a
        # row written by SQL outside intake), so no check can be asked about it.
        return SweepRecord(UNREGISTERED, defect_id, repo, fingerprint,
                           detector_id, reason=FINGERPRINT_UNNAMED,
                           result=str(exc), dry_run=dry_run)

    if result.absent:
        return SweepRecord(CLEAR, defect_id, repo, fingerprint, detector_id,
                           result=result.result, dry_run=dry_run)

    if result.broken:
        return _broken_record(detector, result, defect_id, repo, fingerprint,
                              dry_run=dry_run, record=record, filings=filings)

    # The detector fired: the verified fix is not holding.
    if dry_run:
        return SweepRecord(REGRESSED, defect_id, repo, fingerprint, detector_id,
                           result=result.result, dry_run=True)
    regressed_at = _iso(now)
    if not _stamp_regression(defect_id, regressed_at, verified_at):
        # Lost the guard: the row moved (another sweep stamped it, or a re-fix
        # was verified between the read and the write). The detector still fired
        # — that is the arm — but this call wrote nothing, and says so.
        return SweepRecord(REGRESSED, defect_id, repo, fingerprint, detector_id,
                           result=result.result, reason="update-guarded")
    return SweepRecord(REGRESSED, defect_id, repo, fingerprint, detector_id,
                       result=result.result, written=True)


def _broken_record(detector, result, defect_id, repo, fingerprint, *, dry_run,
                   record, filings):
    """One broken candidate. The *filing* is memoised per detector id per run.

    Every candidate is still invoked and gets its own broken arm — one row's
    broken result may not be reused to claim another row was checked. But the
    detector is one broken tool, so it is sighted once: three broken candidates
    in a run must not read as ``recurrence_count = 3``.
    """
    if dry_run:
        return SweepRecord(BROKEN, defect_id, repo, fingerprint, detector.id,
                           result=result.result, reason=result.reason,
                           dry_run=True)
    cached = filings.get(detector.id)
    if cached is None:
        try:
            filed = file_broken_detector(detector, result, record=record)
        except Exception as exc:  # noqa: BLE001 — an arm, not a crash
            cached = (False, f"failed: {exc}")
        else:
            outcome = getattr(filed, "outcome", "") or "filed"
            cached = (True, RECURRED if outcome == RECURRED else outcome)
        filings[detector.id] = cached
    filed_ok, outcome = cached
    return SweepRecord(BROKEN, defect_id, repo, fingerprint, detector.id,
                       result=result.result, reason=result.reason,
                       filed=filed_ok, file_outcome=outcome)


# ── the sweep ───────────────────────────────────────────────────


def sweep(*, registry=None, runner=None, dry_run=False, now=None, record=None):
    """Re-run the detector of every verified, not-regressed defect."""
    registry = _detectors.REGISTRY if registry is None else registry
    now = now or _now()

    rows = _read(_SELECT_CANDIDATES_SQL)
    skipped_no_detector = _count(_COUNT_NO_DETECTOR_SQL)
    skipped_unverified = _count(_COUNT_UNVERIFIED_SQL)

    # One broken detector is one sighting *per run*: the memo lives here so it
    # cannot leak across runs (a nightly recurrence per run is the honest
    # signal), while staying per-run so three candidates file once.
    filings = {}
    records = tuple(
        _record_for_row(row, registry=registry, runner=runner, dry_run=dry_run,
                        now=now, record=record, filings=filings)
        for row in rows)
    return SweepRun(records,
                    skipped_no_detector=skipped_no_detector,
                    skipped_unverified=skipped_unverified,
                    dry_run=dry_run)


# ── CLI ──────────────────────────────────────────────────────────


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="tms defect sweep",
        description="Re-run the declared detector of every verified defect and "
                    "stamp regressed_at when it fires again. Prints checked / "
                    "skipped-no-detector / broken every run; a detector-less row "
                    "is never silently counted as clear.",
        epilog="Exit 0 = every candidate got a decided arm (a found regression is "
               "a successful sweep); 1 = a broken or unregistered detector, or a "
               "filing that failed — an incomplete sweep must not be "
               "success-shaped; 2 = usage, validation or database error.",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="run the detectors and print the arms; write nothing "
                             "and file nothing")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output")
    return parser


def main(argv=None):
    """Entry point for ``tms defect sweep``. Returns an exit status."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "sweep":
        argv = argv[1:]
    args = _build_parser().parse_args(argv)

    try:
        run = sweep(dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 — the CLI's edge, by design
        if os.environ.get("TMS_DEBUG"):
            raise
        print(f"tms defect sweep: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(run.as_dict(), indent=2))
    else:
        for record in run.records:
            print(record)
        print(run.summary())
        if run.skipped_no_detector:
            print(f"note: {run.skipped_no_detector} defect(s) have no detector "
                  "and can never be re-checked (not swept, not clear)")
        if run.skipped_unverified:
            print(f"note: {run.skipped_unverified} defect(s) have a detector but "
                  "are not verified yet (tms defect verify owns them)")
    return 1 if run.incomplete else 0


if __name__ == "__main__":
    sys.exit(main())
