---
id: "native-docker-01"
status: ready
blocked-by: []
---

# Resolve one trusted local endpoint or none

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N1

## Scope

Harden the isolated prototype resolver and exercise it through the staged executable. Honor effective config and CLI off before discovery. Validate explicit DOCKER_HOST first; otherwise allow explicit default or a provably config-free implicit default only.

**Excludes:** Reading credentials, launching context helpers, remote transports or changing production defaults.

## Acceptance criteria

A recording socket sees only the selected absolute Unix path. No discovery in off mode; no fallback for malformed, remote, inaccessible or ambiguous selections. Named contexts require an explicit override. Distinguish disabled, unavailable and successful empty inventory without a Docker CLI. Host output stays valid and errors omit secret markers.

## Validation

Run `python3 scripts/build-docker-socket-prototype.py` and use `target/docker-socket-prototype-src` for staged Blood tests. Run staged `blood test` and invoke the staged `docker --json` with an isolated home, empty PATH, conflicting overrides, config file/FIFO/symlink, missing/denied sockets and remote targets. Assert prompt completion, exact contacts and clean stdout/stderr.
