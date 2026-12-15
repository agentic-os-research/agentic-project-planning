-- SPDX-License-Identifier: GPL-3.0-only
-- Copyright (C) 2026 James Morris
-- Durable, WAL-enabled SQLite schema for autonomous multi-agent PM governance.
-- Note: Per-connection PRAGMAs (`foreign_keys = ON`, `busy_timeout = 5000`) must
-- be enabled on every writer connection (`scripts/pm_ctl.py` enforces this).
-- WAL requires a local filesystem supporting shared-memory locking; do not place the DB on network shares.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS milestones (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(id) > 0),
    seq INTEGER NOT NULL UNIQUE CHECK (seq >= 0),
    title TEXT NOT NULL CHECK (length(title) > 0),
    status TEXT NOT NULL CHECK (status IN ('PLANNED', 'ACTIVE', 'REVIEW_CHECKPOINT', 'COMPLETED', 'DESCOPED')),
    est_credits_min INTEGER NOT NULL CHECK (est_credits_min >= 0),
    est_credits_max INTEGER NOT NULL CHECK (est_credits_max >= est_credits_min),
    credit_ceiling REAL CHECK (credit_ceiling IS NULL OR credit_ceiling > 0.0),
    actual_credits REAL NOT NULL DEFAULT 0.0 CHECK (actual_credits >= 0.0),
    summary TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    milestone_id TEXT NOT NULL REFERENCES milestones(id),
    decision TEXT NOT NULL CHECK (decision IN ('CONTINUE', 'RESCOPE', 'PAUSE', 'KILL')),
    decided_by TEXT NOT NULL CHECK (length(decided_by) > 0),
    credits_spent REAL NOT NULL CHECK (credits_spent >= 0.0),
    notes TEXT NOT NULL,
    decided_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS workstreams (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(id) > 0),
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'PAUSED', 'COMPLETED', 'CANCELLED')),
    owned_paths TEXT NOT NULL,
    primary_tier TEXT NOT NULL,
    worktree_dir TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(id) > 0),
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PROPOSED', 'ACCEPTED', 'SUPERSEDED')),
    summary TEXT NOT NULL,
    decided_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS opens (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(id) > 0),
    title TEXT NOT NULL,
    impact TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED', 'DEFERRED')),
    target_milestone TEXT NOT NULL REFERENCES milestones(id),
    closure_experiment TEXT NOT NULL,
    resolution TEXT,
    CHECK (status != 'CLOSED' OR (resolution IS NOT NULL AND length(resolution) > 0))
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(id) > 0),
    milestone_id TEXT NOT NULL REFERENCES milestones(id),
    workstream_id TEXT NOT NULL REFERENCES workstreams(id),
    title TEXT NOT NULL CHECK (length(title) > 0),
    status TEXT NOT NULL DEFAULT 'QUEUED' CHECK (
        status IN ('QUEUED', 'IN_PROGRESS', 'VERIFYING', 'REVIEWING', 'MERGED', 'ESCALATED', 'BLOCKED', 'CANCELLED')
    ),
    assigned_tier TEXT NOT NULL CHECK (assigned_tier IN (
        'TIER_PLAN_REVIEW',
        'TIER_CORE_SYSTEMS',
        'TIER_BOUNDED_IMPL',
        'TIER_DRIFT_AUDIT',
        'TIER_MECHANICAL',
        'TIER_ADVERSARIAL_SEC',
        'TIER_MECHANICAL_SEC'
    )),
    assigned_model TEXT NOT NULL CHECK (length(assigned_model) > 0),
    assigned_family TEXT NOT NULL CHECK (length(assigned_family) > 0),
    lease_owner TEXT,
    lease_generation INTEGER NOT NULL DEFAULT 0 CHECK (lease_generation >= 0),
    lease_expires_at TEXT,
    escalation_round INTEGER NOT NULL DEFAULT 0 CHECK (escalation_round >= 0),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0 AND attempts <= 3),
    remediates_review_id INTEGER REFERENCES reviews(id),
    drift_exempt INTEGER NOT NULL DEFAULT 0 CHECK (drift_exempt IN (0, 1)),
    allow_reassignment INTEGER NOT NULL DEFAULT 0 CHECK (allow_reassignment IN (0, 1)),
    verify_nonce INTEGER NOT NULL DEFAULT 0 CHECK (verify_nonce >= 0),
    verification_cmd TEXT NOT NULL CHECK (length(verification_cmd) > 0),
    verified_sha TEXT,
    commit_sha TEXT,
    merge_seq INTEGER UNIQUE,
    credits_used REAL NOT NULL DEFAULT 0.0 CHECK (credits_used >= 0.0),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS task_deps (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on_task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    PRIMARY KEY (task_id, depends_on_task_id),
    CHECK (task_id != depends_on_task_id)
);

DROP TRIGGER IF EXISTS trg_task_deps_forbid_update;
CREATE TRIGGER trg_task_deps_forbid_update
BEFORE UPDATE ON task_deps
BEGIN
    SELECT RAISE(ABORT, 'TASK_DEPS_IMMUTABLE: delete and re-insert edges instead of updating in place');
END;

DROP TRIGGER IF EXISTS trg_task_deps_no_cycles;
CREATE TRIGGER trg_task_deps_no_cycles
BEFORE INSERT ON task_deps
BEGIN
    SELECT RAISE(ABORT, 'DEPENDENCY_ON_MERGED_OR_UNSETTLED_TASK: cannot add prerequisites to a MERGED task or a task with an unsettled merge_intent')
    WHERE EXISTS (SELECT 1 FROM tasks WHERE id = NEW.task_id AND status = 'MERGED')
       OR EXISTS (SELECT 1 FROM merge_intents mi WHERE mi.task_id = NEW.task_id AND mi.settled = 0);

    SELECT RAISE(ABORT, 'DEPENDENCY_CYCLE: inserting edge would create a cycle in task_deps')
    WHERE EXISTS (
        WITH RECURSIVE reach(id) AS (
            SELECT NEW.depends_on_task_id
            UNION
            SELECT d.depends_on_task_id FROM task_deps d JOIN reach r ON d.task_id = r.id
        )
        SELECT 1 FROM reach WHERE id = NEW.task_id
    );
END;

CREATE TABLE IF NOT EXISTS task_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    escalation_round INTEGER NOT NULL CHECK (escalation_round >= 0),
    attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1 AND attempt_number <= 3),
    candidate_sha TEXT,
    stage TEXT NOT NULL CHECK (stage IN ('IMPLEMENT', 'VERIFY', 'REVIEW')),
    credits_spent REAL NOT NULL DEFAULT 0.0 CHECK (credits_spent >= 0.0),
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (task_id, escalation_round, attempt_number)
);

CREATE TABLE IF NOT EXISTS escalation_resolutions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    resolved_round INTEGER NOT NULL CHECK (resolved_round >= 0),
    resolved_by TEXT NOT NULL CHECK (length(resolved_by) > 0),
    resolution TEXT NOT NULL CHECK (length(resolution) > 0),
    new_tier TEXT,
    new_model TEXT,
    new_family TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (task_id, resolved_round)
);

CREATE TABLE IF NOT EXISTS merge_intents (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id),
    intent_token TEXT NOT NULL UNIQUE CHECK (length(intent_token) > 0),
    git_common_dir TEXT NOT NULL CHECK (length(git_common_dir) > 0),
    git_repo TEXT NOT NULL CHECK (length(git_repo) > 0),
    ff_branch TEXT NOT NULL CHECK (length(ff_branch) > 0),
    old_sha TEXT NOT NULL CHECK (length(old_sha) > 0),
    new_sha TEXT NOT NULL CHECK (length(new_sha) > 0),
    credits REAL NOT NULL DEFAULT 0.0 CHECK (credits >= 0.0),
    ref_applied INTEGER NOT NULL DEFAULT 0 CHECK (ref_applied IN (0, 1)),
    settled INTEGER NOT NULL DEFAULT 0 CHECK (settled IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Block ANY new merge_intent globally across the ledger while another unsettled intent exists
-- so merge_seq order always matches Git order (and legacy multi-intent DBs can still upgrade
-- triggers and drain existing unsettled rows before installing idx_merge_intents_single_unsettled).
DROP INDEX IF EXISTS idx_merge_intents_one_unsettled_per_ref;

DROP TRIGGER IF EXISTS trg_merge_intents_block_while_ref_unsettled;
CREATE TRIGGER trg_merge_intents_block_while_ref_unsettled
BEFORE INSERT ON merge_intents
WHEN EXISTS (
    SELECT 1 FROM merge_intents mi
    WHERE mi.settled = 0
      AND mi.task_id != NEW.task_id
)
BEGIN
    SELECT RAISE(ABORT, 'REF_RESERVED_BY_UNSETTLED_INTENT: reconcile existing unsettled merge_intent first');
END;

-- Block reclaiming, failing, re-verifying, or cancelling a task that has an unsettled merge_intent,
-- while allowing accounting-only updates (such as credits_used from a priced review veto).
DROP TRIGGER IF EXISTS trg_tasks_hold_unsettled_merge_intent;
CREATE TRIGGER trg_tasks_hold_unsettled_merge_intent
BEFORE UPDATE OF status, lease_owner, lease_generation, verified_sha, commit_sha, attempts, escalation_round ON tasks
WHEN NEW.status != 'MERGED'
  AND EXISTS (SELECT 1 FROM merge_intents mi WHERE mi.task_id = OLD.id AND mi.settled = 0)
BEGIN
    SELECT RAISE(ABORT, 'UNSETTLED_MERGE_INTENT: reconcile pending merge before modifying or reclaiming task');
END;

CREATE TABLE IF NOT EXISTS spend_events (
    idempotency_key TEXT PRIMARY KEY NOT NULL CHECK (length(idempotency_key) > 0),
    milestone_id TEXT NOT NULL REFERENCES milestones(id),
    task_id TEXT REFERENCES tasks(id),
    credits REAL NOT NULL CHECK (credits >= 0.0),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

DROP TRIGGER IF EXISTS trg_spend_events_apply;
CREATE TRIGGER trg_spend_events_apply
AFTER INSERT ON spend_events
BEGIN
    UPDATE milestones
    SET actual_credits = actual_credits + NEW.credits
    WHERE id = NEW.milestone_id;

    UPDATE tasks
    SET credits_used = credits_used + NEW.credits,
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE NEW.task_id IS NOT NULL AND id = NEW.task_id;
END;

CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_key TEXT NOT NULL UNIQUE CHECK (length(review_key) > 0),
    milestone_id TEXT NOT NULL REFERENCES milestones(id),
    review_type TEXT NOT NULL CHECK (review_type IN (
        'PROJECT_REALISM',
        'CROSS_FAMILY_DIFF',
        'DRIFT_SCOPE_AUDIT',
        'ADVERSARIAL_SECURITY',
        'MECHANICAL_SECURITY_SCAN'
    )),
    task_id TEXT REFERENCES tasks(id),
    lease_generation INTEGER CHECK (lease_generation IS NULL OR lease_generation >= 1),
    escalation_round INTEGER NOT NULL DEFAULT 0 CHECK (escalation_round >= 0),
    attempt_index INTEGER NOT NULL DEFAULT 0 CHECK (attempt_index >= 0),
    candidate_sha TEXT NOT NULL CHECK (length(candidate_sha) > 0),
    covered_through_merge_seq INTEGER CHECK (covered_through_merge_seq IS NULL OR covered_through_merge_seq >= 1),
    reviewer_tier TEXT NOT NULL CHECK (reviewer_tier IN (
        'TIER_PLAN_REVIEW',
        'TIER_CORE_SYSTEMS',
        'TIER_BOUNDED_IMPL',
        'TIER_DRIFT_AUDIT',
        'TIER_ADVERSARIAL_SEC',
        'TIER_MECHANICAL_SEC'
    )),
    reviewer_model TEXT NOT NULL CHECK (length(reviewer_model) > 0),
    reviewer_family TEXT NOT NULL CHECK (length(reviewer_family) > 0),
    verdict TEXT NOT NULL CHECK (verdict IN ('PASS', 'PASS_WITH_MINOR_NOTES', 'CHANGES_REQUIRED')),
    p0_count INTEGER NOT NULL DEFAULT 0 CHECK (p0_count >= 0),
    p1_count INTEGER NOT NULL DEFAULT 0 CHECK (p1_count >= 0),
    credits_spent REAL NOT NULL DEFAULT 0.0 CHECK (credits_spent >= 0.0),
    report_path TEXT NOT NULL CHECK (length(report_path) > 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (
        (verdict = 'CHANGES_REQUIRED')
        OR (p0_count = 0 AND p1_count = 0)
    )
);

CREATE TABLE IF NOT EXISTS governance_state (
    id INTEGER PRIMARY KEY NOT NULL CHECK (id = 1),
    drift_threshold INTEGER NOT NULL DEFAULT 3 CHECK (drift_threshold >= 1),
    audited_through_merge_seq INTEGER NOT NULL DEFAULT 0 CHECK (audited_through_merge_seq >= 0),
    next_merge_seq INTEGER NOT NULL DEFAULT 1 CHECK (next_merge_seq >= 1),
    require_distinct_family INTEGER NOT NULL DEFAULT 1 CHECK (require_distinct_family IN (0, 1)),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

INSERT OR IGNORE INTO governance_state (id, drift_threshold, audited_through_merge_seq, next_merge_seq, require_distinct_family)
VALUES (1, 3, 0, 1, 1);

DROP TRIGGER IF EXISTS trg_protect_governance_singleton;
CREATE TRIGGER trg_protect_governance_singleton
BEFORE DELETE ON governance_state
BEGIN
    SELECT RAISE(ABORT, 'GOVERNANCE_STATE_PROTECTED: singleton row cannot be deleted');
END;

-- Validate remediates_review_id on tasks (must reference an OUTSTANDING CHANGES_REQUIRED DRIFT_SCOPE_AUDIT).
DROP TRIGGER IF EXISTS trg_tasks_validate_remediation_ref_insert;
CREATE TRIGGER trg_tasks_validate_remediation_ref_insert
BEFORE INSERT ON tasks
WHEN NEW.remediates_review_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1 FROM reviews r
      JOIN governance_state g ON g.id = 1
      WHERE r.id = NEW.remediates_review_id
        AND r.review_type = 'DRIFT_SCOPE_AUDIT'
        AND r.verdict = 'CHANGES_REQUIRED'
        AND r.covered_through_merge_seq > g.audited_through_merge_seq
  )
BEGIN
    SELECT RAISE(ABORT, 'INVALID_REMEDIATION_REF: remediates_review_id must point to an outstanding failed DRIFT_SCOPE_AUDIT');
END;

DROP TRIGGER IF EXISTS trg_tasks_validate_remediation_ref_update;
CREATE TRIGGER trg_tasks_validate_remediation_ref_update
BEFORE UPDATE OF remediates_review_id ON tasks
WHEN NEW.remediates_review_id IS NOT NULL
  AND NOT EXISTS (
      SELECT 1 FROM reviews r
      JOIN governance_state g ON g.id = 1
      WHERE r.id = NEW.remediates_review_id
        AND r.review_type = 'DRIFT_SCOPE_AUDIT'
        AND r.verdict = 'CHANGES_REQUIRED'
        AND r.covered_through_merge_seq > g.audited_through_merge_seq
  )
BEGIN
    SELECT RAISE(ABORT, 'INVALID_REMEDIATION_REF: remediates_review_id must point to an outstanding failed DRIFT_SCOPE_AUDIT');
END;

DROP TRIGGER IF EXISTS trg_tasks_insert_queued_only;
CREATE TRIGGER trg_tasks_insert_queued_only
BEFORE INSERT ON tasks
WHEN NEW.status != 'QUEUED' OR NEW.attempts != 0 OR NEW.escalation_round != 0
  OR NEW.commit_sha IS NOT NULL OR NEW.verified_sha IS NOT NULL OR NEW.merge_seq IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'INVALID_TASK_INSERT: tasks must be inserted in QUEUED state with attempts=0');
END;

-- Make MERGED and CANCELLED strictly terminal (allow only the one-time merge_seq stamp and credits_used updates).
DROP TRIGGER IF EXISTS trg_tasks_terminal_states;
CREATE TRIGGER trg_tasks_terminal_states
BEFORE UPDATE ON tasks
WHEN OLD.status IN ('MERGED', 'CANCELLED')
  AND NOT (
      OLD.status = 'MERGED'
      AND NEW.status = 'MERGED'
      AND OLD.merge_seq IS NULL
      AND NEW.merge_seq IS NOT NULL
      AND COALESCE(NEW.commit_sha, '') = COALESCE(OLD.commit_sha, '')
      AND COALESCE(NEW.verified_sha, '') = COALESCE(OLD.verified_sha, '')
      AND NEW.attempts = OLD.attempts
      AND NEW.escalation_round = OLD.escalation_round
  )
  AND (
      NEW.status != OLD.status
      OR COALESCE(NEW.commit_sha, '') != COALESCE(OLD.commit_sha, '')
      OR COALESCE(NEW.verified_sha, '') != COALESCE(OLD.verified_sha, '')
      OR COALESCE(NEW.merge_seq, -1) != COALESCE(OLD.merge_seq, -1)
      OR NEW.drift_exempt != OLD.drift_exempt
      OR NEW.attempts != OLD.attempts
      OR NEW.escalation_round != OLD.escalation_round
  )
BEGIN
    SELECT RAISE(ABORT, 'TERMINAL_TASK_STATE: MERGED and CANCELLED tasks cannot transition or alter state');
END;

DROP TRIGGER IF EXISTS trg_tasks_freeze_assignment;
CREATE TRIGGER trg_tasks_freeze_assignment
BEFORE UPDATE ON tasks
WHEN OLD.status != 'QUEUED'
  AND (NEW.assigned_tier != OLD.assigned_tier OR NEW.assigned_model != OLD.assigned_model OR NEW.assigned_family != OLD.assigned_family)
  AND NEW.allow_reassignment = 0
BEGIN
    SELECT RAISE(ABORT, 'ASSIGNMENT_FROZEN: cannot alter tier/model/family outside escalation resolution');
END;

DROP TRIGGER IF EXISTS trg_tasks_hold_escalated;
CREATE TRIGGER trg_tasks_hold_escalated
BEFORE UPDATE OF status ON tasks
WHEN OLD.status = 'ESCALATED' AND NEW.status NOT IN ('ESCALATED', 'CANCELLED')
  AND NEW.escalation_round = OLD.escalation_round
BEGIN
    SELECT RAISE(ABORT, 'ESCALATION_LOCKED: insert into escalation_resolutions before resuming an ESCALATED task');
END;

-- Validate and apply task_failures only on in-flight tasks matching current round & attempt.
DROP TRIGGER IF EXISTS trg_validate_task_failure;
CREATE TRIGGER trg_validate_task_failure
BEFORE INSERT ON task_failures
BEGIN
    SELECT RAISE(ABORT, 'FAILURE_NOT_IN_FLIGHT: task must be IN_PROGRESS, VERIFYING, or REVIEWING to record a failure')
    WHERE NOT EXISTS (
        SELECT 1 FROM tasks t
        WHERE t.id = NEW.task_id
          AND t.status IN ('IN_PROGRESS', 'VERIFYING', 'REVIEWING')
          AND t.escalation_round = NEW.escalation_round
          AND t.attempts + 1 = NEW.attempt_number
    );
END;

DROP TRIGGER IF EXISTS trg_record_failure_and_escalate;
CREATE TRIGGER trg_record_failure_and_escalate
AFTER INSERT ON task_failures
BEGIN
    UPDATE tasks
    SET attempts = NEW.attempt_number,
        status = CASE WHEN NEW.attempt_number >= 3 THEN 'ESCALATED' ELSE 'QUEUED' END,
        verified_sha = NULL,
        commit_sha = NULL,
        lease_owner = NULL,
        lease_expires_at = NULL,
        credits_used = credits_used + NEW.credits_spent,
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE id = NEW.task_id;

    UPDATE milestones
    SET actual_credits = actual_credits + NEW.credits_spent
    WHERE id = (SELECT milestone_id FROM tasks WHERE id = NEW.task_id);
END;

-- Apply authorized escalation resolution: advance escalation_round, reset attempts to 0, re-queue.
DROP TRIGGER IF EXISTS trg_apply_escalation_resolution;
CREATE TRIGGER trg_apply_escalation_resolution
BEFORE INSERT ON escalation_resolutions
BEGIN
    SELECT RAISE(ABORT, 'TASK_NOT_ESCALATED: escalation_resolutions requires task in ESCALATED state at matching round')
    WHERE NOT EXISTS (
        SELECT 1 FROM tasks t
        WHERE t.id = NEW.task_id AND t.status = 'ESCALATED' AND t.escalation_round = NEW.resolved_round
    );
END;

DROP TRIGGER IF EXISTS trg_apply_escalation_resolution_after;
CREATE TRIGGER trg_apply_escalation_resolution_after
AFTER INSERT ON escalation_resolutions
BEGIN
    UPDATE tasks
    SET allow_reassignment = 1,
        assigned_tier = COALESCE(NEW.new_tier, assigned_tier),
        assigned_model = COALESCE(NEW.new_model, assigned_model),
        assigned_family = COALESCE(NEW.new_family, assigned_family),
        escalation_round = NEW.resolved_round + 1,
        attempts = 0,
        verified_sha = NULL,
        commit_sha = NULL,
        status = 'QUEUED',
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE id = NEW.task_id;

    UPDATE tasks SET allow_reassignment = 0 WHERE id = NEW.task_id;
END;

-- Validate reviews: active attempt/generation binding, cross-family check, and DRIFT_SCOPE_AUDIT rules.
DROP TRIGGER IF EXISTS trg_reviews_validate_insert;
CREATE TRIGGER trg_reviews_validate_insert
BEFORE INSERT ON reviews
BEGIN
    SELECT RAISE(ABORT, 'STALE_TASK_REVIEW: task review must match current REVIEWING task round, attempt, lease_generation, and milestone')
    WHERE NEW.task_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM tasks t
          WHERE t.id = NEW.task_id
            AND t.milestone_id = NEW.milestone_id
            AND t.status = 'REVIEWING'
            AND t.escalation_round = NEW.escalation_round
            AND t.attempts = NEW.attempt_index
            AND (NEW.lease_generation IS NOT NULL AND t.lease_generation = NEW.lease_generation)
            AND t.verified_sha = NEW.candidate_sha
      );

    SELECT RAISE(ABORT, 'SELF_FAMILY_REVIEW_FORBIDDEN: CROSS_FAMILY_DIFF reviewer_family and model must differ from author')
    WHERE NEW.review_type = 'CROSS_FAMILY_DIFF' AND NEW.task_id IS NOT NULL
      AND EXISTS (
          SELECT 1 FROM tasks t
          WHERE t.id = NEW.task_id
            AND (
                t.assigned_model = NEW.reviewer_model
                OR (
                    COALESCE((SELECT require_distinct_family FROM governance_state WHERE id = 1), 1) = 1
                    AND t.assigned_family = NEW.reviewer_family
                )
            )
      );

    SELECT RAISE(ABORT, 'INVALID_DRIFT_AUDIT_TIER: DRIFT_SCOPE_AUDIT requires reviewer_tier = TIER_DRIFT_AUDIT')
    WHERE NEW.review_type = 'DRIFT_SCOPE_AUDIT' AND NEW.reviewer_tier != 'TIER_DRIFT_AUDIT';

    SELECT RAISE(ABORT, 'INVALID_DRIFT_AUDIT_TARGET: DRIFT_SCOPE_AUDIT must specify valid covered_through_merge_seq and matching merged commit_sha')
    WHERE NEW.review_type = 'DRIFT_SCOPE_AUDIT'
      AND (
          NEW.covered_through_merge_seq IS NULL
          OR NOT EXISTS (
              SELECT 1 FROM tasks m
              WHERE m.merge_seq = NEW.covered_through_merge_seq
                AND m.commit_sha = NEW.candidate_sha
          )
      );
END;

DROP TRIGGER IF EXISTS trg_reviews_charge_credits;
CREATE TRIGGER trg_reviews_charge_credits
AFTER INSERT ON reviews
WHEN NEW.credits_spent > 0
BEGIN
    UPDATE milestones
    SET actual_credits = actual_credits + NEW.credits_spent
    WHERE id = NEW.milestone_id;

    UPDATE tasks
    SET credits_used = credits_used + NEW.credits_spent,
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE NEW.task_id IS NOT NULL AND id = NEW.task_id;
END;

-- Block verifying or merging into a non-ACTIVE or PAUSE/KILL-gated milestone,
-- EXCEPT when settling a merge_intent where ref_applied = 1 (Git ref ALREADY moved before crash).
DROP TRIGGER IF EXISTS trg_tasks_block_frozen_milestone_progress;
CREATE TRIGGER trg_tasks_block_frozen_milestone_progress
BEFORE UPDATE OF status, verified_sha ON tasks
WHEN NEW.status IN ('VERIFYING', 'REVIEWING', 'MERGED')
  AND NOT (
      NEW.status = 'MERGED'
      AND EXISTS (SELECT 1 FROM merge_intents mi WHERE mi.task_id = NEW.id AND mi.new_sha = NEW.commit_sha AND mi.settled = 0 AND mi.ref_applied = 1)
  )
BEGIN
    SELECT RAISE(ABORT, 'MILESTONE_NOT_ACTIVE_OR_HALTED: milestone must be ACTIVE and not PAUSE/KILL-gated')
    WHERE NOT EXISTS (
        SELECT 1 FROM milestones m
        WHERE m.id = NEW.milestone_id
          AND m.status = 'ACTIVE'
          AND COALESCE(
              (SELECT c.decision NOT IN ('PAUSE', 'KILL') FROM checkpoints c WHERE c.milestone_id = m.id ORDER BY c.id DESC LIMIT 1),
              1
          ) = 1
    );
END;

DROP TRIGGER IF EXISTS trg_tasks_validate_merge;
CREATE TRIGGER trg_tasks_validate_merge
BEFORE UPDATE OF status ON tasks
WHEN NEW.status = 'MERGED' AND OLD.status != 'MERGED'
BEGIN
    SELECT RAISE(ABORT, 'UNSETTLED_OTHER_MERGE_INTENT: reconcile existing unsettled merge_intent before merging another task')
    WHERE NOT EXISTS (
        SELECT 1 FROM merge_intents mi_self
        WHERE mi_self.task_id = NEW.id AND mi_self.new_sha = NEW.commit_sha AND mi_self.settled = 0 AND mi_self.ref_applied = 1
    )
      AND EXISTS (
        SELECT 1 FROM merge_intents mi WHERE mi.settled = 0 AND mi.task_id != NEW.id
    );

    SELECT RAISE(ABORT, 'INVALID_MERGE_SOURCE_STATE: task must be in REVIEWING state to transition to MERGED')
    WHERE OLD.status != 'REVIEWING';

    SELECT RAISE(ABORT, 'UNMET_DEPENDENCY: prerequisite task in task_deps is not MERGED')
    WHERE EXISTS (
        SELECT 1 FROM task_deps d
        JOIN tasks dep ON dep.id = d.depends_on_task_id
        WHERE d.task_id = NEW.id AND dep.status != 'MERGED'
    );

    SELECT RAISE(ABORT, 'UNVERIFIED_MERGE: commit_sha and matching verified_sha are required before MERGED')
    WHERE NEW.commit_sha IS NULL OR length(NEW.commit_sha) = 0
       OR NEW.verified_sha IS NULL OR NEW.verified_sha != NEW.commit_sha;

    SELECT RAISE(ABORT, 'MISSING_OR_SUPERSEDED_REVIEW: latest CROSS_FAMILY_DIFF on current attempt, lease_generation & commit_sha must be PASS')
    WHERE NOT EXISTS (
        SELECT 1 FROM merge_intents mi WHERE mi.task_id = NEW.id AND mi.new_sha = NEW.commit_sha AND mi.settled = 0 AND mi.ref_applied = 1
    )
    AND COALESCE(
        (
            SELECT r.verdict IN ('PASS', 'PASS_WITH_MINOR_NOTES')
               AND r.p0_count = 0 AND r.p1_count = 0
               AND r.reviewer_model != NEW.assigned_model
               AND (
                   COALESCE((SELECT require_distinct_family FROM governance_state WHERE id = 1), 1) = 0
                   OR r.reviewer_family != NEW.assigned_family
               )
            FROM reviews r
            WHERE r.task_id = NEW.id
              AND r.review_type = 'CROSS_FAMILY_DIFF'
              AND r.lease_generation = NEW.lease_generation
              AND r.escalation_round = NEW.escalation_round
              AND r.attempt_index = NEW.attempts
              AND r.candidate_sha = NEW.commit_sha
            ORDER BY r.id DESC
            LIMIT 1
        ),
        0
    ) != 1;

    -- Cumulative drift gate counts only non-exempt merges (drift_exempt = 0);
    -- remediation exemption applies only when remediates_review_id points to a currently outstanding failed drift audit.
    SELECT RAISE(ABORT, 'DRIFT_AUDIT_REQUIRED: run a passing DRIFT_SCOPE_AUDIT covering recent merges first')
    WHERE NOT EXISTS (
        SELECT 1 FROM merge_intents mi WHERE mi.task_id = NEW.id AND mi.new_sha = NEW.commit_sha AND mi.settled = 0 AND mi.ref_applied = 1
    )
      AND NEW.assigned_tier IN ('TIER_BOUNDED_IMPL', 'TIER_MECHANICAL')
      AND (
          NEW.remediates_review_id IS NULL
          OR NOT EXISTS (
              SELECT 1 FROM reviews rf
              JOIN governance_state g ON g.id = 1
              WHERE rf.id = NEW.remediates_review_id
                AND rf.review_type = 'DRIFT_SCOPE_AUDIT'
                AND rf.verdict = 'CHANGES_REQUIRED'
                AND rf.covered_through_merge_seq > g.audited_through_merge_seq
          )
      )
      AND COALESCE(
          (
              SELECT COUNT(m.id) >= g.drift_threshold
              FROM governance_state g
              LEFT JOIN tasks m
                ON m.status = 'MERGED'
               AND m.assigned_tier IN ('TIER_BOUNDED_IMPL', 'TIER_MECHANICAL')
               AND m.drift_exempt = 0
               AND m.merge_seq > g.audited_through_merge_seq
              WHERE g.id = 1
          ),
          1
      );
END;

DROP TRIGGER IF EXISTS trg_tasks_assign_merge_seq;
CREATE TRIGGER trg_tasks_assign_merge_seq
AFTER UPDATE OF status ON tasks
WHEN NEW.status = 'MERGED' AND OLD.status != 'MERGED'
BEGIN
    UPDATE tasks
    SET merge_seq = (SELECT next_merge_seq FROM governance_state WHERE id = 1),
        drift_exempt = CASE
            WHEN NEW.remediates_review_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM reviews rf
                JOIN governance_state g ON g.id = 1
                WHERE rf.id = NEW.remediates_review_id
                  AND rf.review_type = 'DRIFT_SCOPE_AUDIT'
                  AND rf.verdict = 'CHANGES_REQUIRED'
                  AND rf.covered_through_merge_seq > g.audited_through_merge_seq
            ) THEN 1
            ELSE 0
        END,
        lease_owner = NULL,
        lease_expires_at = NULL,
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE id = NEW.id;

    UPDATE governance_state
    SET next_merge_seq = next_merge_seq + 1,
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE id = 1;
END;

DROP TRIGGER IF EXISTS trg_advance_drift_watermark;
CREATE TRIGGER trg_advance_drift_watermark
AFTER INSERT ON reviews
WHEN NEW.review_type = 'DRIFT_SCOPE_AUDIT'
  AND NEW.reviewer_tier = 'TIER_DRIFT_AUDIT'
  AND NEW.verdict IN ('PASS', 'PASS_WITH_MINOR_NOTES')
  AND NEW.p0_count = 0
  AND NEW.p1_count = 0
BEGIN
    UPDATE governance_state
    SET audited_through_merge_seq = MAX(audited_through_merge_seq, NEW.covered_through_merge_seq),
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE id = 1;
END;

DROP TRIGGER IF EXISTS trg_milestones_validate_insert;
CREATE TRIGGER trg_milestones_validate_insert
BEFORE INSERT ON milestones
WHEN NEW.status = 'ACTIVE' AND NEW.seq > 0
BEGIN
    SELECT RAISE(ABORT, 'CHECKPOINT_GATE_REQUIRED: cannot insert seq > 0 directly as ACTIVE without completed predecessor & CONTINUE checkpoint')
    WHERE COALESCE(
        (
            SELECT prev.status = 'COMPLETED'
               AND COALESCE(
                   (SELECT c.decision = 'CONTINUE' FROM checkpoints c WHERE c.milestone_id = prev.id ORDER BY c.id DESC LIMIT 1),
                   0
               )
            FROM milestones prev
            WHERE prev.seq < NEW.seq AND prev.status != 'DESCOPED'
            ORDER BY prev.seq DESC
            LIMIT 1
        ),
        0
    ) != 1;
END;

DROP TRIGGER IF EXISTS trg_milestones_validate_transition;
CREATE TRIGGER trg_milestones_validate_transition
BEFORE UPDATE OF status ON milestones
BEGIN
    -- Activating milestone seq > 0 requires the latest non-descoped predecessor to exist,
    -- be COMPLETED, and have its LATEST checkpoint decision == 'CONTINUE'.
    SELECT RAISE(ABORT, 'CHECKPOINT_GATE_REQUIRED: latest non-descoped predecessor must be COMPLETED with latest checkpoint CONTINUE')
    WHERE NEW.status = 'ACTIVE' AND OLD.status != 'ACTIVE' AND NEW.seq > 0
      AND COALESCE(
          (
              SELECT prev.status = 'COMPLETED'
                 AND COALESCE(
                     (SELECT c.decision = 'CONTINUE' FROM checkpoints c WHERE c.milestone_id = prev.id ORDER BY c.id DESC LIMIT 1),
                     0
                 )
              FROM milestones prev
              WHERE prev.seq < NEW.seq AND prev.status != 'DESCOPED'
              ORDER BY prev.seq DESC
              LIMIT 1
          ),
          0
      ) != 1;

    -- Also block activating or resuming a milestone whose own latest checkpoint is PAUSE or KILL.
    SELECT RAISE(ABORT, 'MILESTONE_HALTED: latest checkpoint on this milestone is PAUSE or KILL')
    WHERE NEW.status = 'ACTIVE'
      AND COALESCE(
          (SELECT c.decision IN ('PAUSE', 'KILL') FROM checkpoints c WHERE c.milestone_id = NEW.id ORDER BY c.id DESC LIMIT 1),
          0
      ) = 1;

    SELECT RAISE(ABORT, 'UNCLOSED_OPENS: close or defer milestone opens before marking COMPLETED')
    WHERE NEW.status = 'COMPLETED' AND OLD.status != 'COMPLETED'
      AND EXISTS (
          SELECT 1 FROM opens o WHERE o.target_milestone = NEW.id AND o.status = 'OPEN'
      );

    SELECT RAISE(ABORT, 'INCOMPLETE_TASKS: all milestone tasks must be MERGED or CANCELLED before COMPLETED')
    WHERE NEW.status = 'COMPLETED' AND OLD.status != 'COMPLETED'
      AND EXISTS (
          SELECT 1 FROM tasks t WHERE t.milestone_id = NEW.id AND t.status NOT IN ('MERGED', 'CANCELLED')
      );
END;

-- Ready tasks include QUEUED tasks (or expired in-progress leases) whose milestone is ACTIVE,
-- not PAUSE/KILL-gated, under its credit_ceiling, and with all prerequisites MERGED.
DROP VIEW IF EXISTS v_ready_tasks;
CREATE VIEW v_ready_tasks AS
SELECT t.id, t.milestone_id, t.workstream_id, t.assigned_tier, t.assigned_model, t.escalation_round, t.attempts, t.title
FROM tasks t
JOIN milestones m ON m.id = t.milestone_id
JOIN workstreams w ON w.id = t.workstream_id
WHERE (
      t.status = 'QUEUED'
      OR (
          t.status IN ('IN_PROGRESS', 'VERIFYING', 'REVIEWING')
          AND t.lease_expires_at IS NOT NULL
          AND t.lease_expires_at <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
      )
  )
  AND m.status = 'ACTIVE'
  AND (m.credit_ceiling IS NULL OR m.actual_credits < m.credit_ceiling)
  AND COALESCE(
      (SELECT c.decision NOT IN ('PAUSE', 'KILL') FROM checkpoints c WHERE c.milestone_id = m.id ORDER BY c.id DESC LIMIT 1),
      1
  ) = 1
  AND w.status = 'ACTIVE'
  AND NOT EXISTS (
      SELECT 1 FROM merge_intents mi WHERE mi.task_id = t.id AND mi.settled = 0
  )
  AND NOT EXISTS (
      SELECT 1 FROM task_deps d
      JOIN tasks dep ON dep.id = d.depends_on_task_id
      WHERE d.task_id = t.id AND dep.status != 'MERGED'
  );

DROP VIEW IF EXISTS v_model_efficacy;
CREATE VIEW v_model_efficacy AS
SELECT
    assigned_model,
    assigned_tier,
    COUNT(*) AS total_tasks,
    SUM(CASE WHEN status = 'MERGED' THEN 1 ELSE 0 END) AS merged_tasks,
    SUM(CASE WHEN status = 'MERGED' AND escalation_round = 0 AND attempts = 0 THEN 1 ELSE 0 END) AS first_pass_merges,
    SUM(CASE WHEN status = 'ESCALATED' OR escalation_round > 0 THEN 1 ELSE 0 END) AS escalated_tasks,
    ROUND(SUM(credits_used), 2) AS total_credits,
    CASE
        WHEN SUM(CASE WHEN status = 'MERGED' THEN 1 ELSE 0 END) > 0
        THEN ROUND(SUM(credits_used) / SUM(CASE WHEN status = 'MERGED' THEN 1 ELSE 0 END), 2)
        ELSE NULL
    END AS credits_per_merged_task
FROM tasks
GROUP BY assigned_model, assigned_tier;

COMMIT;
