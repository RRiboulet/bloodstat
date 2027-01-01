---
id: "native-docker-07"
status: ready
blocked-by: ["native-docker-06"]
---

# Independently review the native candidate’s authority

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N1, N2

## Scope

Obtain independent security review of the exact candidate, including endpoint precedence, FFI capabilities, parser limits, cancellation, secret handling and staging path guards. Reuse the prototype’s previous findings and regression cases.

**Excludes:** Self-approval, production switch or tracing inside timed runs.

## Acceptance criteria

Record reviewer, revision, findings and disposition. Require no unresolved blockers, independent re-review of fixes and evidence that no unauthorized path, network connection, secret output, privilege change or mutation occurs. A prior prototype review does not satisfy this gate.

## Validation

Run build-script scratch regressions and staged hostile-socket tests. Separately trace `connect` for trusted, disabled and rejected configurations, confirming only approved local Docker contacts. Check synthetic markers across channels and symlink/FIFO regressions. Recheck changed candidate inputs.
