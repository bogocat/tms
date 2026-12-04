"""Producer #2 — distillery silent success (tms#157).

The #913/#914/#915/#944 class: a run that reports **success** while writing
nothing. That class is invisible to an error rate — ``status='success'`` *is* the
signal the dashboard draws — so it needs a detector that reads the payload,
not the status.

This detector reads ``bogocat.media_digest_runs`` and, for the passes that must
write content, flags ``status='success'`` runs whose **required content fields**
are empty:

| pass | the payload that must exist | signal |
|---|---|---|
| ``canonical-map`` | ``canonical_topics`` and ``canonical_traditions`` | ``empty-mapping`` |
| ``core-extract`` | ``chapter_summaries`` and ``best_quotes`` | ``empty-extraction`` |
| ``review-synthesis`` | ``review_html`` | ``empty-review`` |

A pass is judged empty only when **every** field it must write is empty: a
canonical-map run that mapped topics but no traditions did write something. The
claim is about those fields and nothing else — a ``core-extract`` run with an
empty ``chapter_summaries``/``best_quotes`` pair can still carry a 700-character
``high_level_summary``, so the finding says "these fields are empty", never "the
run wrote nothing" (review of #166: all three live findings contradicted the
stronger sentence their own artifacts disproved).

Fingerprints: ``distillery-silent-success:<signal>:<item_id>``. Only the latest
successful run per ``(item, pass)`` is judged, so a superseded empty run stops
being a current finding — the item is the stable identity, the run is not, and a
re-run that wrote content is the pipeline's own statement that the earlier run
is no longer the state of the world.

Why the window defaults to the whole ledger: an old silent success is still a
silent success, and a bounded window would hide exactly the class of defect this
detector exists to find (the May 2026 empty mappings are the first thing it
finds). ``since_days`` exists for callers that want a cheap nightly sweep over
recent runs only.

CLI:
``PYTHONPATH=lib python3 -m tms.producers.distillery_silent_success [--repo R] [--since-days N] [--dry-run]``

(The ``PYTHONPATH=lib`` is required from the repo root — the package is under
``lib/``, so omitting it makes the scheduled sweep die at import and report no
findings.)
"""

import datetime
import sys
from dataclasses import dataclass

from tms import detectors as contract
from tms.producers import (Finding, build_parser, fetch, file_findings,
                           json_payload, rows_as_dicts, utc_now)

DETECTOR = "distillery-silent-success"
DEFAULT_REPO = "distillery"


@dataclass(frozen=True)
class EmptyRule:
    """What a pass must write, and what to call it when it wrote none of it."""

    signal: str
    fields: tuple
    explanation: str


RULES = {
    "canonical-map": EmptyRule(
        "empty-mapping",
        ("canonical_topics", "canonical_traditions"),
        "canonical_topics and canonical_traditions are both empty — no topics "
        "or traditions were mapped",
    ),
    "core-extract": EmptyRule(
        "empty-extraction",
        ("chapter_summaries", "best_quotes"),
        "chapter_summaries and best_quotes are both empty — no per-chapter "
        "summaries and no quotes were extracted",
    ),
    "review-synthesis": EmptyRule(
        "empty-review",
        ("review_html",),
        "review_html is blank — no review was written",
    ),
}

#: Column order of :data:`SQL`. Rows become dicts through this tuple (see
#: ``rows_as_dicts``), so a SELECT reorder fails the pinning test instead of
#: shifting ``started_at``/``ended_at``/``artifact`` one field along.
SQL_COLUMNS = ("item_id", "pass_id", "started_at", "ended_at", "artifact")

SQL = """
    SELECT item_id, pass_id, started_at, ended_at, artifact
      FROM bogocat.media_digest_runs
     WHERE status = 'success'
       AND pass_id IN ({placeholders})
       {window}
     ORDER BY item_id, pass_id, ended_at
"""


def _is_empty(value):
    """Empty means "nothing was written", not "falsy".

    A payload field that is ``0`` or ``false`` is content; only missing, blank or
    zero-length containers count as empty.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


def find_findings(rows):
    """Pure rules: run-ledger rows -> findings, one per (item, pass).

    Only the **latest successful run** per ``(item_id, pass_id)`` is judged. An
    empty payload from a run that a later run superseded is history, not a
    current defect: without this, every sweep re-files findings for items that
    have since been re-run successfully and ``recurrence_count`` climbs for a
    fixed defect. (There is no "resolved" write path yet — #158/#159 — so the
    detector has to be honest about what is still true.)
    """
    latest = {}
    for row in rows:
        item_id, pass_id = row["item_id"], row["pass_id"]
        rule = RULES.get(pass_id)
        if rule is None:
            continue
        stamp = str(row["ended_at"] or row["started_at"] or "")
        key = (item_id, pass_id)
        if key not in latest or stamp >= latest[key]["stamp"]:
            latest[key] = {"stamp": stamp, "artifact": row["artifact"],
                           "rule": rule}

    findings = []
    for (item_id, pass_id), entry in sorted(latest.items()):
        rule = entry["rule"]
        payload = json_payload(entry["artifact"])
        # The fields must be PRESENT and empty. A pass id can be reused by a
        # different pipeline version whose payload has other keys entirely
        # (`core-extract` v3 writes scene_summaries/best_lines, not
        # chapter_summaries) — an absent key is not an empty one, and reading it
        # as empty files an empty-fields claim against runs whose payload has a
        # different shape.
        if not all(field in payload for field in rule.fields):
            continue
        if not all(_is_empty(payload[field]) for field in rule.fields):
            continue
        # No run stamp: descriptions are first-sight-wins, so "the most recent
        # run (ended …)" would still be on the row after a later run superseded
        # it — a stale claim about a run the finding no longer describes.
        findings.append(Finding(
            rule.signal, str(item_id),
            f"item {item_id} (pass {pass_id}): {rule.explanation}",
        ))
    return findings


def collect(since_days=0, now=None):
    return find_findings(ledger_rows(since_days=since_days, now=now))


def ledger_rows(since_days=0, now=None):
    """The successful-run rows this detector judges — the one place the read lives."""
    passes = sorted(RULES)
    placeholders = ", ".join(["%s"] * len(passes))
    params = list(passes)
    window = ""
    if since_days and int(since_days) > 0:
        reference = now or utc_now()
        if isinstance(reference, str):
            reference = datetime.datetime.fromisoformat(reference)
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=datetime.timezone.utc)
        cutoff = reference - datetime.timedelta(days=int(since_days))
        # The predicate goes in the WHERE clause. Appending it to the end of the
        # statement would land it after ORDER BY, where sqlite parses it as part
        # of the sort expression (silently unfiltered) and postgres rejects it.
        window = "AND started_at >= %s"
        params.append(cutoff.isoformat())
    return rows_as_dicts(SQL_COLUMNS, fetch(
        SQL.format(placeholders=placeholders, window=window), tuple(params)))


def sweep(repo=DEFAULT_REPO, dry_run=False, since_days=0, now=None, write=print):
    """Read the run ledger and file every silent success it finds."""
    findings = collect(since_days=since_days, now=now)
    return file_findings(DETECTOR, repo, findings, dry_run=dry_run, write=write)


#: Every signal this detector can answer a per-fingerprint check about. A row
#: naming a signal outside this set is a check this detector cannot perform, and
#: ``check()`` says so with exit 2 rather than answering "absent".
SIGNALS = tuple(sorted(rule.signal for rule in RULES.values()))


class UpstreamEmpty(ValueError):
    """The run ledger returned no rows, so nothing was observed.

    An empty ledger is not "the silent success is gone": answering 1 off an empty
    read is the absence-of-evidence-selects-the-negative-claim failure (ADR-003),
    and under the sweep it would report a verified fix as holding when the check
    could not see any data at all.
    """


def check(fingerprint, *, since_days=0, now=None):
    """Re-ask this detector about ONE fingerprint — the #159 sweep interface.

    Same rules and same window semantics as the sweep (:func:`collect`),
    narrowed to the single ``(signal, stable-key)`` the register row names: ``0``
    when that silent success is still the latest run for that item, ``1`` when it
    is gone (a later run wrote content, or the item no longer has an empty
    payload) — which is exactly what a verified fix looks like from here.
    """
    _named, signal, key = contract.split_fingerprint(fingerprint,
                                                   detector_id=DETECTOR)
    if signal not in SIGNALS:
        raise ValueError(
            f"{DETECTOR} emits {list(SIGNALS)}; the row asks about signal "
            f"{signal!r}, which this detector cannot answer")
    rows = ledger_rows(since_days=since_days, now=now)
    if not rows:
        raise UpstreamEmpty(
            f"{DETECTOR}: the run ledger returned no successful rows for "
            f"{sorted(RULES)} — nothing was observed, so 'absent' cannot be "
            "the answer")
    findings = find_findings(rows)
    matching = [finding for finding in findings
                if finding.signal == signal and finding.key == key]
    for finding in matching:
        print(finding.description)
    return contract.EXIT_PRESENT if matching else contract.EXIT_ABSENT


def main(argv=None):
    parser = build_parser(
        "python3 -m tms.producers.distillery_silent_success",
        DETECTOR,
        "File distillery runs that reported success while writing nothing into "
        "the defect register.",
        DEFAULT_REPO,
    )
    parser.add_argument("--since-days", type=int, default=0,
                        help="only consider runs started in the last N days "
                             "(default: the whole ledger)")
    parser.add_argument(
        "--check", metavar="FINGERPRINT", default=None,
        help="answer the tms#159 sweep about ONE fingerprint instead of "
             "sweeping: exit 0 = still present, 1 = absent, 2 = this check "
             "cannot answer. Read-only: --repo and --dry-run are not used "
             "with it")
    args = parser.parse_args(argv)
    if args.check is not None:
        # `is not None`, not truthiness: an empty fingerprint must be a usage
        # error, never a fall-through into the filing sweep below.
        if args.dry_run:
            print(f"{DETECTOR}: --dry-run is meaningless with --check (a check "
                  "writes nothing) — drop one of them", file=sys.stderr)
            return 2
        try:
            return check(args.check, since_days=args.since_days)
        except Exception as exc:  # noqa: BLE001 — the exit-status contract
            # Exit 2, never 1: an exception is not the answer "the condition is
            # absent", and exit 1 would be read as checked-and-clear.
            print(f"{DETECTOR}: check {args.check!r} failed: {exc}",
                  file=sys.stderr)
            return 2
    filed = sweep(repo=args.repo, dry_run=args.dry_run,
                  since_days=args.since_days)
    mode = "would file" if args.dry_run else "filed"
    print(f"{DETECTOR}: {mode} {filed} finding(s)"
          + (" (dry run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
