---
id: "native-docker-06"
status: ready
blocked-by: ["native-docker-01","native-docker-02","native-docker-03","native-docker-04"]
---

# Build a native-only candidate without switching production

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N1, N2, N3, N4

## Scope

Integrate the four isolated paths in the staged build using the existing worker, channels and scheduler. Prepare a reproducible native-only cutover tree and record its revision, build inputs and digest. Keep the current production CLI authoritative outside that candidate.

**Excludes:** Production adoption, CLI fallback, curl, extra services or public interface changes.

## Acceptance criteria

Candidate runs without Docker CLI and never spawns it. Healthy live watch advances from inventory to inspect and second-sample CPU for running rows only. Off skips discovery; failure leaves host sampling operational. No generated sources or binaries enter tracked production builds.

## Validation

Run `python3 scripts/build-docker-socket-prototype.py`, `python3 -m unittest tests/test_docker_socket_prototype.py -v` and staged `blood check`, `blood lint`, `blood test`. Compare staged `docker --json` and watch observations on an explicitly trusted local daemon; record sanitized counts and digest.
