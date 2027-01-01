---
id: "native-docker-10"
status: ready
blocked-by: ["native-docker-07","native-docker-08","native-docker-09"]
---

# Promote only the reviewed and verified native collector

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N1, N2, N3, N4, N5, N6

## Scope

Match security approval, integration results and budget records to the exact candidate being promoted. Replace production CLI collection entirely. Reconcile M2, [ticket 13](v0.1.0-13-docker.md), help, installation and validation docs and active fixtures; preserve historical baseline evidence.

**Excludes:** Public flags, automatic CLI fallback, budget waivers, release or merge authorization.

## Acceptance criteria

Block on missing, failed or mismatched evidence. Revalidate affected gates if code or build inputs change. Production auto uses only the approved worker, off makes no contact and missing CLI alone is not an error. Guidance explains explicit local DOCKER_HOST or DOCKER_CONTEXT=default selection and existing permission requirements.

## Validation

Compare promoted sources and build inputs with reviewed manifests. Run `./scripts/check-blood-format.sh`, `blood check`, `blood lint`, `blood test`, `blood build --release -o bloodstat` and both acceptance suites against `./bloodstat`. Inspect `--help`, no-CLI auto/off behavior and both native CI records before adoption.
