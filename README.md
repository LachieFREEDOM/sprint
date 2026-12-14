# sprint

[![CI](https://github.com/LachieFREEDOM/sprint/actions/workflows/ci.yml/badge.svg)](https://github.com/LachieFREEDOM/sprint/actions/workflows/ci.yml)

**Turn idle hours into finished, verified, reversible work.** Say `sprint 2h` (or `sprint overnight`) to your agent and walk away. A deterministic planner reads every AI capacity pool you pay for, works out how much of each can be spent before you're back or before it resets, and decides for every job **where it runs** and **which model does it**. Your agent picks from that shortlist. When you return you get one short briefing.

Sprint runs Lachie's Grok Bot agent fleet day to day, and it works with any agent harness that can run a shell command on a heartbeat (Grok Bot, OpenClaw, Hermes Agent, OpenCode, Claude Code, Codex, cron plus a script).

![Sprint in six parts: plans reset unused, the planner spends what expires first, hard limits stay in code, a different model family verifies, you steer or it waits, and you return to one briefing](docs/images/strip.png)

Python 3.10+ · standard library only · zero AI calls in the planner · [MIT](LICENSE)

*Part of the CyberFreedom agent-ops stack alongside [switchboard](https://github.com/LachieFREEDOM/switchboard), [capacity-governor](https://github.com/LachieFREEDOM/capacity-governor), [contracts](https://github.com/LachieFREEDOM/contracts), [pulse](https://github.com/LachieFREEDOM/pulse) and [skills](https://github.com/LachieFREEDOM/skills).*

## Why

- **Capacity is perishable.** Weekly and monthly AI plans reset whether you used them or not. Sprint spends the pool that expires first and tells you before capacity goes to waste.
- **Attention is scarce.** You get one briefing and one decision at a time, not a stream of pings.
- **Limits are code, not vibes.** The agent decides what's wise. The script decides what's allowed, and the agent can't argue its way past it.

![Without Sprint, capacity sits unused until plans reset. With sprint 2h, that same window becomes finished, verified work and one briefing](docs/images/s1.png)

## Quickstart

```sh
git clone https://github.com/LachieFREEDOM/sprint
cd sprint
python3 -m venv .venv && . .venv/bin/activate
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q tests     # includes tests/test_e2e.py: a full simulated run, start to stop
```

To plan against your own pools:

1. Copy `sprint.profile.example.json` to `sprint.profile.json` and set your timezone, lanes and extra hard-limit words.
2. Point `switchboard_root` at a [switchboard](https://github.com/LachieFREEDOM/switchboard) install (it reads `policy.json` and `state/backends.json`), or use `.` with the bundled recommender and a minimal `policy.json`.
3. Write the shared pool's usage to `state/usage_feed.json` as `{"pct_used": 30, "observed_at": ISO, "resets_at": ISO}`, or pass `--grok-pct` at each checkpoint.
4. Run `python3 sprint.py plan 2h`, then `route --job job.json` and `shortlist --jobs jobs.json`. `tests/test_e2e.py` shows the exact files.

Exit codes: `0` full plan, `3` plan produced but degraded (an optional source is missing, so that pool is excluded and named), `2` can't plan (a required input is missing), `4` a tripwire halted the run.

## Commands

| Command | What it does |
|---|---|
| `plan [window]` | Read-only plan for a window (`2h`, `90m`, `overnight`, `until-07:30`, `open`) |
| `start <window> --words "..."` | Start a run. Records the owner's exact words; nothing runs inline without an active run |
| `status` | Active run plus a fresh plan for the time left |
| `stop --reason ...` | End the run (any message from the owner counts as their return) |
| `route --job FILE` | One job: eligible routes and models, the default pick, a verifier from a different model family, and a reason |
| `shortlist --jobs FILE` | Rank candidates by value × reversibility × verifiability × capacity fit |
| `choose --job FILE --route R [--backend B --model M] --reason ...` | Log the agent's pick; refuses anything outside the eligible set |
| `calibrate` | Calibration ledger: predicted vs actual minutes and pool burn per backend; writes *suggestions* only, never applied |
| `verdict --sb-job ID --result pass\|fail` | Record the verifier's outcome in the ledger |
| `nudge` | Use it or lose it: one line when a pool will reset with lots unused. Never starts a run |
| `guard` | Safety tripwires for the active run; halts and alerts on breach |
| `preview --jobs FILE` | Dry run of the first wave: route, model, verifier and rough pool cost per job. Launches and writes nothing |
| `pause` / `resume` | Steer without ending the run: pause blocks every pick and the heartbeat wakes nobody |
| `focus WORD` / `focus --clear` | Rank jobs that mention WORD 1.5x higher (a nudge, never a filter) |
| `skip POOL` / `unskip POOL` | Keep a pool out of every option, e.g. save it for live chat |
| `playbook --reason TEXT` | One fixed recovery per failure class (auth, quota, stall, refusal, verify_fail, unknown); at most one retry |

![Every 30 minutes you can pause, resume, focus a word so matching jobs rank 1.5x higher, or skip a pool. After two empty passes it waits instead of inventing work](docs/images/s5.png)

## How a run works

```mermaid
flowchart LR
  you["'sprint 2h'"] --> start["sprint.py start"]
  start --> tick["Heartbeat every 30 min"]
  tick --> guard{"guard: tripwires clear?"}
  guard -- no --> halt["Halt + alert + briefing"]
  guard -- yes --> sl["shortlist: eligible routes + models"]
  sl --> agent["Agent picks (choose --reason)"]
  agent --> run["Job runner / inline / handoff"]
  run --> verify["Verifier from another model family"]
  verify --> ledger["Calibration ledger"]
  ledger --> tick
  classDef base fill:#f1f5f9,stroke:#475569,color:#0f172a
  classDef stop fill:#fff7ed,stroke:#c2410c,color:#7c2d12
  class you,start,tick,guard,sl,agent,run,verify,ledger base
  class halt stop
```

![A zero-AI planner ranks pools by time to reset, spends the one that resets soonest, stops at the plan limit with no paid credits, and previews route, model, verifier and rough cost before anything launches](docs/images/s2.png)

## Safety model (enforced in code)

![The script draws the hard-limit fence and the agent picks inside it. Sends, posts, spending, deletes, pushes and credentials wait in needs-you. A tripwire halts the run on three fails, a burn spike, overtime, a limit breach or no end status](docs/images/s3.png)

- **Hard limits, not overridable:** no unattended sends or posts, spending, deletes, pushes or publishes, credential or schedule changes, unsubscribes, or legal, health or client work. A matching job (by action tag *or* by its text) comes back `decision_queue` with an empty eligible set. The profile can **add** hard-limit words; it can never remove one.
- **Inline only inside a run the owner started**, recorded with their exact words.
- **Specialist lanes:** work owned by another agent becomes a handoff, never done inline.
- **Tripwires (`guard`):** three failed jobs in a row, a pool burning faster than its hourly limit, a hard-limit job slipping into the job runner, a finished job with no end status, or a run past its window. Any one halts the run, writes a halt file and alerts.
- **Never spends real money:** subscription windows stop at their cap; no fall-through to paid credits.
- **Fail closed:** a broken profile stops the planner; a broken control file counts as paused; an unknown failure is parked, never retried blindly.
- **Suggestions, not self-edits:** the calibration ledger proposes model-table and pacing changes; it never applies them.

## Model choice

![A job is done by one model family and checked by another, then marked verified. On failure there is one fixed recovery per class and at most one retry. Auth is not retried](docs/images/s4.png)

`model_matrix.json` is one table: each candidate model's pool, family, privacy clearance and a 0–5 fit per task type (deep reasoning, code, research, writing, judgement, review). `sb/recommend.py` ranks picks:

- **Privacy first.** Private data never goes to a free model. Uncensored work goes to an uncensored private provider. Free tiers are only for deliberately public text.
- **Score = 0.45 fit + 0.30 pool headroom + 0.25 reset timing.** The pool nearest its reset with headroom gets spent first.
- **The verifier is always a different model family from the worker.** If none has headroom, verify with tests and mark the result unverified.

Edit the table to match your own subscriptions.

## Configuration

`sprint.profile.json` (or `$SPRINT_PROFILE`) holds everything specific to your installation: `timezone`, `switchboard_root` (a [switchboard](https://github.com/LachieFREEDOM/switchboard) install, or `.` for the bundled recommender), `disk_path`, `notify_module` (a Python module with `deliver(subject, body, lines, slug)`), `extra_hard_words` and `lanes`. State goes to `$SPRINT_STATE` (default `./state`). Capacity readings are local files: a usage feed for the shared pool (`--grok-pct` writes one), Codex session logs, switchboard state, and a plan-credit ledger. A missing optional source makes the plan degraded, never silently wrong.

## The agent recipe

[SKILL.md](SKILL.md) is the agent-side recipe: invocation grammar, the wave loop, work sourcing, the return briefing, and "decide like the owner". Drop it into your harness's skills folder.

![You come back to one briefing: needs-you, one decision at a time, then what shipped and was verified, then capacity used. The calibration ledger and the use-it-or-lose-it nudge only suggest. They never change the run](docs/images/s6.png)

## Built and tested on

Built for and run daily on Lachie's Grok Bot fleet: a coordinator plus specialist agents sharing a weekly Grok pool, a ChatGPT/Codex plan, Claude and plan-credit API keys, with the [switchboard](https://github.com/LachieFREEDOM/switchboard) job runner. The tests run on Python 3.10 and 3.13 in CI, standard library plus pytest.

```sh
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q tests
```

## Licence

MIT © 2026 LachieFREEDOM
