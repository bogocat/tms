-- Migration: regression_count's comment names both detection writers (tms#159)
--
-- 010 corrected this column's comment to say the counter moves at DETECTION, and
-- named defect INTAKE (#157) as the writer. tms#159 added a SECOND detection
-- writer: the nightly regression sweep, whose guarded UPDATE is
--
--     SET regressed_at = %s, regression_count = regression_count + 1
--
-- (`lib/tms/defect_sweep.py`, `_WRITE_SQL`). 012 superseded the `regressed_at`
-- comment to name both writers but deliberately left this one alone — it even
-- pins that it does not restate this contract — so the live comment still names
-- one of the two writers, and contradicts 012's "set by one of TWO detection
-- writers" the moment anyone reads the two comments together.
--
-- WHAT CHANGES: the writer list.
--
-- WHAT DOES NOT CHANGE (stated in the new comment so this correction cannot be
-- read as a semantic change):
--
--   * the counter moves at DETECTION only — the sighting of a verified row that
--     sets `regressed_at` — by whichever detection writer observed it;
--   * one regression is counted once;
--   * the re-fix writer (#158) clears `regressed_at` when a re-fix is verified
--     and MUST NOT increment this counter;
--   * `recurrence_count` is a different fact (a re-sighting of a known bug, not
--     a regression) and is untouched by either detection writer's regression
--     arm. `defect_sweep` writes only `regressed_at` + `regression_count`
--     precisely so it cannot inflate `recurrence_count`.
--
-- Comment-only and re-runnable: `COMMENT ON` replaces, so applying it twice is a
-- no-op. No table, index, constraint, grant or row is touched, and nothing here
-- reads the register.
--
-- NOT applied by the PR that ships this file: an operator applies it after merge,
-- the same as 012.
--
-- Applied by: psql service=pg-superuser -f schema/migrations/013-defect-regression-count-writers.sql
--
-- ROLLBACK — not executed by this file. The block below is the exact statement
-- that restores 010's text, kept inside comment markers so a copy-paste cannot
-- run it by accident; `tests/test_defect_register_migration.py` extracts the
-- block, applies it on a scratch database and asserts the comment comes back
-- byte-for-byte. The markers are machine-read: keep them.
--
-- ROLLBACK-BEGIN
-- COMMENT ON COLUMN tms_review.escaped_defects.regression_count IS
--     'Number of regressions recorded for this fingerprint. Incremented by defect INTAKE (#157) at DETECTION: the sighting of a verified row that sets regressed_at. The re-fix writer (#158/#159) clears regressed_at when a re-fix is verified and must NOT increment this counter — one regression is counted once, at the moment a detector saw it come back.';
-- ROLLBACK-END

BEGIN;

COMMENT ON COLUMN tms_review.escaped_defects.regression_count IS
    'Number of regressions recorded for this fingerprint. Incremented at DETECTION by either detection writer: defect INTAKE (#157) when a producer re-sights a verified row, and the nightly regression SWEEP (#159, lib/tms/defect_sweep.py) when it re-runs a verified row''s detector and the check fires again. A regression is counted once, at the moment a detector saw it come back; the re-fix writer (#158) clears regressed_at when a re-fix is verified and must NOT increment this counter. recurrence_count is a separate fact (a re-sighting of a known bug) and is not touched by a regression.';

COMMIT;
