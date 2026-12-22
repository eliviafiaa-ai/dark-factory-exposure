# Dark Factory — Exposure (Stages 1–4)

Team: zieskaz (solo) · Track: Exposure · Dark Factory Hackathon (Starfield Labs × BAND)

A three-seat software factory built in BAND — planner, builder, reviewer — built the
Exposure service through stage 3 from a single human dispatch, with no steering during
the run. During stage 4 the shared model-provider quota was exhausted; stage 4 code
written by the builder seat was then verified and finished outside the room (see
FACTORY.md, "What failed") and is submitted with that disclosure.

## How to read this repository

- `FACTORY.md` — the factory: seats, design choices, costs, failure handling.
- `mandates/` — one generic mandate per seat (planner, builder, reviewer), each naming
  its harness and model.
- `room.json` — the full BAND room download for the submitted run (unchanged).
- `usage.json` — model token usage for the run.
- `stage-1/` … `stage-4/` — each a complete, buildable service for that stage
  (Dockerfile, RUN.md, source). Stage N extends stage N−1.

## Run a stage

Follow that folder's `RUN.md`, e.g.:

```sh
cd stage-3
docker build -t exposure-stage-3 .
docker run --rm -e PORT=8080 -p 8080:8080 -v exposure-data:/data exposure-stage-3
curl -i http://localhost:8080/health
```

Each service uses only the Python standard library at runtime and makes no outbound
network calls.

## What was built

- **Stage 1** — deployments, releases, advisories, scans, exposures with fix-by days,
  and the daily patch plan. Accepted by the reviewer after a fix rejecting forged
  state imports; sample suite 8/8 direct plus additional probes.
- **Stage 2** — packages from four ecosystems with their own version ordering, upgrades
  sharing a maintenance slot, and the operations dashboard. Builder and reviewer probes passed.
- **Stage 3** — releases that require other packages, top-level packages behind an
  exposure, and reading exposures as of an earlier day. Independent review found a real
  defect (replayed idempotent response bytes mismatched after import from stage 2);
  the builder fixed it and the reviewer re-verified before acceptance.
- **Stage 4** — advisory amendments/withdrawals, late exploit flags, late scans,
  reading what was known (`known`/`as_of`), accepted risk, and failed upgrades.
  Written by the builder seat; verified/finished after the quota failure as disclosed
  in FACTORY.md.
