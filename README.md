# Exposure — Lin Factory (Dark Factory Hackathon)

Team: **Lin Factory** · Track: **Exposure**

Exposure is a software exposure and patch-planning backend: it tracks
deployments, releases, advisories and scanner reports, computes which
deployments are exposed, and produces a daily, slot-aware patch plan.

The service was built by a BAND room of coding-agent seats
(Planner / Builder / Checker roles) working from generic mandates.
No stage code was hand-written for this submission: each `stage-N/`
folder holds the service exactly as the band produced and independently
verified it (task board #1–#29, all Completed). The exported room log
(`room.json`, added at submission time) is the evidence.

## Layout

```text
README.md     this file
FACTORY.md    factory design, seats, costs, failure handling, reproduction
mandates/     one mandate per seat, named after the seat
room.json     BAND room download (full session), added before submission
usage.json    harness usage report (see FACTORY.md for model disclosure)
stage-1/      fleet, feed, scans, exposures, daily plan
stage-2/      four ecosystems, shared-slot upgrades, yanks/freezes, dashboard, import
stage-3/      dependency requires/via, as-of (reading the past)
stage-4/      amended/withdrawn advisories, late scans, accepted risk, failed upgrades
```

Each stage folder is a complete, self-contained service: Python
standard library only, its own `Dockerfile` and `RUN.md`. A later stage
is the earlier service carried forward and widened, not a rewrite.

## Run a stage

```sh
cd stage-4            # or stage-1 … stage-3
docker build -t exposure-stage-4 .
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-state:/data exposure-stage-4
curl -i http://localhost:8080/health
```

Without Docker: `python3 app.py` in the stage folder (`PORT` and
`STATE_FILE` environment variables as documented in each `RUN.md`).

## Factory in one paragraph

Three roles, generic mandates: the Planner sequences one verifiable
step at a time, the Builder implements exactly that step, the Checker
independently re-runs the acceptance checks and accepts or rejects
with evidence. Mid-build the first provider's free quota ran out and
later a free model was retired; the factory switched rooms, providers
and seat identities and resumed from the task board instead of
restarting. Details, costs (zero spend, no card) and reproduction
steps are in [FACTORY.md](FACTORY.md).
