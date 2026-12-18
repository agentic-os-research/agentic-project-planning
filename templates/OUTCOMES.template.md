# Outcome Register: `<PROJECT_NAME>`

A record of every problem found in the project's work: where it was found, which earlier check it got past, and what was done about it. It is how the checks themselves are judged at each checkpoint. Keep it in the control plane at `pm/ledger/outcomes.md`. Dates are UTC, as in the ledger.

- **One entry per problem per change**, or per task where no change exists yet. A rejecting review and the failure recorded after it are one entry. An entry can refer to several runs.
- **Where a problem was found and which earlier layer it got past are separate columns.** A problem found by a drift audit was caught there and also got past the merge gate.
- **A problem that did not block is entered too.** A minor review finding is a fault in the candidate, with what was done about it.
- **Entries carry references to evidence, never raw output.**
- **A failed official verification is entered as unresolved** and stops its task until it is classified.

| ID | Date | Task & Commit the Problem Is In | Problem (Plain Words) & Severity | Where Found | Earlier Layer It Got Past | Classification | Runs & Evidence | What Was Done |
|---|---|---|---|---|---|---|---|---|
| `OUT-001` | `<YYYY-MM-DD>` | `<TASK_ID>` @ `<FULL_COMMIT_SHA_OR_NONE>` | `<PROBLEM_AND_SEVERITY>` | `<LAYER_AND_THE_TASK_IF_FOUND_DURING_ANOTHER>` | `<LAYERS_OR_NONE_OR_NOT_ESTABLISHED>` | `<CLASSIFICATION>` | `<PATHS>` | `<FIX_TASK_OPEN_ITEM_RULE_OR_NOTHING>` |

**Where Found** is one of: worker's own run, stronger check run by the orchestrator (see the skill's `UPGRADING.md`), official verification, diff review, drift audit, milestone gate, after merge, after release.

**Classification**: a failed official verification is unresolved, and then one of fault in the candidate, infrastructure fault, fault in the check or its harness, or already on the target branch. A finding from a review or an audit takes one of the same values, or false alarm when it proved wrong.

## Checkpoint Summary

| Checkpoint | Found, by Layer | Got Past an Earlier Layer, by Layer | False Alarms | Infrastructure Faults | Check Faults | Already on the Branch | Merged Changes With Nothing Recorded One Milestone Later | Slow or Inconsistent Checks |
|---|---|---|---:|---:|---:|---:|---:|---|
| `<MILESTONE_OR_DATE>` | `<COUNTS>` | `<COUNTS>` | `<N>` | `<N>` | `<N>` | `<N>` | `<N_OR_NOT_YET_COUNTABLE>` | `<CHECKS>` |

With a handful of tasks per milestone these figures describe what happened. They do not support statistical conclusions.
