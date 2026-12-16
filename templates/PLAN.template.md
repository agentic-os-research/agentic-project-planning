# Project & Implementation Plan: `<PROJECT_NAME>`

- **Relative Workspace Root**: `.`
- **Pinned Upstream Baseline**: `<UPSTREAM_URL_BRANCH_AND_COMMIT_SHA>`
- **Ceremony Level**: `<LEVEL_2_OR_LEVEL_3>` | **Milestone Credit Ceiling**: `<MAX_CREDITS_PER_MILESTONE>`
- **Companion Artifacts**: `pm/ledger/decisions/ADR-000.md` | `pm/ledger/opens.md` | `HANDOFF.md`

---

## 1. Problem Statement, Non-Goals & Locked Decisions

`<ONE_PARAGRAPH_PROBLEM_AND_VALUE_STATEMENT>`

- **Explicit Non-Goals**: `<ITEMS_CUT_OR_DEFERRED_OUT_OF_SCOPE>`

1. **`DEC-001` — Upstream Baseline & Scope Footprint**: `<CHOICE_AND_RATIONALE>`
2. **`DEC-002` — Core Architecture & Interface Boundary**: `<CHOICE_AND_RATIONALE>`
3. **`DEC-003` — Initial MVP Slice vs. Deferred Features**: `<CHOICE_AND_RATIONALE>`
4. **`DEC-004` — Validation, Offload & Provenance Strategy**: `<CHOICE_AND_RATIONALE>`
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
| **WS1** | Toolchains, Harnesses & Offload Runners | `<PATHS>` | `TIER_BOUNDED_IMPL` + `TIER_MECHANICAL` |
| **WS2** | Core Runtime / Platform Invariants | `<PATHS>` | `TIER_CORE_SYSTEMS` |
| **WS3** | Shared Types & Protocol / ABI Layer | `<PATHS>` | `TIER_CORE_SYSTEMS` / `TIER_BOUNDED_IMPL` |
| **WS4** | Application / Feature Modules | `<PATHS>` | `TIER_BOUNDED_IMPL` |
| **WS5** | Conformance, Fuzzing & Security Gates | `<PATHS>` | `TIER_ADVERSARIAL_SEC` + `TIER_MECHANICAL_SEC` |

---

## 4. Major Milestones, Derivation & Calibrated Credit Budget

| Milestone & Exit Gate | Est. Tasks | Est. Runs / Calls | Active Time | Base Credits | Buffered (+25%) | Actual Credits |
|---|---:|---:|---:|---:|---:|---:|
| **M0: Baseline, Pilot Cohort, Skeletons & Heartbeat** *(re-anchors run costs)* | `<N>` | `<R / C>` | `<HRS>` | `<BASE>` | `<BUF>` | `0` |
| **M1 (INITIAL MVP RELEASE)** *(end-to-end vertical slice + Security Gate 1)* | `<N>` | `<R / C>` | `<HRS>` | `<BASE>` | `<BUF>` | `0` |
| **Subtotal Through Initial MVP (`M0 + M1`)** | **`<N>`** | **`<R / C>`** | **`<HRS>`** | **`<BASE>`** | **`<BUF>`** | **`0`** |
| **M2: Secondary Workloads & Dynamic Features** | `<N>` | `<R / C>` | `<HRS>` | `<BASE>` | `<BUF>` | `0` |
| **M3: Hardening, Scaling & Benchmarks** | `<N>` | `<R / C>` | `<HRS>` | `<BASE>` | `<BUF>` | `0` |
| **Project Total** | **`<N>`** | **`<R / C>`** | **`<HRS>`** | **`<BASE>`** | **`<BUF>`** | **`0`** |

> **Human Checkpoint Rule**: Advancing from `M(k)` to `M(k+1)` requires closing or explicitly deferring `M(k)` opens, marking `M(k)` `COMPLETED`, and then recording a `CONTINUE` decision in `checkpoints` (a `RESCOPE`, `PAUSE`, or `KILL` decision keeps `M(k+1)` closed). Approvals recorded before or during the milestone do not count.

---

## 5. Active Technical Opens Register

| Open ID & Plain-Language Title | Why It Matters | Target Checkpoint & Empirical Closure Experiment |
|---|---|---|
| **`OPEN-001` — `<PLAIN_TITLE>`** | `<IMPACT>` | Close in `<MILESTONE>` via `<EXPERIMENT>` |
