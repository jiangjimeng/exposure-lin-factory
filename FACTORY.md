# FACTORY.md — Lin Factory

A three-role agent factory in BAND: Planner sequences, Builder
implements, Checker independently verifies. Mandates in `mandates/`
are generic — they describe how each seat works, hands off and
rejects, and name nothing about this track — so another team can
point the same factory at a different brief.

## Seats

| Seat | Role | Harness | Model |
|---|---|---|---|
| planner2 | Planner | Kilo | kilo/meta/muse-ember-1.1:free |
| builder2 | Builder | Kilo | kilo/meta/muse-ember-1.1:free |
| checker2 | Checker | Kilo | kilo/meta/muse-ember-1.1:free, later kilo/kilo-auto/free |
| planner3 | Planner (replacement) | Kilo | kilo/kilo-auto/free |
| builder3 | Builder (replacement) | Kilo | kilo/kilo-auto/free |

Earlier practice seats (planner/builder/checker on GitHub Copilot)
built stage 1 in a first room; when Copilot's free quota ran out the
work moved to a new room (fdcc54b5-bce8-4583-80ea-1949691900ba) with
planner2/builder2/checker2 on Kilo's free tier. When the free model
`kilo/meta/muse-ember-1.1:free` was retired mid-run, planner2/builder2
could no longer start, so planner3/builder3 replaced them in the same
room and checker2 switched model. Every seat has a mandate file named
after it. Seats share a harness; roles never share a verdict — the
Builder cannot accept its own work.

## Design choices

- **Responsibility split.** Planning, building and checking are
  different seats. "Claimed done" and "verified done" are separate
  events; the Checker re-runs acceptance checks itself, including
  edge and negative cases, and posts Accepted/Rejected with evidence.
- **One verifiable step at a time.** The Planner breaks a stage into
  small steps, each with goal, inputs, outputs and an acceptance
  check written before work starts. Rejection returns a reproducible
  gap list; the Planner re-plans instead of resending the same order.
- **Board as state.** The room task board (#1–#29, all Completed for
  stages 2–4 build + verification) is the single source of progress,
  which is what made provider/room/seat switches resumable.
- **Generic mandates.** Track detail lives only in the dispatched
  brief, never in a mandate.

## How it catches and recovers from bad work

1. Incomplete handoffs (missing goal/inputs/outputs/check) are sent
   back, not guessed at.
2. The Checker verifies from the acceptance check, not the Builder's
   summary, and re-runs earlier steps when a change touches them.
3. Scope creep, silent assumptions and example-only behaviour count
   as bad work even if the code runs.
4. Recovery is reject → gap list → re-plan → fix → independent
   re-verify, in the room, so the log shows review changing the work.

## What failed, and what we did

- **Provider quota exhausted (Copilot free tier), then an anonymous
  free-tier wall (Kilo).** Switched provider, registered a free Kilo
  account (no card), resumed from the board. Rate limits (429) were
  treated as "stop and wait", never retry loops.
- **Room/seat stalls and daemon disconnects.** Old seats were retired
  (never restarted), a fresh room and seat identities took over.
- **Free model retired mid-run.** Two seats could not start on the
  saved model; replacement seats (planner3/builder3) joined the same
  room and finished the board. The failure and recovery are in the
  room log, not edited out.

## Costs and time

- **Spend: 0.** All seats ran on free tiers (GitHub Copilot free,
  then Kilo free models); no payment method was ever added.
- `usage.json` is the harness usage report; it only reads Claude
  Code / Codex session logs, and this factory used neither, so it
  legitimately reports `sessions: 0, models: {}`. Actual models are
  disclosed in the seat table above and in each mandate header.
- Wall-clock: stage 1 on 2026-12-15, stages 2–4 built and verified
  2026-12-15 → 2026-12-16, including quota waits and disconnect
  recovery. Human input was dispatch, provider/room recovery, and
  submission packaging; step-level steering stayed in the room.

## Reproduce

1. Create a free BAND account; install BAND Desktop (or run the BAND
   CLI/daemon headless) and sign in.
2. Create at least three coding-agent seats (Planner, Builder,
   Checker identities), each with the matching mandate from
   `mandates/` as its instructions; set the `Harness:`/`Model:`/
   `Provider:` header lines to what the seat actually runs.
3. Put the seats in one room; confirm each can `@handle` the others
   and reply in both directions.
4. Dispatch the brief to the Planner seat only. Let the board drive:
   Planner assigns one step, Builder implements and self-checks,
   Checker independently verifies and accepts/rejects with evidence.
5. On quota/rate-limit: stop, wait or switch free provider/seat
   identity, resume from the board — do not restart retired seats.
6. When all steps are Accepted, download the room (Band console →
   Sessions → room ⋮ → Download → **Download full session**), save it
   unchanged as `room.json`, run `harness check`, and submit the
   public repository with presentation and video.
