# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 James Morris
"""Automated unit, CLI & governance-trigger tests for agentic-project-planning."""

from __future__ import annotations

import base64
import gzip
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CALIBRATOR = REPO_ROOT / "scripts" / "calibrate-usage-telemetry.py"
PM_CTL = REPO_ROOT / "scripts" / "pm_ctl.py"
REDACTOR = REPO_ROOT / "scripts" / "redact_identifiers.py"
SCHEMA_SQL = REPO_ROOT / "templates" / "pm-schema.sql"
EXAMPLE_SPEC = REPO_ROOT / "templates" / "plan-spec.example.json"


class TelemetryCalibratorTests(unittest.TestCase):
    def test_csv_row_aggregation_invariance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_split = Path(td) / "split.csv"
            p_split.write_text(
                "\ufeffmodel,calls,credits,input_tokens,cache_read_tokens,cache_write_tokens,output_tokens\n"
                "alpha,1,6.0,1000,800,100,50\n"
                "alpha,1,6.0,1000,800,100,50\n",
                encoding="utf-8",
            )
            p_agg = Path(td) / "agg.csv"
            p_agg.write_text(
                "model,calls,credits,input_tokens,cache_read_tokens,cache_write_tokens,output_tokens\n"
                "alpha,2,12.0,2000,1600,200,100\n",
                encoding="utf-8",
            )
            r1 = json.loads(
                subprocess.check_output([sys.executable, str(CALIBRATOR), "--csv", str(p_split), "--json"], text=True)
            )
            r2 = json.loads(
                subprocess.check_output([sys.executable, str(CALIBRATOR), "--csv", str(p_agg), "--json"], text=True)
            )
            self.assertEqual(r1["models"][0]["avg_credits_per_call"], 6.0)
            self.assertEqual(r1["models"], r2["models"])

    def test_exclusive_accounting_auto_detected_and_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "u.jsonl"
            p.write_text(
                json.dumps({
                    "model_id": "m1",
                    "run_id": "r1",
                    "calls": 10,
                    "input_tokens": 100,
                    "cache_read_tokens": 900,
                    "cache_write_tokens": 0,
                    "output_tokens": 50,
                }) + "\n",
                encoding="utf-8",
            )
            rep = json.loads(
                subprocess.check_output([sys.executable, str(CALIBRATOR), "--jsonl", str(p), "--anonymize", "--json"], text=True)
            )
            self.assertEqual(rep["input_accounting_mode"], "auto_detected_exclusive")
            m = rep["models"][0]
            self.assertEqual(m["model"], "Model-1")
            self.assertEqual(m["cache_read_pct"], 90.0)
            self.assertIsNone(m["avg_credits_per_call"])
            self.assertIn("UNPRICED", m["diagnostic"])

    def test_mean_run_projection_and_unpriced_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Skewed run costs: 3 runs at 10, 1 run at 170 -> mean = 50, median = 10.
            # Projecting 4 runs must recover exact expected spend = 200.0 (not 40.0).
            jpath = Path(td) / "skew.jsonl"
            lines = [
                json.dumps({"model": "m_skew", "run_id": f"r{i}", "calls": 5, "credits": c, "input_tokens": 5000})
                for i, c in enumerate([10.0, 10.0, 10.0, 170.0])
            ]
            jpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
            spath = Path(td) / "spec.json"
            spath.write_text(
                json.dumps({
                    "contingency_multiplier": 1.25,
                    "mvp_milestones": ["M0"],
                    "tier_models": {"TIER_CORE_SYSTEMS": "m_skew", "TIER_MECHANICAL": "missing_m"},
                    "milestones": [{"id": "M0", "tier_allocations": {"TIER_CORE_SYSTEMS": {"runs": 4}}}],
                }),
                encoding="utf-8",
            )
            rep = json.loads(
                subprocess.check_output(
                    [sys.executable, str(CALIBRATOR), "--jsonl", str(jpath), "--plan-spec", str(spath), "--json"],
                    text=True,
                )
            )
            self.assertEqual(rep["plan_projection"]["mvp_base_credits"], 200.0)
            self.assertEqual(rep["plan_projection"]["total_buffered_credits"], 250.0)

            # Adding an unpriced tier must fail closed without --allow-unpriced, and return None totals with it.
            spath_bad = Path(td) / "spec_bad.json"
            spath_bad.write_text(
                json.dumps({
                    "contingency_multiplier": 1.25,
                    "mvp_milestones": ["M0"],
                    "tier_models": {"TIER_CORE_SYSTEMS": "m_skew", "TIER_MECHANICAL": "missing_m"},
                    "milestones": [{"id": "M0", "tier_allocations": {"TIER_CORE_SYSTEMS": {"runs": 4}, "TIER_MECHANICAL": {"runs": 2}}}],
                }),
                encoding="utf-8",
            )
            res = subprocess.run(
                [sys.executable, str(CALIBRATOR), "--jsonl", str(jpath), "--plan-spec", str(spath_bad)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)

            rep_inc = json.loads(
                subprocess.check_output(
                    [sys.executable, str(CALIBRATOR), "--jsonl", str(jpath), "--plan-spec", str(spath_bad), "--allow-unpriced", "--json"],
                    text=True,
                )
            )
            self.assertFalse(rep_inc["plan_projection"]["complete"])
            self.assertIsNone(rep_inc["plan_projection"]["total_base_credits"])
            self.assertEqual(rep_inc["plan_projection"]["known_total_base_credits"], 200.0)


class PmControllerLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.db = Path(self.td.name) / "pm.sqlite"
        self.audit = Path(self.td.name) / "audit.jsonl"
        self._ctl("init", "--schema", str(SCHEMA_SQL))
        self._ctl("add-milestone", "--id", "M0", "--seq", "0", "--title", "Boot", "--status", "ACTIVE", "--min-credits", "100", "--max-credits", "200", "--ceiling", "500", "--summary", "s")
        self._ctl("add-milestone", "--id", "M1", "--seq", "1", "--title", "DescopeMe", "--status", "PLANNED", "--min-credits", "100", "--max-credits", "200", "--summary", "s")
        self._ctl("add-milestone", "--id", "M2", "--seq", "2", "--title", "MVP", "--status", "PLANNED", "--min-credits", "200", "--max-credits", "400", "--summary", "s")
        self._ctl("add-workstream", "--id", "WS1", "--name", "W", "--owned-paths", "a/", "--primary-tier", "TIER_BOUNDED_IMPL", "--worktree-dir", "wt/1")

    def tearDown(self) -> None:
        self.td.cleanup()

    def _ctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [sys.executable, str(PM_CTL), "--db", str(self.db), "--audit-log", str(self.audit), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            raise AssertionError(f"pm_ctl {args} failed ({res.returncode}): {res.stderr or res.stdout}")
        return res

    def _ctl_expect_fail(self, *args: str) -> str:
        res = subprocess.run(
            [sys.executable, str(PM_CTL), "--db", str(self.db), "--audit-log", str(self.audit), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0, f"Expected failure for {args}, but succeeded")
        return f"{res.stdout}\n{res.stderr}"

    def test_pass_then_rejection_then_fail_blocks_merge_and_executes_verify_cmd(self) -> None:
        self._ctl("add-task", "--id", "T_BAD_CMD", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "bad", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--verification-cmd", "false")
        gen_bad = json.loads(self._ctl("claim", "--task-id", "T_BAD_CMD", "--owner", "w1").stdout)["lease_generation"]
        self._ctl_expect_fail("verify", "--task-id", "T_BAD_CMD", "--owner", "w1", "--generation", str(gen_bad), "--sha", "s0")
        self._ctl("cancel", "--task-id", "T_BAD_CMD", "--reason", "test done")
        # Cancelled is terminal: cannot fail or re-queue.
        self._ctl_expect_fail("fail", "--task-id", "T_BAD_CMD", "--owner", "w1", "--generation", str(gen_bad), "--stage", "VERIFY", "--reason", "late")

        # Pass -> later CHANGES_REQUIRED on same SHA -> merge MUST fail!
        self._ctl("add-task", "--id", "T1", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "t1", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--verification-cmd", "true")
        gen1 = json.loads(self._ctl("claim", "--task-id", "T1", "--owner", "w1").stdout)["lease_generation"]
        self._ctl("renew", "--task-id", "T1", "--owner", "w1", "--generation", str(gen1), "--ttl", "7200")
        self._ctl("verify", "--task-id", "T1", "--owner", "w1", "--generation", str(gen1), "--sha", "sha_pre_rebase")
        # Rebase changes SHA while in REVIEWING -> verify from REVIEWING succeeds without burning a strike!
        self._ctl("verify", "--task-id", "T1", "--owner", "w1", "--generation", str(gen1), "--sha", "sha_a")
        # Self-family review MUST be rejected!
        self._ctl_expect_fail("record-review", "--review-key", "rk-self", "--type", "CROSS_FAMILY_DIFF", "--task-id", "T1", "--generation", str(gen1), "--round", "0", "--attempt", "0", "--sha", "sha_a", "--tier", "TIER_CORE_SYSTEMS", "--model", "mA2", "--family", "fA", "--verdict", "PASS", "--report", "pm/r0.md")
        self._ctl("record-review", "--review-key", "rk-1", "--type", "CROSS_FAMILY_DIFF", "--task-id", "T1", "--generation", str(gen1), "--round", "0", "--attempt", "0", "--sha", "sha_a", "--tier", "TIER_CORE_SYSTEMS", "--model", "mB", "--family", "fB", "--verdict", "PASS", "--report", "pm/r1.md")
        self._ctl("record-review", "--review-key", "rk-2", "--type", "CROSS_FAMILY_DIFF", "--task-id", "T1", "--generation", str(gen1), "--round", "0", "--attempt", "0", "--sha", "sha_a", "--tier", "TIER_CORE_SYSTEMS", "--model", "mC", "--family", "fC", "--verdict", "CHANGES_REQUIRED", "--p1", "1", "--report", "pm/r2.md")
        self._ctl_expect_fail("merge", "--task-id", "T1", "--owner", "w1", "--generation", str(gen1), "--sha", "sha_a")

        # Record failure -> clears verified_sha, increments attempts; re-claim, verify, approve, merge idempotently!
        self._ctl("fail", "--task-id", "T1", "--owner", "w1", "--generation", str(gen1), "--stage", "REVIEW", "--reason", "r2", "--credits", "5.0")
        gen2 = json.loads(self._ctl("claim", "--task-id", "T1", "--owner", "w1").stdout)["lease_generation"]
        self._ctl("verify", "--task-id", "T1", "--owner", "w1", "--generation", str(gen2), "--sha", "sha_a")
        # Replaying delayed attempt-0 review onto generation 2 / attempt 1 MUST be rejected!
        self._ctl_expect_fail("record-review", "--review-key", "rk-stale", "--type", "CROSS_FAMILY_DIFF", "--task-id", "T1", "--generation", str(gen1), "--round", "0", "--attempt", "0", "--sha", "sha_a", "--tier", "TIER_CORE_SYSTEMS", "--model", "mB", "--family", "fB", "--verdict", "PASS", "--report", "pm/r1.md")
        self._ctl_expect_fail("merge", "--task-id", "T1", "--owner", "w1", "--generation", str(gen2), "--sha", "sha_a")
        self._ctl("record-review", "--review-key", "rk-3", "--type", "CROSS_FAMILY_DIFF", "--task-id", "T1", "--generation", str(gen2), "--round", "0", "--attempt", "1", "--sha", "sha_a", "--tier", "TIER_CORE_SYSTEMS", "--model", "mB", "--family", "fB", "--verdict", "PASS", "--credits", "3.0", "--report", "pm/r3.md")
        # Idempotent replay of rk-3 must NOT double-charge, while conflicting reuse of rk-3 MUST fail!
        self._ctl("record-review", "--review-key", "rk-3", "--type", "CROSS_FAMILY_DIFF", "--task-id", "T1", "--generation", str(gen2), "--round", "0", "--attempt", "1", "--sha", "sha_a", "--tier", "TIER_CORE_SYSTEMS", "--model", "mB", "--family", "fB", "--verdict", "PASS", "--credits", "3.0", "--report", "pm/r3.md")
        self._ctl_expect_fail("record-review", "--review-key", "rk-3", "--type", "CROSS_FAMILY_DIFF", "--task-id", "T1", "--generation", str(gen2), "--round", "0", "--attempt", "1", "--sha", "sha_a", "--tier", "TIER_CORE_SYSTEMS", "--model", "mB", "--family", "fB", "--verdict", "CHANGES_REQUIRED", "--p1", "1", "--report", "pm/r3.md")
        self._ctl("merge", "--task-id", "T1", "--owner", "w1", "--generation", str(gen2), "--sha", "sha_a", "--credits", "7.0")
        self._ctl("merge", "--task-id", "T1", "--owner", "w1", "--generation", str(gen2), "--sha", "sha_a", "--credits", "7.0")
        conn = sqlite3.connect(self.db)
        cr = conn.execute("SELECT credits_used FROM tasks WHERE id = 'T1'").fetchone()[0]
        conn.close()
        self.assertEqual(cr, 15.0)

    def test_three_strike_escalation_recovery_and_second_round_failure(self) -> None:
        self._ctl("add-task", "--id", "TE", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "te", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--verification-cmd", "true")
        for _ in range(3):
            g = json.loads(self._ctl("claim", "--task-id", "TE", "--owner", "w1").stdout)["lease_generation"]
            self._ctl("fail", "--task-id", "TE", "--owner", "w1", "--generation", str(g), "--stage", "IMPLEMENT", "--reason", "err", "--credits", "10.0")
        # Now ESCALATED; cannot claim until resolved.
        self._ctl_expect_fail("claim", "--task-id", "TE", "--owner", "w1")
        self._ctl("resolve-escalation", "--task-id", "TE", "--resolved-by", "arch", "--resolution", "split", "--new-model", "mA2")
        # Can now claim AND fail again in escalation_round=1 without CHECK/UNIQUE crash!
        g4 = json.loads(self._ctl("claim", "--task-id", "TE", "--owner", "w1").stdout)["lease_generation"]
        out = json.loads(
            self._ctl("fail", "--task-id", "TE", "--owner", "w1", "--generation", str(g4), "--stage", "VERIFY", "--reason", "err2").stdout
        )
        self.assertEqual(out["attempt"], 1)
        self.assertEqual(out["status"], "QUEUED")

    def test_drift_sha_binding_remediation_and_kill_halts_inflight_merge(self) -> None:
        for i in range(4):
            self._ctl("add-task", "--id", f"D{i}", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "d", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--verification-cmd", "true")
        # Cycle check via add-dep!
        self._ctl("add-dep", "--task-id", "D3", "--depends-on", "D0")
        self._ctl_expect_fail("add-dep", "--task-id", "D0", "--depends-on", "D3")
        for i in range(3):
            g = json.loads(self._ctl("claim", "--task-id", f"D{i}", "--owner", "w1").stdout)["lease_generation"]
            self._ctl("verify", "--task-id", f"D{i}", "--owner", "w1", "--generation", str(g), "--sha", f"s{i}")
            self._ctl("record-review", "--review-key", f"rk-d{i}", "--type", "CROSS_FAMILY_DIFF", "--task-id", f"D{i}", "--generation", str(g), "--round", "0", "--attempt", "0", "--sha", f"s{i}", "--tier", "TIER_CORE_SYSTEMS", "--model", "mB", "--family", "fB", "--verdict", "PASS", "--report", "pm/r.md")
            self._ctl("merge", "--task-id", f"D{i}", "--owner", "w1", "--generation", str(g), "--sha", f"s{i}")

        # Lying drift audit claiming covered_seq=3 with sha from merge 1 ('s0') MUST fail!
        self._ctl_expect_fail("record-review", "--review-key", "rk-lie", "--milestone-id", "M0", "--type", "DRIFT_SCOPE_AUDIT", "--sha", "s0", "--covered-seq", "3", "--tier", "TIER_DRIFT_AUDIT", "--model", "aud", "--family", "fC", "--verdict", "PASS", "--report", "pm/a.md")
        # Failed drift audit at seq=3 ('s2') allows a remediation task to merge without deadlock!
        f_rev = json.loads(self._ctl("record-review", "--review-key", "rk-dfail", "--milestone-id", "M0", "--type", "DRIFT_SCOPE_AUDIT", "--sha", "s2", "--covered-seq", "3", "--tier", "TIER_DRIFT_AUDIT", "--model", "aud", "--family", "fC", "--verdict", "CHANGES_REQUIRED", "--p1", "1", "--credits", "20.0", "--report", "pm/af.md").stdout)["review_id"]
        self._ctl("add-task", "--id", "D_FIX", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "fix", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--remediates-review-id", str(f_rev), "--verification-cmd", "true")
        gf = json.loads(self._ctl("claim", "--task-id", "D_FIX", "--owner", "w1").stdout)["lease_generation"]
        self._ctl("verify", "--task-id", "D_FIX", "--owner", "w1", "--generation", str(gf), "--sha", "sfix")
        self._ctl("record-review", "--review-key", "rk-dfix", "--type", "CROSS_FAMILY_DIFF", "--task-id", "D_FIX", "--generation", str(gf), "--round", "0", "--attempt", "0", "--sha", "sfix", "--tier", "TIER_CORE_SYSTEMS", "--model", "mB", "--family", "fB", "--verdict", "PASS", "--report", "pm/r.md")
        self._ctl("merge", "--task-id", "D_FIX", "--owner", "w1", "--generation", str(gf), "--sha", "sfix")

        # Clean drift audit at seq=4 ('sfix') advances watermark and rejects stale remediation refs!
        self._ctl("record-review", "--review-key", "rk-dpass", "--milestone-id", "M0", "--type", "DRIFT_SCOPE_AUDIT", "--sha", "sfix", "--covered-seq", "4", "--tier", "TIER_DRIFT_AUDIT", "--model", "aud", "--family", "fC", "--verdict", "PASS", "--report", "pm/ap.md")
        self._ctl_expect_fail("add-task", "--id", "D_STALE_REM", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "bad", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--remediates-review-id", str(f_rev), "--verification-cmd", "true")

        # Claim D3, then KILL M0 -> in-flight verify/merge MUST be blocked immediately!
        g3 = json.loads(self._ctl("claim", "--task-id", "D3", "--owner", "w1").stdout)["lease_generation"]
        self._ctl("checkpoint", "--milestone-id", "M0", "--decision", "KILL", "--decided-by", "human", "--notes", "emergency stop")
        self._ctl_expect_fail("verify", "--task-id", "D3", "--owner", "w1", "--generation", str(g3), "--sha", "s3")
        # Resume M0 with CONTINUE, verify Opens gate, then complete M0 and activate M2 over descoped M1!
        self._ctl("checkpoint", "--milestone-id", "M0", "--decision", "CONTINUE", "--decided-by", "human", "--notes", "cleared")
        self._ctl("cancel", "--task-id", "D3", "--reason", "not needed")
        self._ctl("add-open", "--id", "O1", "--title", "open1", "--impact", "imp", "--milestone-id", "M0", "--experiment", "exp")
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M0", "--status", "COMPLETED")
        self._ctl("close-open", "--id", "O1", "--resolution", "closed")
        self._ctl("milestone-status", "--milestone-id", "M0", "--status", "COMPLETED")
        self._ctl("milestone-status", "--milestone-id", "M1", "--status", "DESCOPED")
        self._ctl("checkpoint", "--milestone-id", "M0", "--decision", "KILL", "--decided-by", "human", "--notes", "stop")
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M2", "--status", "ACTIVE")
        self._ctl("checkpoint", "--milestone-id", "M0", "--decision", "CONTINUE", "--decided-by", "human", "--notes", "go")
        self._ctl("milestone-status", "--milestone-id", "M2", "--status", "ACTIVE")


    def test_git_ff_merge_never_advances_ref_when_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as gdir:
            gp = Path(gdir)
            subprocess.check_call(["git", "-C", gdir, "init", "-b", "main"], stdout=subprocess.DEVNULL)
            subprocess.check_call(["git", "-C", gdir, "config", "user.email", "t@example.org"])
            subprocess.check_call(["git", "-C", gdir, "config", "user.name", "Test"])
            (gp / "f.txt").write_text("base\n", encoding="utf-8")
            subprocess.check_call(["git", "-C", gdir, "add", "f.txt"])
            subprocess.check_call(["git", "-C", gdir, "commit", "-m", "base"], stdout=subprocess.DEVNULL)
            base_sha = subprocess.check_output(["git", "-C", gdir, "rev-parse", "HEAD"], text=True).strip()

            subprocess.check_call(["git", "-C", gdir, "checkout", "-b", "work"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            (gp / "f.txt").write_text("cand\n", encoding="utf-8")
            subprocess.check_call(["git", "-C", gdir, "commit", "-am", "cand"], stdout=subprocess.DEVNULL)
            cand_sha = subprocess.check_output(["git", "-C", gdir, "rev-parse", "HEAD"], text=True).strip()

            self._ctl("add-task", "--id", "TG", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "tg", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--verification-cmd", "true")
            gen = json.loads(self._ctl("claim", "--task-id", "TG", "--owner", "w1").stdout)["lease_generation"]
            self._ctl("verify", "--task-id", "TG", "--owner", "w1", "--generation", str(gen), "--sha", cand_sha, "--workdir", gdir, "--require-git")

            # Merge WITHOUT review MUST fail and leave refs/heads/main at base_sha!
            self._ctl_expect_fail("merge", "--task-id", "TG", "--owner", "w1", "--generation", str(gen), "--sha", cand_sha, "--git-repo", gdir, "--ff-branch", "main")
            main_now = subprocess.check_output(["git", "-C", gdir, "rev-parse", "refs/heads/main"], text=True).strip()
            self.assertEqual(main_now, base_sha)

            # After approval, merge advances refs/heads/main to cand_sha!
            self._ctl("record-review", "--review-key", "rk-tg", "--type", "CROSS_FAMILY_DIFF", "--task-id", "TG", "--generation", str(gen), "--round", "0", "--attempt", "0", "--sha", cand_sha, "--tier", "TIER_CORE_SYSTEMS", "--model", "mB", "--family", "fB", "--verdict", "PASS", "--report", "pm/rg.md")
            self._ctl("merge", "--task-id", "TG", "--owner", "w1", "--generation", str(gen), "--sha", cand_sha, "--git-repo", gdir, "--ff-branch", "main")
            main_after = subprocess.check_output(["git", "-C", gdir, "rev-parse", "refs/heads/main"], text=True).strip()
            self.assertEqual(main_after, cand_sha)


class RedactorTests(unittest.TestCase):
    def test_redactor_catches_symlinks_sqlite_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as cfg:
            f = Path(td) / "log.jsonl"
            f.write_text('{"actor": "secret-eval-v1", "ok": true}\n', encoding="utf-8")
            mfile = Path(cfg) / "maps.txt"
            mfile.write_text("secret-eval-v1=>Unlisted-1\n", encoding="utf-8")
            subprocess.check_call(
                [sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--map-file", str(mfile)]
            )
            self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["actor"], "Unlisted-1")

        # Every symlink must fail, even when its name and target are benign.
        with tempfile.TemporaryDirectory() as td:
            os.symlink("benign.txt", Path(td) / "clean-link")
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        # Git metadata must never be silently skipped.
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".git").mkdir()
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        # Binary SQLite image in staged export must fail closed!
        with tempfile.TemporaryDirectory() as td:
            sqlite3.connect(Path(td) / "state.sqlite").execute("CREATE TABLE t(x INT)").connection.close()
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        # JSON unicode-escaped confidential token, uppercase .JSON, and duplicate keys must all fail closed!
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "ESC.JSON").write_text('{"path": "C:\\\\Users\\\\\\u0073ecret-eval\\\\f"}', encoding="utf-8")
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "dup.json").write_text('{"k": "\\u0073ecret-eval", "k": "clean"}', encoding="utf-8")
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

    def test_redactor_rejects_opaque_and_encoded_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "payload.gz").write_bytes(gzip.compress(b"secret-eval"))
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "payload.txt").write_text("secret-eval", encoding="utf-32")
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        with tempfile.TemporaryDirectory() as td:
            encoded = base64.b64encode(b"secret-eval").decode("ascii")
            (Path(td) / "payload.txt").write_text(encoded, encoding="utf-8")
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        with tempfile.TemporaryDirectory() as td:
            encoded = base64.b64encode(b"aaaaaaaaaaaa").decode("ascii")
            self.assertFalse(any(char.isdigit() for char in encoded))
            (Path(td) / "payload.txt").write_text(encoded, encoding="utf-8")
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "a{12}", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        with tempfile.TemporaryDirectory() as td:
            encoded = base64.b64encode(gzip.compress(b"secret-eval")).decode("ascii")
            (Path(td) / "payload.txt").write_text(encoded, encoding="utf-8")
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

    def test_redactor_detects_json_by_content_and_preserves_utf16(self) -> None:
        escaped = '{"cells":[{"source":["' + "\\u0073" + 'ecret-eval"]}]}'
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "notebook.ipynb").write_text(escaped, encoding="utf-8")
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "payload.txt").write_text(escaped, encoding="utf-8")
            res = subprocess.run([sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--dry-run"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as cfg:
            payload = Path(td) / "payload.txt"
            payload.write_text("secret-eval", encoding="utf-16")
            map_file = Path(cfg) / "maps.txt"
            map_file.write_text("secret-eval=>Unlisted-1\n", encoding="utf-8")
            subprocess.check_call(
                [sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--map-file", str(map_file)]
            )
            self.assertEqual(payload.read_text(encoding="utf-16"), "Unlisted-1")


if __name__ == "__main__":
    unittest.main()
