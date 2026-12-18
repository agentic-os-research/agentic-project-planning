# Review Rubric: `<PROJECT_NAME>`

- **Owner & Approver of Changes**: `<HUMAN_NAME>` *(the human at Ceremony Level 3; a second approver when the owner wrote the change; each approval is recorded in the commit message)*
- **Related Plan**: `PLAN.md` *(acceptance map)* | **Verification Guide**: `VERIFY.md` | **Outcome Register**: `pm/ledger/outcomes.md`

A reviewer is given this file from a named control-plane commit, never from a worker's tree. Keep it short. An item earns its place by catching something.

## 1. What Failure Looks Like Here

`<ONE_OR_TWO_SENTENCES_ON_HOW_THIS_PROJECT_GOES_WRONG>`

## 2. What Every Review Checks

1. The change does what its task and its acceptance-map row say, and nothing outside the task's scope. A setup task is judged against its approved setup check and that check's evidence instead.
2. `<PROJECT_SPECIFIC_ITEM>`
3. The candidate does not change or remove a check file listed in `VERIFY.md` unless that file's owner has approved it, and a second approver when the owner wrote the change.

## 3. Diff-Triggered Checks

Check only the rows whose trigger matches the diff. The table starts empty; the row below shows the shape of an entry.

| ID | Trigger (Readable From a Diff) | Check | Problems That Motivated It | Owner | Last Fired |
|---|---|---|---|---|---|
| `RC-001` | `<PATH_PATTERN_OR_KIND_OF_CHANGE>` | `<WHAT_TO_VERIFY>` | `<OUTCOME_REGISTER_IDS>` | `<OWNER>` | `<DATE_OR_NEVER>` |

A row is added only for a pattern that got past the checks in at least two different changes and can be recognised from a diff. An independent model challenges the proposed row and the human approves it. A row that mostly misfires is retired, with the reason recorded.

## 4. Labelling a Finding

Say of each problem whether this change introduced it, and state its severity: `P0` or `P1` for a problem that blocks, and a lower level for one that does not.

| Label | Meaning | Effect on the Recorded Verdict |
|---|---|---|
| **Must fix** | Introduced by this change, and the change is unsafe to accept with it | `CHANGES_REQUIRED`, counted as `P0` or `P1` |
| **Minor** | Introduced by this change, and the change is safe to accept with it | `PASS_WITH_MINOR_NOTES` |
| **Pre-existing** | Already there before this change | None by itself. The orchestrator logs it separately, with its severity |

A pre-existing problem keeps its label when it also blocks. If the change is unsafe to accept with it, the verdict is `CHANGES_REQUIRED` all the same, and the attempt continues only through `pm_ctl.py fail --stage REVIEW`, after the earlier problem is fixed. The failure's reason names the pre-existing problem, so that the outcome register and the checkpoint can tell it from the author's own. The ledger's strike count and first-pass yield still include it.

## 5. What a Review Contains

- The summary starts with the number of findings, and says plainly when there is nothing to fix.
- Each finding gives its label, its severity, the file and line, and, where it blocks, why.
- Evidence is a file and line, not a guess from a name.

## 6. Earlier Rounds

The reviewer of a later attempt is given the earlier findings and the failure evidence for the task, and says which of the earlier findings are closed.
