# M8: collect local Docker metrics without the Docker CLI

**Status: design approved 2026-12-31. Production cutover remains gated on independent security review and candidate verification.**
Related: [roadmap M8](../roadmap.md), [v0.1.0 P2, C3, M2–M3, V1–V2](v0.1.0.md),
[#23 and #24 validation](../validation.md), [isolated prototype](../docker-socket-prototype.md).

## Objective and decision boundary

Keep Docker available on small Linux hosts without exceeding the existing CPU,
resident memory or binary budgets. Preserve host monitoring, privacy, existing
permissions, optional Docker, CLI/config syntax, JSON schema and dashboard behavior.
These are existing requirements. **Approved change:** replace the CLI collector
for `docker=auto` with the hardened in-process Blood Unix socket collector, without
a CLI fallback. At cutover this amends M2's CLI source and the missing-CLI expectation in
[ticket 13](tickets/v0.1.0-13-docker.md), which explicitly excluded direct sockets.
Reconcile those documents, help, installation guidance and acceptance fixtures in
the adoption review. Until cutover the production CLI collector remains authoritative.

## Verified baseline at `f9c1237`

`docker.blood` resolves an endpoint once and spawns staggered CLI helpers. The
[ARM64 baseline](../validation.md#arm64-m8-baseline-2026-12-31-24) measured 1.2154%
of one core and 43,581,440 B concurrent tree RSS over 600 s in auto mode. The
Docker child alone contributed 31,748,096 B at peak. Slower polling cannot make
that sample fit. Off passed (0.5969%, 11,177,984 B tree).

The isolated template built with Blood 0.0.26; eight socket and three staging tests
passed. On ARM64 with explicit default context and four containers (three running),
a separate 30 s warmup + 120 s auto probe measured 0.6096%, 7,376,896 B tree and
1,706,176 B executable. A separate live watch observed restart counts for four and
CPU/memory for three. These are **not matched release runs**: the harness exited 1
because it requires a `docker` child. Local ignored records: `target/m8-arm64-full.json`
and `target/m8-native-investigation/{benchmark,live-evidence-summary}.json`.

## Requirements and acceptance

### N1 — Choose one local endpoint or none

`--docker off` or effective config `off` bypasses even discovery. In auto, retain
Bloodstat's explicit `DOCKER_HOST` precedence and validated absolute `unix:///`
paths only. Otherwise accept `DOCKER_CONTEXT=default` or an implicit default only
when client config is provably absent; use `/var/run/docker.sock`. Reject named
contexts, ambiguous config, inaccessible paths and unsupported schemes without
contacting another endpoint. Never read credentials, invoke context helpers or
silently substitute the default daemon. Explain how to select a trusted local
socket explicitly. Missing CLI alone is no longer an error.

**Check — resolver and installed CLI:** `blood test` plus `python3 tests/acceptance_cli.py --candidate ./bloodstat` with an isolated home, recording Unix sockets,
empty CLI PATH, both overrides, config file/FIFO/symlink, denied/missing socket,
remote and malformed endpoints. Assert exactly the intended endpoint or no contact,
no blocking config read, disabled vs unavailable vs successful empty inventory,
valid host output and no secret marker in stdout/stderr.

### N2 — Bound the authority and cost of each request

Only the Docker worker may open a Docker socket. Use nonblocking Linux Unix I/O,
minimum required FFI capability and fixed HTTP GET targets: `/version` for discovery,
then versioned `/containers/json?all=1`, `/containers/{id}/json` and
`/containers/{id}/stats?stream=false&one-shot=true`. Require full 64-hex IDs from
inventory. Select the highest common **tested** API version within daemon min/max;
reject malformed or disjoint ranges. Cache per daemon, renegotiate on incompatible
response after backoff. No TCP, DNS, redirects, proxy, shell, mutation or elevated
permissions. Existing socket access is powerful; GET-only is an application rule,
not a daemon permission boundary.

Cap each response at 1 MiB including framing, enforce bounded parsing and an
absolute batch deadline including connect, headers, body and decoding. Discard
unneeded fields immediately; never expose or persist payloads, endpoints, labels,
environment, arguments, logs or daemon errors. Close descriptors on every path.

**Check — fake Unix server and security review:** `blood test` records exact requests
for overlapping/disjoint API ranges, daemon replacement, hostile IDs, redirects,
fragmented/chunked, oversized, malformed and stalled replies. Inject secret markers;
assert bounded failure, redaction and stable FD counts after repeated cancellation.
Trace `connect` in a separate live run: only approved local Docker endpoints for
this collector. Independent security review of FFI, parser, staging and endpoint
selection must pass before production adoption.

### N3 — Preserve metric meaning and identity

The worker owns bounded last-good rows, observation times and CPU baselines keyed
by full ID. Preserve public identity formatting and existing output fields. Include
stopped containers; collect stats only for running ones. Inspect supplies restart
count and health when present. No health check is not unhealthy. Validate response
identity; a disappearing container or mismatched response cannot update another row.
Never treat absence, denial, truncation or a failed request as an empty success.

Use [Docker CPU deltas](https://docs.docker.com/reference/api/engine/version/v1.57/operations/ContainerStats/)
with valid previous counters or the previous per-ID sample. Missing first sample,
reset or nonpositive system delta yields null; a valid zero CPU delta yields zero.
Invalidate baselines on disappearance, restart or daemon change. Match [Docker's
memory accounting](https://docs.docker.com/reference/cli/docker/container/stats/)
for cgroup v1/v2; preserve nulls and avoid unsigned underflow.

**Check — parser, model and output:** `blood test` exercises two successive samples,
zeroed previous counters, reset, ID reuse by name, 404, missing fields, no health
check and both cgroups. Compare deterministic same-snapshot JSON, plain and PTY
inspect values and ages. Live watch must progress from inventory to inspect and
second-sample CPU without manufacturing values for stopped containers.

### N4 — Remain responsive, fair and recoverable

Keep one worker, one in-flight request, 5 s scheduler ticks and existing staggered
inventory/stats/inspect periods (10/15/30 s). Bound discovery to 1 s and respective
batches to 1.5/4/2 s, respecting the outer scheduler deadline. Cancellation must
interrupt waits. Rotate eligible IDs across batches (max 64 per batch); report
partial coverage at the 256-row inventory cap, never silently imply completeness.
Keep unrefreshed field ages honest. A failed or overdue refresh retains last-good
data as stale with age; back off independently and clear staleness only on actual
recovery. Healthy host frames must not depend on Docker progress.

**Check — scheduler fixtures and PTY:** use deterministic clocks and 65/257-row
fixtures, including a slow first ID. Verify later IDs make progress, no overlap,
no fabricated freshness and explicit partial status within the existing schema.
Run `python3 tests/acceptance_pty.py --candidate ./bloodstat` against a fake socket:
healthy → stall under bounded CPU pressure → resize 160 to 40 columns → recover.
Observe host updates, stale age, responsive keys, one recovered collector and clean
terminal/FD shutdown on quit, signal, disconnect and watch broken pipe (CLI suite).

### N5 — Prove active collection without weakening accounting

Replace CLI-only proof for native candidates with positive **interactive-session**
evidence: observe advancing inventory and stats/inspect timestamps for known running
fixtures in the measured process, or equivalent correlated accepted socket requests.
A separate successful `docker --json`, absence of children or a connection alone
is insufficient. Empty inventory is a functional success, not workload evidence.
Off must show no Docker activity. Retain legacy helper checks for CLI baselines and
count all child costs for either transport. Keep tracing outside timed benchmarks.

**Check — harness:** `python3 scripts/measure_performance.py --self-check` must reject
a no-op dashboard with a successful standalone probe, frozen observations, missing
proof and off-mode traffic. Accept a genuinely advancing childless collector and a
legacy CLI fixture. Retain raw sanitized evidence and fail incomplete runs explicitly.

### N6 — Meet unchanged release gates

**Check — installed release on native ARM64 and x86-64:** follow [validation](../validation.md)
and v0.1.0 §6. Run `blood build --release -o bloodstat`, then on each architecture
`python3 scripts/measure_performance.py --candidate ./bloodstat --docker both --soak-seconds 86400 --report-json target/m8-native.json`
with explicit trusted local context and a recorded nonempty workload. Preserve
separate reports. Use 30 s warmup, 600 s measurement per mode, 30 launches and 100
keys; record revision, compiler, host, workload, misses and raw samples. Require
<2,000,000 B executable, <1% total one-core CPU, <20,000,000 B each app and
concurrent tree peak RSS, first frame <300 ms and input <100 ms per V2, responsive
exit and zero monitoring writes. Inspect the real 24 h history for RSS growth,
FD/child leaks, stalled collection, writes and responsive exit. A quick run or
missing evidence cannot pass. Any miss blocks release pending resolution or a
separately reviewed change; no threshold changes here.

## Non-goals, approved decisions and remaining risks

No remote/TLS Docker, new public flags, extra daemon, curl dependency, CLI fallback,
container operations, dashboard redesign, ticket creation or release authorization.
The prototype's unversioned paths, sequential fan-out, connect backlog behavior
and silent row cap are not approved production defaults.

- **Compatibility approved:** follow N1. For ambiguous configuration or named
  contexts, require explicit selection via a validated local `DOCKER_HOST` or
  `DOCKER_CONTEXT=default`. Never guess the intended daemon.
- **Replacement approved:** after independent security review and successful
  candidate verification, replace the CLI collector entirely. Do not fall back
  to the CLI on failure.
- **Evidence still needed:** establish tested API bounds across daemon versions,
  verify fairness and stale behavior under load, and investigate long-run memory
  growth. Do not infer a leak or a pass from the short prototype run.
