# Engineering Guide: Planning, Scoping & Budgeting Autonomous Multi-Agent Projects

This guide explains the engineering principles behind `agentic-project-planning`
for humans leading complex, security-critical software efforts with autonomous
coding and review agents. Section 5.6 also holds the verification commands
that `SKILL.md` and `UPGRADING.md` refer to.

---

## 1. Why Upfront Agentic Plans Break — and How to Fix Them

| Common Failure Mode | Root Cause | Structural Remedy |
|---|---|---|
| **Imaginary Upstream Seams** | Planner assumes Component A works on Platform B without checking trait bounds | **Phase 1 Source Audit + Phase 6 Realism Gate** verify exact trait/provider matrices against pinned source before coding |
| **Parallel Merge Gridlock** | Five parallel agents all edit root workspace manifests and global lint ratchets | **Single-Commit Skeleton Pinning**: Architect lands all empty module stubs, manifest entries, and ratchet prefixes in M0 before fan-out |
| **Runaway Credit Burn** | Using uncached or legacy models, or using frontier reasoning models to scrape logs and fix formatting | **Empirical Telemetry Calibration + 7-Tier Routing** (`TIER_MECHANICAL` handles high-turn chores at ~2.5%-10% per-call cost) |
| **Silent Architectural Drift** | Fast implementation models add unrequested abstractions, subtle edge-case shortcuts, or dead code over 15+ PRs | **Database-Checked Drift Gate**: Every `N` (e.g., 3) implementation merges, an auditor from a different model and family reviews cumulative branch diffs against `PLAN.md` and `ADR-*.md`; a failed audit blocks every other merge until remediation lands and a newer audit passes |
| **Infinite Retry Loops** | Worker fails a broken test command 10 times in a row, burning budget and polluting worktrees | **3-Strike Circuit Breaker** + **M0 Baseline Verification** (verify unmodified upstream builds first; escalate after 3 failed attempts) |
| **Checks That Cannot Fail** | A task's check is `true`, only builds, or is judged by files the task itself edits, so a wrong change passes it | **Verification Harness Bootstrap** (a procedure, not a ledger rule): before its task is dispatched each check is shown to work in the way that fits its kind (a baseline check passes on the pinned upstream and fails on a known fault; a check for new behaviour fails because the behaviour is missing), and its runner, grading rules, and reference data come from a revision the candidate cannot change |
| **Retry Until Green** | A failed verification is rerun, skipped, or padded with sleeps until it passes, and nobody records why it failed | **Failure Classification + Outcome Register** (a procedure, not a ledger rule): a failed official verification stops the task until its cause is recorded as a fault in the candidate, the infrastructure, the check, or the target branch |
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

---

## 5. Verification Engineering

Agents can be given more work only when their output is checked with
evidence. The ledger enforces that an ordinary merge has a verification record
for the exact commit, and a passing review of that commit from a model not
recorded as an author of the task. What the record shows depends on how the
verification was done: one run in an isolated export shows that the task's
check ran against the committed files, and a record-only one ran nothing
here. Neither says whether the check was any good. That part is procedure:
the orchestrator and the human apply it, and `scripts/pm_ctl.py` does not
enforce it.

Scale it by ceremony level. Level 1 names the one command that runs the change
and keeps a reference to its output. Level 2 fills in the verification section
of `PLAN.md` and keeps the outcome register. Level 3 adds separate `VERIFY.md`
and `REVIEW.md` files.

### 5.1 Start From What the Project Must Do

- **Acceptance Map**: For each capability, written from the user's point of
  view, record how it is exercised, the expected result, and what the result
  is compared against. The map is the worker's guide and the reviewer's
  grading rubric.
- **End-to-End Checks First**: A check that boots, drives, and inspects the
  real system is hard to fool and has a definite finish line, and a good one
  names the step that failed. For systems work the path is whatever exercises
  the real system: an emulator boot and a workload, an API harness, the
  hardware.
- **Reference Results**: A check needs something to compare against.
  - *An existing system*: run the old and the new on the same generated or
    sampled inputs, normalise the differences that do not matter, and keep a
    list of approved differences.
  - *A statement that must always hold*: a round trip, an invariant,
    idempotency, or equivalence with a simple reference, tried against
    generated inputs. Generated inputs are chosen without knowing how the
    code was written, so they are less likely to share the blind spots of
    the model that wrote it. The statement itself can still be wrong.
  - *An expected output* for fixed inputs.

### 5.2 What Makes a Check Trustworthy

- **It Can Fail**: A check nobody has seen fail has shown nothing. Before a
  task is dispatched, a baseline check has been seen to pass and to fail on a
  known fault, and a check for new behaviour has been seen to fail because
  the behaviour is missing and for no other reason. Its pass on the candidate
  comes later, as a condition of accepting the candidate. A known fault shows
  that the check is sensitive to that fault, not that no wrong change could
  pass it, so say what each check cannot catch.
- **It Gives the Same Answer Twice**: An inconsistent check teaches a worker
  to rerun instead of fix. Repeat the demonstration wherever the result has to
  be the same every time.
- **It Is Fast Enough to Be Run**: A slow check gets run less often. Seconds
  for the inner loop, minutes for task verification. Merges are serialized, so
  a check that takes hours gates the milestone exit, not every merge.
- **The Change Cannot Replace It**: `verify --require-git` runs the recorded
  command in an export of the candidate commit, so any test file, script, or
  ratchet table in that tree is the candidate's own version. Keep the harness
  outside the trees workers change, read it from an approved revision, and
  give the check files that must live with the code an owner. A candidate's
  diff then cannot replace the runner, the grading rules, or the reference
  data. It can still change a check file in its own tree. That needs the
  owner's approval, and approval does not make the verification independent
  of the change: a check running in the candidate's exported tree sees the
  candidate's version of any in-tree file it reads, and a removed file is
  absent. None of this is a sandbox: code that a check runs has the
  orchestrator's privileges.
- **Its Output Is Kept**: The controller uses only the exit status. The
  wrapper in section 5.6 writes both output streams of each run to a new
  private file. Tracked documents carry a path or a sanitised excerpt. Logs
  can contain secrets.

### 5.3 Conditions, Not Reminders

A line telling a worker to be careful is read once and competes with
everything else in its context. A condition is applied every time: a task is
dispatched when its check has been shown to work, and a candidate is accepted
with its commit ID and the output of the worker's own passing run on a clean
tree at that commit. The worker's output is a claim, and the official
verification is what tests the commit. When a check keeps failing for the
same reason, make the fix executable first (a hook, a lint rule, a test) and
reach for a clearer instruction second.

### 5.4 When a Check Fails

- **Classify Before Retrying**: A failed official verification has one of four
  causes: the candidate, the infrastructure, the check or its harness, or a
  problem already on the target branch. Only the first is recorded with
  `pm_ctl.py fail`. The three-strike breaker and first-pass yield measure the
  implementer, and charging them for a broken host or a wrong expected result
  distorts the comparison between models. Rerunning without classifying hides
  both an unreliable check and an intermittent fault in the candidate.
- **Label Pre-Existing Problems**: A reviewer says of each problem whether
  this change introduced it. One that was already there is always logged
  separately, with its severity. Whether it blocks this change is a separate
  question. If the change is unsafe to accept with it, the rejecting verdict
  stands, and the ledger offers one way on: fix the earlier problem, record a
  review failure, and start a new attempt. Name the pre-existing problem in
  the failure's reason. The register and the checkpoint can then tell that
  failure from the author's own. The ledger's strike count and first-pass
  yield cannot, and still include it.
- **A Stuck Task Waits for a Person**: Nothing is let through because it was
  blocked often enough.

### 5.5 Judging the Checks Themselves

- **Outcome Register**: For every problem, record where it was found and,
  separately, which earlier layer it got past. A problem a drift audit finds
  was caught there and also got past the merge gate.
- **At Each Checkpoint**: Count what each layer caught and what got past it,
  set false alarms, infrastructure faults, and check faults apart, and name
  the checks that were slow or inconsistent. With a handful of tasks per
  milestone these figures describe what happened. They do not support
  statistical conclusions.
- **Turn Misses Into Rules Sparingly**: A new review-rubric item needs a
  pattern that got past the checks in at least two different changes and can
  be recognised from a diff. An independent model challenges it and the human
  approves it. Within one review job, tune one reviewer with a written rubric
  and give it the earlier rounds before adding a second reviewer.
- **Prune**: Test suites, verification steps, and instruction files only grow
  unless someone tidies them. Retire a rule or check that mostly misfires,
  with the reason recorded. Do not retire one that guards something required
  only because it has not fired.

### 5.6 Commands

In these commands every filesystem path is absolute and stays inside its
quotation marks. `<SKILL_DIR>` is the directory that holds this guide.

**Export a harness revision, and confirm the export.** The first command
needs a directory that does not exist yet. `<HARNESS_DIR_IN_REPO>` is a path
inside the harness repository, with no leading slash; leave it empty when the
harness is the whole repository. `git archive` leaves out any file that an
`export-ignore` attribute names, so use the export only if both commands
succeed. The second compares the export with the revision file by file:
names, contents, and executable bits. It reports a file that is missing,
extra, or changed, and anything that is not a regular file inside the export
itself, such as a symbolic link to a file or a directory.

`mkdir -m 700 "<HARNESS_EXPORT>" && git -C "<HARNESS_REPO>" archive "<HARNESS_COMMIT>:<HARNESS_DIR_IN_REPO>" | tar -x -C "<HARNESS_EXPORT>"`

`python3 -c "import hashlib,os,subprocess,sys; repo,tree,exp=sys.argv[1:4]; raw=subprocess.run(['git','-C',repo,'ls-tree','-r','-z',tree],check=True,capture_output=True).stdout; want={os.fsdecode(e.split(b'\t',1)[1]):tuple(e.split(b'\t',1)[0].decode().split()) for e in raw.split(b'\0') if e}; root=os.path.realpath(exp); blob=lambda d,o:hashlib.new('sha1' if len(o)==40 else 'sha256',b'blob %d\0'%len(d)+d).hexdigest(); state=lambda p:(lambda f:None if os.path.realpath(f)!=os.path.join(root,p) or not os.path.isfile(f) else ('100755' if os.stat(f).st_mode&0o100 else '100644','blob',blob(open(f,'rb').read(),want[p][2])))(os.path.join(exp,p)); have={os.path.relpath(os.path.join(d,n),exp) for d,ds,fs in os.walk(exp,onerror=lambda e:sys.exit(str(e))) for n in fs+[x for x in ds if os.path.islink(os.path.join(d,x))]}; bad=sorted(p for p in set(want)|have if p not in want or state(p)!=want[p]); [print('DIFFERS:',p) for p in bad]; print(len(want),'files in the revision,',len(bad),'differ'); sys.exit(0 if want and not bad else 1)" "<HARNESS_REPO>" "<HARNESS_COMMIT>:<HARNESS_DIR_IN_REPO>" "<HARNESS_EXPORT>"`

The export is the orchestrator's. Give workers their own readable copy of the
approved revision to run before they hand over, and keep the export, the
ledger, and the evidence out of their reach.

**Run an isolated verification and keep its output.** The wrapper is for
verification that executes in an isolated export. Each run gets a new file in
a private, untracked directory that workers cannot write. Name the file for
the task, its round, attempt, and lease generation, the commit, and a run
number, so that a repeated run gets a new name. Its first line names the
task, the commit, the verification mode, and the harness revision, and its
last line gives the controller's exit status. For a check that does
not use the harness, leave out `PM_HARNESS_DIR` and write `none` for the
revision. Record-only verification runs nothing here, so keep the external
result that its `--evidence` names instead.

`( umask 077; set -C; echo "task=<TASK_ID> commit=<FULL_COMMIT_ID> mode=EXECUTED_ISOLATED harness=<HARNESS_COMMIT>" > "<EVIDENCE_FILE>" || exit 97; if PM_HARNESS_DIR="<HARNESS_EXPORT>" python3 "<SKILL_DIR>/scripts/pm_ctl.py" --db "<LEDGER>" verify --task-id "<TASK_ID>" --owner "<OWNER>" --generation "<GENERATION>" --sha "<FULL_COMMIT_ID>" --require-git --git-repo "<INTEGRATION_REPO>" >> "<EVIDENCE_FILE>" 2>&1; then rc=0; else rc=$?; fi; echo "controller exit status: $rc" >> "<EVIDENCE_FILE>" || exit 98; exit $rc )`

- **Exit 0**: the check ran and passed, and its output was kept.
- **Exit 97**: the evidence file already existed or could not be created.
  Nothing ran.
- **Exit 98**: the last line could not be written. The file is incomplete,
  and this status says nothing about whether the check passed.
- **Any other status** is the controller's own. The file holds the check's
  output and exit code, or the controller's reason for not running it, such
  as a lease that had run out.

When evidence is missing or incomplete, hold the candidate. A run that was
killed can leave a file with no last line, a task still in `VERIFYING`, and
no audit record in the ledger at all. Establish from the file and the ledger
whether the check ran and what it returned. If it failed, classify the
failure before anything else. If the task is stuck in `VERIFYING`, confirm
first that the earlier run has stopped. A lease that has already run out
needs nothing more. Shorten one that is still current with
`pm_ctl.py renew --ttl 1`, giving the same owner and generation, and wait
until `pm_ctl.py status` marks it `[EXPIRED]`. Then claim the task again and
use the new generation. Only a run known to have passed can simply be
repeated: verifying a commit again costs the task nothing, and it clears the
earlier result first.

The wrapper does not limit a file's size. Where the project sets a limit,
check each file after its run, and when one is over, keep its first and last
parts, mark where it was cut, and record its original size.

**Read the ledger without touching it.** The ledger uses write-ahead logging,
so copying the database file can miss committed changes. Take a snapshot with
SQLite's backup facility, into a private directory, and query only the
snapshot. The first command refuses to overwrite an existing file, so each
snapshot gets a new name. The second prints each row as a JSON array.

`python3 -c "import os,pathlib,sqlite3,sys; src,dst=sys.argv[1:3]; os.close(os.open(dst,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)); s=sqlite3.connect(pathlib.Path(src).resolve().as_uri()+'?mode=ro',uri=True); d=sqlite3.connect(dst); s.backup(d); d.close(); s.close()" "<LEDGER>" "<SNAPSHOT>"`

`python3 -c "import json,pathlib,sqlite3,sys; c=sqlite3.connect(pathlib.Path(sys.argv[1]).resolve().as_uri()+'?mode=ro',uri=True); [print(json.dumps(r)) for r in c.execute(sys.argv[2])]" "<SNAPSHOT>" "<QUERY>"`

The query for merged work by verification mode, which every checkpoint packet
reports:

`SELECT milestone_id, verification_mode, COUNT(*) FROM tasks WHERE status = 'MERGED' GROUP BY 1, 2 ORDER BY 1, 2`

To adopt these practices in a project that was set up with an earlier version
of the skill, follow `UPGRADING.md`.
