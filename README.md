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
  Checks cycle-free task dependencies, lease generations, and that the merged
  commit is the verified one, identified by its full commit ID (never a branch
  name). `verify --require-git` runs the task's check in a fresh export of that
  commit. A merge needs a passing diff review from a model and family that never
  authored the task, and any rejection of the current attempt blocks it. Three
  failures lock a task as `ESCALATED` until a resolution is recorded. A failed
  drift audit blocks every other merge until bounded remediation lands and a
  newer audit passes. The next milestone opens only on a
  `CONTINUE` decision recorded after the previous one is `COMPLETED`.
- **Verification Guidance (`templates/VERIFY.template.md`, `templates/REVIEW.template.md`, `templates/OUTCOMES.template.md`)**:
  An acceptance map from what the project must do to the check that shows it,
  a harness kept out of reach of the changes it judges, a demonstration that
  each check can fail, kept output for every verification run, and a register
  of what got past the checks. These are procedures for the orchestrator and
  the human; the controller does not enforce them.
- **Deterministic Identifier Redactor (`scripts/redact_identifiers.py`)**:
  Replaces confidential or non-public model/environment identifiers with stable
  `Unlisted-1..N` aliases in staged text exports, then refuses to write if the
  scrub pattern still matches the text, a normalized or unescaped form of it,
  JSON values, or base64 and hexadecimal payloads. It rejects what it cannot
  inspect: Git metadata, symlinks, special or oversized files, binary content,
  invisible characters, and unreadable encodings. Encoding detection is
  heuristic; see the limitations below.

## Repository Map

- [SKILL.md](SKILL.md) — Drop-in 8-phase workflow skill (Ceremony Sizing ->
  Source Discovery -> Human Scoping -> Telemetry Calibration -> Offload Split ->
  PM Scaffolding -> Pre-M0 Review Gate -> Execution & Checkpoint Steering).
- [.github/skills/repo-security-review/SKILL.md](.github/skills/repo-security-review/SKILL.md)
  — Reusable final repository security review, remediation, policy, and
  publication-gate workflow.
- [GUIDE.md](GUIDE.md) — Engineering handbook covering prompt-cache crossover
  math, run-length stratification, efficacy vs. efficiency metrics, merge
  protocols, and verification engineering with the commands it uses.
- [UPGRADING.md](UPGRADING.md) — Adopting a newer version of the skill in an
  existing project, pinning an installed checkout, and migrating a ledger.
- [SECURITY.md](SECURITY.md) — Supported versions, private reporting, and the
  non-production threat model.
- [CONTRIBUTING.md](CONTRIBUTING.md) — Contribution workflow, validation,
  licensing, and AI-assistance disclosure.
- `scripts/calibrate-usage-telemetry.py` — Usage telemetry analyzer &
  plan-bound budget calculator.
- `scripts/pm_ctl.py` — Reference SQLite state & JSONL audit-log controller.
- `scripts/redact_identifiers.py` — Atomic `Unlisted-1..N` export redactor.
- `templates/` — Reusable control-plane artifacts:
  - [templates/PLAN.template.md](templates/PLAN.template.md)
  - [templates/ADR-000.template.md](templates/ADR-000.template.md)
  - [templates/HANDOFF.template.md](templates/HANDOFF.template.md)
  - [templates/VERIFY.template.md](templates/VERIFY.template.md)
  - [templates/REVIEW.template.md](templates/REVIEW.template.md)
  - [templates/OUTCOMES.template.md](templates/OUTCOMES.template.md)
  - [templates/roles/ROLES.template.md](templates/roles/ROLES.template.md)
  - `templates/pm-schema.sql` & `templates/plan-spec.example.json`
- `tests/test_smoke.py` — Automated verification of telemetry math, CSV/JSONL
  edge cases, SQLite triggers, and redaction gates.

## Quickstart & Worked Example

Requires Python 3.11 or later and Git 2.32 or later.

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

`python3 scripts/pm_ctl.py --db ~/.local/state/demo-pm/pm.sqlite init`

Keep the ledger in a directory only you can write. `pm_ctl.py` creates it with
owner-only permissions and refuses shared locations such as `/tmp`, an existing
file, or a ledger whose schema differs from `templates/pm-schema.sql`. To carry
an older ledger forward, run
`python3 scripts/pm_ctl.py --db <new-ledger> migrate --from <old-ledger>`; the
old file is only read.

Install into your agent platform's skill directory (`<SKILLS_DIR>`):

`ln -s /path/to/agentic-project-planning <SKILLS_DIR>/agentic-project-planning`

The linked checkout is live: every agent session reads `SKILL.md` and runs
`scripts/` from it. Switching its branch or editing it changes the skill for
every project at once, so change the skill in a separate worktree. A project
set up with an earlier version keeps working to its own documents until its
human approves an upgrade; see [UPGRADING.md](UPGRADING.md).

## Maturity, Scope & Limitations

- **Maturity**: Extracted during the scoping, architecture-review, and control-plane
  initialization phase of a security-critical systems porting project; budget
  accuracy should always be re-anchored against Milestone 0 actuals.
- **When NOT to Use Full Ceremony**: Single-PR features, 1-3 file bugfixes, or
  1-day spikes should stop at Ceremony Level 1 in [SKILL.md](SKILL.md); full
  worktree + SQLite governance pays off only on multi-milestone, multi-stream
  efforts.
- **Cooperative Tripwires vs. Sandbox Security**: SQLite triggers in
  `pm-schema.sql` catch orchestration mistakes when the PM holds the DB handle.
  They are not a security boundary: any process that can write the ledger file
  can bypass them, `decided_by` and reviewer labels are attestations the
  database cannot authenticate, and `verification_cmd` runs with the
  orchestrator's privileges. Isolating untrusted code or PoCs requires OS/VM
  sandboxes on separate scratch hosts.
- **Verification Guidance Is Procedural**: The acceptance map, the harness
  kept outside worker trees, the demonstration that a check can fail, the kept
  output, the classification of failed verifications, and the outcome register
  are procedures in [SKILL.md](SKILL.md) and the templates. `pm_ctl.py` records
  a verification for a commit and the mode it was obtained in; a record-only
  verification ran nothing here. It does not check that the check could fail,
  where the files it ran came from, that its output was kept, or that a
  failure was classified before a retry. The guidance has been exercised on
  disposable trial projects and not yet on a real one.
- **Git Integration Limits**: `verify --require-git` reads a candidate through
  a private Git directory of its own, so the candidate repository's
  configuration and hooks are never consulted. Moving the target branch
  (`merge`) has to run Git in the integration repository itself. `pm_ctl.py`
  refuses any integration repository whose effective configuration defines a
  `hook.*` key and switches off other known routes by which Git configuration
  can run a program, including hooks in files, filesystem monitors, signature
  verifiers, and transports used to fetch missing objects. Git has no switch
  that ignores repository configuration entirely, and a worker that can write
  the integration Git directory can race the configuration check or move refs
  directly. Treat this as defence in depth: use a separate bare integration
  repository that only the orchestrator can write, does not share a Git
  directory with worker worktrees, and receives candidates through a
  hash-checked fetch. `verify --in-place` and verification without
  `--require-git` do not bind the check to committed bytes; the mode used is
  stored with the task.
- **Redactor Limits**: The redactor finds identifiers in plain, escaped,
  normalized, JSON, base64, and hexadecimal forms. It cannot recognise every
  encoding (encryption, compression, custom alphabets), so a clean result means
  no known form was found. Run it on a private copy that nothing else writes
  to, and pass confidential values in owner-only files (`--scrub-regex-file`,
  `--map-file`, both `chmod 600`) rather than on the command line.
- **License**: Copyright (C) 2026 James Morris. Licensed under the
  [GNU General Public License, version 3 only](LICENSE) (`GPL-3.0-only`).
  Commits up to and including `8685bdd` were released under the MIT License.

## How This Was Made

Written with AI assistance in GitHub Copilot CLI, primarily claude-opus-5.5,
with independent AI reviews by claude-fable-5.2 and gpt-6.2-astra and an
AI-assisted security review before release. Human review of the original
workflow and schema: James Morris has reviewed it.

Schema version 2 and the hardened controller, redactor, and calibrator respond
to a Rhyolite multi-model static security scan of commit `150d8f3` run on
2026-12-15 (scans by Unlisted-1, Unlisted-2, and gemini-4-neon; consolidation
by Unlisted-1, which took over after the provider refused the planned
consolidator, claude-fable-5.2; 17 findings). The Rhyolite remediation was
written by claude-fable-5.2 in GitHub Copilot CLI and reviewed by gemini-4-neon
over five rounds; the last round reported no remaining defects. A final
claude-opus-5.5 security review found the repository-configured hook bypass
fixed here; Unlisted-1 implemented the guard, regression coverage, and release
policies in GitHub Copilot CLI. James Morris reviewed the remediation branch
and approved it for push on 2026-12-15.

The reusable `repo-security-review` skill was extracted from that release
workflow by Unlisted-1 in GitHub Copilot CLI and reviewed by claude-opus-5.5,
which found no issues. Human review of the extracted skill: pending.

On 2026-12-16, claude-opus-5.5 in GitHub Copilot CLI corrected the
consolidation credit above, which previously named claude-fable-5.2, after
checking the scan's run records.

The verification guidance (the verification conditions in `SKILL.md`, section
5 of `GUIDE.md`, `UPGRADING.md`, and the `VERIFY`, `REVIEW`, and `OUTCOMES`
templates) applies lessons from
https://claude.dev/blog/how-the-claude-code-team-thinks-about-verification/
to this workflow. claude-fable-5.2 wrote it in GitHub Copilot CLI on
2026-12-17, from a plan that gpt-6.3-astra reviewed over four rounds. The same
reviewer then reviewed the text itself over four rounds. The first three
reported 17, 18, and 9 findings, each addressed in the next revision. The
fourth confirmed those closed, reported two minor issues (one in the wording,
one in a disposable trial driver), and judged the text ready for the owner to
review once they were corrected, which they were. Two fresh agent sessions
(models not recorded) each followed an earlier revision of the text to
scaffold a trial project, one at Ceremony Level 3 and one at Level 2. They
played every role and assumed every approval themselves, so they did not
exercise independent review, the harness review, or the Phase 6 gates. Their
findings about this change informed the revision; the gaps they found in the
released workflow are left for a later change. The verification and adoption
commands were run against disposable projects built with the released
controller and schema, and the ledger-identification commands against ledgers
built from earlier commits. That tests the commands, not the workflow as a
whole, and the guidance has not been used on a real project. Human review:
James Morris approved the plan's direction and scope; his review of this text
is pending.
