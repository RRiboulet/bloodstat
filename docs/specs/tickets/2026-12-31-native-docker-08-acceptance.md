---
id: "native-docker-08"
status: ready
blocked-by: ["native-docker-06"]
---

# Demonstrate native CLI parity and recovery under pressure

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N1, N3, N4

## Scope

Extend [v0.1.0-22](v0.1.0-22-integration.md) with recording Unix fixtures and reuse its native ARM64/x86-64 acceptance matrix. Preserve legacy stub coverage while the CLI is authoritative.

**Excludes:** Performance certification, redesigned views or a replacement for existing integration evidence.

## Acceptance criteria

Same-snapshot JSON, plain and PTY inspect agree on identity, fields and ages. Cover N1’s endpoint matrix without a CLI. Under bounded CPU pressure stall a healthy source, resize 160→40, observe host updates, stale age and responsive input, then recover with one collector. Quit, signal, disconnect and watch broken pipe promptly close FDs and restore the terminal where applicable. No secrets escape.

## Validation

Run `python3 tests/acceptance_cli.py --candidate "$CANDIDATE"` and `python3 tests/acceptance_pty.py --candidate "$CANDIDATE"` against the staged release on both native hosts. Attach sanitized failure-drill timelines, socket counts and lifecycle observations to the existing integration record.
