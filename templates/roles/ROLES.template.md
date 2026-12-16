# Agent Role Profiles (Model-Neutral Templates)

Bind concrete models and read-only vs. read-write tool allowlists per platform
when initializing a Ceremony-Level-2 or Level-3 project:

1. **`pm-orchestrator` (`TIER_CORE_SYSTEMS`, read-only on target source tree)**:
   - Owns task decomposition, worktree lifecycle, `scripts/pm_ctl.py` state
     transitions, verification execution, review dispatch, serialized rebasing /
     integration checks, and `HANDOFF.md` updates.
   - Never edits production source files or records a review verdict.
   - Holds the only write access to the PM ledger and to the integration
     repository; workers hand over full commit IDs, never branch names.
2. **`systems-architect` (`TIER_CORE_SYSTEMS`, write-scoped to ADRs & M0 skeletons)**:
   - Authors `ADR-*.md` and lands the single Milestone 0 skeleton commit pinning
     trait signatures, workspace manifests, and lint/ratchet tables before
     parallel workstreams fan out.
3. **`workstream-implementer` (`TIER_CORE_SYSTEMS` or `TIER_BOUNDED_IMPL`, write-scoped to assigned worktree)**:
   - Implements one task claimed for it by the orchestrator, runs local lints
     and verification, and returns candidate commit SHA + test output.
4. **`mechanical-worker` (`TIER_MECHANICAL`, write-scoped to assigned worktree or `pm/ledger/` notes, never `pm/state/`)**:
   - Executes deterministic table transcription, formatting/lint cleanup, log
     extraction, and artifact transfers without changing public interfaces or
     `unsafe` invariants.
5. **`cross-family-reviewer` (`TIER_BOUNDED_IMPL` or `TIER_CORE_SYSTEMS` from a distinct `reviewer_family`, read-only)**:
   - Reviews exact `candidate_sha` diffs for correctness, spec fidelity, and
     test adequacy.
6. **`drift-auditor` (`TIER_DRIFT_AUDIT`, read-only)**:
   - Audits cumulative branch diffs through `covered_through_merge_seq` against
     `PLAN.md` and `ADR-*.md` every `N` merges and at milestone checkpoints.
7. **`adversarial-reviewer` (`TIER_ADVERSARIAL_SEC` + `TIER_MECHANICAL_SEC`, read-only on production code)**:
   - Performs offensive boundary analysis, static/binary scans, and PoC
     regression authoring.
