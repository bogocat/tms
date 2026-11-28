-- Migration: a verification must carry the sha that proves it (tms#158)
--
-- 008 made `verified_at` mean "detector passed on the deployed fix" and left
-- `deployed_sha` as *optional evidence*:
--
--   COMMENT ON COLUMN ...deployed_sha IS 'Commit/image sha the fix was actually
--   running as. Optional evidence — verification is gated on merged_at +
--   detector, not on this column.';
--
-- #158's verifier makes the sha the point: `verified_at` means "observed
-- running", and the row only proves that if it also records *what* was running.
-- A `verified_at` with a NULL `deployed_sha` is therefore an assertion about a
-- deployment with no deployment evidence — the same unsupported-assertion shape
-- 008's other CHECKs exist to refuse (`regressed_at` without a detector,
-- `verified_at` without a merge). It becomes a schema constraint so that no
-- writer, present or future, can produce it:
--
--   verified_at IS NULL OR deployed_sha IS NOT NULL
--
-- What this does NOT constrain:
--
--   * `deployed_sha` without `verified_at` — evidence can exist before a
--     verdict. A future writer that records "what is running" without claiming
--     the fix is in it stays legal (nothing writes that today).
--   * the shape of the sha. It is whatever the evidence said — a 40-char commit
--     sha from the verifier, or a post-mortem's short sha. Constraining the
--     format would reject rows whose provenance is a human, and the register's
--     job is to record what was observed, not to force one reader's format.
--   * timestamp ordering (merged_at <= verified_at). A verification observed
--     before the merge is nonsense, but the verifier cannot write it (it is
--     written from the merged row), and a CHECK here would only fire on a
--     backfill. Note it; do not enforce it.
--
-- Applied state: no live row is affected — every row's `verified_at` is NULL
-- (checked 2026-11-28: the register's one merged row is `fixed`, with
-- verified_at and deployed_sha both NULL and `detector` NULL, so 008's detector
-- gate keeps it unverifiable until a detector exists for it).
--
-- Applied by: psql service=pg-superuser -f schema/migrations/011-verification-requires-deployed-sha.sql
--
-- Re-runnable: the ADD CONSTRAINT is guarded by a pg_constraint lookup and the
-- COMMENTs replace themselves, so a second apply is a no-op.

BEGIN;

-- ── 1. the invariant ─────────────────────────────────────────────

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conname = 'escaped_defects_verification_requires_sha'
           AND conrelid = 'tms_review.escaped_defects'::regclass
    ) THEN
        ALTER TABLE tms_review.escaped_defects
            ADD CONSTRAINT escaped_defects_verification_requires_sha
            CHECK (verified_at IS NULL OR deployed_sha IS NOT NULL);
    END IF;
END
$$;

-- ── 2. the columns now say what they mean ────────────────────────
--
-- 008's prose is superseded, not edited: that file is the record of what #156
-- shipped and it is already applied. The live comment is what a future author
-- reads *instead of* the code, so the live comment is what has to change
-- (same reasoning as 010's correction of `regression_count`).

COMMENT ON COLUMN tms_review.escaped_defects.verified_at IS
    'When the merged fix was observed RUNNING, not when it merged. Written by the verifier (tms#158) together with deployed_sha, from the image the running pod serves — never from a manifest, where kustomize''s newTag and a stalled Image Updater both lie. Requires merged_at and detector (008 CHECKs) and deployed_sha (011 CHECK). Carries no precedence over regressed_at: defects_v reports regressed first.';

COMMENT ON COLUMN tms_review.escaped_defects.deployed_sha IS
    'The commit actually serving traffic when verified_at was set, resolved from the running pod''s image (image tag → repo commit). Evidence, not decoration: 011 requires it whenever verified_at is set. Contains the merge commit rather than equalling it — a later deploy of an unrelated commit still runs the fix.';

COMMENT ON VIEW tms_review.defects_v IS
    'Defect register with derived status (regressed > verified > fixed > fix-proposed > new). Status is never written — it is computed from regressed_at/verified_at/merged_at/fix_pr. One row per (repo, fingerprint), forever. `verified` means the fix was observed RUNNING as deployed_sha (tms#158), not merely merged.';

COMMIT;
