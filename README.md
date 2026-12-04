# tms — tmux session manager + agent workflow

Session management and GitHub issue dispatch for multi-agent coding workflows.

## Quick start

```bash
# Deploy to /usr/local/bin (bin + lib — the Python modules in lib/tms/
# must be installed alongside the scripts)
sudo cp -r bin lib /usr/local/

# Browse sessions
tms

# Browse open issues across repos
tms issues

# Dispatch an agent on an issue
tmq distillery 245
```

## Review Routing (tms#94)

The review poller classifies PR diffs for **specialist reviewer signals**
that determine which specialist personas join the review panel.

### Specialist signals

| Signal | Detection | Specialist persona |
|--------|-----------|-------------------|
| `security` | Diff contains auth/crypto/session/token/password/permission/policy keywords in added lines, or file paths containing `auth`, `secret`, `crypto`, `permission`, `policy` anywhere in the path (e.g. `authenticator.py`, `crypto_helper.py`, `my-secrets.yaml`) | `reviewer-security` |
| `schema` | Diff touches migration/SQL/schema/alembic files, or contains DDL keywords (`CREATE TABLE`, `ALTER TABLE`, `DROP TABLE`, `ADD COLUMN`, `CREATE INDEX`) in added lines | `reviewer-schema` |
| `duplication` | >40% of changed lines are deletions, or duplicated added-line blocks | *(future — persona TBD)* |
| `editorial` | ALL changed files are documentation (`*.md`, `*.rst`, `*.txt`, `docs/`, `README*`, `CHANGELOG*`, `LICENSE*`) | *(fast-path — generalist still runs)* |

### Composition rule

**Specialists ADD to the default panel, never replace it.** The generalist
`reviewer` + `reviewer-m3` pass always runs. Specialist signals add additional
reviewer personas to the panel.

### TMQ_SPECIALIST env contract

When the review poller dispatches `tmq review`, it sets the `TMQ_SPECIALIST`
environment variable to a comma-separated list of signal names (e.g.
`security,schema`). The review session reads this variable to include the
corresponding specialist reviewer personas. No specialists = empty/unset
variable = generalist-only panel.

### Adding a new specialist signal

1. Add the signal name to `SPECIALIST_SIGNALS` in `lib/tms/diff_shape.py`
2. Implement detection logic in `classify_diff()`
3. Add unit tests in `tests/test_diff_shape.py`
4. Create the specialist persona skill in `pi-dotfiles/skills/reviewer-<signal>/SKILL.md`
5. Wire it in the review session prompt (reads `TMQ_SPECIALIST`)
6. Update the routing table above

## Quick start

## Tools

### tms — session manager

```
tms                  fzf picker: browse/attach/kill sessions
tms ls               list all sessions (ISSUE + AGENT + ST columns)
tms stale            find abandoned sessions (>7d idle)
tms clean            kill stale + compact scratch sessions
tms issues [repo]    browse open GitHub issues + dispatch agents
tms new              create a GitHub issue (gh issue create wrapper)
tms import           wrap a legacy c/o/p scratch session as aoe
tms events           fleet dispatch metrics (issue #53)
tms defect           file a defect into the register (tms#157)
tms defect record-merge  record merged_at from a fix PR's merge event (tms#168)
tms defect deployed-sha  which commit the running pod serves, read-only (tms#158)
tms defect verify       set deployed_sha + verified_at when the fix is running (tms#158)
tms defect overdue      file a follow-up when a merged fix never deploys (tms#158)
tms defect sweep        re-run the detectors of verified defects (tms#159)
```

### tms defect deployed-sha — the deploy fact (tms#158)

```
tms defect deployed-sha <repo> [--json]
```

`merged_at` proves a fix merged; it does not prove the fix is *running* — the
`[CI gates decoupled]` and `[deploy-drift]` failure classes are exactly that gap.
This read resolves the commit actually serving traffic, from the **running
pod's** image (`kubectl get pods -n <ns> -o json`), never from
`deployment.yaml`/`kustomization.yaml`: `newTag` overrides the manifest tag for
every kustomized app, and a manifest is intent rather than fact.

The fleet does not serve sha tags, so the pod's image tag is resolved to the
commit it was built from via `gh api repos/<slug>/commits/<tag>` — live CI tags
the commit it checks out and builds that same checkout. A moving tag (`latest`)
is refused rather than resolved.

| arm | fact |
|---|---|
| `resolved` | one image across the workload's live pods, tag → exactly one commit sha |
| `unmapped` | no K8s deployment registered for the repo (arr-stack, cron, live checkouts) |
| `unreadable` | kubectl failed, no `Running` pod, or the app container is absent |
| `unresolvable` | the image names no commit: no tag, a moving tag, or a tag the repo does not publish |
| `split` | workloads (or replicas) served different commits — a partial rollout |

An `unresolvable` row also carries a `reason` that says *which*:

| reason | HTTP | fact |
|---|---|---|
| `tag-unresolved` | 422 | **decided**: the repo publishes no such tag (GitHub's only answer about an unknown ref) |
| `repo-unreadable` | 404 | **outage**: the repo is absent or not visible to this token — a wrong slug, or a lost grant |
| `gh-failure` | 127 and anything else | **outage**: rate limit, 5xx, rejected token, `gh` not installed |

All three leave the arm `unresolvable`, so the CLI's exit status treats them
alike (`1`). They are not alike to a caller: `tag-unresolved` is a fact about
the app and may outweigh `repo-unreadable`/`gh-failure`, which are facts about
the tooling and must never be mistaken for a healthy sweep. That distinction
lives in `reason` and in `defect_deploy.TRANSIENT_REASONS` — the frozenset the
verifier and the sweep alias — not in an exit code.

404 is deliberately *not* read as "no such tag": GitHub returns 404 for the
**repo** (including a valid token that lacks access to a private one), so
folding it in would record "we stopped being able to see the repo" as a
permanent, decided "their CI does not tag its releases".

None of the absent arms means "not deployed": absence of evidence may not select
a negative claim (ADR-003). Exit `0` = `resolved`, `1` = any other arm, `2` =
usage error. No database is touched — `deployed_sha`/`verified_at` are the
verifier's write, not this read's. `unmapped` also lists the registered repos on
stderr (never in `--json`) so a typo'd repo name does not read as "this app is
not on K8s".

### tms defect verify — the fix observed running (tms#158)

```
tms defect verify <defect-id> [--dry-run] [--json]
tms defect verify --pending [--dry-run] [--json]
```

`merged_at` proves a fix merged; `verified_at` now means **observed running**,
and this is the only writer of `verified_at`/`deployed_sha`. It reads the merge
commit from the fix PR's merge event (`#168`'s boundary, re-read — the row does
not store the commit), then asks whether the commit actually serving traffic
**contains** it: `ahead`/`identical` verifies, `behind` is the one status that
proves the deploy has not happened, and `diverged` is unproven (non-ancestry is
not non-deployment). Containment, not equality — a later unrelated deploy still
runs the fix.

| arm | fact | write |
|---|---|---|
| `verified` | the running commit contains the merge commit | sets `deployed_sha` + `verified_at` |
| `already-verified` | the row already holds a verification | none (no reads) |
| `not-deployed` | the running commit provably predates the merge (`behind`) | none — stays `fixed` |
| `no-merge` | `merged_at IS NULL` | none — the merge writer owns the row |
| `no-detector` | `detector IS NULL`, so 008 forbids `verified_at` | none (no reads) |
| `deploy-unobservable` | the cluster read proved nothing (unmapped app, moving tag, kubectl down, no running pod, split replicas, container absent) | none |
| `merge-unresolved` | the PR's merge event cannot be re-read | none |
| `containment-unproven` | the compare API decided neither way (`diverged` included) or the compare call failed | none |

`deployed_sha` and `verified_at` are written together, and migration 011 makes
that a schema constraint (`verified_at IS NOT NULL ⇒ deployed_sha IS NOT NULL`):
a verification without the sha that proves it is an unsupported assertion. Exit
`0` = every visited row got a decided arm (not "something was verified" — a
row with no detector is decided forever); `1` = an undecided arm
(`merge-unresolved`/`containment-unproven`/`compare-unproven`) **or** a read
that proved nothing and can change on a later read (`kubectl-failure`,
`gh-failure`, `repo-unreadable`, `no-running-pod`, `workloads-disagree`),
because an outage or a rollout in flight must not be success-shaped; `2` =
usage/validation/DB error. A permanent fact about an app
(`no-deployment-registered`, `moving-tag`, `tag-unresolved`, `container-absent`
— pods up but not running the registered container, so the registry entry is
wrong, not a rollout) stays `0`. Status stays derived: a verified row reads
`verified` in `defects_v` because `verified_at` moved.

### tms defect overdue — the bounded wait (tms#158)

```
tms defect overdue [--window-days N] [--dry-run] [--json]
```

A fix may sit merged-but-unverified for **7 days** (`--window-days`): the
legitimate path is ~3 minutes, but a window is what separates "Image Updater is
slow" from "the deploy did not happen". Past the window, and only when the
running commit **provably predates** the merge (`behind` — `diverged` proves
non-ancestry only and escalates nothing), it files one issue in the app's repo
naming the app, the expected commit and the running one.

| arm | fact | action |
|---|---|---|
| `within-window` | merged less than N days ago | none — no cluster read |
| `not-deployed` | running commit provably predates the merge | files / `already-filed` / `would-file` / `dedupe-unchecked` |
| `deploy-unobservable` | the cluster proved nothing | none — unreadable is not failed (an outage or a rollout in flight — `kubectl-failure`, `gh-failure`, `repo-unreadable`, `no-running-pod`, `workloads-disagree` — exits 1; a permanent absence does not) |
| `deploy-observed` | the fix *is* running, the row is unstamped | none — the verifier's write converges it, not this sweep |

No database column is written: the defect id in the follow-up's title is the
dedupe key, so a second run finds its own issue and files nothing. The id is
matched in the title **or the body** — the generated title carries a
`merged 8d ago` age, and an operator tidying it must not re-arm escalation into
a duplicate per sweep. The dedupe
read has three outcomes — found, proven absent, and **could not check** (a gh
failure, an unparseable list, or a scan that returned its full 1000-issue page).
"Could not check" is `action=dedupe-unchecked`, exit `1` and **nothing filed**:
a daily sweep that read an outage as "no existing issue" would duplicate every
overdue row and report success.

`--state all` is the deliberate final-close contract: closing a follow-up ends
escalation for that row, and reopening it (or filing by hand) resumes it. The
sweep does not reopen or comment — that is a notification subsystem, explicitly
out of scope.

Exit `0` = every visited row got a decided arm, `1` = an undecided arm, a failed
filing, an unchecked dedupe, or a transient read failure, `2` = usage/DB error.

### tms defect sweep — re-testing what was verified (tms#159)

```
tms defect sweep [--dry-run] [--json]
```

`verified_at` is otherwise a permanent claim: the check passed the day it ran and
the register can never say otherwise. This sweep re-runs the detector of every
row that is verified and not already regressed — the issue's predicate verbatim,
`detector IS NOT NULL AND verified_at IS NOT NULL AND regressed_at IS NULL`.

| arm | fact | write |
|---|---|---|
| `regressed` | the detector fired again | sets `regressed_at`, bumps `regression_count` |
| `clear` | the detector ran, the condition is gone | none — the checked-and-clear report |
| `broken` | the check could not answer (crash, timeout, signal, unspawnable) | files a defect **against the detector**; the defect row is untouched |
| `unregistered` | the row names a detector nobody declared, or a fingerprint that cannot name one | none — nothing is run |
| `skipped-no-detector` | `detector IS NULL` | none — never a candidate |
| `skipped-unverified` | a detector exists, `verified_at IS NULL` | none — the verifier's row |

Every arm prints every run, zeros included:

```
counts candidates=2 checked=2 regressed=1 clear=1 broken=0 unregistered=0 skipped-no-detector=4 skipped-unverified=97
```

`checked` counts only rows whose detector was actually invoked
(`regressed + clear + broken`), so a night where every candidate is
`unregistered` reports `checked=0` — it does not look like a pass.
`skipped-no-detector` counts **every** detector-less row, not just merged ones:
migration 008 already makes `verified_at` without a detector impossible, so "can
never be re-checked" is exactly "has no detector", and counting only the merged
subset would hide the newest coverage holes.

Only the two regression columns move — deliberately **not** through
`record_defect()`, whose verified-row arm also bumps `recurrence_count`. A
regression is not a recurrence: `recurrence_count` and `last_seen_at` are
untouched, `status` stays derived, and a stamped `regressed_at` *is* the register
reopening the defect (no GitHub issue is reopened or commented on). The guarded
`UPDATE … WHERE … regressed_at IS NULL RETURNING` means a second night cannot
double-count one regression, and a sweep that loses the guard reports
`written=False reason=update-guarded` instead of claiming a stamp it did not make.

A **broken** check files a `logic` defect in the detector's owner repo
(`tms`) with `detector=None` and a `manual:<sha256>` fingerprint keyed on the
detector id only, so the second night is a `recurred` on one row rather than a
row per night per affected defect. The filing carries the reason and the check's
captured stderr.

Exit `0` = every candidate got a decided arm (a found regression is a successful
sweep, like intake's `recurred`); `1` = a broken or unregistered detector, or a
filing that failed — an incomplete sweep must not be success-shaped; `2` =
usage/DB error. `--dry-run` runs the checks and writes and files nothing.

#### The detector interface

A detector id resolves to a declared command and a result contract
(`tms/detectors.py`):

| exit | meaning |
|---|---|
| `0` | the condition is **present** — the defect is back |
| `1` | **absent** — checked, clear |
| anything else | the check itself is **broken** (crash, timeout, signal, unspawnable) |

The argv is a tuple of literals plus five placeholders expanded from the row —
`{detector}`, `{repo}`, `{signal}`, `{key}`, `{fingerprint}` — never a shell. An
undeclared placeholder is refused at declaration time, because a typo'd
`{fingerpint}` reaching a check as a literal makes it answer "absent" for the
truly wrong reason. Both live ids are declared (`pipeline-health`,
`distillery-silent-success`), each backed by its producer's
`--check <fingerprint>` mode, which re-asks that producer's own rules about the
one `(signal, stable-key)` the row names. Adding a detector is one `register()`
entry plus a command that honours the contract; an id that appears in the
register but not in `detectors.REGISTRY` sweeps as `unregistered`.

#### Nightly run

The cron entry is versioned at
[`scripts/cron/tms-defect-sweep.cron`](scripts/cron/tms-defect-sweep.cron):
**05:10 local time** (this host's cron runs America/New_York, so the entry sits
before the 06:50 deploy-drift probe and the 07:00 book/queue battery in the same
timezone — it deliberately does not set `TZ=UTC`), appending to
`/var/log/tms-defect-sweep.log` with the run's exit status on its own line.

It is **not installed by this repo**. Installing it into `/etc/cron.d` is an
operator action; the file's header carries the exact commands and the first-run
runbook (`--dry-run` first). Do not install it before the sweep and the detector
wiring are merged into the checkout `/usr/local/bin/tms` resolves to.

Nothing consumes that log yet — it is written for an operator to read and there
is no briefing line or alert on it, so a broken night is **recorded on disk**
before the morning jobs run, not surfaced to anyone. A consumer is a follow-up,
not something this entry provides.

### tms defect record-merge — the merge fact (tms#168)

```
tms defect record-merge <defect-id> [--dry-run] [--json]
tms defect record-merge --pending [--dry-run] [--json]
```

`defects_v` derives `fixed` from `merged_at IS NOT NULL`, and this is the only
writer of that column. The fact comes from the fix PR's **merge event** —
`gh pr view <fix_pr> --json state,mergedAt,mergeCommit`, then a containment
check (`gh api repos/<org>/<repo>/compare/<mergeCommit.oid>...<default-branch>`
→ `ahead` or `identical`). A named `fix_pr` is never treated as a merge, and no
other column moves: not `verified_at`, `deployed_sha`, `regressed_at`, the
counters, or status.

| arm | fact | write |
|---|---|---|
| `merged` | observed, contained merge event | sets `merged_at` |
| `already-recorded` | the row already holds a stamp | none (no gh call) |
| `unmerged` | `state=OPEN` | none |
| `fix-pr-closed` | `state=CLOSED` without merging | none |
| `unknown` | gh failure, missing PR, absent merge event, containment | none |

`--pending` sweeps every row with `fix_pr IS NOT NULL AND merged_at IS NULL`
and prints all five counts, zeros included. Exit `0` = every visited row got a
decided arm; `1` = at least one `unknown` (a gh outage must not be
success-shaped); `2` = usage, validation or database error. `--dry-run` takes
the arm and writes nothing. Merge commit, containment and reason are reported
but not stored — `deployed_sha` belongs to the verifier (#158).

### tms defect — defect register intake (tms#157)

```
tms defect --repo <r> --class <c> --fingerprint <f> --description <d>
           [--detector <id>] [--severity <s>] [--source <s>]
           [--introducing-pr <n>] [--introducing-commit <sha>]
           [--discovered-at <iso>] [--dry-run] [--json]
```

One row per `(repo, fingerprint)` forever: a second sighting bumps
`recurrence_count`, a sighting of a verified row sets `regressed_at`. Prints the
outcome (`inserted` / `recurred` / `regressed`) — never just an id. See
[docs/defect-intake.md](docs/defect-intake.md) for the fingerprint convention
and the producer contract.

### tms events — fleet dispatch metrics + review poller

```
tms events transitions    poll aoe + tmux panes, emit state-transition events
tms events stats           compute and print aggregate metrics report
tms events stats --json    machine-readable JSON output
tms events stats --since YYYY-MM-DD   filter from date
tms events stats --by-class          per-class (repo:dispatch_type) with rounds & cost (#112)
tms events stats --by-class --json   machine-readable per-class JSON (#112)
tms events scan-reviews    list open PRs lacking reviewer verdicts (#57)
tms events scan-reviews --dispatch    spawn tmq review for never-reviewed PRs
tms events sync-outcomes   resolve dispatch outcomes from GitHub → dispatch_outcomes (#119)
tms events sync-outcomes --since 7 --dry-run    bounded window, print-only
```

Every `tmq` dispatch appends an event record to `tms_review.events`
(postgres). `tms events transitions`
polls running sessions and emits transition events when `<<AGENT-STATE>>`
markers change. `tms events stats` reads the event log and computes:
- Issue→merge latency (p50/p90)
- Review rounds per PR
- BLOCKED frequency vs clean MERGE-READY
- Plan-gate fast-path rate
- Per-model outcome rates
- Per-class breakdown (`--by-class`): dispatches, pass-rate, median rounds,
  blocked-class distribution, median cost per merged PR (tms#112)

See [docs/events-format.md](docs/events-format.md) for the event log schema
and consumer guide.

### tmq — issue → agent dispatcher

```
tmq <repo> <num>                     dispatch pi on issue
tmq <repo> <num> --agent cc          use Claude Code
tmq <repo> <num> --type review       code review
tmq list                             known repos
```

## Architecture

```
tms (browse + manage)
├── session view — attach, kill, rename, clean stale
│   └── column ST: aoe Running/Waiting/Idle for aoe sessions
│       (or derived from pane cmd for raw tmux sessions)
├── issues view — browse GitHub issues, pipeline status, dispatch
├── new       — create GitHub issues (wraps gh issue create)
└── import    — wrap a legacy c/o/p scratch session as an aoe session

tmq (issue → agent spawn)
├── gh issue view → build prompt
├── git worktree add → isolate working tree
└── aoe add → spawn agent (appears in aoe dashboard)

aoe (Agent of Empires — monitoring)
├── session dashboard + web + mobile
└── status: Running / Waiting / Idle / Error / Stopped
```

Three tools, three layers. aoe manages sessions; tmq dispatches work; tms connects them.
The session→issue mapping in tms reads the worktree branch directly (via
`git -C <path> branch --show-current`) and falls back to parsing the aoe
title only when the session is on a main checkout.

## Event log (dispatch metrics)

Fleet-wide dispatch metrics are stored in postgres (migrated from JSONL, tms#65):

```
tms_review.events                 dispatch/transition/failed events (postgres)
/tmp/tmq-last-status-cache.json    transition detector state (ephemeral)
~/.local/state/tmq/events.jsonl.bak.YYYY-MM-DD  legacy JSONL (migrated 2026-07-12)
```

Event types: `dispatch` (tmq spawn), `dispatch_failed` (spawn failure),
`transition` (AGENT-STATE marker change). Full schema and consumer guide
in [docs/events-format.md](docs/events-format.md).

## Defect register

`tms_review.escaped_defects` is the fleet's defect register (revived in
tms#156): **one row per `(repo, fingerprint)` forever**, enforced by a partial
unique index for rows that carry a fingerprint. A bug that comes back bumps
`recurrence_count` — it never inserts a second row. Hand-filed pre-#156 rows
carry a `manual:` fingerprint derived from
`repo || defect_class || description`.

Intake has landed (#157): `record_defect()` in `tms/defects.py` is the upsert
path that enforces the one-row invariant for every row a **producer** or the
`tms defect` CLI files. `record_escaped_defect()` (the review-eval harness) is
unchanged and still writes NULL fingerprints, and those rows remain deliberately
unconstrained — do not assume the one-row invariant covers NULL-fingerprint rows.

`status` is **derived**, never written. It lives in `tms_review.defects_v`:

| status | the fact the row proves |
|---|---|
| `regressed` | `regressed_at` — a detector saw the bug come back after a merged fix |
| `verified` | `verified_at` + `deployed_sha` — the merged fix was observed **running** as exactly that commit (tms#158) |
| `fixed` | `merged_at` — a fix is merged |
| `fix-proposed` | `fix_pr` names a fix PR; the merge is unproven |
| `new` | discovery only |

`regressed` is a *current* state, not a history flag: the writer that verifies a
re-fix clears `regressed_at`, and `regression_count` keeps the history. The
counter is incremented **at detection, by either detection writer** — intake
(#157) when a producer re-sights a verified row, or the nightly sweep (#159,
`tms defect sweep`) when it re-runs a verified row's detector and the check fires
again — so one regression is counted once. The re-fix writer must not touch it
(migration 010 replaced the column comment that said the reverse; #158 owns the
clearing side; 013 names both detection writers in that comment). The sweep
deliberately leaves `recurrence_count`/`last_seen_at` alone — a regression is not
a recurrence. `detector`, `merged_at`,
`regressed_at` and the `verified_at`/`deployed_sha` pair are cross-checked by
constraints — a row cannot report a regression it has no detector for, nor a
regression/verification of a fix it never merged, and it cannot claim a
verification without the commit that was running (migration 011).

`detector` is nullable on purpose: a defect with no re-runnable check may not
claim automatic regression detection, and the schema enforces the
consequence (`regressed_at` requires `detector`). The naming convention is live
with intake (#157): a producer supplies `<detector>:<signal>:<stable-key>` and
intake rejects a detector-sourced fingerprint that is not prefixed with its own
detector id. Verification is #158; re-testing what was verified is the nightly
sweep (#159, below).

`introducing_pr` and `introducing_commit` are nullable too (migration 009), for
the same reason: a defect filed by a detector has **no introducing PR** to name,
and storing `0` or `''` to satisfy a NOT NULL would be exactly the fabricated
fact the `fix_pr`-is-not-`fixed` rule exists to prevent.

```bash
# Apply (documented path) — in order; an operator who stops at 008 leaves the
# register unable to accept a detector-filed row, one who stops at 009 leaves
# the regression counter documented as the re-fix writer's business, and one who
# stops at 010 leaves a verification free to claim a fix was running without
# recording which commit was running.
psql service=pg-superuser -f schema/migrations/008-defect-fingerprint.sql
psql service=pg-superuser -f schema/migrations/009-defect-intake-nullable.sql
psql service=pg-superuser -f schema/migrations/010-defect-regression-count-semantics.sql
psql service=pg-superuser -f schema/migrations/011-verification-requires-deployed-sha.sql
# 012 and 013 only refresh two column comments (both regression writers are now
# named, no semantics change). Comment-only, re-runnable, and applied by an
# operator after merge.
psql service=pg-superuser -f schema/migrations/012-defect-regression-writers.sql
psql service=pg-superuser -f schema/migrations/013-defect-regression-count-writers.sql

# What the register currently says
psql service=bogocat_ro \
  -c 'SELECT status, count(*) FROM tms_review.defects_v GROUP BY 1'
```

## Dependencies

- `tmux` — session substrate
- `fzf` — interactive picker
- `gh` — GitHub CLI (issue/PR queries + creation)
- `python3` — JSON processing
- `pytest` (dev) — `pip install pytest`
- `aoe` (optional) — session registration + status in Agent of Empires

## Development

```bash
# Run the test suite (fast — 137 tests, ~0.5s)
pytest tests/ -v

# The pre-push hook runs the same tests before allowing a push.
# To install (one-time):
git config core.hooksPath .githooks
# Bypass with `git push --no-verify` if needed.

# Test layout
#   lib/tms/                  Python modules extracted from bin/tms
#   tests/                    pytest test suite
#   .githooks/pre-push        version-controlled pre-push hook
```

The test suite guards the five P0/P1 regressions from PR #7's
multi-model review (cache-write races, bare `except`, `os.path.isdir`
vs worktrees, `re.match` vs `re.search`, branch-first false-positives).
See `tests/test_session_matcher.py` and `tests/test_cache_atomic_writes.py`
for the named regression tests.
