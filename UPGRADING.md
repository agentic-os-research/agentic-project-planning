# Upgrading a Project to a Newer Version of This Skill

This guide is for a project that was set up with an earlier version of the
skill. It covers adopting new guidance in the project's own documents and
moving a ledger to a newer schema. Everything in it is a procedure for the
orchestrator and the human. `scripts/pm_ctl.py` enforces none of it.

In the commands, every filesystem path is absolute and stays inside its
quotation marks. `<SKILL_DIR>` is the directory that holds this guide.

## 1. Publishing, Adopting, and Migrating Are Three Events

1. **Publishing**: the installed skill changes.
2. **Adopting**: a project's documents and practices change, by a recorded
   human decision.
3. **Migrating**: a project's ledger moves to a newer schema.

Publishing must not cause adoption. A project whose `PLAN.md` does not record
adoption of a version keeps working to its own documents. A project set up
before the plan template had a version field records the revision it was
built from if that is known, and `unknown` otherwise. Where a project's own
documents do not establish how it was being run, ask the human. Do not infer
it.

## 2. An Installed Checkout Is Live

The skill is installed by symlinking a checkout into a skills directory, and
`scripts/pm_ctl.py` finds its schema beside itself. So switching the branch of
an installed checkout, or editing it, changes what every agent session that
uses the skill reads and runs, in every project.

Check whether a skills directory links to a checkout, and where it leads:

`python3 -c "import pathlib,sys; p=pathlib.Path(sys.argv[1]); print(('symlink to ' if p.is_symlink() else 'not a symlink: ' if p.exists() else 'missing: ')+str(p.resolve()))" "<SKILLS_DIR>/agentic-project-planning"`

Change the skill in a separate worktree, never in the installed checkout:

`git -C "<SKILL_CHECKOUT>" worktree add -b "<BRANCH>" "<NEW_DIR>" main`

Before a controller or schema that existing ledgers cannot open is installed,
point every project that still uses the previous ledger format at a checkout
known to be compatible, and have it run that checkout's `scripts/pm_ctl.py`:

`git -C "<SKILL_CHECKOUT>" worktree add --detach "<PINNED_DIR>" "<RELEASE_TAG>"`

Publishing guidance alone does not require any project to pin. `SECURITY.md`
supports `main` and the latest tagged release, so a pin that has fallen behind
the latest tag is unsupported. Review each pin at the project's next milestone
boundary.

## 3. Adopting the Verification Guidance

This procedure is for a project whose ledger the released controller opens
(section 5). It changes nothing in the ledger's structure, and it does not
cancel, replace, or re-point any task: cancelling a task strands every task
that depends on it, because the controller can add a dependency and cannot
remove one.

### 3.1 Prepare (Nothing Is in Force Yet)

1. **Get the human's approval to start.**
2. **Record what the project runs today**: the skill revision if known, and
   whether a pinned checkout is needed.
3. **Take a consistent snapshot of the ledger** and query only the snapshot,
   with the two commands under "Read the ledger without touching it" in
   `GUIDE.md` section 5.6.
4. **Take stock** from the snapshot:

   | What | Query |
   |---|---|
   | Schema version (section 5) | `PRAGMA user_version` |
   | Application ID (section 5) | `PRAGMA application_id` |
   | Work in flight and locked tasks | `SELECT id, status, lease_owner, lease_generation, lease_expires_at, escalation_round, attempts FROM tasks WHERE status IN ('IN_PROGRESS', 'VERIFYING', 'REVIEWING', 'ESCALATED') ORDER BY id` |
   | An unsettled merge | `SELECT task_id, ff_branch, old_sha, new_sha, ref_applied FROM merge_intents WHERE settled = 0` |
   | Dependencies that are not yet merged | `SELECT d.task_id, d.depends_on_task_id, t.status FROM task_deps d JOIN tasks t ON t.id = d.depends_on_task_id WHERE t.status != 'MERGED' ORDER BY 1, 2` |
   | Latest decision on each milestone | `SELECT m.id, m.status, (SELECT printf('%s %s', c.kind, c.decision) FROM checkpoints c WHERE c.milestone_id = m.id ORDER BY c.id DESC LIMIT 1) FROM milestones m ORDER BY m.seq` |
   | Merged tasks by verification mode | `SELECT milestone_id, verification_mode, COUNT(*) FROM tasks WHERE status = 'MERGED' GROUP BY 1, 2 ORDER BY 1, 2` |
   | Every task's check (read for checks that cannot fail, or that only build) | `SELECT id, status, verification_cmd FROM tasks ORDER BY id` |
   | Recorded failures | `SELECT task_id, escalation_round, attempt_number, stage, candidate_sha, reason, created_at FROM task_failures ORDER BY id` |
   | Reviews that required changes, including failed drift audits | `SELECT id, review_type, task_id, candidate_sha, reviewer_model, p0_count, p1_count, report_path FROM reviews WHERE verdict = 'CHANGES_REQUIRED' ORDER BY id` |
   | Verifications that passed or were aborted, and recorded failures | `SELECT id, ts, event, payload FROM audit_events WHERE event IN ('task_verify_aborted', 'task_verified', 'task_failed') ORDER BY id` |

   The audit records are not a complete history of runs: a run that was
   killed can leave none, and an aborted one may never have started its
   check. An aborted verification followed by a pass on the same commit, with
   no failure recorded between, is a lead. It may be a retry after an
   infrastructure fault, or a rerun nobody examined. Compare it with the
   reason in the record and with what the project wrote down at the time.
5. **Start the outcome register from that history, as leads to classify.** A
   recorded failure may be a real fault, a false alarm, or an interruption.
   Group the events that describe one problem. Add defects known to have
   escaped: reverts in the Git history, fixes to merged work, and what the
   human remembers.
6. **Draft the documents without putting them in force**: the verification
   strategy and an acceptance map for the remaining milestones, the verify and
   review files (or the `PLAN.md` section for Ceremony Level 2), and the roles
   changes. Review rubric rows come only from patterns that recur in the
   register across different changes. Do not rewrite the history sections.
7. **Build the harness outside the worker trees**, have it reviewed
   independently against known-good and known-bad examples, and export it
   (`GUIDE.md` section 5.6). Run the baseline checks that apply to the
   current tip of the target branch, and run them on a copy with a known
   fault to show that they can fail; section 3.3 shows how to run a check
   against an exact commit. A check for behaviour that is not built yet is
   shown as `SKILL.md` Phase 5 requires: it fails on the tip because the
   behaviour is missing, and for no other reason, and it passes against
   something that already has the behaviour where such a thing exists.
   Classify any other failure as `SKILL.md` Phase 5 does: a fault in the
   infrastructure, in the new harness, or in the branch. Write up what the
   harness finds as proposed tasks and as register entries. Add nothing to
   the ledger yet: a new task in an active milestone can be claimed at once,
   and keeps the milestone from closing. Give the human the list of merged
   work whose check was weak or absent. A fault in the branch is resolved, or
   explicitly set aside by the human as a known problem, before the stronger
   check is applied to other work. Setting a problem aside never turns a
   failing run into a recorded pass.

### 3.2 Activate (One Recorded Point)

8. **Stop new dispatch, then refresh the inventory.** Confirm the commit at the
   tip of the target branch, and run the harness again if the tip has moved.
   Confirm which milestone can still take new tasks: a completed or descoped
   milestone accepts neither tasks nor open items. Record the ID, escalation
   round, and attempt number of each task that is in progress, verifying, or
   under review; the in-flight query in step 4 prints all three. Only those
   exact attempts finish under the standard they started with. Renewing or
   re-claiming a lease, rebasing, and repeating a verification do not start a
   new attempt.
9. **Get the human's activation decision and record it**, including what
   happens to each proposed task. Only then create the approved tasks.
10. **Put the documents in force together.** Write the adopted version into the
    `PLAN.md` header and write a decision record in the control plane. Mention
    the adoption in the notes of the next checkpoint that happens anyway. Do
    not record a checkpoint only for this. A checkpoint's decision takes
    effect: the latest one on a milestone gates its work, and the next
    milestone starts only on a milestone-exit decision to continue. Which
    kind can be recorded depends on the milestone's status: plan approval
    while planned, steering while active or under review, milestone exit once
    completed, and none once descoped.
11. **Resume the dispatch that was already authorised.**

### 3.3 After Activation

The ledger cannot see any of this. It is the orchestrator's procedure.

**A task created at or after activation** records the harness as its check
and follows `SKILL.md` Phase 5 like any task in a new project.

**A task whose recorded check predates activation keeps its ID and that
check**, which cannot be changed. The exact attempts recorded in step 8
finish under the earlier standard. Every other attempt of such a task follows
the procedure below: the next attempt of a queued task, whether or not it had
failed before; a later attempt of a task that was in flight; and any attempt
after an escalation is resolved. For these attempts the stronger check, once
shown to work, is what satisfies the dispatch condition in Phase 5 of
`SKILL.md`. The orchestrator runs it first, against the exact candidate
commit, and runs the official verification only if it passes. After a
rebase, a re-claim, or a new candidate, both run again. Before merging,
confirm that the stronger check passed for that exact commit.

**A failure stops the task** and goes into the outcome register to be
classified, as `SKILL.md` Phase 5 describes. A confirmed fault in the
candidate is recorded once, against the project's task in the project's
ledger, whichever check caught it. The project task's lease has to be
current:

`python3 "<SKILL_DIR>/scripts/pm_ctl.py" --db "<LEDGER>" fail --task-id "<TASK_ID>" --owner "<OWNER>" --generation "<PROJECT_GENERATION>" --stage VERIFY --sha "<FULL_COMMIT_ID>" --reason "<WHAT_FAILED_AND_WHERE_THE_EVIDENCE_IS>"`

That uses one of the task's three allowed failures, and the third locks the
task until an escalation is resolved. It also releases the lease, so claim
the task again before the next attempt. Never record a failure in the check
ledger described below. Its tasks are reusable checks, not work, and three
failures would lock one.

**Run a stronger check through a separate, private ledger** kept only for
that purpose. The controller then runs it the way it runs an official
verification: in a fresh export of exactly that commit, written without
reading the repository's configuration, hooks, or filters. This works for
candidates the controller can export that way, which excludes commits with
submodules. A project that verifies in place, records verification done
elsewhere, or uses the ledger without Git needs its own approved procedure,
and with record-only verification that means fresh external evidence for
each new candidate. Set the check ledger up once:

`python3 "<SKILL_DIR>/scripts/pm_ctl.py" --db "<CHECK_LEDGER>" init`

`python3 "<SKILL_DIR>/scripts/pm_ctl.py" --db "<CHECK_LEDGER>" add-milestone --id CHECKS --seq 0 --title "Stronger checks" --status ACTIVE --min-credits 0 --max-credits 0 --summary "Runs stronger checks against exact commits"`

`python3 "<SKILL_DIR>/scripts/pm_ctl.py" --db "<CHECK_LEDGER>" add-workstream --id CHECKS --name "Stronger checks" --owned-paths none --primary-tier TIER_CORE_SYSTEMS --worktree-dir none`

Add one task for each stronger check, and claim it. Keep the check's logic in
the harness, so that the command is one short call with no single quotation
mark in it, such as `sh "$PM_HARNESS_DIR/<RUNNER>" <CHECK_ID>`:

`python3 "<SKILL_DIR>/scripts/pm_ctl.py" --db "<CHECK_LEDGER>" add-task --id "<CHECK_ID>" --milestone-id CHECKS --workstream-id CHECKS --title "<WHAT_THE_CHECK_SHOWS>" --tier TIER_CORE_SYSTEMS --model "<ORCHESTRATOR_MODEL>" --family "<ORCHESTRATOR_FAMILY>" --verification-cmd '<STRONGER_CHECK_COMMAND>'`

`python3 "<SKILL_DIR>/scripts/pm_ctl.py" --db "<CHECK_LEDGER>" claim --task-id "<CHECK_ID>" --owner "<OWNER>"`

The claim prints the check's lease generation, which is not the project
task's. A lease lasts four hours by default; `--ttl <SECONDS>` sets another
length, and it must outlast the check. When it runs out, claim the check
again and use the new generation.

**Run the stronger check with the wrapper in `GUIDE.md` section 5.6**, which
keeps its output. Give the wrapper the check ledger, the check's ID as the
task, and the check's lease generation. The file's first line then names the
check, not the project task: name the evidence file for the project task,
its round, attempt, and lease generation, the commit, the check ID, and a run
number, and list it in the project task's dispatch note. Run one verification
at a time for each check ID. If a run is killed, its check can stay in
`VERIFYING`; recover it as `GUIDE.md` section 5.6 describes.

Where the project's official verification executes in an isolated export, it
is run with the same wrapper, against the project's ledger, task, and lease.
Record-only verification runs nothing here: keep the external result for
that candidate, and the reference to it that `--evidence` records.

The check ledger's audit records list the runs that passed and the runs that
were aborted in an orderly way, each with its commit. They are a useful
cross-check on the evidence files and not a complete record: a run that was
killed can leave none.

## 4. Moving a Ledger to a Newer Schema

### 4.1 From the Original Schema to Version 2

`migrate` copies a ledger made with the original, unversioned schema into a
new version 2 ledger. It only reads its source, so give it a snapshot:

`python3 "<SKILL_DIR>/scripts/pm_ctl.py" --db "<NEW_LEDGER>" migrate --from "<SNAPSHOT>"`

The result is a conversion, not a faithful copy:

- Every task with a verified commit gets the verification mode `LEGACY`. The
  old ledger did not record how it was verified.
- Every checkpoint becomes a plan approval or a steering decision. None counts
  as a milestone exit, so the next milestone needs a new milestone-exit
  decision.
- Authorship history is rebuilt from each task's current assignment and its
  recorded reassignments. An earlier author of a reassigned task can be
  missing, and with it the bar on that model reviewing the task.
- Model and family names are trimmed and lower-cased.
- The original controller wrote its audit log straight to a file, when one
  was named. None of it is in the old ledger, so keep that file. It says of
  each recorded verification whether the check ran here (`ran_cmd`).
- `migrate` checks its source's version and table names, not its whole
  schema. Identify the source first (section 5).

This guide does not give a procedure for migrating a project that has work in
flight. Migrate a snapshot into a scratch file, compare it with the old
ledger, and take what cannot be established (who authored what, and how
merged work was verified) to the human before anything is cut over.

### 4.2 A Later Schema Change

No later schema exists yet. When one does, its migration follows this order.

1. **Trial.** Migrate a fresh snapshot into a scratch file with the new
   controller, without `--audit-log`, so that nothing reaches the live log.
   Compare contents, not only row counts: task states, verification modes,
   checkpoint kinds and the latest decision on each milestone, the authorship
   history of each task, governance settings, spend totals, and the audit
   records with their IDs and which of them are exported. Discard the result.
2. **Quiesce.** Stop dispatch, then wait for or stop every writer: verification
   runs, review recording, spend recording, and audit export. Account for
   every lease. Settle or release any unsettled merge with the old controller.
   If the project uses an audit log, export pending records with the old
   controller. If it does not, they stay in the ledger.
3. **Migrate** from a final snapshot and compare again.
4. **Cut over.** Switch every invocation to the new controller and the new
   ledger together. Keep the old controller and old ledger as a pair,
   unchanged.
5. **Before the first operational write to the new ledger**, the migration can
   be abandoned by discarding the new file.
6. **After it, go forward only.** The two ledgers would otherwise diverge in
   tasks, spend, audit records, and Git history.
7. **Mark earlier work honestly.** Keep the evidence and references that
   exist. Invent nothing.

## 5. Which Ledgers Can Be Upgraded

Read a snapshot's schema version and application ID with the first two
queries in section 3.1, and ask the released controller whether it opens the
snapshot:

`python3 "<SKILL_DIR>/scripts/pm_ctl.py" --db "<SNAPSHOT>" status`

| What the snapshot shows | What it is | What to do |
|---|---|---|
| `status` succeeds | A ledger with the released version 2 schema | Section 3 applies. No migration is needed. |
| Version 2, application ID 1347240780, and `status` says the ledger does not match the schema | Unsupported. A ledger created from one of the two development commits before the first release (`ba541cf`, `b747a96`) looks like this, and so does one whose schema was altered | Stop and ask the human. |
| Version 0, application ID 0 | Possibly the original, unversioned schema. Any SQLite file that never set these values shows the same | Establish where the file came from, and compare its schema with the original using the command below. Only if it matches does section 4.1 apply. |
| Anything else | Unrecognised | Stop and ask the human. |

This compares every table, index, trigger, and view of a snapshot with the
original schema, which is the one in commit `150d8f3`. The original
controller could add one index of its own, so the command accepts exactly two
sets of objects: that schema alone, and that schema with that index as the
controller defined it. It exits 0 only on a match:

`git -C "<SKILL_CHECKOUT>" show 150d8f3:templates/pm-schema.sql | python3 -c "import pathlib,sqlite3,sys; q='SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name'; ref=sqlite3.connect(':memory:'); ref.executescript(sys.stdin.read()); want=ref.execute(q).fetchall(); want and ref.execute('CREATE UNIQUE INDEX idx_merge_intents_single_unsettled ON merge_intents ((1)) WHERE settled = 0'); got=sqlite3.connect(pathlib.Path(sys.argv[1]).resolve().as_uri()+'?mode=ro',uri=True).execute(q).fetchall(); same=bool(want) and got in (want,ref.execute(q).fetchall()); print('schema matches the original' if same else 'schema DIFFERS from the original'); sys.exit(0 if same else 1)" "<SNAPSHOT>"`

## 6. What Cannot Be Undone

- Cancelling a task. Check what depends on it first.
- Recording a checkpoint. Its decision takes effect.
- Recording a failure against a task. It uses one of the task's three.
- The first operational write to a migrated ledger.
- Exporting into the live audit log.

Never edit history to look as if it met a newer standard, and never change
the recorded check of a task. A harness revision changes under a task that is
in progress only by its owner's recorded decision (`SKILL.md` Phase 5).
