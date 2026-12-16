# Engineering Guide: Planning, Scoping & Budgeting Autonomous Multi-Agent Projects

This guide explains the engineering principles behind `agentic-project-planning`
for humans leading complex, security-critical software efforts with autonomous
coding and review agents.

---

## 1. Why Upfront Agentic Plans Break — and How to Fix Them

| Common Failure Mode | Root Cause | Structural Remedy |
|---|---|---|
| **Imaginary Upstream Seams** | Planner assumes Component A works on Platform B without checking trait bounds | **Phase 1 Source Audit + Phase 6 Realism Gate** verify exact trait/provider matrices against pinned source before coding |
| **Parallel Merge Gridlock** | Five parallel agents all edit root workspace manifests and global lint ratchets | **Single-Commit Skeleton Pinning**: Architect lands all empty module stubs, manifest entries, and ratchet prefixes in M0 before fan-out |
| **Runaway Credit Burn** | Using uncached or legacy models, or using frontier reasoning models to scrape logs and fix formatting | **Empirical Telemetry Calibration + 7-Tier Routing** (`TIER_MECHANICAL` handles high-turn chores at ~2.5%-10% per-call cost) |
| **Silent Architectural Drift** | Fast implementation models add unrequested abstractions, subtle edge-case shortcuts, or dead code over 15+ PRs | **Database-Checked Drift Gate**: Every `N` (e.g., 3) implementation merges, an auditor from a different model and family reviews cumulative branch diffs against `PLAN.md` and `ADR-*.md`; a failed audit blocks further implementation merges until remediation lands and a newer audit passes |
| **Infinite Retry Loops** | Worker fails a broken test command 10 times in a row, burning budget and polluting worktrees | **3-Strike Circuit Breaker** + **M0 Baseline Verification** (verify unmodified upstream builds first; escalate after 3 failed attempts) |
| **Impossible Security Claims** | Treating a standard non-confidential VMM/container host as an untrusted memory adversary | **Per-Backend Threat Model (`ADR-000`)** explicitly stating which properties hold on dev backends vs. production TEE/hypervisor backends |

---

## 2. Telemetry-Driven Model Efficiency & Efficacy

### 2.1 Why Token Rate Cards Mislead (Disjoint Bucket Formula)
Public or internal rate cards quote prices per million input and output tokens.
In real agentic engineering, however, a single task spans 15 to 60 tool-use
turns where gross input $I$ splits into three **disjoint** buckets — fresh
uncached input $(1 - c - w)I$, cache writes $wI$, and cache reads $cI$ — plus
output tokens $O$:

$$\text{Effective Call Cost} = (1 - c - w) \cdot I \cdot P_{\text{in}} + w \cdot I \cdot P_{\text{write}} + c \cdot I \cdot P_{\text{cache}} + O \cdot P_{\text{out}}$$

Where $P_{\text{in}}, P_{\text{write}}, P_{\text{cache}}, P_{\text{out}}$ are
full prices per million tokens (with $I$ and $O$ expressed in millions of tokens,
and $0 \le c + w \le 1$).
Always treat actual server-billed credits as authoritative; the formula above
explains *why* two critical effects appear in `scripts/calibrate-usage-telemetry.py`:

1. **Prompt-Cache Crossover**: A frontier systems model with $P_{\text{in}} = 100$,
   $P_{\text{write}} = 125$, $P_{\text{cache}} = 10$, $P_{\text{out}} = 500$,
   $c = 0.95$, and $w = 0.03$ costs **3.65 credits/call** at
   $I = 200\text{K}, O = 1.2\text{K}$ — nearly $3\times$ cheaper than the
   **10.26 credits/call** of a nominally cheaper mid-tier model
   ($P_{\text{in}} = 60, P_{\text{write}} = 60, P_{\text{cache}} = 30, P_{\text{out}} = 300$)
   achieving $c = 0.35, w = 0.05$.
2. **Run-Length Stratification & Expected-Value Means**: Short 1-5 call
   subagents pay heavy cache-write warmup ($w$), 10-40 call task loops hit peak
   cache efficiency, and 150+ call runs accumulate heavy context tails. Budget
   milestone sums from empirical **`run_credits_mean`** (reporting
   `run_credits_p50` / `run_credits_p90` for spread) so right-skewed run tails
   are never systematically under-budgeted.

### 2.2 Measuring Efficacy Alongside Efficiency (`v_model_efficacy`)

Low cost per call is worthless if a model takes four retries or leaks subtle
bugs. Measure efficacy directly in `templates/pm-schema.sql` (`v_model_efficacy`):

1. **Credits per Independently Accepted Task** (`SUM(credits_used) / merged_tasks`
   within matched task tiers, including failed attempts and review rework).
2. **First-Pass Merge Yield** (`first_pass_merges / total_tasks`) and
   **3-Strike Escalation Rate**.
3. **Mechanical Offload Bound**: Offloading a fraction $s$ of project calls to a
   mechanical tier with cost ratio $r = C_{\text{mech}} / C_{\text{core}}$
   reduces call spend by at most $s \cdot (1 - r)$ (e.g., $s = 0.25, r = 0.05 \implies \approx 23.8\%$
   savings on matched calls; typically **15%-25%** net savings once run-length
   differences are accounted for). Use `TIER_MECHANICAL` strictly on
   deterministic chores where acceptance gates verify output mechanically.

---

## 3. Scoping for Rapid Concrete Value (MVP + Opens Discipline)

Complex systems ports and greenfield runtimes face unknown hardware quirks,
toolchain bugs, and upstream gaps. Rather than pretending Milestone 0 can
foresee every Milestone 3 detail:

- **Milestone 0 (Bootstrap & Heartbeat)**: Verify unmodified upstream baseline,
  install toolchains, run a minimal hardware/emulator capability probe, pin
  shared skeletons/ADRs, and prove a minimal end-to-end "heartbeat" through the
  autonomous PM pipeline.
- **Milestone 1 (Initial MVP Release)**: Deliver the narrowest complete vertical
  slice that runs real workloads through the target architecture and passes the
  first adversarial security gate. Cut optional compatibility layers (e.g.,
  dynamic linking, secondary shims, multi-core scaling) cleanly into M2/M3.
- **Explicit Opens Register**: Log every deferred unknown with a concrete
  closure experiment. Closing an Open via a 20-minute spike in M0/M1 beats
  debating it abstractly during initial planning.

---

## 4. Resilience, Crash Recovery & Human Handoffs

Autonomous runs span hours or days across power blips, network drops, and human
context switches:

- **Idempotent Step Journaling**: Checkpoint expensive workflow stages by
  versioned keys so resuming an interrupted run replays completed work instead
  of re-billing it. Also check session event logs before re-running interrupted
  review subagents after a crash or power loss.
- **Self-Relocating Paths**: Resolve repository roots dynamically (`git rev-parse`,
  `Path(__file__).resolve()`, `import.meta.url`) rather than hardcoding
  absolute paths that break when directories move or sync to remote VMs.
- **Restartable `HANDOFF.md`**: Every milestone or session boundary updates a
  single root `HANDOFF.md` with: (1) current phase & verified commit SHAs,
  (2) active blockers, (3) what the human needs to review and *why*, and
  (4) one exact copy-pasteable next command.
