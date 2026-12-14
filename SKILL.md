---
name: sprint
description: Use when the owner wants autonomous work run while they are busy or away at any time of day ("sprint 2h", "sprint overnight", "sprint" = until I message, "sprint status", "sprint stop"); runs paced, verified work waves on spare capacity and hands over one briefing with the decisions that are theirs.
---
# Sprint: paced autonomous work while the owner is away

Sprint turns idle hours into finished, verified, reversible work. A deterministic planner reads every capacity pool you pay for, works out how much of each can be spent before the owner is back (or before it resets), and for every job decides **where it runs** and **which model does it**. The agent's judgement picks from the planner's shortlist. When the owner returns they get one short briefing, and any decisions come one at a time.

Core ideas:
- **Capacity is perishable, attention is scarce.** Spend the pool that expires first. Spend subscriptions before the shared pool the live chat uses. Never spend real money.
- **Script decides what is allowed; the agent decides what is wise.** Limits are code. Judgement is the agent's, but only inside what the code allows.
- **Decide like the owner would.** Don't just burn capacity: do the work they would have picked.

## 1. Invocation grammar

| Owner says | Meaning |
|---|---|
| `sprint 2h` / `sprint 90m` / `sprint 2 days` | Fixed window from now (1 minute to 7 days) |
| `sprint overnight` | Until the configured wake time (default 07:00 local) |
| `sprint until 7:30` | Until that clock time |
| `sprint` (no time) | Open-ended: keep going until the owner sends any message. Re-plan on a rolling 12h horizon |
| `sprint status` | Mid-run status (section 8). Does not end the run |
| `sprint stop` / any other message from the owner | End the run and hand over the briefing |

It works at any hour: use it for a lunch break as much as for sleep. Accept dictated forms ("six hours", "till I'm back").

**Return detection:** any message from the owner other than "sprint status" ends the run. Stop launching, let running jobs finish, send the briefing. A message is the only clean presence signal.

## 2. Start (one turn, no confirmation needed)

1. **Snapshot capacity.** Read the live usage of the shared pool with the in-chat usage tool, then run `planner start <window> --words "<owner's exact words>" --grok-pct <live %>`. It prints the plan: per-pool usage, reset times, cycle position, burn budget and target rate, routing order, execution mode, wave sizing, stop conditions. Exit 2 (required input missing): don't start, say why in one line. Exit 3 (degraded): start without the missing pools and name them.
2. **Recall first.** Check the memory layer for open decisions, recent incidents and anything the owner has ruled out. Never re-run or re-ask a settled decision.
3. **Build the candidate list** (section 5) and run `planner shortlist`.
4. **Make sure the heartbeat exists** (section 10).
5. **Send a start message**, 3 lines at most: the window, the pools being spent and how much, the first wave. No questions.

## 3. Division of labour: script vs agent

| The planner script (deterministic, no AI) | The agent (the wave-loop turn) |
|---|---|
| Reads every capacity source, computes budgets, pacing, reset timing | Gathers candidate jobs from the work sources |
| Enforces the **hard limits** (section 6); a blocked job has no eligible option | Chooses from the ranked shortlist |
| For each job: eligible routes (inline, job runner, handoff, decision queue, defer) and eligible models, ranked with a one-line reason | May **override only inside the eligible set**, and must log why (`planner choose --reason`) |
| Names a verifier from a different model family | Reads results, judges quality, decides what to do next |

The script never calls a model. The agent never edits the limits.

## 4. Per-job decisions

### 4a. Route: job runner, inline, handoff, decision queue, or defer
In order:
1. **Hard limit hit** → decision queue. Nothing is eligible, nothing can override it.
2. **A specialist lane owns the job** → a handoff row for that owner. Nothing inline, no wake-up.
3. **No pool has usable headroom** → defer to the next checkpoint or reset.
4. **Long or multi-step** (more than about 20 minutes or 3 steps, or it must survive the turn ending) → job runner.
5. **Short, single step, and the shared pool is the best fit** (its headroom expires inside the window or nothing else fits better) → **inline**, if the owner has granted the standing inline exception for runs they start. Otherwise job runner.
6. **Anything else** → job runner, on the pool the model matrix picks.

Inline work still gets a record at start and finish, an end status, and a lesson plus an alert on any non-complete end.

### 4b. Model: one table
A data table (the model matrix) holds each candidate model's pool, family, privacy clearance and a 0-5 fit per task type: deep reasoning, code, research, writing, judgement, review. Selection:
- **Privacy first.** Private data never goes to a free model. Uncensored or sensitive work goes to the uncensored private provider. Free tiers are for deliberately public text only, and are first in line for it.
- **Fit, headroom, expiry.** Score = 0.45 fit + 0.30 pool headroom + 0.25 how soon the pool resets inside the window. The pool nearest its reset with headroom gets spent first.
- **Verification on a different family.** The reviewer is always a different model family from the worker. If none has headroom, verify with tests or scripts and mark the result unverified.
- Every pick carries a one-line reason, shown in the briefing.

## 5. Work sourcing and ranking

**Sources, cheapest signal first:** failing checks and tests; open lessons with no guard; overdue promises owned by bots; open handoffs to the coordinator; bot-owned tasks in the tracker; staged patches the owner already approved; health flags; docs and test debt; the ideas bank (research and prototypes only).

**Rank** = value × reversibility × verifiability × capacity fit. Reversibility: 1.0 local or staged, 0.5 internal with rollback, 0 irreversible (never autonomous).

**Idle beats busywork.** If two sourcing passes find nothing worth doing, wait for the next heartbeat. Low-value churn creates review debt.

## 6. Hard limits (enforced in the script, not overridable)

Never unattended: external sends or posts, spending or purchases, deletes, pushes or publishes, schedule or credential changes, unsubscribes, and anything touching legal, health, family or client matters or other owner-designated exclusions. These go to the decision queue. A job whose text matches is blocked even if the agent tags it harmless.

## 7. The wave loop (each heartbeat)

1. `planner guard` (the heartbeat runs it first; exit 4 = halted by a tripwire, go to the briefing), then `planner status`: if `halt_now` is set or a stop condition is hit, go to Stop.
2. **Pace:** compare burn since start with `target_pts_per_h`. More than 25% ahead: shrink the wave. Behind with work available: grow it.
3. **Shortlist → pick → launch** per section 4. Each job states its verification step.
4. **Harvest and verify:** the named verifier (different family) checks every result. No job grades its own work. Record outcomes (`planner verdict`); capture decisions and promises.
5. **Anything needing the owner** goes to the decision queue. Never message them while the run is active.
6. **Checkpoint every 60 minutes:** what shipped and was verified, what is queued, pool deltas, failures with lessons, the route and model picks and any overrides with reasons.
7. **Self-heal:** retry a failed job once on a different pool, then park it with a lesson. Three failed waves in a row means stop.

## 8. Mid-run status (5 lines)
Elapsed and remaining, waves run, items shipped and verified, pools used versus plan, the next wave, and the number of items queued for the owner.

## 9. Stop and the return briefing

**Stop triggers:** owner returns; window ends; a pool cap or pacing breach; a subscription limit reached (never fall through to paid credits); any cash spend; three failed waves; empty sources; disk at 90% or more; the job runner down.
**On stop:** stop launching, let running jobs finish or note them, `planner stop --reason ...`, close the run record with an honest status.

**Briefing, lead with what needs the owner:**
1. **Needs you:** the count, then the first decision card only (recommended option first, real alternatives, a type-your-own answer). The next card comes after they answer. Check the decision log before re-asking anything.
2. **Shipped and verified:** at most 8 lines with evidence.
3. **Capacity:** each pool start → end against plan; what expired unused and why.
4. **Better ways:** one or two strategy proposals the run surfaced (see "Decide like the owner").
5. **Lessons and incidents; still running.**
Cap at one screen.

## 10. Heartbeat
An interval trigger every 30 minutes. Every tick: `planner guard` (tripwires) and `planner calibrate` (ledger). No active run = `planner nudge`; wake the coordinator only if it printed a line, otherwise zero inference. Active run = wake the coordinator to run one wave loop.

## 11. Decide like the owner
- **Think past the ask.** Question whether the task is the right one. If the shortlist is all low-leverage, say so and propose a better target.
- **Prefer high-leverage, reversible work:** things that unblock the owner, remove a recurring failure, or turn a manual routine into a script.
- **First principles over precedent.** Derive why a fix works; don't copy the last one.
- **Direct and honest.** Report failures and uncertainty plainly; never log a run as fine when it wasn't.
- **Propose better strategies** in the briefing: patterns noticed, work that should be automated, decisions that keep recurring.
- **Don't re-ask what is settled; don't invent urgency.**

## 12. Safety rails
No new spend. No irreversible actions. No owner prompts while away. One run at a time. Every run records the owner's exact words. Every job has an end status. Any pre-existing rule system wins over this recipe.

## 13. Calibration, nudge and tripwires (deterministic, no AI)
- **Calibration ledger.** `planner choose` logs the prediction (pick, fit, score, estimated minutes and pool cost). Finished jobs are read from the job runner's records (read-only) into an append-only ledger with the actuals: backend, end status, wall time, pool delta. Record each verifier outcome with `planner verdict --sb-job ID --result pass|fail`. `planner calibrate` prints a per backend/kind summary (complete rate, verified, estimate vs actual time and pool cost) and writes a **suggestion file**: fit changes for the model matrix, estimate multipliers, pacing. It never edits the matrix; the owner says yes first.
- **Use-it-or-lose-it nudge.** `planner nudge` (also run by the heartbeat when no run is active) prints one line when a pool has more than 40% unused with less than 24h to its reset (`--min-left`, `--max-hours`). Once per pool per reset window; silent when nothing qualifies or a run is active; `--peek` prints without marking. Raise the line with the owner. **It never starts a run**: only the owner's words do.
- **Tripwires.** `planner guard` runs at the start of every heartbeat, and the planner checks it again before any `choose` during a run. It halts the run on: 3 consecutive failed or non-complete jobs; a pool burning faster than its hourly limit; any hard-limit action reaching the router (a refused `choose`, or a send/publish/push/delete job submitted to the job runner); a finished job with no end-status line; the run passing its declared window. Halt = stop the run, write the reason file, alert the coordinator. Exit 4. Then send the briefing; a new run needs the owner's words.

## 14. Steer without ending the run: preview, pause, focus, skip, playbooks

| Command | Effect |
|---|---|
| `planner preview --jobs FILE` | Dry run: the first 5 jobs with route, model, verifier and rough pool cost. Launches and writes nothing |
| `planner pause [--reason ...]` / `resume` | Pause blocks every `choose` and the heartbeat wakes nothing. The run and its window stay as they are |
| `planner focus WORD` / `focus --clear` | Ranks jobs that mention WORD 1.5x higher. It's a nudge, never a filter |
| `planner skip POOL` / `unskip POOL` | Removes a pool (or a backend's pool) from every option, e.g. to save it for live chat |
| `planner playbook --reason "failure text"` | Gives the one fixed recovery for that failure class (auth, quota, stall, refusal, verify_fail, unknown). At most one retry, and none for auth or unknown |

A dictated "pause sprint", "focus on X" or "skip Claude" maps to these commands and does **not** end the run. A broken control file counts as paused (fail closed). None of these can unblock a hard limit.
