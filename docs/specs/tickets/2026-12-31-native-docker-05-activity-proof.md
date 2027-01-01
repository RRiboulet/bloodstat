---
id: "native-docker-05"
status: ready
blocked-by: []
---

# Prove live Docker activity in the measured session

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N5

## Scope

Extend `scripts/measure_performance.py` and synthetic drivers to correlate advancing inventory and stats/inspect observations or equivalent accepted requests with the actual measured dashboard. Retain the legacy CLI baseline path and sanitized raw evidence.

**Excludes:** Product flags, timed tracing, gate changes or counting a standalone probe as interactive evidence.

## Acceptance criteria

Accept advancing childless and legacy CLI fixtures. Reject no-op dashboards despite a successful separate probe, connect-only activity, empty workload, frozen or missing evidence and any off-mode Docker traffic. Incomplete runs exit nonzero. Include all child CPU and concurrent RSS regardless of transport.

## Validation

Run `python3 scripts/measure_performance.py --self-check`; inspect positive and negative reports for session attribution, unchanged accounting and explicit incompleteness. Keep synthetic evidence ineligible for release.
