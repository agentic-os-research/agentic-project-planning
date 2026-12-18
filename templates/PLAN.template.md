# Project & Implementation Plan: `<PROJECT_NAME>`

- **Relative Workspace Root**: `.`
- **Pinned Upstream Baseline**: `<UPSTREAM_URL_BRANCH_AND_COMMIT_SHA>`
- **Skill Version Adopted**: `<SKILL_FULL_COMMIT_SHA_AND_ANY_TAG_OR_NOTE_OF_LOCAL_CHANGES>` *(the project works to this version until the human approves adopting a newer one; see the skill's `UPGRADING.md`)*
- **Ceremony Level**: `<LEVEL_2_OR_LEVEL_3>` | **Milestone Credit Ceiling**: `<MAX_CREDITS_PER_MILESTONE>`
- **Companion Artifacts**: `pm/ledger/decisions/ADR-000.md` | `pm/ledger/opens.md` | `pm/ledger/outcomes.md` | `HANDOFF.md` | `VERIFY.md` and `REVIEW.md` *(Level 3)*

---

## 1. Problem Statement, Non-Goals & Locked Decisions

`<ONE_PARAGRAPH_PROBLEM_AND_VALUE_STATEMENT>`

- **Explicit Non-Goals**: `<ITEMS_CUT_OR_DEFERRED_OUT_OF_SCOPE>`

1. **`DEC-001` — Upstream Baseline & Scope Footprint**: `<CHOICE_AND_RATIONALE>`
2. **`DEC-002` — Core Architecture & Interface Boundary**: `<CHOICE_AND_RATIONALE>`
3. **`DEC-003` — Initial MVP Slice vs. Deferred Features**: `<CHOICE_AND_RATIONALE>`
4. **`DEC-004` — Definition of Done, Verification & Offload Strategy**: `<CHOICE_AND_RATIONALE>`
5. **`DEC-005` — Model-Tier Bindings, Family Diversity & Spend Caps**: `<CHOICE_AND_RATIONALE>`

---

## 2. Capability-Tier Model Routing Matrix

> **Independence Rule**: `CROSS_FAMILY_DIFF` review of any task must execute on a model with a distinct `reviewer_family` (and distinct `reviewer_model`) from `assigned_family`.

| Tier Role | Bound Model ID | Family ID | Settings | Assigned Scope & Guardrails |
|---|---|---|---|---|
| **`TIER_PLAN_REVIEW`** | `<MODEL_ID>` | `<FAM_C>` | `<SETTINGS>` | Bounded milestone planning & 3rd-family checkpoint reviews |
| **`TIER_CORE_SYSTEMS`** | `<MODEL_ID>` | `<FAM_A>` | `<SETTINGS>` | PM orchestration, ADRs, core security/memory/concurrency invariants |
| **`TIER_BOUNDED_IMPL`** | `<MODEL_ID>` | `<FAM_B>` | `<SETTINGS>` | Parallel module implementation & cross-family diff review of `<FAM_A>` |
| **`TIER_DRIFT_AUDIT`** | `<MODEL_ID>` | `<FAM_A>` | `<SETTINGS>` | Cumulative branch audit every `3` bounded/mechanical merges + milestone gates |
| **`TIER_MECHANICAL`** | `<MODEL_ID>` | `<FAM_B>` | `<SETTINGS>` | Spec tables, lint/format sweeps, log triage, artifact sync, bookkeeping |
| **`TIER_ADVERSARIAL_SEC`** | `<MODEL_ID>` | `<FAM_S>` | `<SETTINGS>` | Threat modeling, trust-boundary falsification, exploit PoC regression tests |
| **`TIER_MECHANICAL_SEC`** | `<MODEL_ID>` | `<FAM_S>` | `<SETTINGS>` | Static analyzers, binary/symbol sweeps, fuzz crash deduplication |
| **Excluded Outliers** | `<BANNED_IDS>` | — | — | Blocked in pre-tool hooks due to low first-pass yield or cost outliers |

---

## 3. Parallel Workstreams & Serialized Integration Protocol

> **Shared-File Rule**: All workspace manifests and global lint/ratchet tables are pinned in one Milestone 0 skeleton commit before `WS1..WSN` fan out in isolated git worktrees. Integration merges serialize onto the target branch: rebase candidate onto latest target HEAD, re-run `verification_cmd`, and obtain a fresh `CROSS_FAMILY_DIFF` approval on the new rebased `commit_sha` before merging.

| Stream | Scope | Exclusively Owned Paths | Primary Tier |
|---|---|---|---|
| **WS1** | Toolchains, Harnesses & Offload Runners *(not the verification harness, which the architect role maintains outside worker trees)* | `<PATHS>` | `TIER_BOUNDED_IMPL` + `TIER_MECHANICAL` |
| **WS2** | Core Runtime / Platform Invariants | `<PATHS>` | `TIER_CORE_SYSTEMS` |
| **WS3** | Shared Types & Protocol / ABI Layer | `<PATHS>` | `TIER_CORE_SYSTEMS` / `TIER_BOUNDED_IMPL` |
| **WS4** | Application / Feature Modules | `<PATHS>` | `TIER_BOUNDED_IMPL` |
| **WS5** | Conformance, Fuzzing & Security Gates | `<PATHS>` | `TIER_ADVERSARIAL_SEC` + `TIER_MECHANICAL_SEC` |

---

## 4. Verification Strategy & Acceptance Map

> **Verification Rule**: A task is dispatched only when its check has been shown to work in the way that fits its kind, and a candidate is accepted only with its full commit ID and the output of the worker's own passing run on a clean tree at that commit. These are orchestrator procedures; the ledger does not enforce them.

| Acceptance ID & Capability (User's View) | Milestone | How It Is Exercised | Expected Result | Compared Against | Checks |
|---|---|---|---|---|---|
| **`ACC-001` — `<CAPABILITY>`** | `<MILESTONE>` | `<END_TO_END_STEPS>` | `<EXPECTED_RESULT>` | `<EXISTING_SYSTEM_STATEMENT_THAT_MUST_HOLD_OR_EXPECTED_OUTPUT>` | `<CHECK_IDS>` |

**Checks Shown to Work** *(the orchestrator adds a row before it dispatches the first task that relies on a check, and a new row when a later harness revision changes what the check does; setup checks such as the baseline have rows too; adding a row needs no approval)*

| Check ID | Kind | Harness Revision | Shown Failing On | Shown Passing On | Times Run & Duration | Date & Evidence |
|---|---|---|---|---|---|---|
| `<CHECK_ID>` | `<BASELINE_OR_NEW_BEHAVIOUR>` | `<FULL_COMMIT_SHA>` | `<KNOWN_FAULT_OR_TREE_WHERE_THE_BEHAVIOUR_IS_MISSING>` | `<PINNED_UPSTREAM_OR_SOMETHING_WITH_THE_BEHAVIOUR_OR_CANDIDATE_PENDING>` | `<N_AND_SECONDS>` | `<DATE_AND_PATH>` |

The rest of this section is for Ceremony Level 2. A Level 3 project records it in `VERIFY.md` and `REVIEW.md` instead and deletes it here, so that each fact is written once.

- **End-to-End Path**: `<HOW_THE_REAL_SYSTEM_IS_BOOTED_DRIVEN_AND_INSPECTED>`
- **Harness Location**: `<CONTROL_PLANE_DIR_OR_HARNESS_REPO>` *(outside the trees workers change; its runner, grading rules, and reference data all come from the approved revision, which is recorded in `HANDOFF.md`)*
- **Check Owner & Approver of Check Changes**: `systems-architect` *(a second approver when the owner wrote the change, for the harness, these notes, and check files in the candidate's tree alike)*
- **Evidence**: `pm/state/evidence/` *(private, untracked, and not writable by workers)* | kept until `<MILESTONE_EXIT_PLUS_PERIOD>` | limit `<BYTES_PER_RUN_AND_IN_TOTAL>`

| Check Tier | Command | Time Budget | Where It Runs | What It Shows | What It Cannot Catch |
|---|---|---:|---|---|---|
| **Inner loop** | `<COMMAND>` | `<SECONDS>` | Worker's worktree | `<SHOWS>` | `<CANNOT_CATCH>` |
| **Task verification** | `<COMMAND>` | `<MINUTES>` | `<ORCHESTRATOR_HOST_AND_ANY_SANDBOX>`, in a fresh export of the commit | `<SHOWS>` | `<CANNOT_CATCH>` |
| **Milestone exit gate** | `<COMMAND>` | `<HOURS>` | `<SCRATCH_OR_TARGET_HOST>` | `<SHOWS>` | `<CANNOT_CATCH>` |

**Review Notes**: `<WHAT_FAILURE_LOOKS_LIKE_HERE_AND_WHAT_EVERY_REVIEW_CHECKS>`. A reviewer says of each problem whether the change under review introduced it, states its severity (`P0` or `P1` for a problem that blocks, and a lower level otherwise), and gives file and line. A problem the change introduced is a must fix, recorded as `CHANGES_REQUIRED`, when the change is unsafe to accept with it, and is minor, recorded as `PASS_WITH_MINOR_NOTES`, otherwise. A pre-existing problem is logged separately, and blocks only when the change is unsafe to accept with it; the ledger then still counts a review failure against the task. A setup task is reviewed against its approved setup check instead of an acceptance-map row. A proposed rubric item is added here once the human approves it.

---

## 5. Major Milestones, Derivation & Calibrated Credit Budget

| Milestone & Exit Gate | Est. Tasks | Est. Runs / Calls | Active Time | Base Credits | Buffered (+25%) | Actual Credits |
|---|---:|---:|---:|---:|---:|---:|
| **M0: Baseline, Pilot Cohort, Skeletons & Heartbeat** *(re-anchors run costs)* | `<N>` | `<R / C>` | `<HRS>` | `<BASE>` | `<BUF>` | `0` |
| **M1 (INITIAL MVP RELEASE)** *(end-to-end vertical slice + Security Gate 1)* | `<N>` | `<R / C>` | `<HRS>` | `<BASE>` | `<BUF>` | `0` |
| **Subtotal Through Initial MVP (`M0 + M1`)** | **`<N>`** | **`<R / C>`** | **`<HRS>`** | **`<BASE>`** | **`<BUF>`** | **`0`** |
| **M2: Secondary Workloads & Dynamic Features** | `<N>` | `<R / C>` | `<HRS>` | `<BASE>` | `<BUF>` | `0` |
| **M3: Hardening, Scaling & Benchmarks** | `<N>` | `<R / C>` | `<HRS>` | `<BASE>` | `<BUF>` | `0` |
| **Project Total** | **`<N>`** | **`<R / C>`** | **`<HRS>`** | **`<BASE>`** | **`<BUF>`** | **`0`** |

> **Human Checkpoint Rule**: Advancing from `M(k)` to `M(k+1)` requires closing or explicitly deferring `M(k)` opens, marking `M(k)` `COMPLETED`, and then recording a `CONTINUE` decision in `checkpoints` (a `RESCOPE`, `PAUSE`, or `KILL` decision keeps `M(k+1)` closed). Approvals recorded before or during the milestone do not count.

> **Exit Gate Rule**: Each milestone's exit gate names the acceptance-map rows (`ACC-*`) it requires.

---

## 6. Active Technical Opens Register

| Open ID & Plain-Language Title | Why It Matters | Target Checkpoint & Empirical Closure Experiment |
|---|---|---|
| **`OPEN-001` — `<PLAIN_TITLE>`** | `<IMPACT>` | Close in `<MILESTONE>` via `<EXPERIMENT>` |
