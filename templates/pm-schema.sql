-- SPDX-License-Identifier: GPL-3.0-only
-- Copyright (C) 2026 James Morris
-- Durable, WAL-enabled SQLite schema for autonomous multi-agent PM governance (schema version 2).
-- Note: Per-connection PRAGMAs (`foreign_keys = ON`, `busy_timeout = 5000`) must
-- be enabled on every writer connection (`scripts/pm_ctl.py` enforces this).
-- WAL requires a local filesystem supporting shared-memory locking; do not place the DB on network shares.
--
-- `scripts/pm_ctl.py` creates ledgers from this file, refuses to open a ledger whose
-- tables, indexes, triggers, or views differ from it, and upgrades older ledgers only
-- through the explicit `migrate` command. Keep every statement re-runnable.
--
-- Triggers are tripwires for a cooperating but fallible orchestrator. Anyone who can
-- write the database file can bypass them; they are not a security boundary.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

BEGIN IMMEDIATE;

PRAGMA application_id = 1347240780;
PRAGMA user_version = 2;

CREATE TABLE IF NOT EXISTS milestones (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(id) > 0),
    seq INTEGER NOT NULL UNIQUE CHECK (seq >= 0),
    title TEXT NOT NULL CHECK (length(title) > 0),
    status TEXT NOT NULL CHECK (status IN ('PLANNED', 'ACTIVE', 'REVIEW_CHECKPOINT', 'COMPLETED', 'DESCOPED')),
    est_credits_min INTEGER NOT NULL CHECK (est_credits_min >= 0),
    est_credits_max INTEGER NOT NULL CHECK (est_credits_max >= est_credits_min),
    credit_ceiling REAL CHECK (credit_ceiling IS NULL OR (credit_ceiling > 0.0 AND credit_ceiling <= 1e15)),
    actual_credits REAL NOT NULL DEFAULT 0.0 CHECK (actual_credits >= 0.0 AND actual_credits <= 1e15),
    summary TEXT NOT NULL
);

-- At most one milestone may be ACTIVE at a time.
CREATE UNIQUE INDEX IF NOT EXISTS idx_milestones_single_active
ON milestones ((1)) WHERE status = 'ACTIVE';

-- kind separates a plan sign-off before work starts (PLAN_APPROVAL), a mid-milestone
-- decision (STEERING), and the decision taken after the milestone is COMPLETED
-- (MILESTONE_EXIT). Only a MILESTONE_EXIT CONTINUE unlocks the next milestone.
-- decided_by is an attestation written by the caller; the database cannot authenticate it.
CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    milestone_id TEXT NOT NULL REFERENCES milestones(id),
    kind TEXT NOT NULL DEFAULT 'STEERING' CHECK (kind IN ('PLAN_APPROVAL', 'STEERING', 'MILESTONE_EXIT')),
    milestone_status TEXT NOT NULL CHECK (milestone_status IN ('PLANNED', 'ACTIVE', 'REVIEW_CHECKPOINT', 'COMPLETED')),
    decision TEXT NOT NULL CHECK (decision IN ('CONTINUE', 'RESCOPE', 'PAUSE', 'KILL')),
    decided_by TEXT NOT NULL CHECK (length(decided_by) > 0),
    credits_spent REAL NOT NULL CHECK (credits_spent >= 0.0 AND credits_spent <= 1e15),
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

-- verified_sha and commit_sha hold full lowercase commit object IDs only (40 or 64 hex
-- digits), never branch names, tags, abbreviations, or revision expressions.
-- assigned_model and assigned_family are stored trimmed and lower-cased so that
-- reviewer-independence comparisons cannot be defeated by case or spacing.
-- verification_mode records how the current verified_sha was obtained:
--   EXECUTED_ISOLATED  verification_cmd ran in a fresh export of the commit
--   EXECUTED_IN_PLACE  verification_cmd ran in a worktree checked to be at the commit
--   EXECUTED_UNBOUND   verification_cmd ran with no Git binding (ledger-only use)
--   RECORD_ONLY        nothing ran here; verification_evidence names the external proof
--   LEGACY             carried over by `pm_ctl.py migrate`; mode was not recorded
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
    assigned_model TEXT NOT NULL CHECK (length(assigned_model) > 0 AND assigned_model = lower(trim(assigned_model))),
    assigned_family TEXT NOT NULL CHECK (length(assigned_family) > 0 AND assigned_family = lower(trim(assigned_family))),
    lease_owner TEXT,
    lease_generation INTEGER NOT NULL DEFAULT 0 CHECK (lease_generation >= 0),
    lease_expires_at TEXT,
    escalation_round INTEGER NOT NULL DEFAULT 0 CHECK (escalation_round >= 0),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0 AND attempts <= 3),
    ever_escalated INTEGER NOT NULL DEFAULT 0 CHECK (ever_escalated IN (0, 1)),
    replaces_task_id TEXT REFERENCES tasks(id),
    remediates_review_id INTEGER REFERENCES reviews(id),
    drift_exempt INTEGER NOT NULL DEFAULT 0 CHECK (drift_exempt IN (0, 1)),
    allow_reassignment INTEGER NOT NULL DEFAULT 0 CHECK (allow_reassignment IN (0, 1)),
    verify_nonce INTEGER NOT NULL DEFAULT 0 CHECK (verify_nonce >= 0),
    verification_cmd TEXT NOT NULL CHECK (length(verification_cmd) > 0),
    verified_sha TEXT CHECK (
        verified_sha IS NULL OR (length(verified_sha) IN (40, 64) AND verified_sha NOT GLOB '*[^0-9a-f]*')
    ),
    commit_sha TEXT CHECK (
        commit_sha IS NULL OR (length(commit_sha) IN (40, 64) AND commit_sha NOT GLOB '*[^0-9a-f]*')
    ),
    verification_mode TEXT CHECK (verification_mode IS NULL OR verification_mode IN (
        'EXECUTED_ISOLATED', 'EXECUTED_IN_PLACE', 'EXECUTED_UNBOUND', 'RECORD_ONLY', 'LEGACY'
    )),
    verification_evidence TEXT,
    merge_seq INTEGER UNIQUE,
    credits_used REAL NOT NULL DEFAULT 0.0 CHECK (credits_used >= 0.0 AND credits_used <= 1e15),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (replaces_task_id IS NULL OR replaces_task_id != id),
    CHECK (verified_sha IS NULL OR verification_mode IS NOT NULL),
    CHECK (
        verification_mode IS NULL OR verification_mode != 'RECORD_ONLY'
        OR (verification_evidence IS NOT NULL AND length(trim(verification_evidence)) > 0)
    )
);

-- Every model and family that has ever been assigned to a task. Escalation can
-- reassign a task; earlier authors must still be barred from reviewing it.
CREATE TABLE IF NOT EXISTS task_contributors (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    model TEXT NOT NULL CHECK (length(model) > 0 AND model = lower(trim(model))),
    family TEXT NOT NULL CHECK (length(family) > 0 AND family = lower(trim(family))),
    first_round INTEGER NOT NULL DEFAULT 0 CHECK (first_round >= 0),
    PRIMARY KEY (task_id, model, family)
);

CREATE TABLE IF NOT EXISTS task_deps (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on_task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    PRIMARY KEY (task_id, depends_on_task_id),
    CHECK (task_id != depends_on_task_id)
);

CREATE TABLE IF NOT EXISTS task_failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    escalation_round INTEGER NOT NULL CHECK (escalation_round >= 0),
    attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1 AND attempt_number <= 3),
    candidate_sha TEXT CHECK (
        candidate_sha IS NULL OR (length(candidate_sha) IN (40, 64) AND candidate_sha NOT GLOB '*[^0-9a-f]*')
    ),
    stage TEXT NOT NULL CHECK (stage IN ('IMPLEMENT', 'VERIFY', 'REVIEW')),
    credits_spent REAL NOT NULL DEFAULT 0.0 CHECK (credits_spent >= 0.0 AND credits_spent <= 1e15),
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (task_id, escalation_round, attempt_number)
);

-- outcome REQUEUE re-queues the task for another round; CANCEL is the only way to
-- cancel an ESCALATED task, so abandoning escalated work always leaves a record.
CREATE TABLE IF NOT EXISTS escalation_resolutions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    resolved_round INTEGER NOT NULL CHECK (resolved_round >= 0),
    resolved_by TEXT NOT NULL CHECK (length(resolved_by) > 0),
    resolution TEXT NOT NULL CHECK (length(resolution) > 0),
    outcome TEXT NOT NULL DEFAULT 'REQUEUE' CHECK (outcome IN ('REQUEUE', 'CANCEL')),
    new_tier TEXT,
    new_model TEXT CHECK (new_model IS NULL OR (length(new_model) > 0 AND new_model = lower(trim(new_model)))),
    new_family TEXT CHECK (new_family IS NULL OR (length(new_family) > 0 AND new_family = lower(trim(new_family)))),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE (task_id, resolved_round),
    CHECK ((new_model IS NULL) = (new_family IS NULL)),
    CHECK (outcome != 'CANCEL' OR (new_tier IS NULL AND new_model IS NULL AND new_family IS NULL))
);

CREATE TABLE IF NOT EXISTS merge_intents (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id),
    intent_token TEXT NOT NULL UNIQUE CHECK (length(intent_token) > 0),
    git_common_dir TEXT NOT NULL CHECK (length(git_common_dir) > 0),
    git_repo TEXT NOT NULL CHECK (length(git_repo) > 0),
    ff_branch TEXT NOT NULL CHECK (length(ff_branch) > 0),
    old_sha TEXT NOT NULL CHECK (length(old_sha) IN (40, 64) AND old_sha NOT GLOB '*[^0-9a-f]*'),
    new_sha TEXT NOT NULL CHECK (length(new_sha) IN (40, 64) AND new_sha NOT GLOB '*[^0-9a-f]*'),
    credits REAL NOT NULL DEFAULT 0.0 CHECK (credits >= 0.0 AND credits <= 1e15),
    ref_applied INTEGER NOT NULL DEFAULT 0 CHECK (ref_applied IN (0, 1)),
    settled INTEGER NOT NULL DEFAULT 0 CHECK (settled IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

-- Only one merge may be in flight across the whole ledger, so merge_seq order always matches Git order.
CREATE UNIQUE INDEX IF NOT EXISTS idx_merge_intents_single_unsettled
ON merge_intents ((1)) WHERE settled = 0;

CREATE TABLE IF NOT EXISTS spend_events (
    idempotency_key TEXT PRIMARY KEY NOT NULL CHECK (length(idempotency_key) > 0),
    milestone_id TEXT NOT NULL REFERENCES milestones(id),
    task_id TEXT REFERENCES tasks(id),
    credits REAL NOT NULL CHECK (credits >= 0.0 AND credits <= 1e15),
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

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
    candidate_sha TEXT NOT NULL CHECK (length(candidate_sha) IN (40, 64) AND candidate_sha NOT GLOB '*[^0-9a-f]*'),
    covered_through_merge_seq INTEGER CHECK (covered_through_merge_seq IS NULL OR covered_through_merge_seq >= 1),
    reviewer_tier TEXT NOT NULL CHECK (reviewer_tier IN (
        'TIER_PLAN_REVIEW',
        'TIER_CORE_SYSTEMS',
        'TIER_BOUNDED_IMPL',
        'TIER_DRIFT_AUDIT',
        'TIER_ADVERSARIAL_SEC',
        'TIER_MECHANICAL_SEC'
    )),
    reviewer_model TEXT NOT NULL CHECK (length(reviewer_model) > 0 AND reviewer_model = lower(trim(reviewer_model))),
    reviewer_family TEXT NOT NULL CHECK (length(reviewer_family) > 0 AND reviewer_family = lower(trim(reviewer_family))),
    verdict TEXT NOT NULL CHECK (verdict IN ('PASS', 'PASS_WITH_MINOR_NOTES', 'CHANGES_REQUIRED')),
    p0_count INTEGER NOT NULL DEFAULT 0 CHECK (p0_count >= 0),
    p1_count INTEGER NOT NULL DEFAULT 0 CHECK (p1_count >= 0),
    credits_spent REAL NOT NULL DEFAULT 0.0 CHECK (credits_spent >= 0.0 AND credits_spent <= 1e15),
    report_path TEXT NOT NULL CHECK (length(report_path) > 0),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    CHECK (
        (verdict = 'CHANGES_REQUIRED')
        OR (p0_count = 0 AND p1_count = 0)
    )
);

-- allow_record_only_verify: 0 forbids `pm_ctl.py verify --record-only` (the default).
-- max_remediation_tasks: how many tasks may claim one failed drift audit's exemption.
CREATE TABLE IF NOT EXISTS governance_state (
    id INTEGER PRIMARY KEY NOT NULL CHECK (id = 1),
    drift_threshold INTEGER NOT NULL DEFAULT 3 CHECK (drift_threshold >= 1),
    audited_through_merge_seq INTEGER NOT NULL DEFAULT 0 CHECK (audited_through_merge_seq >= 0),
    next_merge_seq INTEGER NOT NULL DEFAULT 1 CHECK (next_merge_seq >= 1),
    require_distinct_family INTEGER NOT NULL DEFAULT 1 CHECK (require_distinct_family IN (0, 1)),
    allow_record_only_verify INTEGER NOT NULL DEFAULT 0 CHECK (allow_record_only_verify IN (0, 1)),
    max_remediation_tasks INTEGER NOT NULL DEFAULT 3 CHECK (max_remediation_tasks >= 1),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

INSERT OR IGNORE INTO governance_state (id, drift_threshold, audited_through_merge_seq, next_merge_seq, require_distinct_family)
VALUES (1, 3, 0, 1, 1);

-- Audit outbox: every state change inserts its audit record in the same transaction,
-- so the record exists exactly when the change committed. `pm_ctl.py` copies rows to
-- the JSONL audit log afterwards and marks them exported.
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    event TEXT NOT NULL CHECK (length(event) > 0),
    payload TEXT NOT NULL,
    exported INTEGER NOT NULL DEFAULT 0 CHECK (exported IN (0, 1))
);

DROP TRIGGER IF EXISTS trg_audit_events_no_delete;
CREATE TRIGGER trg_audit_events_no_delete
BEFORE DELETE ON audit_events
BEGIN
    SELECT RAISE(ABORT, 'AUDIT_EVENTS_IMMUTABLE: audit records cannot be deleted');
END;

DROP TRIGGER IF EXISTS trg_audit_events_no_rewrite;
CREATE TRIGGER trg_audit_events_no_rewrite
BEFORE UPDATE ON audit_events
WHEN NEW.id != OLD.id OR NEW.ts != OLD.ts OR NEW.event != OLD.event OR NEW.payload != OLD.payload
  OR (OLD.exported = 1 AND NEW.exported != 1)
BEGIN
    SELECT RAISE(ABORT, 'AUDIT_EVENTS_IMMUTABLE: only the exported flag may be set');
END;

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

DROP TRIGGER IF EXISTS trg_task_contributors_immutable_update;
CREATE TRIGGER trg_task_contributors_immutable_update
BEFORE UPDATE ON task_contributors
BEGIN
    SELECT RAISE(ABORT, 'TASK_CONTRIBUTORS_IMMUTABLE: contributor history cannot be changed');
END;

DROP TRIGGER IF EXISTS trg_task_contributors_immutable_delete;
CREATE TRIGGER trg_task_contributors_immutable_delete
BEFORE DELETE ON task_contributors
BEGIN
    SELECT RAISE(ABORT, 'TASK_CONTRIBUTORS_IMMUTABLE: contributor history cannot be deleted');
END;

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

-- Spend recorded against a task must be booked to that task's own milestone.
DROP TRIGGER IF EXISTS trg_spend_events_validate;
CREATE TRIGGER trg_spend_events_validate
BEFORE INSERT ON spend_events
WHEN NEW.task_id IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'SPEND_MILESTONE_MISMATCH: spend for a task must be booked to that task''s milestone')
    WHERE NOT EXISTS (
        SELECT 1 FROM tasks t WHERE t.id = NEW.task_id AND t.milestone_id = NEW.milestone_id
    );
END;

DROP TRIGGER IF EXISTS trg_spend_events_immutable;
CREATE TRIGGER trg_spend_events_immutable
BEFORE UPDATE ON spend_events
BEGIN
    SELECT RAISE(ABORT, 'SPEND_EVENTS_IMMUTABLE: spend events cannot be changed');
END;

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

DROP TRIGGER IF EXISTS trg_protect_governance_singleton;
CREATE TRIGGER trg_protect_governance_singleton
BEFORE DELETE ON governance_state
BEGIN
    SELECT RAISE(ABORT, 'GOVERNANCE_STATE_PROTECTED: singleton row cannot be deleted');
END;

-- A remediation task must point at an OUTSTANDING failed DRIFT_SCOPE_AUDIT, belong to the
-- audited milestone (or any milestone once that one is closed), and stay within the
-- per-audit remediation bound, so one failed audit cannot exempt unlimited work.
DROP TRIGGER IF EXISTS trg_tasks_validate_remediation_ref_insert;
CREATE TRIGGER trg_tasks_validate_remediation_ref_insert
BEFORE INSERT ON tasks
WHEN NEW.remediates_review_id IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'INVALID_REMEDIATION_REF: remediates_review_id must point to an outstanding failed DRIFT_SCOPE_AUDIT')
    WHERE NOT EXISTS (
        SELECT 1 FROM reviews r
        JOIN governance_state g ON g.id = 1
        WHERE r.id = NEW.remediates_review_id
          AND r.review_type = 'DRIFT_SCOPE_AUDIT'
          AND r.verdict = 'CHANGES_REQUIRED'
          AND r.covered_through_merge_seq > g.audited_through_merge_seq
    );

    SELECT RAISE(ABORT, 'REMEDIATION_WRONG_MILESTONE: remediation must stay in the audited milestone while it is open')
    WHERE EXISTS (
        SELECT 1 FROM reviews r
        JOIN milestones rm ON rm.id = r.milestone_id
        WHERE r.id = NEW.remediates_review_id
          AND r.milestone_id != NEW.milestone_id
          AND rm.status NOT IN ('COMPLETED', 'DESCOPED')
    );

    SELECT RAISE(ABORT, 'REMEDIATION_BOUND_EXCEEDED: too many remediation tasks for one failed drift audit; re-audit first')
    WHERE (
        SELECT COUNT(*) FROM tasks t
        WHERE t.remediates_review_id = NEW.remediates_review_id AND t.status != 'CANCELLED'
    ) >= (SELECT max_remediation_tasks FROM governance_state WHERE id = 1);
END;

DROP TRIGGER IF EXISTS trg_tasks_validate_remediation_ref_update;
CREATE TRIGGER trg_tasks_validate_remediation_ref_update
BEFORE UPDATE OF remediates_review_id, milestone_id ON tasks
WHEN NEW.remediates_review_id IS NOT NULL
  AND (NEW.remediates_review_id IS NOT OLD.remediates_review_id OR NEW.milestone_id != OLD.milestone_id)
BEGIN
    SELECT RAISE(ABORT, 'INVALID_REMEDIATION_REF: remediates_review_id must point to an outstanding failed DRIFT_SCOPE_AUDIT')
    WHERE NOT EXISTS (
        SELECT 1 FROM reviews r
        JOIN governance_state g ON g.id = 1
        WHERE r.id = NEW.remediates_review_id
          AND r.review_type = 'DRIFT_SCOPE_AUDIT'
          AND r.verdict = 'CHANGES_REQUIRED'
          AND r.covered_through_merge_seq > g.audited_through_merge_seq
    );

    SELECT RAISE(ABORT, 'REMEDIATION_WRONG_MILESTONE: remediation must stay in the audited milestone while it is open')
    WHERE EXISTS (
        SELECT 1 FROM reviews r
        JOIN milestones rm ON rm.id = r.milestone_id
        WHERE r.id = NEW.remediates_review_id
          AND r.milestone_id != NEW.milestone_id
          AND rm.status NOT IN ('COMPLETED', 'DESCOPED')
    );

    SELECT RAISE(ABORT, 'REMEDIATION_BOUND_EXCEEDED: too many remediation tasks for one failed drift audit; re-audit first')
    WHERE (
        SELECT COUNT(*) FROM tasks t
        WHERE t.remediates_review_id = NEW.remediates_review_id AND t.status != 'CANCELLED' AND t.id != OLD.id
    ) >= (SELECT max_remediation_tasks FROM governance_state WHERE id = 1);
END;

DROP TRIGGER IF EXISTS trg_tasks_insert_queued_only;
CREATE TRIGGER trg_tasks_insert_queued_only
BEFORE INSERT ON tasks
WHEN NEW.status != 'QUEUED' OR NEW.attempts != 0 OR NEW.escalation_round != 0
  OR NEW.commit_sha IS NOT NULL OR NEW.verified_sha IS NOT NULL OR NEW.merge_seq IS NOT NULL
  OR NEW.ever_escalated != 0 OR NEW.verification_mode IS NOT NULL OR NEW.verification_evidence IS NOT NULL
  OR NEW.drift_exempt != 0 OR NEW.allow_reassignment != 0 OR NEW.lease_owner IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'INVALID_TASK_INSERT: tasks must be inserted in QUEUED state with attempts=0');
END;

-- Closed milestones accept no new work.
DROP TRIGGER IF EXISTS trg_tasks_reject_closed_milestone;
CREATE TRIGGER trg_tasks_reject_closed_milestone
BEFORE INSERT ON tasks
BEGIN
    SELECT RAISE(ABORT, 'MILESTONE_CLOSED: cannot add tasks to a COMPLETED or DESCOPED milestone')
    WHERE EXISTS (SELECT 1 FROM milestones m WHERE m.id = NEW.milestone_id AND m.status IN ('COMPLETED', 'DESCOPED'));

    SELECT RAISE(ABORT, 'INVALID_REPLACEMENT: replaces_task_id must name a CANCELLED task in the same milestone')
    WHERE NEW.replaces_task_id IS NOT NULL
      AND NOT EXISTS (
          SELECT 1 FROM tasks old
          WHERE old.id = NEW.replaces_task_id AND old.status = 'CANCELLED' AND old.milestone_id = NEW.milestone_id
      );
END;

DROP TRIGGER IF EXISTS trg_tasks_identity_immutable;
CREATE TRIGGER trg_tasks_identity_immutable
BEFORE UPDATE OF milestone_id, replaces_task_id, ever_escalated ON tasks
WHEN NEW.milestone_id != OLD.milestone_id
  OR NEW.replaces_task_id IS NOT OLD.replaces_task_id
  OR NEW.ever_escalated < OLD.ever_escalated
BEGIN
    SELECT RAISE(ABORT, 'TASK_IDENTITY_IMMUTABLE: milestone, replacement lineage, and escalation history cannot be rewritten');
END;

DROP TRIGGER IF EXISTS trg_opens_reject_closed_milestone_insert;
CREATE TRIGGER trg_opens_reject_closed_milestone_insert
BEFORE INSERT ON opens
BEGIN
    SELECT RAISE(ABORT, 'MILESTONE_CLOSED: cannot add opens to a COMPLETED or DESCOPED milestone')
    WHERE EXISTS (SELECT 1 FROM milestones m WHERE m.id = NEW.target_milestone AND m.status IN ('COMPLETED', 'DESCOPED'));
END;

DROP TRIGGER IF EXISTS trg_opens_reject_closed_milestone_update;
CREATE TRIGGER trg_opens_reject_closed_milestone_update
BEFORE UPDATE OF status, target_milestone ON opens
WHEN (NEW.status = 'OPEN' AND OLD.status != 'OPEN') OR NEW.target_milestone != OLD.target_milestone
BEGIN
    SELECT RAISE(ABORT, 'MILESTONE_CLOSED: cannot reopen or move opens into a COMPLETED or DESCOPED milestone')
    WHERE EXISTS (SELECT 1 FROM milestones m WHERE m.id = NEW.target_milestone AND m.status IN ('COMPLETED', 'DESCOPED'));
END;

DROP TRIGGER IF EXISTS trg_tasks_record_contributor_insert;
CREATE TRIGGER trg_tasks_record_contributor_insert
AFTER INSERT ON tasks
BEGIN
    INSERT OR IGNORE INTO task_contributors (task_id, model, family, first_round)
    VALUES (NEW.id, NEW.assigned_model, NEW.assigned_family, NEW.escalation_round);
END;

DROP TRIGGER IF EXISTS trg_tasks_record_contributor_update;
CREATE TRIGGER trg_tasks_record_contributor_update
AFTER UPDATE OF assigned_model, assigned_family ON tasks
BEGIN
    INSERT OR IGNORE INTO task_contributors (task_id, model, family, first_round)
    VALUES (NEW.id, NEW.assigned_model, NEW.assigned_family, NEW.escalation_round);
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
      OR COALESCE(NEW.verification_mode, '') != COALESCE(OLD.verification_mode, '')
      OR COALESCE(NEW.verification_evidence, '') != COALESCE(OLD.verification_evidence, '')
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

-- An ESCALATED task leaves that state only through an escalation_resolutions row:
-- REQUEUE advances the round, CANCEL records why the work was abandoned.
DROP TRIGGER IF EXISTS trg_tasks_hold_escalated;
CREATE TRIGGER trg_tasks_hold_escalated
BEFORE UPDATE OF status ON tasks
WHEN OLD.status = 'ESCALATED' AND NEW.status != 'ESCALATED'
  AND NEW.escalation_round = OLD.escalation_round
  AND NOT (
      NEW.status = 'CANCELLED'
      AND EXISTS (
          SELECT 1 FROM escalation_resolutions er
          WHERE er.task_id = OLD.id AND er.resolved_round = OLD.escalation_round AND er.outcome = 'CANCEL'
      )
  )
BEGIN
    SELECT RAISE(ABORT, 'ESCALATION_LOCKED: record an escalation resolution before resuming or cancelling an ESCALATED task');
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
        ever_escalated = CASE WHEN NEW.attempt_number >= 3 THEN 1 ELSE ever_escalated END,
        verified_sha = NULL,
        commit_sha = NULL,
        verification_mode = NULL,
        verification_evidence = NULL,
        lease_owner = NULL,
        lease_expires_at = NULL,
        credits_used = credits_used + NEW.credits_spent,
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE id = NEW.task_id;

    UPDATE milestones
    SET actual_credits = actual_credits + NEW.credits_spent
    WHERE id = (SELECT milestone_id FROM tasks WHERE id = NEW.task_id);
END;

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

DROP TRIGGER IF EXISTS trg_escalation_resolutions_immutable;
CREATE TRIGGER trg_escalation_resolutions_immutable
BEFORE UPDATE ON escalation_resolutions
BEGIN
    SELECT RAISE(ABORT, 'ESCALATION_RESOLUTIONS_IMMUTABLE: resolutions cannot be changed');
END;

-- Apply an escalation resolution: REQUEUE advances escalation_round, resets attempts and
-- re-queues (optionally reassigning model and family together); CANCEL cancels the task.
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
        verification_mode = NULL,
        verification_evidence = NULL,
        status = 'QUEUED',
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE id = NEW.task_id AND NEW.outcome = 'REQUEUE';

    UPDATE tasks SET allow_reassignment = 0 WHERE id = NEW.task_id AND NEW.outcome = 'REQUEUE';

    UPDATE tasks
    SET status = 'CANCELLED',
        lease_owner = NULL,
        lease_expires_at = NULL,
        updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
    WHERE id = NEW.task_id AND NEW.outcome = 'CANCEL';
END;

-- Validate reviews: active attempt/generation binding, reviewer independence from every
-- past and present author of the task, and DRIFT_SCOPE_AUDIT rules.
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

    SELECT RAISE(ABORT, 'SELF_FAMILY_REVIEW_FORBIDDEN: CROSS_FAMILY_DIFF reviewer model and family must differ from every author of the task')
    WHERE NEW.review_type = 'CROSS_FAMILY_DIFF' AND NEW.task_id IS NOT NULL
      AND EXISTS (
          SELECT 1 FROM task_contributors c
          WHERE c.task_id = NEW.task_id
            AND (
                c.model = NEW.reviewer_model
                OR (
                    COALESCE((SELECT require_distinct_family FROM governance_state WHERE id = 1), 1) = 1
                    AND c.family = NEW.reviewer_family
                )
            )
      );

    SELECT RAISE(ABORT, 'INVALID_DRIFT_AUDIT_TIER: DRIFT_SCOPE_AUDIT requires reviewer_tier = TIER_DRIFT_AUDIT')
    WHERE NEW.review_type = 'DRIFT_SCOPE_AUDIT' AND NEW.reviewer_tier != 'TIER_DRIFT_AUDIT';

    SELECT RAISE(ABORT, 'INVALID_DRIFT_AUDIT_TARGET: DRIFT_SCOPE_AUDIT must cover the latest merge, name its commit_sha, and be booked to its milestone')
    WHERE NEW.review_type = 'DRIFT_SCOPE_AUDIT'
      AND (
          NEW.task_id IS NOT NULL
          OR NEW.covered_through_merge_seq IS NULL
          OR NEW.covered_through_merge_seq != (SELECT MAX(merge_seq) FROM tasks)
          OR NOT EXISTS (
              SELECT 1 FROM tasks m
              WHERE m.merge_seq = NEW.covered_through_merge_seq
                AND m.commit_sha = NEW.candidate_sha
                AND m.milestone_id = NEW.milestone_id
          )
      );

    -- The auditor must be independent of the work the drift gate governs: every
    -- bounded-implementation or mechanical merge, and every remediation merge of
    -- any tier, since the last passing audit.
    SELECT RAISE(ABORT, 'SELF_DRIFT_AUDIT_FORBIDDEN: DRIFT_SCOPE_AUDIT reviewer model and family must differ from the authors of the audited implementation and remediation merges')
    WHERE NEW.review_type = 'DRIFT_SCOPE_AUDIT'
      AND EXISTS (
          SELECT 1 FROM tasks m
          JOIN task_contributors c ON c.task_id = m.id
          WHERE m.status = 'MERGED'
            AND (m.assigned_tier IN ('TIER_BOUNDED_IMPL', 'TIER_MECHANICAL') OR m.remediates_review_id IS NOT NULL)
            AND m.merge_seq > (SELECT audited_through_merge_seq FROM governance_state WHERE id = 1)
            AND m.merge_seq <= NEW.covered_through_merge_seq
            AND (
                c.model = NEW.reviewer_model
                OR (
                    COALESCE((SELECT require_distinct_family FROM governance_state WHERE id = 1), 1) = 1
                    AND c.family = NEW.reviewer_family
                )
            )
      );

    -- A failed audit is a veto: a passing audit clears it only once a task linked to
    -- that audit as its remediation has merged afterwards and is covered by the pass.
    SELECT RAISE(ABORT, 'DRIFT_VETO_UNRESOLVED: an outstanding failed DRIFT_SCOPE_AUDIT has no merged remediation; merge its remediation and audit the new tip')
    WHERE NEW.review_type = 'DRIFT_SCOPE_AUDIT'
      AND NEW.verdict IN ('PASS', 'PASS_WITH_MINOR_NOTES')
      AND EXISTS (
          SELECT 1 FROM reviews rf
          JOIN governance_state g ON g.id = 1
          WHERE rf.review_type = 'DRIFT_SCOPE_AUDIT'
            AND rf.verdict = 'CHANGES_REQUIRED'
            AND rf.covered_through_merge_seq > g.audited_through_merge_seq
            AND NOT EXISTS (
                SELECT 1 FROM tasks fix
                WHERE fix.remediates_review_id = rf.id
                  AND fix.status = 'MERGED'
                  AND fix.merge_seq > rf.covered_through_merge_seq
                  AND fix.merge_seq <= NEW.covered_through_merge_seq
            )
      );
END;

DROP TRIGGER IF EXISTS trg_reviews_immutable_update;
CREATE TRIGGER trg_reviews_immutable_update
BEFORE UPDATE ON reviews
BEGIN
    SELECT RAISE(ABORT, 'REVIEWS_IMMUTABLE: recorded reviews cannot be changed');
END;

DROP TRIGGER IF EXISTS trg_reviews_immutable_delete;
CREATE TRIGGER trg_reviews_immutable_delete
BEFORE DELETE ON reviews
BEGIN
    SELECT RAISE(ABORT, 'REVIEWS_IMMUTABLE: recorded reviews cannot be deleted');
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

    SELECT RAISE(ABORT, 'UNVERIFIED_MERGE: commit_sha, matching verified_sha, and a recorded verification mode are required before MERGED')
    WHERE NEW.commit_sha IS NULL OR length(NEW.commit_sha) = 0
       OR NEW.verified_sha IS NULL OR NEW.verified_sha != NEW.commit_sha
       OR NEW.verification_mode IS NULL;

    -- Any rejection recorded against the current attempt blocks the merge, whatever
    -- order reviews arrived in. Record the failure (`pm_ctl.py fail`) to start a new attempt.
    SELECT RAISE(ABORT, 'REVIEW_VETO_OUTSTANDING: a review of the current attempt required changes; record the failure and submit a new attempt')
    WHERE NOT EXISTS (
        SELECT 1 FROM merge_intents mi WHERE mi.task_id = NEW.id AND mi.new_sha = NEW.commit_sha AND mi.settled = 0 AND mi.ref_applied = 1
    )
      AND EXISTS (
        SELECT 1 FROM reviews r
        WHERE r.task_id = NEW.id
          AND r.escalation_round = NEW.escalation_round
          AND r.attempt_index = NEW.attempts
          AND (r.verdict = 'CHANGES_REQUIRED' OR r.p0_count > 0 OR r.p1_count > 0)
    );

    SELECT RAISE(ABORT, 'MISSING_OR_SUPERSEDED_REVIEW: a passing CROSS_FAMILY_DIFF from an independent reviewer on the current attempt, lease_generation & commit_sha is required')
    WHERE NOT EXISTS (
        SELECT 1 FROM merge_intents mi WHERE mi.task_id = NEW.id AND mi.new_sha = NEW.commit_sha AND mi.settled = 0 AND mi.ref_applied = 1
    )
    AND NOT EXISTS (
        SELECT 1 FROM reviews r
        WHERE r.task_id = NEW.id
          AND r.review_type = 'CROSS_FAMILY_DIFF'
          AND r.lease_generation = NEW.lease_generation
          AND r.escalation_round = NEW.escalation_round
          AND r.attempt_index = NEW.attempts
          AND r.candidate_sha = NEW.commit_sha
          AND r.verdict IN ('PASS', 'PASS_WITH_MINOR_NOTES')
          AND r.p0_count = 0 AND r.p1_count = 0
          AND NOT EXISTS (
              SELECT 1 FROM task_contributors c
              WHERE c.task_id = NEW.id
                AND (
                    c.model = r.reviewer_model
                    OR (
                        COALESCE((SELECT require_distinct_family FROM governance_state WHERE id = 1), 1) = 1
                        AND c.family = r.reviewer_family
                    )
                )
          )
    );

    -- An outstanding failed drift audit blocks every other merge, whatever its tier; only
    -- tasks remediating an outstanding failed audit may merge until a newer audit passes.
    SELECT RAISE(ABORT, 'DRIFT_VETO_OUTSTANDING: a failed DRIFT_SCOPE_AUDIT is unresolved; only its remediation tasks may merge')
    WHERE NOT EXISTS (
        SELECT 1 FROM merge_intents mi WHERE mi.task_id = NEW.id AND mi.new_sha = NEW.commit_sha AND mi.settled = 0 AND mi.ref_applied = 1
    )
      AND EXISTS (
          SELECT 1 FROM reviews rf
          JOIN governance_state g ON g.id = 1
          WHERE rf.review_type = 'DRIFT_SCOPE_AUDIT'
            AND rf.verdict = 'CHANGES_REQUIRED'
            AND rf.covered_through_merge_seq > g.audited_through_merge_seq
      )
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
      );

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

-- A checkpoint records the milestone's status when the decision was taken, and its
-- kind must fit that status, so an early approval can never pass for an exit decision.
DROP TRIGGER IF EXISTS trg_checkpoints_validate_insert;
CREATE TRIGGER trg_checkpoints_validate_insert
BEFORE INSERT ON checkpoints
BEGIN
    SELECT RAISE(ABORT, 'CHECKPOINT_STATUS_MISMATCH: milestone_status must equal the milestone''s current status (DESCOPED milestones take no checkpoints)')
    WHERE NOT EXISTS (
        SELECT 1 FROM milestones m WHERE m.id = NEW.milestone_id AND m.status = NEW.milestone_status
    );

    SELECT RAISE(ABORT, 'CHECKPOINT_KIND_MISMATCH: PLAN_APPROVAL needs a PLANNED milestone, STEERING an ACTIVE or REVIEW_CHECKPOINT one, MILESTONE_EXIT a COMPLETED one')
    WHERE NOT (
        (NEW.kind = 'PLAN_APPROVAL' AND NEW.milestone_status = 'PLANNED')
        OR (NEW.kind = 'STEERING' AND NEW.milestone_status IN ('ACTIVE', 'REVIEW_CHECKPOINT'))
        OR (NEW.kind = 'MILESTONE_EXIT' AND NEW.milestone_status = 'COMPLETED')
    );
END;

DROP TRIGGER IF EXISTS trg_checkpoints_immutable_update;
CREATE TRIGGER trg_checkpoints_immutable_update
BEFORE UPDATE ON checkpoints
BEGIN
    SELECT RAISE(ABORT, 'CHECKPOINTS_IMMUTABLE: recorded decisions cannot be changed');
END;

DROP TRIGGER IF EXISTS trg_checkpoints_immutable_delete;
CREATE TRIGGER trg_checkpoints_immutable_delete
BEFORE DELETE ON checkpoints
BEGIN
    SELECT RAISE(ABORT, 'CHECKPOINTS_IMMUTABLE: recorded decisions cannot be deleted');
END;

-- Milestones are created PLANNED or ACTIVE. Activating one (at insert or later) requires:
-- no later-sequence milestone has started; and the nearest earlier non-descoped milestone,
-- if any, is COMPLETED with a MILESTONE_EXIT CONTINUE as its latest checkpoint.
DROP TRIGGER IF EXISTS trg_milestones_validate_insert;
CREATE TRIGGER trg_milestones_validate_insert
BEFORE INSERT ON milestones
BEGIN
    SELECT RAISE(ABORT, 'INVALID_MILESTONE_INSERT: milestones must be created PLANNED or ACTIVE with no recorded spend')
    WHERE NEW.status NOT IN ('PLANNED', 'ACTIVE') OR NEW.actual_credits != 0;

    SELECT RAISE(ABORT, 'MILESTONE_ORDER_VIOLATION: a later-sequence milestone has already started')
    WHERE NEW.status = 'ACTIVE'
      AND EXISTS (
          SELECT 1 FROM milestones later
          WHERE later.seq > NEW.seq AND later.status IN ('ACTIVE', 'REVIEW_CHECKPOINT', 'COMPLETED')
      );

    SELECT RAISE(ABORT, 'CHECKPOINT_GATE_REQUIRED: the previous milestone must be COMPLETED with a MILESTONE_EXIT CONTINUE as its latest checkpoint')
    WHERE NEW.status = 'ACTIVE'
      AND COALESCE(
          (
              SELECT prev.status = 'COMPLETED'
                 AND COALESCE(
                     (SELECT c.decision = 'CONTINUE' AND c.kind = 'MILESTONE_EXIT'
                      FROM checkpoints c WHERE c.milestone_id = prev.id ORDER BY c.id DESC LIMIT 1),
                     0
                 )
              FROM milestones prev
              WHERE prev.seq < NEW.seq AND prev.status != 'DESCOPED'
              ORDER BY prev.seq DESC
              LIMIT 1
          ),
          1
      ) != 1;
END;

DROP TRIGGER IF EXISTS trg_milestones_identity_immutable;
CREATE TRIGGER trg_milestones_identity_immutable
BEFORE UPDATE OF id, seq ON milestones
WHEN NEW.id != OLD.id OR NEW.seq != OLD.seq
BEGIN
    SELECT RAISE(ABORT, 'MILESTONE_IDENTITY_IMMUTABLE: milestone id and seq cannot be changed');
END;

DROP TRIGGER IF EXISTS trg_milestones_no_delete;
CREATE TRIGGER trg_milestones_no_delete
BEFORE DELETE ON milestones
WHEN OLD.status != 'PLANNED'
BEGIN
    SELECT RAISE(ABORT, 'MILESTONE_DELETE_FORBIDDEN: only PLANNED milestones can be deleted');
END;

DROP TRIGGER IF EXISTS trg_milestones_validate_transition;
CREATE TRIGGER trg_milestones_validate_transition
BEFORE UPDATE OF status ON milestones
WHEN NEW.status != OLD.status
BEGIN
    SELECT RAISE(ABORT, 'MILESTONE_TERMINAL: COMPLETED and DESCOPED milestones cannot change status')
    WHERE OLD.status IN ('COMPLETED', 'DESCOPED');

    SELECT RAISE(ABORT, 'INVALID_MILESTONE_TRANSITION: allowed moves are PLANNED->ACTIVE, ACTIVE<->REVIEW_CHECKPOINT, ACTIVE/REVIEW_CHECKPOINT->COMPLETED, and ->DESCOPED')
    WHERE NOT (
        (NEW.status = 'ACTIVE' AND OLD.status IN ('PLANNED', 'REVIEW_CHECKPOINT'))
        OR (NEW.status = 'REVIEW_CHECKPOINT' AND OLD.status = 'ACTIVE')
        OR (NEW.status = 'COMPLETED' AND OLD.status IN ('ACTIVE', 'REVIEW_CHECKPOINT'))
        OR NEW.status = 'DESCOPED'
    );

    SELECT RAISE(ABORT, 'MILESTONE_ORDER_VIOLATION: a later-sequence milestone has already started')
    WHERE NEW.status = 'ACTIVE' AND OLD.status = 'PLANNED'
      AND EXISTS (
          SELECT 1 FROM milestones later
          WHERE later.seq > NEW.seq AND later.status IN ('ACTIVE', 'REVIEW_CHECKPOINT', 'COMPLETED')
      );

    SELECT RAISE(ABORT, 'CHECKPOINT_GATE_REQUIRED: the previous milestone must be COMPLETED with a MILESTONE_EXIT CONTINUE as its latest checkpoint')
    WHERE NEW.status = 'ACTIVE' AND OLD.status = 'PLANNED'
      AND COALESCE(
          (
              SELECT prev.status = 'COMPLETED'
                 AND COALESCE(
                     (SELECT c.decision = 'CONTINUE' AND c.kind = 'MILESTONE_EXIT'
                      FROM checkpoints c WHERE c.milestone_id = prev.id ORDER BY c.id DESC LIMIT 1),
                     0
                 )
              FROM milestones prev
              WHERE prev.seq < NEW.seq AND prev.status != 'DESCOPED'
              ORDER BY prev.seq DESC
              LIMIT 1
          ),
          1
      ) != 1;

    -- A milestone whose latest checkpoint is PAUSE or KILL can be neither (re)activated nor completed.
    SELECT RAISE(ABORT, 'MILESTONE_HALTED: latest checkpoint on this milestone is PAUSE or KILL')
    WHERE NEW.status IN ('ACTIVE', 'COMPLETED')
      AND COALESCE(
          (SELECT c.decision IN ('PAUSE', 'KILL') FROM checkpoints c WHERE c.milestone_id = NEW.id ORDER BY c.id DESC LIMIT 1),
          0
      ) = 1;

    SELECT RAISE(ABORT, 'UNCLOSED_OPENS: close or defer milestone opens before marking COMPLETED or DESCOPED')
    WHERE NEW.status IN ('COMPLETED', 'DESCOPED')
      AND EXISTS (
          SELECT 1 FROM opens o WHERE o.target_milestone = NEW.id AND o.status = 'OPEN'
      );

    SELECT RAISE(ABORT, 'INCOMPLETE_TASKS: all milestone tasks must be MERGED or CANCELLED before COMPLETED or DESCOPED')
    WHERE NEW.status IN ('COMPLETED', 'DESCOPED')
      AND EXISTS (
          SELECT 1 FROM tasks t WHERE t.milestone_id = NEW.id AND t.status NOT IN ('MERGED', 'CANCELLED')
      );

    -- A milestone cannot be declared complete while a failed drift audit of its own
    -- work is unresolved; remediate and pass a newer audit first.
    SELECT RAISE(ABORT, 'DRIFT_VETO_OUTSTANDING: a failed DRIFT_SCOPE_AUDIT of this milestone is unresolved; remediate before marking it COMPLETED')
    WHERE NEW.status = 'COMPLETED'
      AND EXISTS (
          SELECT 1 FROM reviews rf
          JOIN governance_state g ON g.id = 1
          WHERE rf.milestone_id = NEW.id
            AND rf.review_type = 'DRIFT_SCOPE_AUDIT'
            AND rf.verdict = 'CHANGES_REQUIRED'
            AND rf.covered_through_merge_seq > g.audited_through_merge_seq
      );

    -- Work that has started can be descoped only on a recorded RESCOPE decision.
    SELECT RAISE(ABORT, 'DESCOPE_REQUIRES_RESCOPE: descoping a started milestone needs a RESCOPE checkpoint as its latest decision')
    WHERE NEW.status = 'DESCOPED' AND OLD.status != 'PLANNED'
      AND COALESCE(
          (SELECT c.decision = 'RESCOPE' FROM checkpoints c WHERE c.milestone_id = NEW.id ORDER BY c.id DESC LIMIT 1),
          0
      ) != 1;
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

-- escalated_tasks counts every task that ever hit three strikes, including ones later
-- cancelled; replacement_tasks counts tasks that restart cancelled work under a new id.
DROP VIEW IF EXISTS v_model_efficacy;
CREATE VIEW v_model_efficacy AS
SELECT
    assigned_model,
    assigned_tier,
    COUNT(*) AS total_tasks,
    SUM(CASE WHEN status = 'MERGED' THEN 1 ELSE 0 END) AS merged_tasks,
    SUM(CASE WHEN status = 'MERGED' AND escalation_round = 0 AND attempts = 0 AND replaces_task_id IS NULL THEN 1 ELSE 0 END) AS first_pass_merges,
    SUM(CASE WHEN status = 'ESCALATED' OR escalation_round > 0 OR ever_escalated = 1 THEN 1 ELSE 0 END) AS escalated_tasks,
    SUM(CASE WHEN replaces_task_id IS NOT NULL THEN 1 ELSE 0 END) AS replacement_tasks,
    ROUND(SUM(credits_used), 2) AS total_credits,
    CASE
        WHEN SUM(CASE WHEN status = 'MERGED' THEN 1 ELSE 0 END) > 0
        THEN ROUND(SUM(credits_used) / SUM(CASE WHEN status = 'MERGED' THEN 1 ELSE 0 END), 2)
        ELSE NULL
    END AS credits_per_merged_task
FROM tasks
GROUP BY assigned_model, assigned_tier;

COMMIT;
