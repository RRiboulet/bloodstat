---
id: "native-docker-03"
status: ready
blocked-by: []
---

# Preserve identity and resource semantics across samples

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N3

## Scope

Drive the prototype decoder and bounded worker-owned last-good row, age and counter state with recorded synthetic responses keyed by full ID. Preserve public identity formatting and schema.

**Excludes:** Transport, scheduling and dashboard redesign.

## Acceptance criteria

Include stopped rows without requesting stats for them. Validate identity; 404, mismatch, missing health checks and failed/partial reads never fabricate health, zeroes or empty success. Inspect supplies restarts and health. Use valid Docker previous counters or saved per-ID deltas; missing baseline, reset or nonpositive system delta yields null, valid zero yields zero. Invalidate on restart, disappearance or daemon change. Apply cgroup v1/v2 cache subtraction without underflow.

## Validation

Run `python3 scripts/build-docker-socket-prototype.py` and use `target/docker-socket-prototype-src` for staged Blood tests. Run staged `blood test` with paired samples, zeroed precpu, reused names, missing fields, counter rollback, changed daemon and cache larger than usage. Compare snapshot fields, nulls and ages against expected rows.
