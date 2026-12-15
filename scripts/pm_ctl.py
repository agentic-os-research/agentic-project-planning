#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 James Morris
"""Reference SQLite state controller, verification runner & audit-log CLI (`pm_ctl.py`).

Provides the single write path for PM state transitions, enforcing per-connection
PRAGMAs (`foreign_keys = ON`, `busy_timeout = 5000`), lease-generation + expiry
fencing on `claim`/`fail`/`verify`/`merge`, real subprocess execution of
`verification_cmd` (unless `--record-only` is explicitly requested), idempotent
spend accounting, and pre-commit/post-commit JSONL audit logging.

Note: Database triggers act as deterministic tripwires for cooperative agent
orchestration; untrusted code execution requires OS/VM sandboxing.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def maybe_install_singleton_intent_index(conn: sqlite3.Connection) -> None:
    has_mi = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='merge_intents'"
    ).fetchone()
    if not has_mi:
        return
    unsettled_cnt = conn.execute("SELECT COUNT(*) FROM merge_intents WHERE settled = 0").fetchone()[0]
    if unsettled_cnt <= 1:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_merge_intents_single_unsettled "
            "ON merge_intents ((1)) WHERE settled = 0;"
        )


def open_rw(db_path: Path, schema_path: Path | None = None) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    if schema_path is not None:
        try:
            conn.executescript(schema_path.read_text(encoding="utf-8"))
            conn.execute("BEGIN IMMEDIATE;")
            maybe_install_singleton_intent_index(conn)
            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            conn.close()
            raise
        conn.execute("PRAGMA foreign_keys = ON;")
    fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
    if fk_errors:
        raise RuntimeError(f"Foreign-key integrity violation: {fk_errors}")
    return conn


def open_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def log_audit(audit_path: Path | None, event: str, payload: dict[str, object]) -> None:
    if audit_path is None:
        return
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": utc_now(), "event": event, **payload}
    with audit_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def cmd_init(args: argparse.Namespace) -> int:
    conn = open_rw(args.db, args.schema)
    conn.close()
    log_audit(args.audit_log, "db_initialized", {"db": str(args.db)})
    print(f"Initialized {args.db}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    conn = open_ro(args.db)
    now = utc_now()
    gov = conn.execute("SELECT * FROM governance_state WHERE id = 1").fetchone()
    unaudited = conn.execute(
        """
        SELECT COUNT(*) AS c FROM tasks
        WHERE status = 'MERGED'
          AND assigned_tier IN ('TIER_BOUNDED_IMPL', 'TIER_MECHANICAL')
          AND drift_exempt = 0
          AND merge_seq > ?
        """,
        (gov["audited_through_merge_seq"],),
    ).fetchone()["c"]
    print(
        f"Drift watermark: audited_through_seq={gov['audited_through_merge_seq']}, "
        f"unaudited_impl_merges={unaudited}/{gov['drift_threshold']}"
    )
    print("In-flight leases:")
    for r in conn.execute(
        "SELECT id, status, lease_owner, lease_generation, escalation_round, attempts, lease_expires_at FROM tasks WHERE status IN ('IN_PROGRESS', 'VERIFYING', 'REVIEWING') ORDER BY id"
    ):
        exp_flag = " [EXPIRED]" if (r["lease_expires_at"] and r["lease_expires_at"] <= now) else ""
        print(
            f"  {r['id']} ({r['status']}) owner={r['lease_owner']} gen={r['lease_generation']} "
            f"round={r['escalation_round']} attempt={r['attempts']} exp={r['lease_expires_at']}{exp_flag}"
        )
    print("Ready tasks:")
    for r in conn.execute("SELECT id, assigned_tier, assigned_model, title FROM v_ready_tasks"):
        print(f"  {r['id']} [{r['assigned_tier']} -> {r['assigned_model']}]: {r['title']}")
    conn.close()
    return 0


def cmd_add_milestone(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    conn.execute(
        """
        INSERT INTO milestones (id, seq, title, status, est_credits_min, est_credits_max, credit_ceiling, summary)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (args.id, args.seq, args.title, args.status, args.min_credits, args.max_credits, args.ceiling, args.summary),
    )
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "milestone_added", {"milestone_id": args.id, "seq": args.seq, "status": args.status})
    return 0


def cmd_add_workstream(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    conn.execute(
        """
        INSERT INTO workstreams (id, name, owned_paths, primary_tier, worktree_dir)
        VALUES (?, ?, ?, ?, ?)
        """,
        (args.id, args.name, args.owned_paths, args.primary_tier, args.worktree_dir),
    )
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "workstream_added", {"workstream_id": args.id})
    return 0


def cmd_add_task(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    conn.execute(
        """
        INSERT INTO tasks (
            id, milestone_id, workstream_id, title, assigned_tier, assigned_model,
            assigned_family, remediates_review_id, verification_cmd
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            args.id,
            args.milestone_id,
            args.workstream_id,
            args.title,
            args.tier,
            args.model,
            args.family,
            args.remediates_review_id,
            args.verification_cmd,
        ),
    )
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "task_added", {"task_id": args.id, "tier": args.tier, "model": args.model})
    return 0


def cmd_add_dep(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    conn.execute("INSERT INTO task_deps (task_id, depends_on_task_id) VALUES (?, ?)", (args.task_id, args.depends_on))
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "dep_added", {"task_id": args.task_id, "depends_on": args.depends_on})
    return 0


def cmd_claim(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    ready = conn.execute("SELECT id FROM v_ready_tasks WHERE id = ?", (args.task_id,)).fetchone()
    if not ready:
        conn.execute("ROLLBACK;")
        raise SystemExit(f"Task {args.task_id} is not ready to claim (unready, paused/killed, or over ceiling)")
    now = utc_now()
    expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=args.ttl)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        """
        UPDATE tasks
        SET status = 'IN_PROGRESS',
            lease_owner = ?,
            lease_generation = lease_generation + 1,
            lease_expires_at = ?,
            verified_sha = NULL,
            commit_sha = NULL,
            updated_at = ?
        WHERE id = ?
        """,
        (args.owner, expires, now, args.task_id),
    )
    gen = conn.execute("SELECT lease_generation FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "task_claimed", {"task_id": args.task_id, "owner": args.owner, "generation": gen})
    print(json.dumps({"task_id": args.task_id, "lease_generation": gen, "lease_expires_at": expires}))
    return 0


def cmd_renew(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    now = utc_now()
    expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=args.ttl)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur = conn.execute(
        """
        UPDATE tasks
        SET lease_expires_at = ?, updated_at = ?
        WHERE id = ? AND lease_owner = ? AND lease_generation = ?
          AND status IN ('IN_PROGRESS', 'VERIFYING', 'REVIEWING')
          AND (lease_expires_at IS NULL OR lease_expires_at > ?)
        """,
        (expires, now, args.task_id, args.owner, args.generation, now),
    )
    if cur.rowcount != 1:
        conn.execute("ROLLBACK;")
        conn.close()
        raise SystemExit("Lease renew failed: task not active, expired, or owner/generation mismatch")
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "lease_renewed", {"task_id": args.task_id, "generation": args.generation, "lease_expires_at": expires})
    print(json.dumps({"task_id": args.task_id, "lease_generation": args.generation, "lease_expires_at": expires}))
    return 0


def cmd_fail(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    now = utc_now()
    row = conn.execute(
        """
        SELECT escalation_round, attempts, lease_owner, lease_generation, lease_expires_at, status
        FROM tasks WHERE id = ?
        """,
        (args.task_id,),
    ).fetchone()
    if not row:
        conn.execute("ROLLBACK;")
        raise SystemExit(f"Unknown task {args.task_id}")
    if (
        row["lease_owner"] != args.owner
        or int(row["lease_generation"]) != args.generation
        or (row["lease_expires_at"] is not None and row["lease_expires_at"] <= now)
    ):
        conn.execute("ROLLBACK;")
        raise SystemExit("Lease owner/generation mismatch or expired lease on fail")
    next_attempt = int(row["attempts"]) + 1
    conn.execute(
        """
        INSERT INTO task_failures (task_id, escalation_round, attempt_number, candidate_sha, stage, credits_spent, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (args.task_id, int(row["escalation_round"]), next_attempt, args.sha, args.stage, args.credits, args.reason, now),
    )
    new_status = conn.execute("SELECT status FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
    conn.execute("COMMIT;")
    conn.close()
    log_audit(
        args.audit_log,
        "task_failed",
        {"task_id": args.task_id, "round": int(row["escalation_round"]), "attempt": next_attempt, "stage": args.stage, "new_status": new_status},
    )
    print(json.dumps({"task_id": args.task_id, "attempt": next_attempt, "status": new_status}))
    return 0


def verify_git_worktree(workdir: Path, expected_sha: str) -> None:
    head = subprocess.run(
        ["git", "-C", str(workdir), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if head.returncode != 0 or head.stdout.strip() != expected_sha:
        raise SystemExit(f"Git HEAD mismatch in {workdir}: expected {expected_sha}, got {head.stdout.strip()!r}")
    dirty = subprocess.run(
        ["git", "-C", str(workdir), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if dirty.returncode != 0 or dirty.stdout.strip() != "":
        raise SystemExit(f"Worktree {workdir} has uncommitted changes during verify")


def cmd_verify(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    now = utc_now()
    row = conn.execute("SELECT verification_cmd FROM tasks WHERE id = ?", (args.task_id,)).fetchone()
    if not row:
        conn.execute("ROLLBACK;")
        conn.close()
        raise SystemExit(f"Unknown task {args.task_id}")

    # Atomically enter VERIFYING from IN_PROGRESS or REVIEWING only (rejecting overlapping VERIFYING runs!),
    # stamping a monotonic verify_nonce and clearing prior verified_sha BEFORE running verification_cmd.
    pre = conn.execute(
        """
        UPDATE tasks
        SET status = 'VERIFYING',
            verify_nonce = verify_nonce + 1,
            verified_sha = NULL,
            commit_sha = NULL,
            updated_at = ?
        WHERE id = ? AND lease_owner = ? AND lease_generation = ?
          AND status IN ('IN_PROGRESS', 'REVIEWING')
          AND (lease_expires_at IS NULL OR lease_expires_at > ?)
        """,
        (now, args.task_id, args.owner, args.generation, now),
    )
    if pre.rowcount != 1:
        conn.execute("ROLLBACK;")
        conn.close()
        raise SystemExit("Task lease invalid, expired, already VERIFYING concurrently, or not active")
    nonce = int(conn.execute("SELECT verify_nonce FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0])
    conn.execute("COMMIT;")

    def reset_on_verify_abort() -> None:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            """
            UPDATE tasks
            SET status = 'IN_PROGRESS', verified_sha = NULL, commit_sha = NULL, updated_at = ?
            WHERE id = ? AND status = 'VERIFYING' AND verify_nonce = ?
            """,
            (utc_now(), args.task_id, nonce),
        )
        conn.execute("COMMIT;")
        conn.close()

    try:
        if args.require_git:
            verify_git_worktree(args.workdir, args.sha)
        if not args.record_only:
            res = subprocess.run(["sh", "-c", row["verification_cmd"]], cwd=args.workdir, check=False)
            if res.returncode != 0:
                raise SystemExit(f"verification_cmd failed with exit code {res.returncode}")
        if args.require_git:
            verify_git_worktree(args.workdir, args.sha)

        conn.execute("BEGIN IMMEDIATE;")
        now2 = utc_now()
        cur = conn.execute(
            """
            UPDATE tasks
            SET status = 'REVIEWING', verified_sha = ?, commit_sha = ?, updated_at = ?
            WHERE id = ? AND lease_owner = ? AND lease_generation = ?
              AND status = 'VERIFYING' AND verify_nonce = ?
              AND (lease_expires_at IS NULL OR lease_expires_at > ?)
            """,
            (args.sha, args.sha, now2, args.task_id, args.owner, args.generation, nonce, now2),
        )
        if cur.rowcount != 1:
            raise SystemExit("Lease invalidated concurrently during verify")
        conn.execute("COMMIT;")
    except BaseException:
        reset_on_verify_abort()
        raise

    conn.close()
    log_audit(args.audit_log, "task_verified", {"task_id": args.task_id, "verified_sha": args.sha, "ran_cmd": not args.record_only})
    return 0


def cmd_record_review(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    ms_id = args.milestone_id
    if args.task_id is not None:
        trow = conn.execute("SELECT milestone_id FROM tasks WHERE id = ?", (args.task_id,)).fetchone()
        if not trow:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit(f"Unknown task {args.task_id}")
        if ms_id is not None and ms_id != trow["milestone_id"]:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit(f"--milestone-id {ms_id!r} disagrees with task milestone {trow['milestone_id']!r}")
        ms_id = trow["milestone_id"]

    existing = conn.execute("SELECT * FROM reviews WHERE review_key = ?", (args.review_key,)).fetchone()
    if existing:
        exp_round = args.round if args.round is not None else 0
        exp_att = args.attempt if args.attempt is not None else 0
        same = (
            existing["milestone_id"] == ms_id
            and existing["review_type"] == args.type
            and existing["task_id"] == args.task_id
            and existing["lease_generation"] == args.generation
            and int(existing["escalation_round"]) == exp_round
            and int(existing["attempt_index"]) == exp_att
            and existing["candidate_sha"] == args.sha
            and existing["covered_through_merge_seq"] == args.covered_seq
            and existing["reviewer_tier"] == args.tier
            and existing["reviewer_model"] == args.model
            and existing["reviewer_family"] == args.family
            and existing["verdict"] == args.verdict
            and int(existing["p0_count"]) == args.p0
            and int(existing["p1_count"]) == args.p1
            and abs(float(existing["credits_spent"]) - float(args.credits)) <= 1e-9
            and existing["report_path"] == args.report
        )
        conn.execute("ROLLBACK;")
        conn.close()
        if not same:
            raise SystemExit(f"Conflicting review_key reuse for {args.review_key!r} with differing payload")
        print(json.dumps({"review_id": existing["id"], "verdict": existing["verdict"], "idempotent_replay": True}))
        return 0

    if args.task_id is not None:
        if args.generation is None or args.round is None or args.attempt is None:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit("Task reviews require explicit --generation, --round, and --attempt dispatched at review start")
    elif not ms_id:
        conn.execute("ROLLBACK;")
        conn.close()
        raise SystemExit("Taskless reviews require --milestone-id")

    cur = conn.execute(
        """
        INSERT INTO reviews (
            review_key, milestone_id, review_type, task_id, lease_generation,
            escalation_round, attempt_index, candidate_sha,
            covered_through_merge_seq, reviewer_tier, reviewer_model, reviewer_family,
            verdict, p0_count, p1_count, credits_spent, report_path
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            args.review_key,
            ms_id,
            args.type,
            args.task_id,
            args.generation,
            args.round if args.round is not None else 0,
            args.attempt if args.attempt is not None else 0,
            args.sha,
            args.covered_seq,
            args.tier,
            args.model,
            args.family,
            args.verdict,
            args.p0,
            args.p1,
            args.credits,
            args.report,
        ),
    )
    rev_id = cur.lastrowid
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "review_recorded", {"review_id": rev_id, "review_key": args.review_key, "type": args.type, "task_id": args.task_id, "verdict": args.verdict})
    print(json.dumps({"review_id": rev_id, "verdict": args.verdict}))
    return 0


def resolve_git_common_dir(git_repo: Path) -> str:
    res = subprocess.run(
        ["git", "-C", str(git_repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        raise SystemExit(f"Failed to resolve git common dir for {git_repo}")
    return str(Path(res.stdout.strip()).resolve())


def inspect_reflog_token(git_repo: str, ref_name: str, token: str) -> tuple[bool, bool]:
    """Return (reflog_readable, token_present)."""
    marker = f"pm_ctl:merge:{token}"
    res = subprocess.run(
        ["git", "-C", git_repo, "log", "-g", "--format=%gs", ref_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return (False, False)
    return (True, any(line.strip() == marker for line in res.stdout.splitlines()))


def ensure_branch_not_checked_out(git_repo: Path, branch: str) -> None:
    wt = subprocess.run(
        ["git", "-C", str(git_repo), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if wt.returncode != 0:
        raise SystemExit(f"Failed to inspect worktrees in {git_repo}")
    target_line = f"branch refs/heads/{branch}"
    for line in wt.stdout.splitlines():
        if line.strip() == target_line:
            raise SystemExit(
                f"Target branch {branch!r} is currently checked out in a worktree of {git_repo}; "
                "detach HEAD or use a bare/integration ref before update-ref."
            )


def cmd_merge(args: argparse.Namespace) -> int:
    if (args.git_repo is None) != (not bool(args.ff_branch)):
        raise SystemExit("--git-repo and --ff-branch must be supplied together")
    repo_str = str(args.git_repo.resolve()) if args.git_repo is not None else ""
    common_dir = resolve_git_common_dir(args.git_repo) if args.git_repo is not None else ""
    log_audit(args.audit_log, "merge_intent", {"task_id": args.task_id, "sha": args.sha, "git_common_dir": common_dir, "ff_branch": args.ff_branch})
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    now = utc_now()
    cur = conn.execute(
        "SELECT status, commit_sha, merge_seq, milestone_id, lease_owner, lease_generation, lease_expires_at FROM tasks WHERE id = ?",
        (args.task_id,),
    ).fetchone()
    if not cur:
        conn.execute("ROLLBACK;")
        conn.close()
        raise SystemExit(f"Unknown task {args.task_id}")

    intent = conn.execute("SELECT * FROM merge_intents WHERE task_id = ?", (args.task_id,)).fetchone()
    if cur["status"] == "MERGED":
        if cur["commit_sha"] != args.sha:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit("Task already MERGED at a different commit_sha")
        expected_common = intent["git_common_dir"] if intent else ""
        expected_branch = intent["ff_branch"] if intent else ""
        if common_dir != expected_common or args.ff_branch != expected_branch:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit("Merge replay arguments disagree with recorded merge target")
        seq = cur["merge_seq"]
        conn.execute("ROLLBACK;")
        conn.close()
        print(json.dumps({"task_id": args.task_id, "merge_seq": seq, "idempotent_replay": True}))
        return 0

    # Crash recovery: settle ONLY when reflog proves THIS exact authorized intent_token advanced the ref
    # AND the current target ref still contains new_sha as an ancestor.
    if intent and int(intent["settled"]) == 0:
        if intent["new_sha"] != args.sha or intent["git_common_dir"] != common_dir or intent["ff_branch"] != args.ff_branch:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit("Unsettled merge_intent exists with different target parameters")
        ref_name = f"refs/heads/{args.ff_branch}"
        tok = str(intent["intent_token"])
        cur_ref = subprocess.run(
            ["git", "-C", repo_str, "rev-parse", "--verify", ref_name],
            capture_output=True,
            text=True,
            check=False,
        )
        if cur_ref.returncode != 0:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit(f"Cannot inspect target ref {ref_name} while merge_intent is unsettled")
        cur_tip = cur_ref.stdout.strip()
        reflog_ok, has_token = inspect_reflog_token(repo_str, ref_name, tok)
        applied_by_us = int(intent["ref_applied"]) == 1 or has_token
        if applied_by_us:
            anc = subprocess.run(
                ["git", "-C", repo_str, "merge-base", "--is-ancestor", args.sha, cur_tip],
                check=False,
            )
            if anc.returncode != 0:
                conn.execute("ROLLBACK;")
                conn.close()
                raise SystemExit(f"Target ref {ref_name} ({cur_tip}) diverged from applied candidate {args.sha}; manual reconciliation required")
            conn.execute("UPDATE merge_intents SET ref_applied = 1 WHERE task_id = ? AND intent_token = ?", (args.task_id, tok))
            conn.execute("UPDATE tasks SET status = 'MERGED', commit_sha = ?, updated_at = ? WHERE id = ?", (args.sha, now, args.task_id))
            if float(intent["credits"]) > 0:
                conn.execute(
                    "INSERT OR IGNORE INTO spend_events (idempotency_key, milestone_id, task_id, credits, note) VALUES (?, ?, ?, ?, 'merge_settlement')",
                    (f"merge:{args.task_id}:{args.sha}", cur["milestone_id"], args.task_id, float(intent["credits"])),
                )
            settled_upd = conn.execute("UPDATE merge_intents SET settled = 1 WHERE task_id = ? AND intent_token = ?", (args.task_id, tok))
            if settled_upd.rowcount != 1:
                conn.execute("ROLLBACK;")
                conn.close()
                raise SystemExit("Failed to settle merge_intent row")
            maybe_install_singleton_intent_index(conn)
            seq = conn.execute("SELECT merge_seq FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
            conn.execute("COMMIT;")
            conn.close()
            log_audit(args.audit_log, "task_merged_recovered", {"task_id": args.task_id, "commit_sha": args.sha, "merge_seq": seq})
            print(json.dumps({"task_id": args.task_id, "merge_seq": seq, "recovered": True}))
            return 0
        if not reflog_ok or cur_tip != intent["old_sha"]:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit(f"Cannot safely release unsettled merge_intent on {ref_name} (reflog_ok={reflog_ok}, tip={cur_tip})")
        # Proven unapplied (reflog readable, token absent, tip == old_sha): commit release immediately
        # so an expired worker lease below cannot roll back the reservation cleanup!
        conn.execute("DELETE FROM merge_intents WHERE task_id = ? AND intent_token = ? AND settled = 0 AND ref_applied = 0", (args.task_id, tok))
        maybe_install_singleton_intent_index(conn)
        conn.execute("COMMIT;")
        conn.execute("BEGIN IMMEDIATE;")
        now = utc_now()
        cur = conn.execute(
            "SELECT status, commit_sha, merge_seq, milestone_id, lease_owner, lease_generation, lease_expires_at FROM tasks WHERE id = ?",
            (args.task_id,),
        ).fetchone()

    if (
        cur["lease_owner"] != args.owner
        or int(cur["lease_generation"]) != args.generation
        or (cur["lease_expires_at"] is not None and cur["lease_expires_at"] <= now)
    ):
        conn.execute("ROLLBACK;")
        conn.close()
        raise SystemExit("Lease owner/generation mismatch or expired lease on merge")

    if args.git_repo is None:
        upd = conn.execute(
            """
            UPDATE tasks
            SET status = 'MERGED', commit_sha = ?, updated_at = ?
            WHERE id = ? AND verified_sha = ? AND lease_owner = ? AND lease_generation = ?
              AND (lease_expires_at IS NULL OR lease_expires_at > ?)
            """,
            (args.sha, now, args.task_id, args.sha, args.owner, args.generation, now),
        )
        if upd.rowcount != 1:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit("Merge rejected: task not verified at sha or lease mismatch")
        if args.credits > 0:
            conn.execute(
                "INSERT OR IGNORE INTO spend_events (idempotency_key, milestone_id, task_id, credits, note) VALUES (?, ?, ?, ?, 'merge_settlement')",
                (f"merge:{args.task_id}:{args.sha}", cur["milestone_id"], args.task_id, args.credits),
            )
        seq = conn.execute("SELECT merge_seq FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
        conn.execute("COMMIT;")
        conn.close()
        log_audit(args.audit_log, "task_merged", {"task_id": args.task_id, "commit_sha": args.sha, "merge_seq": seq})
        print(json.dumps({"task_id": args.task_id, "merge_seq": seq}))
        return 0

    # Txn 1: Validate ALL merge triggers inside SAVEPOINT BEFORE persisting merge_intents!
    ref_name = f"refs/heads/{args.ff_branch}"
    ensure_branch_not_checked_out(args.git_repo, args.ff_branch)
    old_ref = subprocess.run(
        ["git", "-C", repo_str, "rev-parse", "--verify", ref_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if old_ref.returncode != 0:
        conn.execute("ROLLBACK;")
        conn.close()
        raise SystemExit(f"Target branch {ref_name} does not exist in {repo_str}")
    old_sha = old_ref.stdout.strip()
    intent_token = uuid.uuid4().hex

    # If target branch already points at args.sha, settle in a single atomic SQLite transaction (no Git write needed).
    if old_sha == args.sha:
        upd_noop = conn.execute(
            """
            UPDATE tasks
            SET status = 'MERGED', commit_sha = ?, updated_at = ?
            WHERE id = ? AND verified_sha = ? AND lease_owner = ? AND lease_generation = ?
              AND (lease_expires_at IS NULL OR lease_expires_at > ?)
            """,
            (args.sha, now, args.task_id, args.sha, args.owner, args.generation, now),
        )
        if upd_noop.rowcount != 1:
            conn.execute("ROLLBACK;")
            conn.close()
            raise SystemExit("Merge rejected: task not verified at sha or lease mismatch")
        if args.credits > 0:
            conn.execute(
                "INSERT OR IGNORE INTO spend_events (idempotency_key, milestone_id, task_id, credits, note) VALUES (?, ?, ?, ?, 'merge_settlement')",
                (f"merge:{args.task_id}:{args.sha}", cur["milestone_id"], args.task_id, args.credits),
            )
        conn.execute(
            """
            INSERT INTO merge_intents (task_id, intent_token, git_common_dir, git_repo, ff_branch, old_sha, new_sha, credits, ref_applied, settled)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 1)
            """,
            (args.task_id, intent_token, common_dir, repo_str, args.ff_branch, old_sha, args.sha, args.credits),
        )
        seq = conn.execute("SELECT merge_seq FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
        conn.execute("COMMIT;")
        conn.close()
        log_audit(args.audit_log, "task_merged", {"task_id": args.task_id, "commit_sha": args.sha, "merge_seq": seq})
        print(json.dumps({"task_id": args.task_id, "merge_seq": seq}))
        return 0

    ff = subprocess.run(["git", "-C", repo_str, "merge-base", "--is-ancestor", old_sha, args.sha], check=False)
    if ff.returncode != 0:
        conn.execute("ROLLBACK;")
        conn.close()
        raise SystemExit(f"Candidate {args.sha} is not a fast-forward descendant of {ref_name} ({old_sha})")

    conn.execute("SAVEPOINT sp_precheck_merge;")
    pre_upd = conn.execute(
        """
        UPDATE tasks
        SET status = 'MERGED', commit_sha = ?, updated_at = ?
        WHERE id = ? AND verified_sha = ? AND lease_owner = ? AND lease_generation = ?
          AND (lease_expires_at IS NULL OR lease_expires_at > ?)
        """,
        (args.sha, now, args.task_id, args.sha, args.owner, args.generation, now),
    )
    if pre_upd.rowcount != 1:
        conn.execute("ROLLBACK;")
        conn.close()
        raise SystemExit("Merge rejected: task not verified at sha or lease mismatch")
    conn.execute("ROLLBACK TO sp_precheck_merge;")
    conn.execute("RELEASE sp_precheck_merge;")

    conn.execute(
        """
        INSERT INTO merge_intents (task_id, intent_token, git_common_dir, git_repo, ff_branch, old_sha, new_sha, credits, ref_applied, settled)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0)
        """,
        (args.task_id, intent_token, common_dir, repo_str, args.ff_branch, old_sha, args.sha, args.credits),
    )
    conn.execute("COMMIT;")

    # Txn 2: Hold BEGIN IMMEDIATE writer lock across revalidation AND reflog-tagged CAS;
    # only delete merge_intents on failure when reflog + tip prove the CAS never wrote!
    conn.execute("BEGIN IMMEDIATE;")
    now_lock = utc_now()
    cas_attempted = False
    try:
        own_chk = conn.execute(
            "SELECT 1 FROM merge_intents WHERE task_id = ? AND intent_token = ? AND settled = 0",
            (args.task_id, intent_token),
        ).fetchone()
        if not own_chk:
            raise SystemExit("Lost merge_intent reservation before CAS")

        conn.execute("SAVEPOINT sp_lock_recheck;")
        conn.execute("DELETE FROM merge_intents WHERE task_id = ? AND intent_token = ?", (args.task_id, intent_token))
        upd_final = conn.execute(
            """
            UPDATE tasks
            SET status = 'MERGED', commit_sha = ?, updated_at = ?
            WHERE id = ? AND verified_sha = ? AND lease_owner = ? AND lease_generation = ?
              AND (lease_expires_at IS NULL OR lease_expires_at > ?)
            """,
            (args.sha, now_lock, args.task_id, args.sha, args.owner, args.generation, now_lock),
        )
        if upd_final.rowcount != 1:
            raise SystemExit("Merge rejected under writer lock: task state or lease changed")
        if args.credits > 0:
            conn.execute(
                "INSERT OR IGNORE INTO spend_events (idempotency_key, milestone_id, task_id, credits, note) VALUES (?, ?, ?, ?, 'merge_settlement')",
                (f"merge:{args.task_id}:{args.sha}", cur["milestone_id"], args.task_id, args.credits),
            )
        conn.execute(
            """
            INSERT INTO merge_intents (task_id, intent_token, git_common_dir, git_repo, ff_branch, old_sha, new_sha, credits, ref_applied, settled)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 1)
            """,
            (args.task_id, intent_token, common_dir, repo_str, args.ff_branch, old_sha, args.sha, args.credits),
        )
        conn.execute("RELEASE sp_lock_recheck;")

        cas_attempted = True
        adv = subprocess.run(
            [
                "git",
                "-C",
                repo_str,
                "-c",
                "core.logAllRefUpdates=always",
                "update-ref",
                "-m",
                f"pm_ctl:merge:{intent_token}",
                ref_name,
                args.sha,
                old_sha,
            ],
            check=False,
        )
        if adv.returncode != 0:
            raise SystemExit(f"Compare-and-swap update-ref failed on {ref_name}")

        seq = conn.execute("SELECT merge_seq FROM tasks WHERE id = ?", (args.task_id,)).fetchone()[0]
        conn.execute("COMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        can_delete = not cas_attempted
        if cas_attempted:
            chk_ref = subprocess.run(
                ["git", "-C", repo_str, "rev-parse", "--verify", ref_name],
                capture_output=True,
                text=True,
                check=False,
            )
            rl_ok, rl_has = inspect_reflog_token(repo_str, ref_name, intent_token)
            if chk_ref.returncode == 0 and chk_ref.stdout.strip() == old_sha and rl_ok and not rl_has:
                can_delete = True
        if can_delete:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "DELETE FROM merge_intents WHERE task_id = ? AND intent_token = ? AND settled = 0 AND ref_applied = 0",
                (args.task_id, intent_token),
            )
            conn.execute("COMMIT;")
        conn.close()
        raise

    conn.close()
    log_audit(args.audit_log, "task_merged", {"task_id": args.task_id, "commit_sha": args.sha, "merge_seq": seq})
    print(json.dumps({"task_id": args.task_id, "merge_seq": seq}))
    return 0


def cmd_resolve_escalation(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    row = conn.execute("SELECT escalation_round FROM tasks WHERE id = ?", (args.task_id,)).fetchone()
    if not row:
        conn.execute("ROLLBACK;")
        raise SystemExit(f"Unknown task {args.task_id}")
    conn.execute(
        """
        INSERT INTO escalation_resolutions (task_id, resolved_round, resolved_by, resolution, new_tier, new_model, new_family)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (args.task_id, int(row["escalation_round"]), args.resolved_by, args.resolution, args.new_tier, args.new_model, args.new_family),
    )
    new_round = int(row["escalation_round"]) + 1
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "escalation_resolved", {"task_id": args.task_id, "new_round": new_round})
    print(json.dumps({"task_id": args.task_id, "escalation_round": new_round, "status": "QUEUED"}))
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    cur = conn.execute(
        "UPDATE tasks SET status = 'CANCELLED', lease_owner = NULL, lease_expires_at = NULL, updated_at = ? WHERE id = ?",
        (utc_now(), args.task_id),
    )
    if cur.rowcount != 1:
        conn.execute("ROLLBACK;")
        raise SystemExit(f"Unknown task {args.task_id}")
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "task_cancelled", {"task_id": args.task_id, "reason": args.reason})
    return 0


def cmd_checkpoint(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    ms = conn.execute("SELECT actual_credits FROM milestones WHERE id = ?", (args.milestone_id,)).fetchone()
    if not ms:
        conn.execute("ROLLBACK;")
        raise SystemExit(f"Unknown milestone {args.milestone_id}")
    conn.execute(
        "INSERT INTO checkpoints (milestone_id, decision, decided_by, credits_spent, notes) VALUES (?, ?, ?, ?, ?)",
        (args.milestone_id, args.decision, args.decided_by, float(ms["actual_credits"]), args.notes),
    )
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "checkpoint_recorded", {"milestone_id": args.milestone_id, "decision": args.decision, "decided_by": args.decided_by})
    return 0


def cmd_milestone_status(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    cur = conn.execute("UPDATE milestones SET status = ? WHERE id = ?", (args.status, args.milestone_id))
    if cur.rowcount != 1:
        conn.execute("ROLLBACK;")
        raise SystemExit(f"Unknown milestone {args.milestone_id}")
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "milestone_status_changed", {"milestone_id": args.milestone_id, "status": args.status})
    return 0


def cmd_add_open(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    conn.execute(
        "INSERT INTO opens (id, title, impact, status, target_milestone, closure_experiment) VALUES (?, ?, ?, 'OPEN', ?, ?)",
        (args.id, args.title, args.impact, args.milestone_id, args.experiment),
    )
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "open_added", {"open_id": args.id})
    return 0


def cmd_close_open(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    cur = conn.execute(
        "UPDATE opens SET status = ?, resolution = ? WHERE id = ?",
        (args.status, args.resolution, args.id),
    )
    if cur.rowcount != 1:
        conn.execute("ROLLBACK;")
        raise SystemExit(f"Unknown open {args.id}")
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "open_updated", {"open_id": args.id, "status": args.status})
    return 0


def cmd_record_spend(args: argparse.Namespace) -> int:
    conn = open_rw(args.db)
    conn.execute("BEGIN IMMEDIATE;")
    conn.execute(
        "INSERT OR IGNORE INTO spend_events (idempotency_key, milestone_id, task_id, credits, note) VALUES (?, ?, ?, ?, ?)",
        (args.key, args.milestone_id, args.task_id, args.credits, args.note),
    )
    conn.execute("COMMIT;")
    conn.close()
    log_audit(args.audit_log, "spend_recorded", {"key": args.key, "credits": args.credits})
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="Reference SQLite PM governance controller")
    p.add_argument("--db", type=Path, required=True)
    p.add_argument("--audit-log", type=Path, default=None)
    sub = p.add_subparsers(dest="cmd", required=True)

    s_init = sub.add_parser("init")
    s_init.add_argument("--schema", type=Path, required=True)

    sub.add_parser("status")

    s_ms = sub.add_parser("add-milestone")
    s_ms.add_argument("--id", required=True)
    s_ms.add_argument("--seq", type=int, required=True)
    s_ms.add_argument("--title", required=True)
    s_ms.add_argument("--status", default="PLANNED", choices=["PLANNED", "ACTIVE", "REVIEW_CHECKPOINT", "COMPLETED", "DESCOPED"])
    s_ms.add_argument("--min-credits", type=int, required=True)
    s_ms.add_argument("--max-credits", type=int, required=True)
    s_ms.add_argument("--ceiling", type=float, default=None)
    s_ms.add_argument("--summary", required=True)

    s_ws = sub.add_parser("add-workstream")
    s_ws.add_argument("--id", required=True)
    s_ws.add_argument("--name", required=True)
    s_ws.add_argument("--owned-paths", required=True)
    s_ws.add_argument("--primary-tier", required=True)
    s_ws.add_argument("--worktree-dir", required=True)

    s_tk = sub.add_parser("add-task")
    s_tk.add_argument("--id", required=True)
    s_tk.add_argument("--milestone-id", required=True)
    s_tk.add_argument("--workstream-id", required=True)
    s_tk.add_argument("--title", required=True)
    s_tk.add_argument("--tier", required=True)
    s_tk.add_argument("--model", required=True)
    s_tk.add_argument("--family", required=True)
    s_tk.add_argument("--remediates-review-id", type=int, default=None)
    s_tk.add_argument("--verification-cmd", required=True)

    s_dep = sub.add_parser("add-dep")
    s_dep.add_argument("--task-id", required=True)
    s_dep.add_argument("--depends-on", required=True)

    s_claim = sub.add_parser("claim")
    s_claim.add_argument("--task-id", required=True)
    s_claim.add_argument("--owner", required=True)
    s_claim.add_argument("--ttl", type=int, default=14400)

    s_rnw = sub.add_parser("renew")
    s_rnw.add_argument("--task-id", required=True)
    s_rnw.add_argument("--owner", required=True)
    s_rnw.add_argument("--generation", type=int, required=True)
    s_rnw.add_argument("--ttl", type=int, default=14400)

    s_fail = sub.add_parser("fail")
    s_fail.add_argument("--task-id", required=True)
    s_fail.add_argument("--owner", required=True)
    s_fail.add_argument("--generation", type=int, required=True)
    s_fail.add_argument("--stage", required=True, choices=["IMPLEMENT", "VERIFY", "REVIEW"])
    s_fail.add_argument("--reason", required=True)
    s_fail.add_argument("--credits", type=float, default=0.0)
    s_fail.add_argument("--sha", default=None)

    s_ver = sub.add_parser("verify")
    s_ver.add_argument("--task-id", required=True)
    s_ver.add_argument("--owner", required=True)
    s_ver.add_argument("--generation", type=int, required=True)
    s_ver.add_argument("--sha", required=True)
    s_ver.add_argument("--workdir", type=Path, default=Path("."))
    s_ver.add_argument("--require-git", action="store_true")
    s_ver.add_argument("--record-only", action="store_true")

    s_rev = sub.add_parser("record-review")
    s_rev.add_argument("--review-key", required=True)
    s_rev.add_argument("--milestone-id", default=None)
    s_rev.add_argument("--type", required=True, choices=["PROJECT_REALISM", "CROSS_FAMILY_DIFF", "DRIFT_SCOPE_AUDIT", "ADVERSARIAL_SECURITY", "MECHANICAL_SECURITY_SCAN"])
    s_rev.add_argument("--task-id", default=None)
    s_rev.add_argument("--generation", type=int, default=None)
    s_rev.add_argument("--round", type=int, default=None)
    s_rev.add_argument("--attempt", type=int, default=None)
    s_rev.add_argument("--sha", required=True)
    s_rev.add_argument("--covered-seq", type=int, default=None)
    s_rev.add_argument("--tier", required=True)
    s_rev.add_argument("--model", required=True)
    s_rev.add_argument("--family", required=True)
    s_rev.add_argument("--verdict", required=True, choices=["PASS", "PASS_WITH_MINOR_NOTES", "CHANGES_REQUIRED"])
    s_rev.add_argument("--p0", type=int, default=0)
    s_rev.add_argument("--p1", type=int, default=0)
    s_rev.add_argument("--credits", type=float, default=0.0)
    s_rev.add_argument("--report", required=True)

    s_mrg = sub.add_parser("merge")
    s_mrg.add_argument("--task-id", required=True)
    s_mrg.add_argument("--owner", required=True)
    s_mrg.add_argument("--generation", type=int, required=True)
    s_mrg.add_argument("--sha", required=True)
    s_mrg.add_argument("--git-repo", type=Path, default=None)
    s_mrg.add_argument("--ff-branch", default="")
    s_mrg.add_argument("--credits", type=float, default=0.0)

    s_esc = sub.add_parser("resolve-escalation")
    s_esc.add_argument("--task-id", required=True)
    s_esc.add_argument("--resolved-by", required=True)
    s_esc.add_argument("--resolution", required=True)
    s_esc.add_argument("--new-tier", default=None)
    s_esc.add_argument("--new-model", default=None)
    s_esc.add_argument("--new-family", default=None)

    s_can = sub.add_parser("cancel")
    s_can.add_argument("--task-id", required=True)
    s_can.add_argument("--reason", required=True)

    s_chk = sub.add_parser("checkpoint")
    s_chk.add_argument("--milestone-id", required=True)
    s_chk.add_argument("--decision", required=True, choices=["CONTINUE", "RESCOPE", "PAUSE", "KILL"])
    s_chk.add_argument("--decided-by", required=True)
    s_chk.add_argument("--notes", required=True)

    s_mst = sub.add_parser("milestone-status")
    s_mst.add_argument("--milestone-id", required=True)
    s_mst.add_argument("--status", required=True, choices=["PLANNED", "ACTIVE", "REVIEW_CHECKPOINT", "COMPLETED", "DESCOPED"])

    s_opn = sub.add_parser("add-open")
    s_opn.add_argument("--id", required=True)
    s_opn.add_argument("--title", required=True)
    s_opn.add_argument("--impact", required=True)
    s_opn.add_argument("--milestone-id", required=True)
    s_opn.add_argument("--experiment", required=True)

    s_copn = sub.add_parser("close-open")
    s_copn.add_argument("--id", required=True)
    s_copn.add_argument("--status", default="CLOSED", choices=["CLOSED", "DEFERRED"])
    s_copn.add_argument("--resolution", required=True)

    s_spd = sub.add_parser("record-spend")
    s_spd.add_argument("--key", required=True)
    s_spd.add_argument("--milestone-id", required=True)
    s_spd.add_argument("--task-id", default=None)
    s_spd.add_argument("--credits", type=float, required=True)
    s_spd.add_argument("--note", default="")

    args = p.parse_args()
    dispatch = {
        "init": cmd_init,
        "status": cmd_status,
        "add-milestone": cmd_add_milestone,
        "add-workstream": cmd_add_workstream,
        "add-task": cmd_add_task,
        "add-dep": cmd_add_dep,
        "claim": cmd_claim,
        "renew": cmd_renew,
        "fail": cmd_fail,
        "verify": cmd_verify,
        "record-review": cmd_record_review,
        "merge": cmd_merge,
        "resolve-escalation": cmd_resolve_escalation,
        "cancel": cmd_cancel,
        "checkpoint": cmd_checkpoint,
        "milestone-status": cmd_milestone_status,
        "add-open": cmd_add_open,
        "close-open": cmd_close_open,
        "record-spend": cmd_record_spend,
    }
    return dispatch[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
