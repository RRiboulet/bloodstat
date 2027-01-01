---
id: "native-docker-02"
status: ready
blocked-by: []
---

# Negotiate and bound read-only Engine requests

Parent: [M8 native Docker collector](../2026-12-31-native-docker.md)\
Requirements: N2, N4

## Scope

Use a supplied validated socket and the isolated worker transport. Establish tested API bounds across daemon versions. Allow GET /version and only N2’s three versioned targets with full 64-hex IDs. Select the highest common tested version, cache per daemon and renegotiate incompatibility after backoff.

**Excludes:** Context selection, metric mapping, TCP, DNS, proxies, redirects, shell, mutations or added privileges.

## Acceptance criteria

Only the worker opens sockets with minimal FFI. Reject malformed/disjoint ranges and hostile paths before data requests. Bound each response including framing to 1 MiB and limit parsing. Nonblocking connect through decoding obeys discovery 1 s and shared inventory/stats/inspect 1.5/4/2 s deadlines, outer deadline and cancellation. Close every FD and discard sensitive fields without logging bodies or daemon errors.

## Validation

Run `python3 scripts/build-docker-socket-prototype.py` and use `target/docker-socket-prototype-src` for staged Blood tests. Run staged `blood test` with recording fake sockets for exact verbs/paths, overlapping ranges, replacement, backlog, fragmented/chunked, oversized, malformed, redirected and stalled replies. Inject secrets; check output and FD counts after repeated cancellation. Record live version compatibility separately.
