# Verification Guide: `<PROJECT_NAME>`

- **Owner & Approver of Changes**: `<HUMAN_NAME>` *(the human at Ceremony Level 3; a second approver when the owner wrote the change; each approval is recorded in the commit message)*
- **Harness Location**: `<CONTROL_PLANE_DIR_OR_HARNESS_REPO>` *(outside the trees workers change; the approved revision is recorded in `HANDOFF.md`)*
- **Related Plan**: `PLAN.md` *(acceptance map, and the record of checks shown to work)* | **Review Rubric**: `REVIEW.md` | **Outcome Register**: `pm/ledger/outcomes.md`

Everything here is a procedure the orchestrator follows. The ledger records a verification for a commit and the mode it was obtained in. It does not enforce where the harness lives, that output is kept, or that a failure was classified.

## 1. Running the System End to End

`<HOW_TO_BOOT_DRIVE_AND_INSPECT_THE_REAL_SYSTEM>`

- **What a Failure Prints**: `<TRACE_LOG_OR_OUTPUT_THAT_NAMES_THE_STEP_THAT_FAILED>`

## 2. The Harness

- Its runner, grading rules, and reference data all come from the approved revision, not from the candidate.
- A task's recorded `verification_cmd` reaches the harness through `PM_HARNESS_DIR`, an absolute path to an export of that revision. The export is made and confirmed with the commands in the skill's `GUIDE.md` section 5.6. The controller also sets `PM_VERIFY_SHA` and `PM_VERIFY_MODE`, which a check can print so that its output names what it ran against.
- A task keeps the harness revision it was dispatched with, which its dispatch note records. If that revision proves to be at fault, the task stops: its move to a corrected revision is the owner's decision, recorded in the dispatch note, and the affected checks are shown to work again.
- **How a Worker Runs It Before Handing Over**: `<COMMAND>` *(from the worker's own readable copy of the approved revision, on a clean tree at the commit handed over; the orchestrator's export, the ledger, and the evidence stay out of a worker's reach)*

## 3. Check Tiers

| Tier | Command | Time Budget | Where It Runs | What It Shows | What It Cannot Catch |
|---|---|---:|---|---|---|
| **Inner loop** | `<COMMAND>` | `<SECONDS>` | Worker's worktree | `<SHOWS>` | `<CANNOT_CATCH>` |
| **Task verification** | `<COMMAND>` | `<MINUTES>` | `<ORCHESTRATOR_HOST_AND_ANY_SANDBOX>`, in a fresh export of the commit | `<SHOWS>` | `<CANNOT_CATCH>` |
| **Milestone exit gate** | `<COMMAND>` | `<HOURS>` | `<SCRATCH_OR_TARGET_HOST>` | `<SHOWS>` | `<CANNOT_CATCH>` |

## 4. Reference Results

What each check compares against.

| Kind | What Is Compared | Inputs | Differences That Are Ignored | Approved Differences |
|---|---|---|---|---|
| **Existing system** | `<OLD_OR_REFERENCE_SYSTEM_AGAINST_THE_NEW_ONE>` | `<GENERATED_OR_SAMPLED_INPUTS>` | `<NORMALISATION>` | `<PATH_TO_APPROVED_LIST>` |
| **Statement that must hold** | `<ROUND_TRIP_INVARIANT_IDEMPOTENCY_OR_EQUIVALENCE>` | `<GENERATOR>` | — | — |
| **Expected output** | `<ACCEPTANCE_MAP_ROWS>` | `<FIXED_INPUTS>` | `<NORMALISATION>` | — |

## 5. Check Files & Owners

A check file is one whose content decides whether a check passes: the harness, and any test, fixture, expected output, or ratchet table in the candidate's tree that a check reads.

| Path or Pattern | Where It Lives | Owner | Why It Is a Check File |
|---|---|---|---|
| `<PATH_OR_PATTERN>` | `<HARNESS_OR_CANDIDATE_TREE>` | `<OWNER>` | `<REASON>` |

A candidate that changes or removes a listed check file is accepted only with its owner's approval, and a second approver's when the owner wrote the change. Approval does not make the verification independent of the change: a check running in the candidate's exported tree sees the candidate's version of any in-tree file it reads, and a removed file is absent. Adding new tests is ordinary work, judged in the diff review.

## 6. Showing That a Check Works

Before a task is dispatched, its check is shown to work in the way that fits its kind. The orchestrator records each demonstration, with the harness revision it ran on, in `PLAN.md` section 4; adding a row there needs no approval. Repeat a demonstration where its result has to be the same every time, and show a check again when a later revision changes what it does.

| Kind of Check | Shown Before Its Task Is Dispatched | Shown Before the Candidate Is Accepted |
|---|---|---|
| **Baseline** | Passes on the pinned upstream, and fails on a copy with a known fault | — |
| **New behaviour** | Fails because the behaviour is missing, not for an unrelated reason; passes against something that already has the behaviour, where such a thing exists | Passes on the candidate |
| **The harness itself** | Approved by the human as setup, and reviewed independently against known-good and known-bad examples | — |

## 7. Evidence

- **Where**: `pm/state/evidence/` *(private, untracked, and not writable by workers; one new file per run, created by the wrapper in the skill's `GUIDE.md` section 5.6 for verification that executes in an isolated export; `<HOW_OUTPUT_IS_KEPT_FOR_ANY_OTHER_MODE>`)*
- **What Each File Records**: the task, the full commit ID, the verification mode, the harness revision, both output streams, and the controller's exit status.
- **Retention & Limits**: kept until `<MILESTONE_EXIT_PLUS_PERIOD>` | `<BYTES_PER_RUN>` per run | `<BYTES_IN_TOTAL>` in total *(the wrapper does not enforce a size limit; the orchestrator checks each file after its run)*

Tracked documents carry a path or a sanitised excerpt, never raw output. Logs can contain secrets.

## 8. When an Official Verification Fails

The task stops until someone has worked out why. The outcome register records the failure as unresolved, and then as one of:

| Classification | What Happens Next | Uses One of the Three Allowed Failures |
|---|---|---|
| Fault in the candidate | Record it with `pm_ctl.py fail` | Yes |
| Infrastructure fault | Fix the environment and verify again | No |
| Fault in the check or its harness | Its owner fixes it, or removes it with a written reason | No |
| Problem already on the target branch | Log it separately as an open item or a new task | No |

Different results on the same commit are a reason to investigate, not a classification: the cause may be an intermittent fault in the candidate. A check is not skipped, padded with sleeps, or rerun until it passes.
