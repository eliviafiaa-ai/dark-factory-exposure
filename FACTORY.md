# FACTORY.md — a three-seat dark factory

## Seats

Three distinct BAND seats, all running the same harness and model (seats may share both):

| Seat | Owns | Mandate |
|---|---|---|
| Planner (lead) | Sequencing, decomposition, self-contained handoffs, final report | `mandates/planner.md` |
| Builder | Implementation, self-verification, small commits with evidence | `mandates/builder.md` |
| Reviewer | Independent verification against the full spec, probes beyond shipped checks | `mandates/reviewer.md` |

Harness: Codex · Model: gpt-6-luna (all three seats).

The mandates are generic: they describe how each seat works — ownership, handoff format,
evidence requirements, rejection rules — and name nothing about the track. The same three
mandates could be pointed at a different problem unchanged.

## How the run worked

- One human dispatch named the task, the spec files, the result repository, and the folder
  layout. After that dispatch there was no human steering, approval, debugging hint, or rerun.
- The planner opened each stage's spec only when that stage started, split it into work
  items, and sent self-contained handoffs (complete task + complete spec text, split into
  numbered parts when long) addressed by literal @handle.
- The builder implemented inside the named stage folder only, verified with the checks the
  handoff named, committed in small steps, and posted the full committed revision in the room.
- The reviewer re-read the spec, ran the checks independently against the exact posted
  revision, and probed requirements the shipped checks do not exercise.
- A stage was accepted only after reviewer approval with evidence. Rejections routed the
  concrete failure back through the room; fixes came back as new revisions and were
  re-verified by the reviewer, never edited by the reviewer.

## Design choices and what they cost

- **Same harness/model for all seats.** Simplest setup and one quota to manage — but a
  shared quota is a single point of failure, and it is exactly what stopped this run
  (below). A production factory should give the reviewer an independent provider.
- **Evidence-or-reject.** Every claim had to carry commands, output, files changed, and the
  committed revision. This cost tokens and wall-clock, and bought real defect detection:
  review caught a forged-state-import weakness in stage 1 and a replayed-response byte
  mismatch on stage-2→3 import in stage 3; both were fixed and re-verified in-room.
- **One heavyweight check at a time.** Avoided machine overload and timing flakes, at the
  cost of parallelism during check runs.
- **Standard-library-only services.** Each stage folder builds a self-contained image with
  no runtime network dependency, so judges' isolated runs match local behaviour.
- **Generic mandates, spec in the room.** Track detail lived only in handoffs, keeping the
  factory reusable; the cost is long handoff messages, split into numbered parts.

## Measured cost and time

From `usage.json` (Codex session logs for the run):

- Model: gpt-6-luna, 9 sessions
- Output tokens: 457,087 · Input tokens: 1,575,308 (85,992,601 cache-read)
- Run window: 2026-12-21 17:35–19:56 UTC (first to last session activity)
- Result: stages 1–3 completed and band-verified; stage 4 code was written by the
  builder seat but not committed or reviewed when the run stopped (see below).

## How the factory catches and recovers from bad work

1. Builder self-checks before claiming done — never weakening or special-casing a check.
2. Reviewer independently re-runs checks on the exact revision and probes unshipped
   requirements (restart, concurrency, state transfer, spec corners).
3. Rejection names the concrete failing behaviour and the spec clause; the builder fixes,
   re-runs, and returns a new revision; the reviewer re-verifies before approving.
4. The planner refuses acceptance without reviewer evidence and records blockers with
   evidence instead of asking the human mid-run.

This loop changed the work twice in the submitted run (stage 1 forged-import fix,
stage 3 replay-byte fix), which is the point: review is a gate, not a courtesy.

## What failed

- **Shared provider quota exhausted during stage 4** (limit until 20 Jan 2027). All three
  seats shared one account, so planner and reviewer stopped with the builder.
  A replacement seat on a second provider (OpenCode + Xingchiapi, approved by the human)
  was attempted on 2026-12-22 and failed: that gateway now rejects API clients
  (`client_not_allowed`, chat completions disabled), so no seat could run on it and no
  credit was spent. Stage 4 was therefore verified and finished outside the room by a
  replacement reviewer process, with defects fixed and re-probed before commit; this is
  disclosed here rather than presented as band work. Stages 1–3 remain pure band work.
- **Official harness could not run in our VM** (containers could not start:
  `setns operation not permitted`, cgroup limits). Verification inside the run used the
  direct sample suite, HTTP probes, and Docker builds; judges run the harness in their
  own environment. This is stated plainly so the evidence is not overstated.
- **Infrastructure interruption mid-run** (VM restart during stage 2 review). The factory
  infrastructure was restored and one infrastructure notice was posted to the room; the
  task and design were not changed by a human.

## Standing this factory up

1. Create three BAND seats (planner, builder, reviewer) and confirm @handle messages
   reach each seat and get replies.
2. Give each seat its mandate from `mandates/` (update the Harness/Model lines to what
   each seat actually runs).
3. Prepare an empty result repository and a workspace with the task specs.
4. Dispatch once: task, spec locations, result repository path, folder layout, and the
   rule that each stage's material opens only when that stage starts.
5. Do not steer. Accept the coordinator's final report, download the room as `room.json`,
   record `usage.json`, and submit.
