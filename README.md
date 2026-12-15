# Agentic Project Planning, Scoping & Telemetry-Driven Model Budgeting

Turn pinned source code and your own local model-usage history into a
right-sized, costed **Initial MVP** and **autonomous multi-agent Project
Manager (PM) control plane** — with explicit human checkpoints, cross-family
review gates, and drift circuit breakers.

## Why This Exists

Multi-agent plans for complex systems and security-sensitive software fail in
five repeatable places:

1. **Unverified Seams**: Agents plan against assumed APIs instead of pinned
   upstream source, discovering missing trait/interface bounds mid-milestone.
2. **Shared-File Gridlock**: Parallel workers simultaneously mutate workspace
   manifests and global lint/ratchet tables.
3. **Sticker-Price Budget Errors**: Teams estimate cost from per-million-token
   rate cards that ignore prompt caching, or burn frontier-model calls on
   formatting, spec tables, and log scraping.
4. **Silent Cumulative Drift**: Fast coding models land 15+ small diffs that
   individually compile yet collectively introduce scope creep or dead
   abstractions.
5. **Unbounded Retries & Self-Approval**: Orchestrators retry broken commands
   in a loop or mark tasks complete without independent verification.

## Core Capabilities

- **Empirical Telemetry Calibrator (`scripts/calibrate-usage-telemetry.py`)**:
  Ingests CSV, JSONL, or configurable SQLite call logs (`--table`, `--col-*`),
  normalizes inclusive vs. exclusive prompt-cache token accounting, computes
  **run-level cost distributions (`p50`/`p90` credits/run and run-length
  strata)** alongside call-weighted per-call rates, supports `--anonymize`
  (`Model-1..N`), and projects milestone budgets from an explicit
  `--plan-spec` JSON file.
- **Model-Neutral 7-Tier Routing & Efficacy Tracking**: Maps whatever models
  you have into functional tiers (`TIER_PLAN_REVIEW`, `TIER_CORE_SYSTEMS`,
  `TIER_BOUNDED_IMPL`, `TIER_DRIFT_AUDIT`, `TIER_MECHANICAL`,
  `TIER_ADVERSARIAL_SEC`, `TIER_MECHANICAL_SEC`) and tracks **credits per
  independently accepted task** and **first-pass merge yield** (`v_model_efficacy`).
- **Reference Governance Schema & CLI (`templates/pm-schema.sql`, `scripts/pm_ctl.py`)**:
  Enforces cycle-free task dependencies, lease generations, matching
  `verified_sha == commit_sha`, distinct-family diff review before `MERGED`,
  automatic 3-strike `ESCALATED` tripwires, monotonic `merge_seq` drift-audit
  watermarks (with a `remediates_review_id` deadlock escape), and human
  milestone `CONTINUE | RESCOPE | PAUSE | KILL` gates.
- **Deterministic Identifier Redactor (`scripts/redact_identifiers.py`)**:
  Replaces confidential or non-public model/environment identifiers with stable
  `Unlisted-1..N` aliases in staged text exports. It rejects Git metadata,
  symlinks, binary/opaque content, and unsupported encodings; validates JSON
  detected from content; and scans embedded base64 text for leftovers.

## Repository Map

- [SKILL.md](SKILL.md) — Drop-in 8-phase workflow skill (Ceremony Sizing ->
  Source Discovery -> Human Scoping -> Telemetry Calibration -> Offload Split ->
  PM Scaffolding -> Pre-M0 Review Gate -> Execution & Checkpoint Steering).
- [GUIDE.md](GUIDE.md) — Engineering handbook covering prompt-cache crossover
  math, run-length stratification, efficacy vs. efficiency metrics, and merge
  protocols.
- `scripts/calibrate-usage-telemetry.py` — Usage telemetry analyzer &
  plan-bound budget calculator.
- `scripts/pm_ctl.py` — Reference SQLite state & JSONL audit-log controller.
- `scripts/redact_identifiers.py` — Atomic `Unlisted-1..N` export redactor.
- `templates/` — Reusable control-plane artifacts:
  - [templates/PLAN.template.md](templates/PLAN.template.md)
  - [templates/ADR-000.template.md](templates/ADR-000.template.md)
  - [templates/HANDOFF.template.md](templates/HANDOFF.template.md)
  - [templates/roles/ROLES.template.md](templates/roles/ROLES.template.md)
  - `templates/pm-schema.sql` & `templates/plan-spec.example.json`
- `tests/test_smoke.py` — Automated verification of telemetry math, CSV/JSONL
  edge cases, SQLite triggers, and redaction gates.

## Quickstart & Worked Example

### 1. Run the Smoke Suite

`python3 -m unittest discover -s tests -v`

### 2. Inspect Prompt-Cache Crossover & Plan-Bound Milestone Projection

`python3 scripts/calibrate-usage-telemetry.py --demo --plan-spec templates/plan-spec.example.json`

Notice in `--demo` output how `synth-high-cache-tier` (sticker 100 credits/1M
fresh input, 10 credits/1M cache-read -> **3.880 credits/call** across mixed
4-to-45 call runs) beats `synth-low-cache-tier` (sticker 60 credits/1M fresh
input, 30 credits/1M cache-read -> **10.287 credits/call**), while
`synth-mechanical-tier` runs deterministic chores at **0.094 credits/call**.

To calibrate your own usage export (CSV, JSONL, or SQLite) with anonymized
model labels:

`python3 scripts/calibrate-usage-telemetry.py --csv my-usage.csv --anonymize`

### 3. Bootstrap & Verify a Local PM Ledger

`python3 scripts/pm_ctl.py --db /tmp/demo-pm.sqlite init --schema templates/pm-schema.sql`

Install into your agent platform's skill directory (`<SKILLS_DIR>`):

`ln -s /path/to/agentic-project-planning <SKILLS_DIR>/agentic-project-planning`

## Maturity, Scope & Limitations

- **Maturity**: Extracted during the scoping, architecture-review, and control-plane
  initialization phase of a security-critical systems porting project; budget
  accuracy should always be re-anchored against Milestone 0 actuals.
- **When NOT to Use Full Ceremony**: Single-PR features, 1-3 file bugfixes, or
  1-day spikes should stop at Ceremony Level 1 in [SKILL.md](SKILL.md); full
  worktree + SQLite governance pays off only on multi-milestone, multi-stream
  efforts.
- **Cooperative Tripwires vs. Sandbox Security**: SQLite triggers in
  `pm-schema.sql` prevent accidental orchestration bugs when the PM holds the
  DB handle; true isolation against untrusted code or PoCs requires OS/VM
  sandboxes on separate scratch hosts.
- **License**: Copyright (C) 2026 James Morris. Licensed under the
  [GNU General Public License, version 3 only](LICENSE) (`GPL-3.0-only`).
  Commits up to and including `8685bdd` were released under the MIT License.

## How This Was Made

Written with AI assistance in GitHub Copilot CLI, primarily claude-opus-5.5,
with independent AI reviews by claude-fable-5.2 and gpt-6.2-astra and an
AI-assisted security review before release. Human review: James Morris has
reviewed it.
