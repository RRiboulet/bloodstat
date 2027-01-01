---
id: "native-docker-09"
status: ready
blocked-by: ["native-docker-05","native-docker-06"]
---

# Verify the installed native candidate on both architectures

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N5, N6

## Scope

Use [v0.1.0-23](v0.1.0-23-budgets.md) for the actual measurements, retaining the existing CLI baseline. Build and install matching candidate releases on ARM64 and x86-64; record revision, digest, compiler, host, workload and raw sanitized results separately.

**Excludes:** Threshold changes, quick-run substitution, tracing inside measurements or release approval.

## Acceptance criteria

Each host passes off and active auto with correlated N5 evidence, all child costs included, executable <2,000,000 B, total idle CPU <1% of one core, app and concurrent tree each <20,000,000 B, frame <300 ms and input <100 ms per V2. Real 24 h history shows continued collection, responsive exit, zero monitoring writes and no progressive RSS, FD or child leak. Missing data or a miss blocks adoption.

## Validation

From the candidate tree run `blood build --release -o bloodstat`. On each native host use an explicit trusted context and nonempty workload; run `python3 scripts/measure_performance.py --candidate "$CANDIDATE" --docker both --soak-seconds 86400 --report-json "target/m8-native-$ARCH.json"` on the installed artifact. Verify 30 s warmup, 600 s per mode, 30 launches, 100 keys, outliers and full soak samples. Preserve both reports.
