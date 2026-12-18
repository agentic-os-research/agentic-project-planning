# Agent Role Profiles (Model-Neutral Templates)

Bind concrete models and read-only vs. read-write tool allowlists per platform
when initializing a Ceremony-Level-2 or Level-3 project. A Level 2 project has
no separate `VERIFY.md` and `REVIEW.md`: read those names below as the
verification section of its `PLAN.md`. The rows the orchestrator adds there to
record a demonstration need no approval.

1. **`pm-orchestrator` (`TIER_CORE_SYSTEMS`, read-only on target source tree)**:
   - Owns task decomposition, worktree lifecycle, `scripts/pm_ctl.py` state
     transitions, verification execution, review dispatch, serialized rebasing /
     integration checks, and `HANDOFF.md` updates.
   - Never edits production source files or records a review verdict.
   - Holds the only write access to the PM ledger and to the integration
     repository; workers hand over full commit IDs, never branch names.
   - Dispatches a task only when its check has been shown to work in the way
     that fits its kind, and records what each implementer and reviewer is
     given in a dispatch note: the task, its check, the harness revision, and
     any earlier findings and evidence.
   - Accepts a candidate only with its full commit ID and the output of the
     worker's own passing run of the harness on a clean tree at that commit.
   - Keeps the output of each official verification in a new private file,
     classifies every failed official verification in the outcome register,
     and logs a pre-existing problem that a reviewer reports.
2. **`systems-architect` (`TIER_CORE_SYSTEMS`, write-scoped to ADRs, M0 skeletons, `VERIFY.md`, `REVIEW.md` & the verification harness)**:
   - Authors `ADR-*.md` and lands the single Milestone 0 skeleton commit pinning
     trait signatures, workspace manifests, and lint/ratchet tables before
     parallel workstreams fan out.
   - Maintains `VERIFY.md`, `REVIEW.md`, and the verification harness. Their
     owner is the human at Ceremony Level 3 and this role at Level 2. A change
     to any of them, or to a check file in a candidate's tree, takes effect
     only when the owner approves it, and a second approver whenever the
     owner wrote the change.
3. **`workstream-implementer` (`TIER_CORE_SYSTEMS` or `TIER_BOUNDED_IMPL`, write-scoped to assigned worktree)**:
   - Implements one task claimed for it by the orchestrator, runs local lints
     and the harness named in `VERIFY.md` on a clean tree at the commit it
     hands over, and returns the full candidate commit ID + the output of
     that run.
   - Does not weaken, skip, or pad a check, does not change or remove a check
     file without its owner's approval, and reports a check that gives
     different results on the same commit.
4. **`mechanical-worker` (`TIER_MECHANICAL`, write-scoped to assigned worktree or `pm/ledger/` notes, never `pm/state/`)**:
   - Executes deterministic table transcription, formatting/lint cleanup, log
     extraction, and artifact transfers without changing public interfaces or
     `unsafe` invariants.
5. **`cross-family-reviewer` (`TIER_BOUNDED_IMPL` or `TIER_CORE_SYSTEMS` from a distinct `reviewer_family`, read-only)**:
   - Reviews exact `candidate_sha` diffs for correctness, spec fidelity, and
     test adequacy, against `REVIEW.md`, its diff-triggered checks that match
     the diff, and the task's acceptance-map row (for a setup task, its
     approved setup check).
   - Says of each problem whether the change introduced it; labels each
     finding must fix, minor, or pre-existing and states its severity; gives
     file and line, and says why a finding blocks; starts the summary with
     the number of findings; asks the orchestrator to log a pre-existing
     problem.
6. **`drift-auditor` (`TIER_DRIFT_AUDIT`, read-only)**:
   - Audits cumulative branch diffs through `covered_through_merge_seq` against
     `PLAN.md` and `ADR-*.md` every `N` merges and at milestone checkpoints.
7. **`adversarial-reviewer` (`TIER_ADVERSARIAL_SEC` + `TIER_MECHANICAL_SEC`, read-only on production code)**:
   - Performs offensive boundary analysis, static/binary scans, and PoC
     regression authoring.
