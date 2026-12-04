-- Migration: name every writer of `regressed_at` (tms#159)
--
-- 010's column comment says `regressed_at` is set by defect INTAKE (#157) at
-- detection. Since tms#159 there is a **second detection writer**: the nightly
-- regression sweep, which re-runs the detector of a verified row and stamps
-- `regressed_at` when the check fires again. The live comment is documentation a
-- future author reads *instead of* the code, and it now names one of two
-- writers — so a re-fix author could reasonably conclude the sweep's stamps are
-- intake's business, and nothing in the database would contradict them.
--
-- What does NOT change: `regression_count` semantics. One regression is counted
-- once, at detection, by whichever detection writer observed it (intake on a
-- producer sighting, the sweep on a re-check); the re-fix writer clears
-- `regressed_at` and must not touch the counter. 010's comment on
-- `regression_count` is left exactly as it is.
--
-- 010's comments are not edited: that migration is applied and is the record of
-- what #156/#157 shipped. This one supersedes the `regressed_at` comment only.
--
-- Comment-only, and re-runnable: `COMMENT ON` replaces, so applying it twice is
-- a no-op. No table, index, constraint or row is touched.
--
-- Applied by: psql service=pg-superuser -f schema/migrations/012-defect-regression-writers.sql

BEGIN;

COMMENT ON COLUMN tms_review.escaped_defects.regressed_at IS
    'When a detector last observed the defect after a merged fix. Set by one of TWO detection writers: defect INTAKE (#157) when a producer re-sights a verified row, and the nightly regression SWEEP (#159, lib/tms/defect_sweep.py) when it re-runs a verified row''s detector and the check fires again. Requires detector IS NOT NULL and merged_at IS NOT NULL (CHECKs). A current state, not a history flag: the re-fix writer clears it once a re-fix is verified, leaving regression_count to preserve the history.';

COMMIT;
