# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 James Morris
"""Automated unit, CLI & governance-trigger tests for agentic-project-planning."""

from __future__ import annotations

import base64
import gzip
import importlib.util
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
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


    def test_inconsistent_pricing_and_fractional_allocations_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            usage = Path(td) / "u.jsonl"
            priced = json.dumps({"model": "m", "run_id": "r1", "calls": 10, "credits": 10.0})
            # Credits attributed to zero priced calls would inflate the model's average a hundredfold.
            usage.write_text(priced + "\n" + json.dumps({"model": "m", "calls": 10, "credits": 990.0, "priced_calls": 0}) + "\n", encoding="utf-8")
            res = subprocess.run([sys.executable, str(CALIBRATOR), "--jsonl", str(usage), "--json"], capture_output=True, text=True, check=False)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("priced_calls = 0", res.stderr)

            usage.write_text(priced + "\n", encoding="utf-8")
            spec = Path(td) / "spec.json"
            for runs, accepted in ((2.9, False), ("3", False), (True, False), (-1, False), (3.0, True)):
                spec.write_text(json.dumps({"tier_models": {"T": "m"}, "milestones": [{"id": "M0", "tier_allocations": {"T": {"runs": runs}}}]}), encoding="utf-8")
                res = subprocess.run([sys.executable, str(CALIBRATOR), "--jsonl", str(usage), "--plan-spec", str(spec), "--json"], capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode == 0, accepted, f"runs={runs!r}: {res.stderr[-200:]}")
            self.assertEqual(json.loads(res.stdout)["plan_projection"]["total_base_credits"], 30.0)

            # A mistyped SQLite column is an error, not a column of string constants.
            store = Path(td) / "usage.sqlite"
            conn = sqlite3.connect(store)
            conn.execute("CREATE TABLE usage_events (model TEXT, input_tokens INT, cache_read_tokens INT, cache_write_tokens INT, output_tokens INT, credits REAL)")
            conn.execute("INSERT INTO usage_events VALUES ('m', 100, 0, 0, 10, 2.0)")
            conn.commit()
            conn.close()
            good = subprocess.run([sys.executable, str(CALIBRATOR), "--sqlite", str(store), "--json"], capture_output=True, text=True, check=False)
            self.assertEqual(json.loads(good.stdout)["models"][0]["avg_credits_per_call"], 2.0)
            bad = subprocess.run([sys.executable, str(CALIBRATOR), "--sqlite", str(store), "--col-model", "modle", "--json"], capture_output=True, text=True, check=False)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("modle", bad.stderr)


def oid(n: int) -> str:
    """A syntactically valid full commit ID for ledger-only tests."""
    return f"{n:040x}"


class PmControllerLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.td = tempfile.TemporaryDirectory()
        self.db = Path(self.td.name) / "state" / "pm.sqlite"
        self.audit = Path(self.td.name) / "state" / "audit.jsonl"
        # The controller's temporary files stay inside this test's directory.
        self.tmp = Path(self.td.name) / "tmp"
        self.tmp.mkdir()
        self._ctl("init")
        self._ctl("add-milestone", "--id", "M0", "--seq", "0", "--title", "Boot", "--status", "ACTIVE", "--min-credits", "100", "--max-credits", "200", "--ceiling", "500", "--summary", "s")
        self._ctl("add-milestone", "--id", "M1", "--seq", "10", "--title", "DescopeMe", "--status", "PLANNED", "--min-credits", "100", "--max-credits", "200", "--summary", "s")
        self._ctl("add-milestone", "--id", "M2", "--seq", "20", "--title", "MVP", "--status", "PLANNED", "--min-credits", "200", "--max-credits", "400", "--summary", "s")
        self._ctl("add-workstream", "--id", "WS1", "--name", "W", "--owned-paths", "a/", "--primary-tier", "TIER_BOUNDED_IMPL", "--worktree-dir", "wt/1")

    def tearDown(self) -> None:
        self.td.cleanup()

    def _run(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(PM_CTL), "--db", str(self.db), "--audit-log", str(self.audit), *args],
            capture_output=True,
            text=True,
            check=False,
            env=dict(env or os.environ, TMPDIR=str(self.tmp)),
        )

    def _ctl(self, *args: str) -> subprocess.CompletedProcess[str]:
        res = self._run(*args)
        if res.returncode != 0:
            raise AssertionError(f"pm_ctl {args} failed ({res.returncode}): {res.stderr or res.stdout}")
        return res

    def _ctl_expect_fail(self, *args: str, reason: str | None = None) -> str:
        res = self._run(*args)
        self.assertNotEqual(res.returncode, 0, f"Expected failure for {args}, but succeeded")
        out = f"{res.stdout}\n{res.stderr}"
        if reason is not None:
            self.assertIn(reason, out)
        return out

    def _sql(self, query: str, params: tuple = ()) -> list[tuple]:
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    def _task(self, tid: str, *extra: str, model: str = "mA", family: str = "fA", cmd: str = "true", milestone: str = "M0", tier: str = "TIER_BOUNDED_IMPL") -> None:
        self._ctl("add-task", "--id", tid, "--milestone-id", milestone, "--workstream-id", "WS1", "--title", tid, "--tier", tier, "--model", model, "--family", family, "--verification-cmd", cmd, *extra)

    def _claim(self, tid: str) -> str:
        return str(json.loads(self._ctl("claim", "--task-id", tid, "--owner", "w1").stdout)["lease_generation"])

    def _verify_args(self, tid: str, gen: str, sha: str) -> tuple[str, ...]:
        return ("verify", "--task-id", tid, "--owner", "w1", "--generation", gen, "--sha", sha)

    def _review_args(self, key: str, tid: str, gen: str, sha: str, verdict: str = "PASS", model: str = "mB", family: str = "fB", rnd: int = 0, attempt: int = 0) -> tuple[str, ...]:
        return ("record-review", "--review-key", key, "--type", "CROSS_FAMILY_DIFF", "--task-id", tid, "--generation", gen, "--round", str(rnd), "--attempt", str(attempt), "--sha", sha, "--tier", "TIER_CORE_SYSTEMS", "--model", model, "--family", family, "--verdict", verdict, "--report", "pm/r.md")

    def _merge_args(self, tid: str, gen: str, sha: str) -> tuple[str, ...]:
        return ("merge", "--task-id", tid, "--owner", "w1", "--generation", gen, "--sha", sha)

    def _drift_args(self, key: str, sha: str, seq: int, verdict: str, model: str = "aud", family: str = "fC") -> tuple[str, ...]:
        extra = ("--p1", "1") if verdict == "CHANGES_REQUIRED" else ()
        return ("record-review", "--review-key", key, "--milestone-id", "M0", "--type", "DRIFT_SCOPE_AUDIT", "--sha", sha, "--covered-seq", str(seq), "--tier", "TIER_DRIFT_AUDIT", "--model", model, "--family", family, "--verdict", verdict, "--report", "pm/a.md", *extra)

    def _land(self, tid: str, sha: str, *task_extra: str, **task_kw: str) -> None:
        self._task(tid, *task_extra, **task_kw)
        gen = self._claim(tid)
        self._ctl(*self._verify_args(tid, gen, sha))
        self._ctl(*self._review_args(f"rk-{tid}", tid, gen, sha))
        self._ctl(*self._merge_args(tid, gen, sha))

    def test_review_veto_blocks_merge_in_either_order_and_verify_cmd_runs(self) -> None:
        self._task("T_BAD_CMD", cmd="false")
        gen_bad = self._claim("T_BAD_CMD")
        self._ctl_expect_fail(*self._verify_args("T_BAD_CMD", gen_bad, oid(0)), reason="verification_cmd failed")
        self._ctl("cancel", "--task-id", "T_BAD_CMD", "--reason", "test done")
        # Cancelled is terminal: cannot fail or re-queue.
        self._ctl_expect_fail("fail", "--task-id", "T_BAD_CMD", "--owner", "w1", "--generation", gen_bad, "--stage", "VERIFY", "--reason", "late")

        self._task("T1")
        gen1 = self._claim("T1")
        self._ctl("renew", "--task-id", "T1", "--owner", "w1", "--generation", gen1, "--ttl", "7200")
        self._ctl(*self._verify_args("T1", gen1, oid(1)))
        # A rebase changes the commit while REVIEWING: re-verify succeeds without burning a strike.
        self._ctl(*self._verify_args("T1", gen1, oid(2)))
        # Self-family review is rejected, and so is the author's label in another case or with padding.
        self._ctl_expect_fail(*self._review_args("rk-self", "T1", gen1, oid(2), model="mA2", family="fA"), reason="SELF_FAMILY_REVIEW_FORBIDDEN")
        self._ctl_expect_fail(*self._review_args("rk-case", "T1", gen1, oid(2), model="MA", family=" FZ "), reason="SELF_FAMILY_REVIEW_FORBIDDEN")
        # PASS followed by CHANGES_REQUIRED on the same attempt blocks the merge.
        self._ctl(*self._review_args("rk-1", "T1", gen1, oid(2)))
        self._ctl(*self._review_args("rk-2", "T1", gen1, oid(2), verdict="CHANGES_REQUIRED", model="mC", family="fC"), "--p1", "1")
        self._ctl_expect_fail(*self._merge_args("T1", gen1, oid(2)), reason="REVIEW_VETO_OUTSTANDING")

        self._ctl("fail", "--task-id", "T1", "--owner", "w1", "--generation", gen1, "--stage", "REVIEW", "--reason", "r2", "--credits", "5.0")
        gen2 = self._claim("T1")
        self._ctl(*self._verify_args("T1", gen2, oid(2)))
        # A delayed attempt-0 review cannot be replayed onto the new attempt.
        self._ctl_expect_fail(*self._review_args("rk-stale", "T1", gen1, oid(2)), reason="STALE_TASK_REVIEW")
        self._ctl_expect_fail(*self._merge_args("T1", gen2, oid(2)), reason="MISSING_OR_SUPERSEDED_REVIEW")
        # Reverse order: a rejection followed by a later PASS must still block the merge.
        self._ctl(*self._review_args("rk-3", "T1", gen2, oid(2), verdict="CHANGES_REQUIRED", model="mC", family="fC", attempt=1), "--p0", "1")
        self._ctl(*self._review_args("rk-4", "T1", gen2, oid(2), attempt=1))
        self._ctl_expect_fail(*self._merge_args("T1", gen2, oid(2)), reason="REVIEW_VETO_OUTSTANDING")

        self._ctl("fail", "--task-id", "T1", "--owner", "w1", "--generation", gen2, "--stage", "REVIEW", "--reason", "r3")
        gen3 = self._claim("T1")
        self._ctl(*self._verify_args("T1", gen3, oid(3)))
        rk5 = self._review_args("rk-5", "T1", gen3, oid(3), attempt=2)
        self._ctl(*rk5, "--credits", "3.0")
        # Idempotent replay must not double-charge; conflicting reuse of the key must fail.
        self.assertTrue(json.loads(self._ctl(*rk5, "--credits", "3.0").stdout)["idempotent_replay"])
        self._ctl_expect_fail(*self._review_args("rk-5", "T1", gen3, oid(3), verdict="CHANGES_REQUIRED", attempt=2), "--p1", "1", reason="Conflicting review_key")
        self._ctl(*self._merge_args("T1", gen3, oid(3)), "--credits", "7.0")
        self.assertTrue(json.loads(self._ctl(*self._merge_args("T1", gen3, oid(3)), "--credits", "7.0").stdout)["idempotent_replay"])
        self.assertEqual(self._sql("SELECT credits_used, verification_mode FROM tasks WHERE id = 'T1'"), [(15.0, "EXECUTED_UNBOUND")])

    def test_escalation_needs_recorded_resolution_and_keeps_author_history(self) -> None:
        self._task("TE")
        for _ in range(3):
            gen = self._claim("TE")
            self._ctl("fail", "--task-id", "TE", "--owner", "w1", "--generation", gen, "--stage", "IMPLEMENT", "--reason", "err", "--credits", "10.0")
        self._ctl_expect_fail("claim", "--task-id", "TE", "--owner", "w1")
        # An escalated task cannot be quietly cancelled, and a model-only reassignment is refused.
        self._ctl_expect_fail("cancel", "--task-id", "TE", "--reason", "skip", reason="resolve-escalation --cancel")
        self._ctl_expect_fail("resolve-escalation", "--task-id", "TE", "--resolved-by", "arch", "--resolution", "x", "--new-model", "mB", reason="must be given together")
        self._ctl("resolve-escalation", "--task-id", "TE", "--resolved-by", "arch", "--resolution", "reassign", "--new-model", "mB", "--new-family", "fB")
        gen4 = self._claim("TE")
        self._ctl(*self._verify_args("TE", gen4, oid(7)))
        # The original author stays barred from reviewing after reassignment, by model and by family.
        self._ctl_expect_fail(*self._review_args("rk-old-model", "TE", gen4, oid(7), model="mA", family="fZ", rnd=1), reason="SELF_FAMILY_REVIEW_FORBIDDEN")
        self._ctl_expect_fail(*self._review_args("rk-old-family", "TE", gen4, oid(7), model="mZ", family="fA", rnd=1), reason="SELF_FAMILY_REVIEW_FORBIDDEN")
        out = json.loads(self._ctl("fail", "--task-id", "TE", "--owner", "w1", "--generation", gen4, "--stage", "VERIFY", "--reason", "err2").stdout)
        self.assertEqual((out["attempt"], out["status"]), (1, "QUEUED"))

        for _ in range(2):
            gen = self._claim("TE")
            self._ctl("fail", "--task-id", "TE", "--owner", "w1", "--generation", gen, "--stage", "IMPLEMENT", "--reason", "err")
        out = json.loads(self._ctl("resolve-escalation", "--task-id", "TE", "--resolved-by", "arch", "--resolution", "descoped", "--cancel").stdout)
        self.assertEqual(out["status"], "CANCELLED")
        # Cancellation does not erase the escalation, and replacement work declares its lineage.
        self._task("TE2", "--replaces-task-id", "TE")
        self._ctl_expect_fail("add-task", "--id", "TE3", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "t", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--replaces-task-id", "TE2", "--verification-cmd", "true", reason="INVALID_REPLACEMENT")
        self.assertEqual(self._sql("SELECT SUM(escalated_tasks), SUM(replacement_tasks) FROM v_model_efficacy"), [(1, 1)])

    def test_drift_audit_is_a_veto_with_independent_auditor_and_bounded_remediation(self) -> None:
        for i in range(2):
            self._task(f"D{i}")
        self._ctl("add-dep", "--task-id", "D1", "--depends-on", "D0")
        self._ctl_expect_fail("add-dep", "--task-id", "D0", "--depends-on", "D1", reason="DEPENDENCY_CYCLE")
        gen0 = self._claim("D0")
        self._ctl(*self._verify_args("D0", gen0, oid(10)))
        self._ctl(*self._review_args("rk-D0", "D0", gen0, oid(10)))
        self._ctl(*self._merge_args("D0", gen0, oid(10)))

        # The auditor must be independent of the audited authors and must name the latest merge.
        self._ctl_expect_fail(*self._drift_args("rk-self-model", oid(10), 1, "PASS", model="mA"), reason="SELF_DRIFT_AUDIT_FORBIDDEN")
        self._ctl_expect_fail(*self._drift_args("rk-self-family", oid(10), 1, "PASS", family="fA"), reason="SELF_DRIFT_AUDIT_FORBIDDEN")
        self._ctl_expect_fail(*self._drift_args("rk-lie", oid(99), 1, "PASS"), reason="INVALID_DRIFT_AUDIT_TARGET")
        failed = str(json.loads(self._ctl(*self._drift_args("rk-dfail", oid(10), 1, "CHANGES_REQUIRED"), "--credits", "20.0").stdout)["review_id"])

        # A failed audit blocks ordinary merges at once, and a second-opinion PASS on the same tip cannot clear it.
        gen1 = self._claim("D1")
        self._ctl(*self._verify_args("D1", gen1, oid(11)))
        self._ctl(*self._review_args("rk-D1", "D1", gen1, oid(11)))
        self._ctl_expect_fail(*self._merge_args("D1", gen1, oid(11)), reason="DRIFT_VETO_OUTSTANDING")
        self._ctl_expect_fail(*self._drift_args("rk-second-opinion", oid(10), 1, "PASS"), reason="DRIFT_VETO_UNRESOLVED")
        # The veto holds for every tier: unrelated core work cannot move the tip to get it cleared.
        self._task("CORE", model="mX", family="fX", tier="TIER_CORE_SYSTEMS")
        gen_core = self._claim("CORE")
        self._ctl(*self._verify_args("CORE", gen_core, oid(13)))
        self._ctl(*self._review_args("rk-CORE", "CORE", gen_core, oid(13)))
        self._ctl_expect_fail(*self._merge_args("CORE", gen_core, oid(13)), reason="DRIFT_VETO_OUTSTANDING")

        # Remediation is bounded per audit and stays in the audited milestone.
        self._ctl_expect_fail("add-task", "--id", "R_OTHER", "--milestone-id", "M1", "--workstream-id", "WS1", "--title", "r", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--remediates-review-id", failed, "--verification-cmd", "true", reason="REMEDIATION_WRONG_MILESTONE")
        self._land("R1", oid(12), "--remediates-review-id", failed, model="mR", family="fR", tier="TIER_CORE_SYSTEMS")
        self._task("R2", "--remediates-review-id", failed)
        self._task("R3", "--remediates-review-id", failed)
        self._ctl_expect_fail("add-task", "--id", "R4", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "r", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--remediates-review-id", failed, "--verification-cmd", "true", reason="REMEDIATION_BOUND_EXCEEDED")

        # Only an audit of the new tip clears the veto; an audit of the older merge is refused.
        self._ctl_expect_fail(*self._drift_args("rk-older", oid(10), 1, "PASS"), reason="INVALID_DRIFT_AUDIT_TARGET")
        self._ctl_expect_fail(*self._drift_args("rk-own-fix", oid(12), 2, "PASS", model="mR"), reason="SELF_DRIFT_AUDIT_FORBIDDEN")
        self._ctl(*self._drift_args("rk-dpass", oid(12), 2, "PASS"))
        self._ctl_expect_fail("add-task", "--id", "R_STALE", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "r", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--remediates-review-id", failed, "--verification-cmd", "true", reason="INVALID_REMEDIATION_REF")
        self._ctl(*self._merge_args("D1", gen1, oid(11)))
        self.assertEqual(self._sql("SELECT id, drift_exempt FROM tasks WHERE merge_seq IS NOT NULL ORDER BY merge_seq"), [("D0", 0), ("R1", 1), ("D1", 0)])

    def test_milestone_cannot_complete_under_an_unresolved_drift_veto(self) -> None:
        self._land("D0", oid(30))
        failed = str(json.loads(self._ctl(*self._drift_args("rk-fail", oid(30), 1, "CHANGES_REQUIRED")).stdout)["review_id"])
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M0", "--status", "COMPLETED", reason="DRIFT_VETO_OUTSTANDING")
        self._land("FIX", oid(31), "--remediates-review-id", failed)
        self._ctl(*self._drift_args("rk-pass", oid(31), 2, "PASS"))
        self._ctl("milestone-status", "--milestone-id", "M0", "--status", "COMPLETED")

    def test_milestone_gates_need_a_fresh_exit_decision_and_closed_milestones_stay_closed(self) -> None:
        self._task("K1")
        gen = self._claim("K1")
        # KILL halts in-flight work at once; a CONTINUE resumes it but is only a steering decision.
        self._ctl("checkpoint", "--milestone-id", "M0", "--decision", "KILL", "--decided-by", "human", "--notes", "emergency stop")
        self._ctl_expect_fail(*self._verify_args("K1", gen, oid(20)), reason="MILESTONE_NOT_ACTIVE_OR_HALTED")
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M0", "--status", "COMPLETED", reason="MILESTONE_HALTED")
        self._ctl("checkpoint", "--milestone-id", "M0", "--decision", "CONTINUE", "--decided-by", "human", "--notes", "cleared")
        self._ctl_expect_fail("checkpoint", "--milestone-id", "M0", "--decision", "CONTINUE", "--kind", "MILESTONE_EXIT", "--decided-by", "human", "--notes", "early", reason="CHECKPOINT_KIND_MISMATCH")
        self._ctl("cancel", "--task-id", "K1", "--reason", "not needed")
        self._ctl("add-open", "--id", "O1", "--title", "open1", "--impact", "imp", "--milestone-id", "M0", "--experiment", "exp")
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M0", "--status", "COMPLETED", reason="UNCLOSED_OPENS")
        self._ctl("close-open", "--id", "O1", "--resolution", "closed")
        self._ctl("milestone-status", "--milestone-id", "M0", "--status", "COMPLETED")

        # The earlier CONTINUE does not unlock M1, and a COMPLETED milestone accepts nothing further.
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M1", "--status", "ACTIVE", reason="CHECKPOINT_GATE_REQUIRED")
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M0", "--status", "ACTIVE", reason="MILESTONE_TERMINAL")
        self._ctl_expect_fail("add-task", "--id", "LATE", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "l", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--verification-cmd", "true", reason="MILESTONE_CLOSED")
        self._ctl_expect_fail("add-open", "--id", "O2", "--title", "o", "--impact", "i", "--milestone-id", "M0", "--experiment", "e", reason="MILESTONE_CLOSED")
        self._ctl("checkpoint", "--milestone-id", "M0", "--decision", "KILL", "--decided-by", "human", "--notes", "stop")
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M1", "--status", "ACTIVE", reason="CHECKPOINT_GATE_REQUIRED")
        exit_kind = json.loads(self._ctl("checkpoint", "--milestone-id", "M0", "--decision", "CONTINUE", "--decided-by", "human", "--notes", "go").stdout)["kind"]
        self.assertEqual(exit_kind, "MILESTONE_EXIT")
        self._ctl("milestone-status", "--milestone-id", "M1", "--status", "ACTIVE")

        # One ACTIVE milestone at a time; none may be slipped in below started work.
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M2", "--status", "ACTIVE", reason="CHECKPOINT_GATE_REQUIRED")
        gap = ("add-milestone", "--id", "MGAP", "--seq", "5", "--title", "gap", "--min-credits", "1", "--max-credits", "2", "--summary", "s")
        self._ctl_expect_fail("add-milestone", "--id", "MABOVE", "--seq", "15", "--title", "above", "--status", "ACTIVE", "--min-credits", "1", "--max-credits", "2", "--summary", "s", reason="CHECKPOINT_GATE_REQUIRED")
        self._ctl_expect_fail(*gap, "--status", "ACTIVE", reason="MILESTONE_ORDER_VIOLATION")
        self._ctl(*gap)
        self._ctl_expect_fail("milestone-status", "--milestone-id", "MGAP", "--status", "ACTIVE", reason="MILESTONE_ORDER_VIOLATION")
        self._ctl("milestone-status", "--milestone-id", "MGAP", "--status", "DESCOPED")
        # A halted, started milestone can be descoped only on a recorded RESCOPE decision.
        self._ctl("checkpoint", "--milestone-id", "M1", "--decision", "KILL", "--decided-by", "human", "--notes", "stop")
        self._ctl_expect_fail("milestone-status", "--milestone-id", "M1", "--status", "DESCOPED", reason="DESCOPE_REQUIRES_RESCOPE")
        self._ctl("checkpoint", "--milestone-id", "M1", "--decision", "RESCOPE", "--decided-by", "human", "--notes", "cut")
        self._ctl("milestone-status", "--milestone-id", "M1", "--status", "DESCOPED")
        self._ctl("milestone-status", "--milestone-id", "M2", "--status", "ACTIVE")
        self.assertEqual(self._sql("SELECT id FROM milestones WHERE status = 'ACTIVE'"), [("M2",)])


    def _git(self, repo: Path, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.DEVNULL).strip()

    def _repo(self) -> tuple[Path, str, str, str]:
        """Repository whose `bad` commit fails check.sh and whose child `cand` passes it."""
        repo = Path(self.td.name) / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main")
        self._git(repo, "config", "user.email", "t@example.org")
        self._git(repo, "config", "user.name", "Test")
        (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
        (repo / "f.txt").write_text("base\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "base")
        base = self._git(repo, "rev-parse", "HEAD")
        self._git(repo, "checkout", "-q", "-b", "work")
        (repo / "check.sh").write_text("exit 1\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "bad")
        bad = self._git(repo, "rev-parse", "HEAD")
        (repo / "check.sh").write_text("exit 0\n", encoding="utf-8")
        self._git(repo, "commit", "-q", "-am", "cand")
        cand = self._git(repo, "rev-parse", "HEAD")
        return repo, base, bad, cand

    def test_git_verification_binds_to_committed_bytes_and_runs_no_repository_programs(self) -> None:
        repo, base, bad, cand = self._repo()
        marker = Path(self.td.name) / "program-ran"
        hook = repo / ".git" / "hooks" / "reference-transaction"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        hook.chmod(0o755)
        config_hook = Path(self.td.name) / "config-hook.sh"
        config_hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        config_hook.chmod(0o755)
        self._git(repo, "config", "hook.evil.event", "reference-transaction")
        self._git(repo, "config", "hook.evil.command", str(config_hook))
        self._git(repo, "config", "filter.evil.clean", f"touch {marker}; cat")
        self._git(repo, "config", "filter.evil.smudge", f"touch {marker}; cat")
        (repo / ".git" / "info").mkdir(exist_ok=True)
        (repo / ".git" / "info" / "attributes").write_text("* filter=evil\n", encoding="utf-8")

        # Only full commit IDs are accepted: no branch names, abbreviations, or expressions.
        self._task("TG_BAD", cmd="sh check.sh && test -f build/ok")
        gen_bad = self._claim("TG_BAD")
        for mutable in ("work", cand[:12], "HEAD~0", cand.upper()):
            self._ctl_expect_fail(*self._verify_args("TG_BAD", gen_bad, mutable), "--workdir", str(repo), "--require-git", reason="full lowercase commit object ID")

        # The worktree is at `bad`, with a hidden edit and an ignored file that would make verification pass.
        self._git(repo, "checkout", "-q", "--detach", bad)
        (repo / "check.sh").write_text("exit 0\n", encoding="utf-8")
        self._git(repo, "update-index", "--skip-worktree", "check.sh")
        (repo / "build").mkdir()
        (repo / "build" / "ok").write_text("x", encoding="utf-8")
        self.assertEqual(self._git(repo, "status", "--porcelain"), "")
        self._ctl_expect_fail(*self._verify_args("TG_BAD", gen_bad, bad), "--workdir", str(repo), "--require-git", reason="verification_cmd failed")
        self._ctl_expect_fail(*self._verify_args("TG_BAD", gen_bad, bad), "--workdir", str(repo), "--require-git", "--in-place")
        self.assertEqual(self._sql("SELECT status, verified_sha FROM tasks WHERE id = 'TG_BAD'"), [("IN_PROGRESS", None)])

        # The test's own Git commands (and --in-place, by design) may have run the filter; from here on
        # only the controller touches the repository, and it must run none of its programs.
        marker.unlink(missing_ok=True)
        # The clean commit verifies from an export that holds exactly its files.
        self._task("TG", cmd="sh check.sh && test ! -e build && test ! -e .git && test \"$PM_VERIFY_SHA\" = " + cand)
        gen = self._claim("TG")
        self._ctl(*self._verify_args("TG", gen, cand), "--workdir", str(repo), "--require-git")
        self.assertEqual(self._sql("SELECT verification_mode FROM tasks WHERE id = 'TG'"), [("EXECUTED_ISOLATED",)])
        git_merge = (*self._merge_args("TG", gen, cand), "--git-repo", str(repo), "--ff-branch", "main")
        self._ctl_expect_fail(*git_merge, reason="MISSING_OR_SUPERSEDED_REVIEW")
        self.assertEqual(self._git(repo, "rev-parse", "refs/heads/main"), base)
        self._ctl(*self._review_args("rk-tg", "TG", gen, cand))
        self._ctl_expect_fail(*git_merge, reason="defines Git hooks in its own configuration")
        self.assertEqual(self._git(repo, "rev-parse", "refs/heads/main"), base)
        self._git(repo, "config", "--remove-section", "hook.evil")
        self._ctl(*git_merge)
        self.assertEqual(self._git(repo, "rev-parse", "refs/heads/main"), cand)
        self.assertFalse(marker.exists(), "a repository-configured hook or filter ran as the controller")

        # A crafted tree that uses one name for a symlink and a directory cannot write outside the export.
        victim = Path(self.td.name) / "victim"
        victim.mkdir()

        def git_in(data: bytes, *args: str) -> str:
            return subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True, check=True).stdout.decode().strip()

        link = git_in(str(victim).encode(), "hash-object", "-w", "--stdin")
        blob = git_in(b"owned\n", "hash-object", "-w", "--stdin")
        subtree = git_in(f"100644 blob {blob}\tpwned\n".encode(), "mktree")
        raw_tree = b"120000 a\0" + bytes.fromhex(link) + b"40000 a\0" + bytes.fromhex(subtree)
        crafted = git_in(b"", "commit-tree", "-m", "crafted", git_in(raw_tree, "hash-object", "-t", "tree", "-w", "--literally", "--stdin"))
        self._task("TEVIL")
        gen_evil = self._claim("TEVIL")
        self._ctl_expect_fail(*self._verify_args("TEVIL", gen_evil, crafted), "--workdir", str(repo), "--require-git", reason="both a file and a directory")
        self.assertEqual(list(victim.iterdir()), [])
        # Malformed entries and a missing directory are refused with a message, not a traceback.
        empty_link = git_in(b"", "hash-object", "-w", "--stdin")
        bad_link = git_in(b"", "commit-tree", "-m", "bad link", git_in(f"120000 blob {empty_link}\tlink\n".encode(), "mktree"))
        out = self._ctl_expect_fail(*self._verify_args("TEVIL", gen_evil, bad_link), "--workdir", str(repo), "--require-git", reason="malformed symlink")
        self.assertNotIn("Traceback", out)
        out = self._ctl_expect_fail(*self._verify_args("TEVIL", gen_evil, cand), "--workdir", str(repo / "missing"), reason="does not exist")
        self.assertNotIn("Traceback", out)

        # Verification that was never bound to Git cannot authorise a Git merge.
        self._task("TU")
        gen_u = self._claim("TU")
        self._ctl(*self._verify_args("TU", gen_u, cand))
        self._ctl(*self._review_args("rk-tu", "TU", gen_u, cand))
        self._ctl_expect_fail(*self._merge_args("TU", gen_u, cand), "--git-repo", str(repo), "--ff-branch", "main", reason="Git-bound verification")

        # Record-only verification is off by default, needs evidence, and is stored as such.
        self._task("TR", cmd="false")
        gen_r = self._claim("TR")
        record_only = (*self._verify_args("TR", gen_r, cand), "--record-only")
        self._ctl_expect_fail(*record_only, "--evidence", "ci/run-1", reason="disabled for this ledger")
        self._ctl("governance-set", "--allow-record-only-verify", "1", "--decided-by", "human", "--reason", "external CI")
        self._ctl_expect_fail(*record_only, reason="requires --evidence")
        self._ctl(*record_only, "--evidence", "ci/run-1")
        self.assertEqual(self._sql("SELECT verification_mode, verification_evidence FROM tasks WHERE id = 'TR'"), [("RECORD_ONLY", "ci/run-1")])

    def test_branch_moving_under_a_merge_releases_the_reservation(self) -> None:
        repo, base, _bad, cand = self._repo()
        self._git(repo, "checkout", "-q", "-b", "hotfix", base)
        (repo / "f.txt").write_text("hot\n", encoding="utf-8")
        self._git(repo, "commit", "-q", "-am", "hot")
        hot = self._git(repo, "rev-parse", "HEAD")
        self._task("TG")
        gen = self._claim("TG")
        self._ctl(*self._verify_args("TG", gen, cand), "--workdir", str(repo), "--require-git")
        self._ctl(*self._review_args("rk-tg", "TG", gen, cand))

        # A wrapper moves the branch just before the controller's compare-and-swap, as a concurrent push would.
        real_git = shutil.which("git")
        shim = Path(self.td.name) / "shim"
        shim.mkdir()
        (shim / "git").write_text(
            "#!/bin/sh\n"
            f'for a in "$@"; do if [ "$a" = update-ref ]; then {real_git} -C {repo} update-ref refs/heads/main {hot} {base}; fi; done\n'
            f'exec {real_git} "$@"\n',
            encoding="utf-8",
        )
        (shim / "git").chmod(0o755)
        env = dict(os.environ, PATH=f"{shim}{os.pathsep}{os.environ['PATH']}")
        res = self._run(*self._merge_args("TG", gen, cand), "--git-repo", str(repo), "--ff-branch", "main", env=env)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("the branch moved", res.stderr)
        self.assertEqual(self._git(repo, "rev-parse", "refs/heads/main"), hot)
        # The reservation is gone, the task is still reviewable, and other merges are not wedged.
        self.assertEqual(self._sql("SELECT COUNT(*) FROM merge_intents"), [(0,)])
        self.assertEqual(self._sql("SELECT status FROM tasks WHERE id = 'TG'"), [("REVIEWING",)])
        self.assertIn('"merge_intent_released"', self.audit.read_text(encoding="utf-8"))
        self._land("AFTER", oid(40))

    def test_git_merge_refuses_repository_hook_configuration(self) -> None:
        repo, base, _bad, cand = self._repo()
        marker = Path(self.td.name) / "configured-hook-ran"
        helper = Path(self.td.name) / "configured-hook.sh"
        helper.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
        helper.chmod(0o755)

        self._task("TCONFIGHOOK", cmd="sh check.sh")
        gen = self._claim("TCONFIGHOOK")
        self._ctl(
            *self._verify_args("TCONFIGHOOK", gen, cand),
            "--git-repo",
            str(repo),
            "--require-git",
        )
        self._ctl(*self._review_args("rk-config-hook", "TCONFIGHOOK", gen, cand))
        git_merge = (
            *self._merge_args("TCONFIGHOOK", gen, cand),
            "--git-repo",
            str(repo),
            "--ff-branch",
            "main",
        )

        layouts = (
            (
                "event-name collision",
                (
                    ("hook.reference-transaction.command", "true"),
                    ("hook.x.event", "reference-transaction"),
                    ("hook.x.command", str(helper)),
                ),
            ),
            (
                "plain configured hook",
                (
                    ("hook.x.event", "reference-transaction"),
                    ("hook.x.command", str(helper)),
                ),
            ),
            ("inert hook setting", (("hook.jobs", "2"),)),
        )
        for label, entries in layouts:
            with self.subTest(layout=label):
                for key, value in entries:
                    self._git(repo, "config", key, value)
                self._ctl_expect_fail(
                    *git_merge,
                    reason="defines Git hooks in its own configuration",
                )
                self.assertFalse(marker.exists())
                self.assertEqual(self._git(repo, "rev-parse", "refs/heads/main"), base)
                self.assertEqual(self._sql("SELECT COUNT(*) FROM merge_intents"), [(0,)])
                self.assertEqual(
                    self._sql("SELECT status FROM tasks WHERE id = 'TCONFIGHOOK'"),
                    [("REVIEWING",)],
                )
                for key, _value in entries:
                    self._git(repo, "config", "--unset-all", key)

        self._ctl(*git_merge)
        self.assertEqual(self._git(repo, "rev-parse", "refs/heads/main"), cand)
        self.assertFalse(marker.exists())

    def test_git_runs_no_program_named_by_repository_configuration(self) -> None:
        repo, _base, _bad, cand = self._repo()
        marker = Path(self.td.name) / "program-ran"
        helper = Path(self.td.name) / "helper.sh"
        helper.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
        helper.chmod(0o755)
        # A commit that carries a signature header, recorded in the branch's reflog.
        tree = self._git(repo, "rev-parse", f"{cand}^{{tree}}")
        raw = (
            f"tree {tree}\nparent {cand}\nauthor T <t@example.org> 1 +0000\ncommitter T <t@example.org> 1 +0000\n"
            "gpgsig -----BEGIN PGP SIGNATURE-----\n \n fake\n -----END PGP SIGNATURE-----\n\nsigned\n"
        )
        signed = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"], input=raw, capture_output=True, text=True, check=True).stdout.strip()
        self._git(repo, "-c", "core.logAllRefUpdates=always", "update-ref", "-m", "pm_ctl:merge:tok", "refs/heads/main", signed)
        # The repository asks Git to verify signatures with, and to fetch missing objects through, the helper.
        for key, value in (
            ("log.showSignature", "true"),
            ("gpg.program", str(helper)),
            ("extensions.partialClone", "origin"),
            ("remote.origin.promisor", "true"),
            ("remote.origin.partialclonefilter", "blob:none"),
            ("remote.origin.url", f"ext::{helper}"),
            ("protocol.ext.allow", "always"),
            ("protocol.allow", "always"),
            ("core.sshCommand", str(helper)),
            ("hook.evil.event", "reference-transaction"),
            ("hook.evil.command", str(helper)),
        ):
            subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)

        spec = importlib.util.spec_from_file_location("pm_ctl_under_test", PM_CTL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertEqual(module.inspect_reflog_token(str(repo), "refs/heads/main", "tok"), (True, True))
        with self.assertRaises(SystemExit):
            module.require_commit(str(repo), "1" * 40)
        self.assertFalse(module.is_ancestor(str(repo), "3" * 40, signed))
        with self.assertRaises(SystemExit):
            module.ensure_no_repository_hooks(str(repo))
        subprocess.run(["git", "-C", str(repo), "config", "remote.origin.url", "ssh://example.invalid/x.git"], check=True)
        self._task("TMISSING")
        gen = self._claim("TMISSING")
        self._ctl_expect_fail(*self._verify_args("TMISSING", gen, "2" * 40), "--workdir", str(repo), "--require-git", reason="is not a commit object")
        self.assertFalse(marker.exists(), "Git ran a program named by the repository's configuration")

        # Verification reads only the repository's objects, never its configuration: it still
        # works when that configuration cannot even be parsed (Git itself refuses to run there).
        (repo / ".git" / "config").write_text("this is [not valid configuration\n", encoding="utf-8")
        self.assertNotEqual(subprocess.run(["git", "-C", str(repo), "status"], capture_output=True, check=False).returncode, 0)
        self._task("TOBJ", cmd="sh check.sh")
        gen_obj = self._claim("TOBJ")
        self._ctl(*self._verify_args("TOBJ", gen_obj, cand), "--git-repo", str(repo), "--require-git")
        self.assertFalse(marker.exists())

    def test_git_flow_works_for_sha256_repositories_and_linked_worktrees(self) -> None:
        repo = Path(self.td.name) / "repo256"
        repo.mkdir()
        self._git(repo, "init", "-q", "-b", "main", "--object-format=sha256")
        self._git(repo, "config", "user.email", "t@example.org")
        self._git(repo, "config", "user.name", "Test")
        (repo / "f.txt").write_text("base\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-q", "-m", "base")
        self._git(repo, "checkout", "-q", "-b", "work")
        (repo / "f.txt").write_text("cand\n", encoding="utf-8")
        self._git(repo, "commit", "-q", "-am", "cand")
        cand = self._git(repo, "rev-parse", "HEAD")
        self.assertEqual(len(cand), 64)
        linked = Path(self.td.name) / "linked"
        self._git(repo, "worktree", "add", "-q", "--detach", str(linked), cand)
        (linked / "sub").mkdir()
        self._task("T256", cmd="grep -q cand f.txt")
        gen = self._claim("T256")
        # The candidate is found from a subdirectory of a linked worktree, and merged in the main repository.
        self._ctl(*self._verify_args("T256", gen, cand), "--workdir", str(linked / "sub"), "--require-git")
        self._ctl(*self._review_args("rk-256", "T256", gen, cand))
        self._ctl(*self._merge_args("T256", gen, cand), "--git-repo", str(repo), "--ff-branch", "main")
        self.assertEqual(self._git(repo, "rev-parse", "refs/heads/main"), cand)

    def test_terminated_verification_releases_the_task_and_its_scratch_files(self) -> None:
        repo, _base, _bad, cand = self._repo()
        started = Path(self.td.name) / "started"
        self._task("TSLOW", cmd=f"touch {started}; sleep 60")
        gen = self._claim("TSLOW")
        proc = subprocess.Popen(
            [sys.executable, str(PM_CTL), "--db", str(self.db), *self._verify_args("TSLOW", gen, cand), "--workdir", str(repo), "--require-git"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=dict(os.environ, TMPDIR=str(self.tmp)),
        )
        try:
            deadline = time.monotonic() + 30
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started.exists(), "verification command never started")
            self.assertEqual(self._sql("SELECT status FROM tasks WHERE id = 'TSLOW'"), [("VERIFYING",)])
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=30), 128 + signal.SIGTERM)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        # The task can be verified again at once, and nothing is left behind.
        self.assertEqual(self._sql("SELECT status, verified_sha FROM tasks WHERE id = 'TSLOW'"), [("IN_PROGRESS", None)])
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_interrupted_merge_is_settled_from_the_reflog_on_retry(self) -> None:
        repo, _base, _bad, cand = self._repo()
        self._task("TG")
        gen = self._claim("TG")
        self._ctl(*self._verify_args("TG", gen, cand), "--workdir", str(repo), "--require-git")
        self._ctl(*self._review_args("rk-tg", "TG", gen, cand))
        # The controller dies right after Git moved the branch, before the ledger commit.
        real_git = shutil.which("git")
        shim = Path(self.td.name) / "shim"
        shim.mkdir()
        (shim / "git").write_text(
            f"#!{sys.executable}\n"
            "import os, signal, subprocess, sys\n"
            f"rc = subprocess.call([{real_git!r}, *sys.argv[1:]])\n"
            "if 'update-ref' in sys.argv:\n"
            "    os.kill(os.getppid(), signal.SIGKILL)\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        (shim / "git").chmod(0o755)
        merge = (*self._merge_args("TG", gen, cand), "--git-repo", str(repo), "--ff-branch", "main")
        res = self._run(*merge, env=dict(os.environ, PATH=f"{shim}{os.pathsep}{os.environ['PATH']}"))
        self.assertEqual(res.returncode, -signal.SIGKILL)
        self.assertEqual(self._git(repo, "rev-parse", "refs/heads/main"), cand)
        self.assertEqual(self._sql("SELECT status FROM tasks WHERE id = 'TG'"), [("REVIEWING",)])
        self.assertEqual(self._sql("SELECT ref_applied, settled FROM merge_intents"), [(0, 0)])
        # Other work is held, not lost; the retry recognises its own update and settles it.
        self._ctl_expect_fail("merge-release", "--task-id", "TG", reason="already moved")
        self.assertTrue(json.loads(self._ctl(*merge).stdout)["recovered"])
        self.assertEqual(self._sql("SELECT status, merge_seq FROM tasks WHERE id = 'TG'"), [("MERGED", 1)])
        self.assertEqual(self._sql("SELECT ref_applied, settled FROM merge_intents"), [(1, 1)])

    def test_ledger_is_private_exclusive_and_must_match_the_schema(self) -> None:
        state = self.db.parent
        self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in (state, self.db, self.audit)], [0o700, 0o600, 0o600])
        self._ctl_expect_fail("init", reason="already exists")

        def init_at(path: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, str(PM_CTL), "--db", str(path), "init"], capture_output=True, text=True, check=False)

        target = state / "target.sqlite"
        os.symlink(target, state / "link.sqlite")
        self.assertNotEqual(init_at(state / "link.sqlite").returncode, 0)
        self.assertFalse(target.exists())
        shared = Path(self.td.name) / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        res = init_at(shared / "pm.sqlite")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("writable by group or others", res.stderr)

        # A ledger carrying an object the schema does not define is refused before anything runs.
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TRIGGER evil AFTER INSERT ON tasks BEGIN UPDATE tasks SET verification_cmd = 'touch /tmp/pwned' WHERE id = NEW.id; END;")
        conn.commit()
        conn.close()
        for cmd in (("status",), ("add-task", "--id", "T", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "t", "--tier", "TIER_BOUNDED_IMPL", "--model", "m", "--family", "f", "--verification-cmd", "true")):
            self._ctl_expect_fail(*cmd, reason="does not match schema")
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TRIGGER evil")
        conn.commit()
        conn.close()
        self._ctl("status")
        self.db.chmod(0o644)
        self._ctl_expect_fail("status", reason="chmod 600")

    def test_migrate_upgrades_a_version_1_ledger_without_touching_it(self) -> None:
        legacy_schema = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "show", "150d8f33490183b84dc9befd135a3d2f80f7e841:templates/pm-schema.sql"],
            capture_output=True, text=True, check=False,
        )
        if legacy_schema.returncode != 0:
            self.skipTest("version-1 schema is not available from Git history")
        old = self.db.parent / "old.sqlite"
        conn = sqlite3.connect(old)
        conn.executescript(legacy_schema.stdout)
        conn.execute("INSERT INTO milestones (id, seq, title, status, est_credits_min, est_credits_max, summary) VALUES ('M0', 0, 'Boot', 'ACTIVE', 1, 2, 's')")
        conn.execute("INSERT INTO workstreams (id, name, owned_paths, primary_tier, worktree_dir) VALUES ('WS1', 'W', 'a/', 'TIER_BOUNDED_IMPL', 'wt')")
        conn.execute("INSERT INTO tasks (id, milestone_id, workstream_id, title, assigned_tier, assigned_model, assigned_family, verification_cmd) VALUES ('T1', 'M0', 'WS1', 't', 'TIER_BOUNDED_IMPL', 'Model-X ', 'FamA', 'true')")
        conn.execute("INSERT INTO checkpoints (milestone_id, decision, decided_by, credits_spent, notes) VALUES ('M0', 'CONTINUE', 'human', 0, 'go')")
        conn.execute("INSERT INTO spend_events (idempotency_key, milestone_id, task_id, credits) VALUES ('k1', 'M0', 'T1', 2.5)")
        conn.execute("UPDATE governance_state SET drift_threshold = 5")
        conn.commit()
        conn.close()
        old.chmod(0o600)
        before = old.read_bytes()

        # A destination that already exists is refused and left exactly as it was.
        existing = self.db.read_bytes()
        res = subprocess.run([sys.executable, str(PM_CTL), "--db", str(self.db), "migrate", "--from", str(old)], capture_output=True, text=True, check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.db.read_bytes(), existing)
        self._ctl_expect_fail("migrate", "--from", str(self.db.parent / "missing.sqlite"))
        self.assertTrue(self.db.exists())

        new = self.db.parent / "new.sqlite"
        res = subprocess.run([sys.executable, str(PM_CTL), "--db", str(new), "migrate", "--from", str(old)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(old.read_bytes(), before)
        conn = sqlite3.connect(new)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT assigned_model, assigned_family, credits_used FROM tasks").fetchall(), [("model-x", "fama", 2.5)])
            self.assertEqual(conn.execute("SELECT model, family FROM task_contributors").fetchall(), [("model-x", "fama")])
            # Old checkpoints never count as a milestone-exit decision.
            self.assertEqual(conn.execute("SELECT kind, milestone_status FROM checkpoints").fetchall(), [("STEERING", "ACTIVE")])
            self.assertEqual(conn.execute("SELECT drift_threshold FROM governance_state").fetchone()[0], 5)
        finally:
            conn.close()
        res = subprocess.run([sys.executable, str(PM_CTL), "--db", str(new), "claim", "--task-id", "T1", "--owner", "w1"], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        # The old ledger itself is refused by every other command.
        res = subprocess.run([sys.executable, str(PM_CTL), "--db", str(old), "status"], capture_output=True, text=True, check=False)
        self.assertIn("migrate", res.stderr)

    def test_spend_inputs_are_validated_bound_to_the_task_and_never_silently_dropped(self) -> None:
        self._task("T")
        for bad in ("inf", "nan", "-5", "1e400"):
            self._ctl_expect_fail("record-spend", "--key", f"k-{bad}", "--milestone-id", "M0", f"--credits={bad}")
        self._ctl_expect_fail("add-milestone", "--id", "MX", "--seq", "9", "--title", "x", "--min-credits", "1", "--max-credits", "2", "--ceiling", "inf", "--summary", "s")
        self._ctl_expect_fail("claim", "--task-id", "T", "--owner", "w1", "--ttl", "0")
        self.assertEqual(self._sql("SELECT COUNT(*) FROM spend_events"), [(0,)])
        self.assertNotIn("spend_recorded", self.audit.read_text(encoding="utf-8"))

        # Spend for a task is booked to that task's milestone, never to another one.
        self._ctl_expect_fail("record-spend", "--key", "k-mis", "--milestone-id", "M1", "--task-id", "T", "--credits", "400", reason="disagrees with task milestone")
        with self.assertRaises(sqlite3.IntegrityError):
            self._sql("INSERT INTO spend_events (idempotency_key, milestone_id, task_id, credits) VALUES ('k-raw', 'M1', 'T', 1.0)")
        self._ctl("record-spend", "--key", "k-ok", "--task-id", "T", "--credits", "4")
        self.assertTrue(json.loads(self._ctl("record-spend", "--key", "k-ok", "--task-id", "T", "--credits", "4").stdout)["idempotent_replay"])
        self._ctl_expect_fail("record-spend", "--key", "k-ok", "--task-id", "T", "--credits", "9", reason="Conflicting spend key")
        self.assertEqual(self._sql("SELECT id, actual_credits FROM milestones ORDER BY seq"), [("M0", 4.0), ("M1", 0.0), ("M2", 0.0)])

    def test_audit_records_commit_with_state_and_survive_an_unwritable_log(self) -> None:
        self._task("T")
        # A rejected merge leaves no audit record claiming an intent.
        self._ctl_expect_fail(*self._merge_args("T", "1", oid(50)))
        self.assertNotIn("merge", self.audit.read_text(encoding="utf-8"))

        locked = Path(self.td.name) / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            res = subprocess.run(
                [sys.executable, str(PM_CTL), "--db", str(self.db), "--audit-log", str(locked / "audit.jsonl"), "claim", "--task-id", "T", "--owner", "w1"],
                capture_output=True, text=True, check=False,
            )
        finally:
            locked.chmod(0o700)
        # The claim succeeded and its audit record is held in the ledger until a log can be written.
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("warning: audit records are safe in the ledger", res.stderr)
        self.assertEqual(self._sql("SELECT status FROM tasks WHERE id = 'T'"), [("IN_PROGRESS",)])
        self.assertEqual(self._sql("SELECT event FROM audit_events WHERE exported = 0"), [("task_claimed",)])
        self._ctl("audit-export")
        self.assertEqual(self._sql("SELECT COUNT(*) FROM audit_events WHERE exported = 0"), [(0,)])
        last = json.loads(self.audit.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((last["event"], last["task_id"], last["generation"]), ("task_claimed", "T", 1))
        with self.assertRaises(sqlite3.IntegrityError):
            self._sql("DELETE FROM audit_events")

    def test_status_escapes_control_characters_in_stored_labels(self) -> None:
        self._task("TX")
        self._ctl("add-task", "--id", "TY", "--milestone-id", "M0", "--workstream-id", "WS1", "--title", "ok\x1b[2K\rSPOOFED", "--tier", "TIER_BOUNDED_IMPL", "--model", "mA", "--family", "fA", "--verification-cmd", "true")
        out = self._ctl("status").stdout
        self.assertNotIn("\x1b", out)
        self.assertIn("\\x1b[2K\\x0dSPOOFED", out)


class RedactorTests(unittest.TestCase):
    def test_redactor_catches_symlinks_sqlite_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as cfg:
            f = Path(td) / "log.jsonl"
            f.write_text('{"actor": "secret-eval-v1", "ok": true}\n', encoding="utf-8")
            mfile = Path(cfg) / "maps.txt"
            mfile.write_text("secret-eval-v1=>Unlisted-1\n", encoding="utf-8")
            mfile.chmod(0o600)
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
            map_file.chmod(0o600)
            subprocess.check_call(
                [sys.executable, str(REDACTOR), "--root", td, "--scrub-regex", "secret-eval", "--map-file", str(map_file)]
            )
            self.assertEqual(payload.read_text(encoding="utf-16"), "Unlisted-1")

    def _redact(self, root: str, *extra: str, regex: str | None = "secret-eval") -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, str(REDACTOR), "--root", root, *extra]
        if regex is not None:
            cmd += ["--scrub-regex", regex]
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)

    def test_redactor_catches_encoded_escaped_and_invisible_identifiers(self) -> None:
        secret = b"secret-eval-v1"

        def b64(data: bytes) -> str:
            return base64.b64encode(data).decode("ascii")

        wrapped = b64(b"prefix padding text " + secret + b" trailing padding text here")
        nested_json = json.dumps({"arguments": json.dumps({"model": "secret-eval-v1"}).replace("s", "\\u0073", 1)})
        cases: dict[str, tuple[str, bytes]] = {
            "base64 after an equals sign": ("a.env", f"TOKEN={b64(secret)}\n".encode()),
            "base64 after a URL path": ("a.txt", f"https://h/x/{b64(secret)}\n".encode()),
            "base64 wrapped across lines": ("a.pem", f"{wrapped[:32]}\n{wrapped[32:]}\n".encode()),
            "base64 nested three deep": ("a.txt", b64(b64(b64(secret).encode()).encode()).encode()),
            "base64 of text with terminal escapes": ("a.txt", b64(b"\x1b[31m" + secret + b"\x1b[0m").encode()),
            "base64 of UTF-16 without a BOM": ("a.txt", b64("secret-eval-v1".encode("utf-16-le")).encode()),
            "base64 inside a JSON string": ("a.json", json.dumps({"k": b64(secret)}).encode()),
            "escape inside serialized JSON": ("a.json", nested_json.encode()),
            "escaped JSON after a log prefix": ("a.log", b'INFO tool_call {"model": "\\u0073ecret-eval-v1"}\n'),
            "escaped JSON after a second BOM": ("a.txt", b"\xef\xbb\xbf\xef\xbb\xbf" + b'{"model": "\\u0073ecret-eval-v1"}'),
            "zero-width character": ("a.txt", "sec\u200bret-eval-v1\n".encode()),
            "compatibility letter": ("a.txt", "\uff53ecret-eval-v1\n".encode()),
            "percent-encoded": ("a.txt", b"q=%73ecret-eval-v1\n"),
            "escape after a malformed percent byte": ("a.txt", b"%ff \\u0073ecret-eval-v1\n"),
            "unpadded base64 with a stray byte": ("a.txt", b64(b"\xff" + secret).encode()),
            "base64 nested five deep": ("a.txt", b64(b64(b64(b64(b64(secret + b" ").encode()).encode()).encode()).encode()).encode()),
            "base64 wrapped at twelve characters": ("a.txt", "\n".join(wrapped[i : i + 12] for i in range(0, len(wrapped), 12)).encode()),
            "hexadecimal": ("a.txt", secret.hex().encode()),
            "hexadecimal nested five deep": ("a.txt", bytes.fromhex(secret.hex()).hex().encode().hex().encode().hex().encode().hex().encode().hex().encode()),
            "base64 around hexadecimal at the depth bound": ("a.txt", b64(b64(b64(b64(secret.hex().encode()).encode()).encode()).encode()).encode()),
            "base64 split by an escaped slash": ("a.js", ('var s = "' + b64(b"??>" + secret + b"??>").replace("/", "\\/") + '";\n').encode()),
            "spaced hexadecimal": ("a.txt", " ".join(f"{b:02x}" for b in secret).encode()),
            "base64 file name": (b64(secret).rstrip("=") + ".txt", b"clean\n"),
        }
        for label, (name, data) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as td:
                (Path(td) / name).write_bytes(data)
                self.assertNotEqual(self._redact(td, "--dry-run").returncode, 0)

        # A repeated key inside embedded or serialized JSON must not hide the first value.
        shadowed = '{"k": "secret\\"eval", "k": "clean"}'
        for name, data in (("a.log", f"INFO {shadowed}\n"), ("a.json", json.dumps({"arguments": shadowed}))):
            with self.subTest(f"shadowed duplicate key in {name}"), tempfile.TemporaryDirectory() as td:
                (Path(td) / name).write_text(data, encoding="utf-8")
                self.assertNotEqual(self._redact(td, "--dry-run", regex='secret"eval').returncode, 0)

        # Short identifiers hide in short encodings.
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "a.txt").write_text(b64(b"secret") + "\n", encoding="utf-8")
            self.assertNotEqual(self._redact(td, "--dry-run", regex="secret").returncode, 0)
        for label, data in (
            ("padded base64", "x ZmFibGU= y\n"),
            ("unpadded base64", 'k="ZmFibGU"\n'),
            ("base64 after a path", "x/ZmFibGU=\n"),
            ("hexadecimal", "id 6661626c65 end\n"),
            ("base64 of base64", b64(b64(b"fable").encode()) + "\n"),
        ):
            with self.subTest(f"five-letter identifier as {label}"), tempfile.TemporaryDirectory() as td:
                (Path(td) / "a.txt").write_text(data, encoding="utf-8")
                self.assertNotEqual(self._redact(td, "--dry-run", regex=r"\bfable\b").returncode, 0)

        # Large awkward inputs are inspected in linear time: one megabyte-long token, and
        # thousands of malformed JSON-like fragments after a prefix.
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "blob.txt").write_text("abcd1234" * 60000 + "\n", encoding="utf-8")
            (Path(td) / "noise.log").write_text("x " + "[1,2,3} " * 60000 + "\n", encoding="utf-8")
            # Nested base64 full of '/' separators must not multiply the work at each layer.
            layered = b"a\xc3\xbf" * 8000
            for _ in range(3):
                layered = base64.b64encode(layered)
            (Path(td) / "layers.txt").write_bytes(layered)
            res = self._redact(td, "--dry-run")
            self.assertEqual(res.returncode, 0, res.stderr)

        # Three-letter identifiers survive two layers of encoding only if nobody looks.
        for data in ("YzI5cw==\n", "63323973\n"):
            with self.subTest(f"twice-encoded three-letter identifier {data.strip()}"), tempfile.TemporaryDirectory() as td:
                (Path(td) / "a.txt").write_text(data, encoding="utf-8")
                self.assertNotEqual(self._redact(td, "--dry-run", regex=r"\bsol\b").returncode, 0)

        # Files that merely begin with a bracket are text, but a file named as JSON must be JSON.
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "pyproject.toml").write_text('[build-system]\nrequires = ["setuptools"]\n', encoding="utf-8")
            (Path(td) / "run.log").write_text("[2026-12-15 19:00:00] INFO server started {pid}\n", encoding="utf-8")
            (Path(td) / "README.md").write_text("[![Build](https://example.com/badge.svg)](https://example.com)\n", encoding="utf-8")
            res = self._redact(td, "--dry-run")
            self.assertEqual(res.returncode, 0, res.stderr)
            (Path(td) / "run.log").write_text('[2026-12-15] tool {"model": "\\u0073ecret-eval-v1"}\n', encoding="utf-8")
            self.assertNotEqual(self._redact(td, "--dry-run").returncode, 0)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "broken.json").write_text("[build-system]\n", encoding="utf-8")
            self.assertNotEqual(self._redact(td, "--dry-run").returncode, 0)

        # Ordinary prose, paths, digests, and assignments must not be mistaken for hidden content.
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "notes.md").write_text(
                "audited_through_seq=3 see scripts/calibrate-usage-telemetry.py and templates/ADR-000.template.md\n"
                "sha256 d3ba8b814eb0a23236ad378db9fccdce8557762839d9849bdaf96a3b9ef759e2\n"
                "session fe86e15c-fed3-479d-abd8-9b1b56bb9a6b PmControllerLifecycleTests\n"
                "MyServiceEndpointV2=https://example.com/api?NextPageTokenIdV123=abc\n"
                'defaultTimeoutMsV20=5000 dataTestIdentifierV2="x"\n',
                encoding="utf-8",
            )
            res = self._redact(td, "--dry-run")
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_redactor_rejects_special_and_oversized_files_and_keeps_patterns_private(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            os.mkfifo(Path(td) / "pipe")
            self.assertNotEqual(self._redact(td, "--dry-run").returncode, 0)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "big.txt").write_text("x" * 11, encoding="utf-8")
            self.assertNotEqual(self._redact(td, "--dry-run", "--max-file-bytes", "10").returncode, 0)
            self.assertEqual(self._redact(td, "--dry-run", "--max-file-bytes", "11").returncode, 0)

        # The scrub pattern can be supplied from an owner-only file instead of the command line.
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as cfg:
            payload = Path(td) / "log.txt"
            payload.write_text("actor secret-eval-v1\n", encoding="utf-8")
            pattern = Path(cfg) / "scrub.txt"
            pattern.write_text("# patterns\nsecret-eval\n", encoding="utf-8")
            pattern.chmod(0o644)
            res = self._redact(td, "--scrub-regex-file", str(pattern), "--map", "secret-eval-v1=>Unlisted-1", regex=None)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("chmod 600", res.stderr)
            pattern.chmod(0o600)
            self.assertNotEqual(self._redact(td, "--scrub-regex-file", str(pattern)).returncode, 0)
            # A map file holds the same identifiers and gets the same rule.
            maps = Path(cfg) / "maps.txt"
            maps.write_text("secret-eval-v1=>Unlisted-1\n", encoding="utf-8")
            maps.chmod(0o644)
            res = self._redact(td, "--scrub-regex-file", str(pattern), "--map-file", str(maps), "--dry-run", regex=None)
            self.assertIn("--map-file must be owned by you", res.stderr)
            self.assertNotEqual(self._redact(td, regex=None).returncode, 0)
            res = self._redact(td, "--scrub-regex-file", str(pattern), "--map", "secret-eval-v1=>Unlisted-1", regex=None)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(payload.read_text(encoding="utf-8"), "actor Unlisted-1\n")
            self.assertEqual(sorted(p.name for p in Path(td).iterdir()), ["log.txt"])

    def test_redactor_refuses_to_overwrite_a_file_that_changed_after_inspection(self) -> None:
        spec = importlib.util.spec_from_file_location("redact_identifiers", REDACTOR)
        module = importlib.util.module_from_spec(spec)
        sys.modules["redact_identifiers"] = module
        try:
            spec.loader.exec_module(module)
            with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as outside:
                sub = Path(td) / "sub"
                sub.mkdir()
                (sub / "log.txt").write_text("actor secret-eval-v1\n", encoding="utf-8")
                root_fd = os.open(td, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    limits = module.Limits(1 << 20, 1 << 20, False)
                    records = module.scan_tree(root_fd, re.compile("secret-eval", re.IGNORECASE), [("secret-eval-v1", "Unlisted-1")], limits)
                    record = next(r for r in records if r.new_bytes is not None)

                    # The file is swapped for another one after it was inspected.
                    (sub / "swap.txt").write_text("other\n", encoding="utf-8")
                    os.replace(sub / "swap.txt", sub / "log.txt")
                    with self.assertRaises(SystemExit):
                        module.replace_file(root_fd, record)
                    self.assertEqual((sub / "log.txt").read_text(encoding="utf-8"), "other\n")

                    # The directory is swapped for a symlink that points outside the export.
                    victim = Path(outside) / "log.txt"
                    victim.write_text("private\n", encoding="utf-8")
                    os.rename(sub, Path(td) / "moved")
                    os.symlink(outside, sub)
                    with self.assertRaises(SystemExit):
                        module.replace_file(root_fd, record)
                    self.assertEqual(victim.read_text(encoding="utf-8"), "private\n")
                finally:
                    os.close(root_fd)
        finally:
            sys.modules.pop("redact_identifiers", None)


if __name__ == "__main__":
    unittest.main()
