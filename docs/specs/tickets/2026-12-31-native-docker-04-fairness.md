---
id: "native-docker-04"
status: ready
blocked-by: []
---

# Keep late containers progressing through stalls

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N4

## Scope

Exercise the isolated scheduler using deterministic time and scripted request outcomes. Preserve 5 s ticks, 10/15/30 s field periods, one worker and at most one in-flight request. Rotate up to 64 eligible IDs per batch and expose partial coverage at the 256-row cap within the existing schema.

**Excludes:** HTTP decoding, actual daemon load and PTY integration.

## Acceptance criteria

Later IDs progress despite a slow first ID. Outer and N4 batch deadlines win over retries. Failed or overdue fields retain last-good values with stale age; unrelated success never refreshes them. Independent backoff clears only on real recovery. Cancellation stops pending work without duplicate collectors or delayed host updates.

## Validation

Run `python3 scripts/build-docker-socket-prototype.py` and use `target/docker-socket-prototype-src` for staged Blood tests. Run staged `blood test` with 65- and 257-row fixtures, stalled first request, partial batches, elapsed deadlines, cancellation and recovery. Assert request order, maximum concurrency, coverage status and per-field timestamps.
