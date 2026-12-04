# Defect register — intake contract

`tms_review.escaped_defects` is the fleet's defect register: **one row per
`(repo, fingerprint)`, forever**. A bug that comes back is the same row with a
higher `recurrence_count`, never a second row, so "has this class of defect
recurred?" is a query instead of a memory.

- Schema and derived status: `schema/migrations/008-defect-fingerprint.sql`
  (`tms_review.defects_v`, status ∈ `new | fix-proposed | fixed | verified | regressed`).
- Nullable introducing columns for detector-sourced rows:
  `schema/migrations/009-defect-intake-nullable.sql`.
- Which writer increments `regression_count`, and when:
  `schema/migrations/010-defect-regression-count-semantics.sql` (intake, at
  detection — the re-fix writer must not touch it).
- Intake (this document): `lib/tms/defects.py`.
- A verification must carry the sha that proves it:
  `schema/migrations/011-verification-requires-deployed-sha.sql`.
- Verification against a deployed fix: `lib/tms/defect_deploy.py` (evidence)
  and `lib/tms/defect_verify.py` (the write). The nightly detector sweep (#159)
  is **not** part of intake.

## `record_defect()`

```python
from tms.defects import record_defect

record = record_defect(
    repo="home-portal",
    defect_class="silent-failure",
    fingerprint="pipeline-health:junction-drift:152",
    description="Oathbringer has no book_topics/book_traditions rows",
    detector="pipeline-health",
)
print(record.outcome, record.recurrence_count)
```

| register state for `(repo, fingerprint)` | action | `outcome` |
|---|---|---|
| no row | INSERT, `recurrence_count = 1` | `inserted` |
| row, not verified | bump `recurrence_count` + `last_seen_at` | `recurred` |
| row, verified | set `regressed_at`, bump `recurrence_count` + `regression_count` | `regressed` |
| row, already regressed | bump `recurrence_count` only | `recurred` |
| row with `merged_at` but no `verified_at` | bump `recurrence_count` (`fixed` is not `verified`) | `recurred` |

`record_defect()` returns a `DefectRecord` — `outcome`, `defect_id`, `repo`,
`fingerprint`, `detector`, `recurrence_count`, `regression_count` — **never a bare
id**. "The same defect again" and "a new defect" are different facts, and an id
alone cannot tell them apart.

The write is one atomic statement
(`INSERT … ON CONFLICT (repo, fingerprint) WHERE fingerprint IS NOT NULL DO UPDATE … RETURNING`),
so two producers filing the same fingerprint cannot race a read-then-insert into
a unique violation. The outcome is read off that statement, not inferred from
counters: the insert arm compares the row's `defect_id` with the uuid **this
call** generated.

First sight wins for `description` and `severity`; a recurrence never rewrites
what the row says it found.

## The fingerprint convention

```
<detector>:<signal>:<stable-key>
```

| segment | who chooses it | rule |
|---|---|---|
| `detector` | the producer | slug `[a-z0-9][a-z0-9-]*`, no colons, no spaces. Must equal the `detector` argument. |
| `signal` | the producer | the producer's own signal class, stable across code changes (`junction-drift`, `quote-decay`, `empty-mapping`, ...). |
| `stable-key` | the producer | the identity of the **bug**, not of a run: a book id, an item id, or a bounded group key (a pass/pipeline name). Never a run id or a timestamp — that turns one recurring bug into a new row per occurrence. |

Hand-filed rows use the #156 formula `manual:<sha256(repo || defect_class || description)>`
and pass `detector=None`.

Intake **rejects** a producer-supplied fingerprint that is not prefixed with its
own detector id (`ValueError`, or exit 2 from the CLI). #159 sweeps on
`detector IS NOT NULL`; a row whose identity does not name its detector can never
be re-checked, so accepting one would plant a row that is never swept.

The full rejection list — everything below is exit 2 / `ValueError`, and the CLI's
`--dry-run` applies exactly the same checks as a write, so nothing here can pass a
dry run and fail later:

| rejected | why |
|---|---|
| a fingerprint that does not start with the given `detector` | its identity does not name the check that can re-sweep it |
| a fingerprint with a detector prefix and **no** `--detector` | same row, unsweepable; the fix is to pass `--detector` or hand-file as `manual:<hash>` |
| any non-`manual:` fingerprint with no `--detector` (including two-segment `<signal>:<key>`) | detector-shaped identity without a detector |
| fewer than two `:`-separated segments, or an empty segment | no signal/key to speak of |
| a fingerprint containing whitespace, or longer than 400 characters | not a stable key |
| a `--detector` that is not a slug `[a-z0-9][a-z0-9-]*` | convention; also makes the prefix rule decidable |
| a `--repo` with surrounding whitespace | dedupe is per `(repo, fingerprint)`; a padded repo would fork the register |
| an unknown `--class`, an empty `--description`/`--severity` | the column vocabulary and NOT NULL constraints, named early |
| `discovery_source='detector'` with no detector | a row that claims a detector it does not name |
| a `--discovered-at` that is not ISO 8601 | found in the CLI, not by `TIMESTAMPTZ` after the row's uuid was minted |

## Vocabulary

- `defect_class` — the register's review-shaped classes
  (`sql-syntax | logic | auth | schema | data-loss | perf | convention`) plus
  **`silent-failure`** for detector findings: the pipeline reported OK and did
  nothing. `review_eval._VALID_DEFECT_CLASSES` (the harness's own contract) is
  deliberately unchanged.
- `discovery_source` — `ci | incident | fix-pr | manual | detector | post-merge-review`.
  Defaults to `detector` when a detector is given, `manual` when it is not.
- `severity` — free-form, default **`ungraded`**. A detector that cannot
  distinguish major from minor must not assert one.
- `detector` — nullable on purpose. No re-runnable check means no automatic
  regression detection, so `regressed_at` may never be set (schema `CHECK`).

## CLI

```bash
tms defect --repo home-portal --class silent-failure \
           --fingerprint pipeline-health:junction-drift:152 \
           --description "Oathbringer has no junction rows" \
           --detector pipeline-health
# inserted home-portal/pipeline-health:junction-drift:152 defect=… recurrence=1 regressions=0

tms defect … --json        # machine-readable DefectRecord
tms defect … --dry-run     # validate + print the plan, write nothing
```

Exit status `0` means the sighting was recorded (any of the three outcomes);
`2` means intake rejected it and nothing was written — including a driver or
connection failure, which is reported as `tms defect: <message>` rather than a
traceback (set `TMS_DEBUG=1` to keep the traceback). Exit status does **not**
distinguish "new" from "recurred" — a caller that needs to react reads `outcome`
from `--json`. Both are successful intakes; only one is news.

`--dry-run` prints the same fields a write would use — `repo`, `defect_class`,
`fingerprint`, `description`, `detector`, `discovery_source`, `severity`,
`introducing_pr`, `introducing_commit`, `discovered_at` — and with `--json` the
payload carries `"outcome": "would-file"` instead of one of the three recorded
outcomes. Nothing is written.

Hand-filing without a detector. The hash covers all three inputs in 008's order
(`repo || defect_class || description`) — `printf '%s'` concatenates its
arguments with no separator, so this reproduces the backfill formula exactly:

```bash
repo=tms; class=convention; desc='what I saw'
fp="manual:$(printf '%s' "$repo" "$class" "$desc" | sha256sum | cut -d' ' -f1)"
tms defect --repo "$repo" --class "$class" --fingerprint "$fp" --description "$desc"
```

A hand-filed row and a later detector sighting of the same bug are **two rows**:
the row's identity must name the check that can re-sweep it, and a `manual:`
hash does not. That is a deliberate cost, not an oversight — see the adoption note
in `lib/tms/defects.py`.

## Recording the merge fact — `merged_at` (tms#168)

`defects_v` derives `fixed` from `merged_at IS NOT NULL`, and
`lib/tms/defect_merge.py` is the only writer of that column. The fact comes from
the fix PR's **merge event** and nowhere else:

```
gh pr view <fix_pr> --repo <slug> --json state,mergedAt,mergeCommit
gh api repos/<slug>                          # default_branch
gh api repos/<slug>/compare/<mergeCommit.oid>...<default_branch>
```

Containment must be `ahead` or `identical`. Checked against the **merge
commit**, not the PR's fix commit: a squash-merged PR's head is `diverged` from
the default branch while its merge commit is contained. A named `fix_pr` is not
a merge, and neither are the row's `introducing_*` columns nor a commit named in
the description — the live home-portal row happens to carry the merge commit as
its `introducing_commit`, which is why the writer's SQL selects a column list
that excludes them.

```sql
UPDATE tms_review.escaped_defects SET merged_at = %s
 WHERE defect_id = %s AND merged_at IS NULL AND fix_pr IS NOT NULL
RETURNING defect_id
```

That is the whole write: guarded on `merged_at IS NULL` (idempotent, never
rewrites a stamp), and the arm is only `merged` when the statement returned a
row. `merged_at` is GitHub's `mergedAt` string verbatim. Nothing else moves —
not `verified_at`, `deployed_sha`, `regressed_at`, the counters, or status;
verification of a deployed fix is #158 and the sweep is #159.

| arm | fact | write |
|---|---|---|
| `merged` | observed, contained merge event | sets `merged_at` |
| `already-recorded` | the row already holds a stamp | none — no gh call at all |
| `unmerged` | `state=OPEN` | none |
| `fix-pr-closed` | `state=CLOSED` without merging | none |
| `unknown` | gh failure, missing PR, absent merge event, containment unproven (`reason` names which) | none |

```bash
tms defect record-merge <defect-id> [--dry-run] [--json]
tms defect record-merge --pending [--dry-run] [--json]
```

`--pending` covers every row with `fix_pr IS NOT NULL AND merged_at IS NULL`
and prints all five counts, zeros included. Exit `0` = every visited row got a
decided arm; `1` = at least one `unknown`; `2` = usage, validation or database
error. A defect with no `fix_pr` has no merge event to resolve: `--pending` skips
it and an explicit id exits `2`.

## tms defect deployed-sha — what is actually running (tms#158)

```bash
tms defect deployed-sha <repo> [--json]
```

The read half of verification: `merged_at` proves a fix merged, this resolves the
commit **serving traffic**. The source is the running pod's container image
(`kubectl get pods -n <ns> -o json`), never `deployment.yaml` or
`kustomization.yaml` — `newTag` overrides the manifest tag for every kustomized
app, so a manifest read reports a tag nobody pulled. The tag is then resolved to
the commit it was built from (`gh api repos/<slug>/commits/<tag>`); the fleet
does not serve sha tags, and a moving tag (`latest`) is refused rather than
resolved.

| arm | fact |
|---|---|
| `resolved` | one commit across the workload's live pods |
| `unmapped` | no K8s deployment registered for the repo (listed in `DEPLOYMENTS`) |
| `unreadable` | kubectl failed, no `Running` pod, or the app container is absent |
| `unresolvable` | the image names no commit: no tag, a moving tag, or an unreadable/unpublished one |
| `split` | workloads (or replicas) served different commits — a partial rollout |

| reason | HTTP | read |
|---|---|---|
| `tag-unresolved` | 422 | decided: the repo publishes no such tag |
| `repo-unreadable` | 404 | outage: the repo is absent or not visible to this token |
| `gh-failure` | 127 / else | outage: rate limit, 5xx, rejected token, no `gh` |

Only `tag-unresolved` is a fact about the app. `repo-unreadable` and
`gh-failure` are in `TRANSIENT_REASONS` — the frozenset the verifier and the
sweep alias — so an outage is never recorded as a per-row fact. None of the
absent arms means "not deployed": absence of evidence may not select a negative
claim (ADR-003). Exit `0` = `resolved`, `1` = any other arm, `2` = usage error;
no database is touched.

```bash
$ tms defect deployed-sha home-portal
resolved repo=home-portal deployed_sha=ccb83dd5… image=10.89.97.201:30500/home-portal:v1.1.316 workloads=home-portal
$ tms defect deployed-sha palimpsest
unresolvable repo=palimpsest image=…/palimpsest-api:v1.0.13 reason=tag-unresolved
```

## Verification — `verified_at` means observed running (tms#158)

A merge is not a deploy. `verified_at` is only set when the commit **actually
serving traffic** carries the merged fix, and the row records which commit that
was (`deployed_sha`). Migration 011 makes the pair indivisible:
`verified_at IS NOT NULL ⇒ deployed_sha IS NOT NULL`.

Two modules, one fact each:

- `lib/tms/defect_deploy.py` — the evidence. Reads the **running pod's** image
  (`kubectl get pods -n <ns> -o json`), never `deployment.yaml` or
  `kustomization.yaml`: `images[].newTag` overrides the deployment tag for every
  kustomized app, and a manifest is intent while a pod is fact. The fleet does
  not serve sha tags, so the pod's tag is resolved to the commit it was built
  from (`gh api repos/<slug>/commits/<tag>` — CI tags the commit it checks out
  and builds the same checkout). `:latest` is refused, not resolved.
- `lib/tms/defect_verify.py` — the write. Re-reads the merge commit from the
  fix PR's merge event (#168's boundary, because the row stores `merged_at` but
  not the commit), then asks the compare API whether the running commit
  contains it.

```sql
UPDATE tms_review.escaped_defects
   SET deployed_sha = %s, verified_at = %s
 WHERE defect_id = %s
   AND verified_at IS NULL   -- never rewrite a stamp
   AND merged_at IS NOT NULL -- 008: a verification needs a merge
   AND detector IS NOT NULL  -- 008: and a re-runnable check
RETURNING defect_id
```

Containment, not equality (`ahead`/`identical`): after the fix merges, later
commits may deploy, and the fix is still running — demanding equality would
un-verify a fix on every subsequent deploy. `behind` is the only status that
proves the deploy did not happen; `diverged` (a rebase, squash or cherry-pick of
the same change) is `containment-unproven` with `reason=diverged` and escalates
nothing.

| arm | fact | write |
|---|---|---|
| `verified` | running commit contains the merge commit | `deployed_sha` + `verified_at` |
| `already-verified` | the row already holds a verification | none — no reads |
| `not-deployed` | running commit provably predates the merge (compare `behind`) | none — stays `fixed` |
| `no-merge` | `merged_at IS NULL` | none — #168's writer owns the row |
| `no-detector` | `detector IS NULL`, so 008 forbids `verified_at` | none — no reads |
| `deploy-unobservable` | the cluster read proved nothing (unmapped app, moving tag, kubectl down, no running pod, split replicas, container absent) | none |
| `merge-unresolved` | the merge event cannot be re-read (gh failure, closed-unmerged, `merged_at` with no `fix_pr`) | none |
| `containment-unproven` | the compare API decided neither way — including `diverged`, which proves non-ancestry but not non-deployment — or the compare call failed | none |

```bash
tms defect deployed-sha <repo> [--json]                 # evidence, read-only
psql service=bogocat_ro -c "SELECT repo, status, deployed_sha FROM tms_review.defects_v"
tms defect verify <defect-id> [--dry-run] [--json]
tms defect verify --pending [--dry-run] [--json]
```

Only `not-deployed` is a positive statement that the deploy has not happened;
the bounded wait and the follow-up issue built on it are #158's third part.
`deploy-unobservable` is the ADR-003 case — an unreadable cluster may not be
reported as a failed deploy. Status is never written: `verified` appears in
`defects_v` because `verified_at` moved, and `regressed_at` still wins.

Exit `0` means every visited row got a *decided* arm — not that anything was
verified: a register whose only merged row carries no detector prints
`no-detector` and exits `0` forever, and the counts line says so. Exit `1` is an
undecided arm **or** a read that proved nothing and can change on a later read —
`kubectl-failure`, `gh-failure`, `repo-unreadable`, `no-running-pod`,
`workloads-disagree` (`UNDECIDED_REASONS` in `lib/tms/defect_verify.py`) —
because an outage or a rollout in flight must not be success-shaped: a
`--pending` sweep run mid-rollout reports a failure, not a healthy sweep. A
permanent fact about an app (`no-deployment-registered`, `moving-tag`,
`tag-unresolved`) is decided and stays `0`, as does `container-absent` — pods
are up but none runs the registered container, so the *registry entry* is wrong
rather than a rollout being in flight, and no later read changes that.

Applied by: `psql service=pg-superuser -f schema/migrations/011-verification-requires-deployed-sha.sql`.
Re-runnable: the constraint is added inside a `pg_constraint` guard and the
comments replace themselves. The migration is **not applied to the live table**
by #158.

## The bounded wait — a fix that never arrives is a defect (tms#158)

`lib/tms/defect_overdue.py` sweeps every merged-but-unverified row with a
detector and, past a documented window (**7 days**, `--window-days`), files a
follow-up in the **app's own repo** when the running commit provably predates
the merge (compare `behind`; `diverged` is unproven, not an absence). The window
is a week because the legitimate path is ~3 minutes (push → Image Updater →
rollout) and a stalled updater or a failed `Build-and-Push` should still be
caught inside a sprint.

| arm | fact | action |
|---|---|---|
| `within-window` | merged less than N days ago | none — no cluster read at all |
| `not-deployed` | past the window, running commit provably predates the merge | files (or `already-filed` / `would-file` / `dedupe-unchecked`) |
| `deploy-unobservable` | past the window, the cluster proved nothing | none — an unreadable deployment is not a failed one, though an outage or a rollout in flight (`kubectl-failure`, `gh-failure`, `repo-unreadable`, `no-running-pod`, `workloads-disagree`) exits 1 |
| `deploy-observed` | what runs *does* contain the merge, but the row is unstamped | none — the verifier's write converges it, not this sweep; reported so a stalled verifier cannot hide here |
| `merge-unresolved` / `containment-unproven` | undecided (includes `diverged`) | none — exit 1 |

The follow-up names the app, the expected (merged) commit and the running one,
and carries the defect id in its title and body. That id **is** the dedupe key:
the sweep writes no database column at all (AC4: only
`deployed_sha`/`verified_at` may move, and those belong to the verifier), so a
second run finds its own issue by listing the app repo's issues and files
nothing. The id is matched in the title **or the body**: the generated title
carries a `merged 8d ago` age, so an operator tidying it (the obvious edit) would
otherwise silently re-arm escalation and earn a duplicate issue per sweep.

The dedupe read has **three** outcomes — found, proven absent, and **could not
check** (a gh failure, an unparseable list, or a scan that came back as its full
1000-issue page). "Could not check" is `action=dedupe-unchecked`, exit `1`, and
**nothing is filed**: a sweep that read an outage as "no existing issue" would
duplicate every overdue row while reporting success. A created issue whose gh
output has no numeric tail is still `filed` (URL recorded, no number) — calling
it a failure would duplicate it on the next run.

`--state all` is deliberate, and it is the final-close contract: closing a
follow-up ends escalation for that row; reopening it (or filing by hand)
resumes it. The sweep never reopens, comments or re-notifies — that would be a
notification subsystem, which #158 rules out.

```bash
tms defect overdue [--window-days N] [--dry-run] [--json]
```

Exit `0` = every visited row decided, `1` = an undecided arm, a failed filing, an
unchecked dedupe, or a read that proved nothing and can change on a later read
(`kubectl-failure`, `gh-failure`, `repo-unreadable`, `no-running-pod`,
`workloads-disagree` — silence from the filer or the cluster must not read as
"nothing was overdue"), `2` = usage/validation/DB error. `--json` carries
`failures` and `undecided` as well as the per-arm/per-action counts, so a cron
consumer does not have to re-derive the exit status from per-record reasons.

## Adding a producer

1. Choose a detector id (slug) and a signal vocabulary; write the fingerprints
   as `<detector>:<signal>:<stable-key>`.
2. Query your own signal, extract the stable key per finding, call
   `record_defect(...)` once per finding with `detector=<id>`.
3. Print each returned `DefectRecord` — the outcome is the operator-facing fact
   ("it was already known" must be visible).
4. Ship a `--dry-run` that lists what would be filed, and run it before the first
   real sweep.
5. **File only what the detector can falsify.** A register row is a claim; an
   empty table that has not run yet is not a defect.

Producers wired by #157 (both read the same postgres state their dashboards read):

| detector id | source of truth | signals |
|---|---|---|
| `pipeline-health` | `bogocat.v_pipeline_health_book` + `bogocat.media_digest_runs` | `missing-distillation`, `insufficient-source-text`, `core-extract-failed`, `distillation-stalled`, `junction-drift`, `quote-decay`, `stale-run` |
| `distillery-silent-success` | `bogocat.media_digest_runs` | `empty-mapping`, `empty-extraction`, `empty-review` |

## Reading the register

```bash
psql service=bogocat_ro \
  -c "SELECT status, count(*) FROM tms_review.defects_v GROUP BY 1" \
  -c "SELECT repo, fingerprint, recurrence_count, regression_count, status
        FROM tms_review.defects_v ORDER BY last_seen_at DESC LIMIT 20"
```

There is no UI for the register yet, and no notification on new defects — the
ledger comes first (see #157's out-of-scope list).
