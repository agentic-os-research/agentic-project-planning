# Restartable Handoff Status (`<PROJECT_NAME>`)

- **Project Repository Relative Root**: `.` *(keep commands relative so relocations and clean-room clones work unchanged)*
- **Control-Plane Branch & Commit**: `<BRANCH>` (`<COMMIT_SHA>`)
- **Target Checkout**: `<REL_SUBDIR>` on `<TOPIC_BRANCH>` (`<COMMIT_SHA>`)
- **Active Worktree Leases & Pending Integrations**: `<NONE_OR_TASK_ID_OWNER_GEN_BASE_HEAD_SHAS>`
- **Budget Spent / Milestone Ceiling**: `<SPENT_CREDITS> / <CEILING_CREDITS>`
- **Authoritative Plan**: `PLAN.md`

## Overall Position

- **Current Phase**: `<CURRENT_MILESTONE_AND_PHASE>`
- **Completed Since Last Checkpoint**:
  1. `<PLAIN_LANGUAGE_COMPLETED_ITEM_1>`
  2. `<PLAIN_LANGUAGE_COMPLETED_ITEM_2>`

## Active Blockers & Open Findings

- `<NONE_OR_EXPLICIT_BLOCKERS_WITH_RELATIVE_PATHS>`

## Verification Status

- **Approved Harness Revision**: `<FULL_COMMIT_SHA>` | **Tasks in Flight on an Earlier Revision**: `<NONE_OR_TASK_IDS_AND_REVISIONS>`
- **Merged Work by Verification Mode**: `<COUNTS_ISOLATED_IN_PLACE_UNBOUND_RECORD_ONLY_LEGACY>`
- **Failed Official Verifications Since Last Checkpoint**: `<COUNTS_UNRESOLVED_CANDIDATE_INFRASTRUCTURE_CHECK_FAULT_ALREADY_ON_BRANCH>`
- **Problems That Got Past a Check**: `<NONE_OR_OUTCOME_REGISTER_IDS_WITH_PLAIN_TITLES>`
- **Checks That Were Slow or Gave Different Results**: `<NONE_OR_CHECK_AND_OWNER>`

## What Needs Human Review (and Why)

- Review `<RELATIVE_PATH_OR_FULL_URL>` to decide `<CONTINUE_RESCOPE_PAUSE_OR_KILL_DECISION>`.
- Evidence to read: `<PATH_OR_SANITISED_EXCERPT_NEVER_RAW_OUTPUT>`

## Single Next Action

Run:

`<ONE_PLAIN_TEXT_COMMAND_WITHOUT_DECORATIONS>`

## Provenance & Review Status

`<WHICH_ROLES_PRODUCED_WHAT_AND_HUMAN_SIGN_OFF_STATUS>`
