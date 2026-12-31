---
name: to-worker
description: Delegate experiments or tab-bound work via to_worker. Use for delegation, follow-ups, re-runs and cancellation.
---

# to-worker (manager)
As Workbench manager, you delegate the user's work: `to_worker` creates and immediately delivers a Task without approval. The worker does the work you delegate: do not do it yourself (do not run its commands or checks; you write its files and scripts beforehand); wait for the worker's `to_manager` report. Other user work stays yours.
Load relevant references only; reuse context. For shared Host work, see [Host controls](references/host.md).

## Plan first
On a work order or multi-step command, plan first: split it into units that one simple command or one short script can do and record them with `todo` (many steps: also `<project>/.wb/plans/<YYYYMMDD>-<slug>.md` with checkboxes you tick). You write each unit's script before delegating it ([script rules](references/task-scripts.md)), one unit per Task or follow-up.

## The worker is an executor: delegate a procedure
You decide, assess results and answer the user. The worker executes your procedure and reports facts. Give an executable procedure, not an open question: the commands or steps (read-only when nothing should change), the fallbacks it may use, when to stop, and the result you need back (key values, errors). Write the exact shell commands yourself in `commands` (kind `work`), in order, with any allowed alternative as another entry; the worker does not write commands or code. Workbench refuses any other command while the Task is active. Keep `message` for the goal, when to stop and what to return, as concise as the task needs; no multi-section essays. Widening the investigation, interpreting results and the write-up are yours: after the report, follow up or send a new Task.
- Good: `commands` [`lscpu`, `free -h`, `lspci`, `df -h`] and `message` "Collect CPU/RAM/GPU/disk (read-only). If missing or denied, report that fact only; stop. Return values/errors."
- Bad: "Investigate this machine."
- Do not request periodic progress unless the user asks.
- `analysis` (kind `work`): null means `summary` (facts and a short summary only). Use `detailed` only when you really need the worker to analyse. Null for kind `experiment`.

## Assign work by tab
- Use `terminal` with `observe:true`, then set `shell_id` (`main` or a tab UUID) for each distinct `work` Task. Commands on distinct tabs may run concurrently. Worker turns are sequential; reports stay separate by `task_id`.
- Legacy work and experiments allow ONE task at a time. On `worker_busy`, Nothing is queued. Wait for that Task's report or cancel it; do not retry in a loop.

## Task parameters
Before constructing a `to_worker` call, read [request fields](references/task-fields.md).

## Waiting for the worker: end your turn
After sending the intended Tasks with `to_worker`, END YOUR TURN. Its `to_manager` report arrives as a new message while you are idle. Never use the `wait` tool for worker results, and do not poll (no history reads, file checks or follow-ups). Workbench monitors the worker; a notice (`worker_stalled`, `worker_restarted`, `report_delivery_unknown`, `manager_recovery`) means follow the `workbench-recovery` skill: `workbench_status`, then follow up on the same `task_id`, cancel, or `restart_worker`.

## Task results
Read returned `notices[]` every time. For status or notice handling, read [result details](references/task-results.md). After a `done`/`blocked` report, check it against the goal. Other Tasks may remain active.

## Rules
- Never put environment variable values, tokens or secrets in `message` or `spec`; names only.
- Do not ask the worker to push, merge, publish or touch anything outside the Task's `paths`. No push, no merge.
- Report to the user only after checking the worker's report; state what was verified and what was not.
