# bloodstat roadmap

The [v0.1.0 specification](specs/v0.1.0.md) defines release requirements. This page describes sequencing and future possibilities, not additional acceptance criteria or shipping dates.

## v0.1.0 — Daily Linux monitoring over SSH

| Order | Work | Evidence before moving on |
|---|---|---|
| M0 | Repository and CI | Pinned Blood toolchain, reproducible test and build jobs |
| M1 | Feasibility | PTY recovery and resize experiments, baseline footprint, Docker cost and timeout measurements |
| M2 | Shared metrics | Linux collectors and normalized snapshots backed by fixtures |
| M3 | Scheduler and history | Bounded retention, independent refresh, stale and recovery tests |
| M4 | Terminal engine | Responsive rendering, input, pause and terminal restoration |
| M5 | Views | Six navigable views, full-screen inspection and stable selection |
| M6 | Docker and diagnostics | Optional container collection, failure isolation and evidence-based warnings |
| M7 | Interfaces | TOML, CLI, JSON schema and NDJSON contract tests |
| M8 | Reliability | Performance report, failure drill and 24-hour soak |
| M9 | Release | Native artifacts, checksums, docs, recording and changelog |

## v0.2 candidates — Deeper inspection

Process trees, grouping and detailed resource history; container ports, logs and Compose grouping; cancellable read-only directory exploration; Docker storage accounting and deeper diagnostics. Review privacy, permissions and scan costs before expanding collection.

## Later possibilities — Agent assistance

Evaluate whether structured CLI output is sufficient before building MCP. Start with user-controlled diagnostic exports. Any future model integration must be optional, keep deterministic diagnostics usable offline, require explicit consent before transmitting data, and never execute remediation commands. No provider, server or release date is committed.
