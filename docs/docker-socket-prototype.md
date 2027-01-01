# Native Docker socket collector candidate (isolated prototype staging)

Status: **isolated staged candidate, not production code and not release
evidence**. Design is approved in the [M8 native Docker collector
spec](specs/2026-12-31-native-docker.md); production cutover remains gated on
independent security review and candidate verification.
Ticket [v0.1.0-13](specs/tickets/v0.1.0-13-docker.md) excludes direct socket
implementation from the production CLI, so this candidate leaves the
production executable surface, flags, help, configuration, JSON schema and
Docker CLI adapter unchanged. `./bloodstat` remains authoritative, no default
switch is made, and no new public CLI flag or environment variable is
introduced. The staged `--native-docker` acceptance flag and
`--native-docker-observer` measurement flag are test-harness options only.

## Security review status

Review findings against the isolated prototype revisions are addressed in the
current candidate:

1. **Unbounded Docker config read / unused deadline — fixed.** The candidate
   never opens or reads `config.json`. Resolution only checks path presence
   with `exists`/stat. An implicit default context is accepted only when the
   config path is provably absent; if `config.json` exists (regular file,
   directory, FIFO or symlink) or its absence cannot be determined, resolution
   fails closed with `context_explicit_required` and requires explicit
   `DOCKER_CONTEXT=default` or a validated `DOCKER_HOST`. A FIFO config path
   therefore cannot block and file contents cannot cause unbounded
   allocation. The unused `context_deadline_ns` field was removed.
2. **Build-script stage guard — fixed.** The builder no longer accepts custom
   `--stage-dir` or `--output` options. Stage and output are fixed under the
   repository `target/` directory; the repository target, stage directory,
   entries inside an existing stage tree, and output path are rejected when
   they are symlinks or not real directories/files before any deletion, copy
   or build. Hard-linked output paths are rejected during preflight and again
   immediately before the build.
3. **Empty `DOCKER_HOST` fallback — fixed.** A set-but-empty `DOCKER_HOST` is
   rejected with `invalid_local_endpoint` without consulting context, config
   or the implicit default socket. Whitespace-only values remain rejected the
   same way.
4. **Pre-connect API range — fixed.** The defense-in-depth target allowlist
   now independently enforces tested API major 1, minors 1.41–1.56 using the
   shared constants, instead of accepting any parsed major/minor pair.
5. **One-shot worker boundary — fixed.** Staged code replaces the one-shot
   `SocketDockerCollector.from_config` + `collect` pair in `main.blood` with a
   forked Docker-worker helper (`socket_docker_collect_once`) using
   `std.tasks` fork/join. One-shot and watch socket I/O therefore execute only
   in forked Docker worker tasks; deadlines and the returned one-shot metrics
   are unchanged. The production checkout keeps the legacy CLI collector and
   is not patched.
6. **Staged authority narrowed where Blood 0.0.26 allows.** The staged
   builder propagates required socket-worker needs rows through staged
   callers, removes `std.sys.Net.Live` from the explicit process provide in
   favor of default `Net` wiring via `main` needs, and leaves only
   `std.os.Libc` added to the explicit process provide. Blood 0.0.26 requires
   package-level `ffi: Ffi {}` for `std.os.Libc`, so that grant remains staged
   only; the production package stays FFI-free.

These fixes have script and staged-source regression tests. The earlier
prototype review is **not** the independent security review required for this
candidate ([ticket 07](specs/tickets/2026-12-31-native-docker-07-security.md));
review of the exact candidate revision, with findings and live `connect`
evidence, is still required. This candidate remains unwired and is not release
evidence.

## Files and build isolation

| File | Purpose |
|---|---|
| `prototype/docker_socket.blood.template` | Current isolated native collector candidate, forked-worker one-shot helper, and fake-socket/config tests: endpoint resolution, versioned API discovery, bounded HTTP/parsing, rotating batches and cleanup. The `.template` suffix keeps the production package from compiling it. |
| `scripts/build-docker-socket-prototype.py` | Stages a temporary source copy at the fixed path `target/docker-socket-prototype-src`, enables `ffi: Ffi {}` there (required by Blood 0.0.26 for `std.os.Libc`/`std.os.unix_connect_nonblocking`), copies the template as `docker_socket.blood`, swaps `DockerCollector` only in staged `main.blood`/`workers.blood`, replaces the one-shot collector pair with the forked-worker helper, and narrows staged provides/needs. Builds the fixed path `target/bloodstat-docker-socket`. Only `--check-only` remains. |
| `tests/test_docker_socket_prototype.py` | Scratch-repository regression tests for removed custom path options, symlink and hard-link rejection before deletion/copy/build, staged worker confinement, and fixed `target/` staging. |
| `tests/native_docker_fixture.py` | Recording synthetic Unix-socket HTTP/1.1 fixture used by the acceptance harness (`--native-docker`); no real daemon or CLI is contacted. |
| `scripts/measure_performance.py` | Performance harness with the opt-in `--native-docker-observer` read-only local proxy and positive native activity evidence; see [validation](validation.md#native-docker-candidate-m8). |

Nothing under the repository root changes for production builds. The staged
candidate binary has the same CLI, help text, config, JSON schema and worker
cadence as `./bloodstat`; only the Docker source transport changes. Removing
the candidate files, their tests and these documents reverses the change
completely.

## How to run

```sh
# Stage, type-check and build the isolated candidate (fixed paths only)
python3 scripts/build-docker-socket-prototype.py

# Build-script path/symlink/hard-link and staging regression tests (scratch repositories)
python3 -m unittest tests/test_docker_socket_prototype.py -v

# Staged checks and tests (includes socket prototype fixtures)
(cd target/docker-socket-prototype-src && blood check && blood lint && blood test)

# Live local candidate check. Hosts with ~/.docker/config.json or
# $DOCKER_CONFIG/config.json require explicit default (or DOCKER_HOST).
DOCKER_CONTEXT=default ./target/bloodstat-docker-socket docker --json
```

`target/` is gitignored. Do not commit `target/`. CLI/PTY acceptance and
`--native-docker-observer` measurement commands are in
[validation.md](validation.md#native-docker-candidate-m8).

## Transport and safety policy (current candidate)

- **Local endpoint only (N1).** `--docker off` or config `docker = "off"`
  skips even discovery and contacts nothing. In auto mode, explicit
  `DOCKER_HOST` takes precedence: only absolute `unix:///` paths up to the
  Linux `sun_path` limit (107 bytes) with no embedded whitespace or control
  bytes are accepted; set-but-empty and whitespace-only values are rejected
  with no fallback to context, config or default socket. `tcp`, `http`,
  `https` and `ssh` return `remote_endpoint_rejected`; other schemes return
  `unsupported_endpoint_rejected`; malformed values return
  `invalid_local_endpoint`. Rejected endpoint values are never echoed.
- **Fail closed on contexts without reading config.** No Docker CLI or
  context helper is run, and Docker client config contents are never read.
  Without `DOCKER_HOST`, `DOCKER_CONTEXT=default` explicitly selects
  `/var/run/docker.sock`; any other nonempty context returns
  `context_unsupported`. An implicit default checks only whether
  `$DOCKER_CONFIG/config.json` or `$HOME/.docker/config.json` exists:
  - provably absent config accepts `/var/run/docker.sock`;
  - an existing file, directory, FIFO, symlink or dangling symlink, a stat
    error, or no locatable config path (`DOCKER_CONFIG` and `HOME` empty or
    unset) fails closed with `context_explicit_required`;
  - explicit `DOCKER_CONTEXT=default` bypasses config checks.
  Existence checks never open the path, so a FIFO cannot block resolution.
- **API discovery and tested version policy (N2).** The first collection
  requests `/version` with a 1 s discovery deadline. `MinAPIVersion` and
  `ApiVersion` must be strict `major.minor` values. The candidate's tested
  range is major 1, minors 1.41–1.56; it selects the highest common version
  inside the daemon's reported range. Malformed, missing or inverted ranges
  return `invalid_response`; a range disjoint from the tested range returns
  `api_version_unsupported`. The pre-connect target allowlist independently
  accepts only tested major 1, minors 1.41–1.56, using the same constants. The
  negotiated version is cached and all data requests use versioned paths:
  `/v<major>.<minor>/containers/json?all=1`,
  `/v<major>.<minor>/containers/<64-hex-id>/json`, and
  `/v<major>.<minor>/containers/<64-hex-id>/stats?stream=false&one-shot=true`.
  HTTP 400 maps to `api_incompatible`, clears negotiation and CPU baselines,
  and retries discovery with backoff (2 s base, doubling to a 30 s cap). No
  version outside the tested range is guessed and there is no CLI fallback.
- **Allowlisted GET only.** Only `/version` and the fixed versioned GET targets
  above, within tested API major 1, minors 1.41–1.56, are accepted. Container
  IDs are exactly 64 hexadecimal characters; short IDs and path injections are
  rejected in inventory parsing and target construction, and a
  defense-in-depth allowlist checks every target before connecting. No TCP,
  DNS, proxy, redirects, shell, mutation or elevated permissions are used.
  GET-only is an application policy, not a Docker daemon permission boundary;
  socket access remains powerful.
- **Worker-confined socket I/O in staged code only.** The staged builder
  replaces the one-shot collector call pair with `socket_docker_collect_once`,
  which uses `std.tasks` fork/join to run collection in a Docker worker task;
  watch paths already fork `docker_worker_loop`. Staged needs rows propagate the
  worker requirements to their callers. The staged explicit process provide is
  narrowed to `std.os.Libc` (plus existing task/env providers), while `Net`
  uses default main wiring; `ffi: Ffi {}` remains required by Blood 0.0.26 for
  `std.os.Libc`. The production checkout remains unmodified and uses the CLI
  collector.
- **Nonblocking connect, deadlines and cancellation.** Uses
  `std.os.unix_connect_nonblocking` with `std.sys.Poll`/`std.sys.Net`, never a
  blocking connect. `EINPROGRESS`/`EAGAIN` (for example a full accept backlog)
  is retried in 10 ms cancellable slices until the deadline instead of failing
  immediately. Phase deadlines are 1 s discovery, 1.5 s inventory, 4 s stats
  and 2 s inspect, also bounded by the 4 s attempt deadline. Cancellation is
  checked before requests and between poll slices.
- **Bounded replies and safe reasons.** Headers are capped at 64 KiB and raw
  response bytes at 1 MiB (`output_limit`); conflicting chunked and
  content-length framing, duplicate lengths, invalid headers and trailing
  bytes are rejected. Any 3xx status returns `redirect_rejected` and is never
  followed. 401/403 map to `permission_denied`, 404 to `not_found`, 408/504 to
  `timeout`, other non-200 statuses to `http_error`. Response bodies, headers,
  daemon errors and endpoint values are never emitted in reasons or output.
- **Fairness, caps and backoff (N4).** Inventory parsing caps input at 4096
  elements and retains at most 256 rows; more than 256 rows reports
  `partial_coverage` rather than silently implying completeness. Stats and
  inspect rotate cursors across eligible rows, issuing at most 64 container
  requests per batch; stats runs only for running containers while inspect
  covers all inventoried rows. Unrefreshed fields keep their prior values and
  ages. Field failures use bounded exponential backoff up to 60 s; failures
  retain last-good rows as stale and clear staleness only on recovery.
- **Descriptors and cleanup.** Every request closes its socket and poller on
  all paths, including timeout, cancellation, redirect, parse failure and
  output-limit errors. Fake-socket tests cover repeated requests/cancellations
  and descriptor stability.
- **No raw secrets.** Only sanitized container name/status, state, health,
  restart count, CPU and memory fields reach the existing metrics model.
  Full inspect bodies, environment, arguments, logs and labels are not
  retained or rendered.

## Build-script path policy

- Stage is fixed to `target/docker-socket-prototype-src`; output is fixed to
  `target/bloodstat-docker-socket`. Custom destructive `--stage-dir` and
  `--output` flags were removed and are rejected by argparse.
- The repository root, repository `target/`, stage directory, output path and
  every entry inside an existing stage tree are checked. Symlinks, hard-linked
  output paths, and path escapes outside the real `target/` directory abort
  before the stage tree is deleted, source files are copied, or the build is
  started. The output path is checked again immediately before `blood build`
  to reject a hard link introduced during staging/check.
- Existing stage trees are only removed after the symlink scan; files are then
  staged into a newly created real directory under `target/`.

## Data semantics

- Inventory parses `Id`, `Names[0]`, `State` and `Status` from the versioned
  `/containers/json?all=1` target. Names and status strings are sanitized;
  health is derived from status text `(healthy)`, `(unhealthy)` and
  `(health: starting)`, matching the production CLI adapter. Duplicate IDs or
  malformed entries fail the response rather than updating rows.
- Inspect parses `Id` (must equal the requested full ID), `State.Status`,
  `State.Health.Status` when present, and `RestartCount`. Absent health checks
  remain unknown/not unhealthy. A mismatched or malformed inspect response is
  `invalid_response` and does not overwrite rows. HTTP 404 sets an inspect
  failure and retains last-good fields rather than reporting healthy/zero.
- Stats parses `cpu_stats` and `precpu_stats`, `memory_stats.usage`,
  `memory_stats.limit`, and cgroup v1/v2 `total_inactive_file`/`inactive_file`
  cache subtraction (no unsigned underflow). CPU percentage uses Docker's
  `(cpu_delta / system_delta) * online_cpus * 100` formula. Zeroed one-shot
  `precpu_stats` fall back to the previous full sample per container; the
  first sample therefore leaves `cpu_percent` null rather than reporting
  zero, and it becomes available on the next valid sample. Reset or
  nonpositive system deltas yield null while a valid zero delta yields zero.
  Missing memory fields stay null, never zero; stats are collected only for
  running rows, and restart/state/daemon changes clear CPU baselines.
- Cadence, scheduler coordination, off/denied/stale/unavailable/collecting
  state rules, stale age, worker channel, worker cancellation and `--docker
  off` behavior are inherited unchanged from the production collector
  orchestrator (inventory 10 s, stats 15 s, inspect 30 s, scheduler Docker
  cadence 5 s, stale at twice inventory cadence). Rotation and partial
  coverage keep unrefreshed fields honest; partial coverage is exposed in the
  existing reason field.

## Historical validation run for the first prototype (superseded)

The results below were collected for an earlier unversioned prototype revision
before the current candidate and native acceptance harness. They are retained
for historical context only, are not current candidate status, and are not
acceptance or release evidence.

Run at that time on an ARM64 host with Blood 0.0.26 and local Docker 29.9.2
(9 containers: 8 running, 1 exited). These are prototype smoke results, not
full V2 acceptance or release evidence. This validation was rerun after both
security-review fixes.

- `./scripts/check-blood-format.sh prototype/docker_socket.blood.template`:
  pass; production formatting (`./scripts/check-blood-format.sh`) and
  production `blood test` (125/125 passed) unchanged.
- Build-script scratch regression tests:
  `python3 -m unittest tests/test_docker_socket_prototype.py -v` -> 3/3
  passed (removed options rejected, symlink target/stage/stage-entry/output
  rejected with outside files preserved, fixed staging under real `target/`).
- Isolated build: `python3 scripts/build-docker-socket-prototype.py` staged,
  checked and built `target/bloodstat-docker-socket` (1,444,032 bytes).
- Staged prototype tests: `(cd target/docker-socket-prototype-src &&
  blood test -k "socket prototype")` -> 8/8 passed, covering endpoint/target
  allowlists, HTTP/chunked/redirect/limit decoding, parser semantics, fake
  socket end-to-end inventory+stats+inspect, timeout/redirect/denied/malformed
  response/missing socket/remote endpoint/unsupported context/cancelled/off,
  descriptor cleanup, and implicit-default config fail-closed behavior
  including a real FIFO config that must not block and explicit
  `DOCKER_CONTEXT=default` bypass.
- Live parity with `DOCKER_CONTEXT=default`:
  `./target/bloodstat-docker-socket docker --json` and
  `./bloodstat docker --json` both returned `status=ok` with the same 9
  `(id, name, state, status)` tuples, prototype stats/inspect fields null, and
  empty stderr. `./target/bloodstat-docker-socket --once` (with explicit
  default) exited 0 and rendered `Docker: 9 container(s)`. Without explicit
  default on this host (where `~/.docker/config.json` exists), the prototype
  failed closed in 0.28 s and returned `unavailable` instead of reading the
  config.
- Quick performance (`measure_performance.py --quick`, not V2 evidence,
  rerun after fixes):
  - Prototype `auto` (explicit `DOCKER_CONTEXT=default`): total CPU 0.6134% of
    one core (app 0.6134%, children 0.0%), app RSS peak 6,127,616 bytes, tree
    RSS peak 5,935,104 bytes, max children 0, first frame p95 21.533 ms, input
    p95 1.105 ms, no writes; all measured gates passed. Prototype `off`: total
    CPU 0.4019%, tree RSS peak 5,410,816 bytes, max children 0; all gates
    passed.
  - Production `auto` comparison on the same host: total CPU 1.0192% (app
    0.6115% + child 0.4077%, **> 1.0% gate**), app RSS peak 5,976,064 bytes,
    **tree RSS peak 35,024,896 bytes > 20 MB gate**, max children 1 (`docker`),
    wait4 child maxrss 28,540 KiB; measured gates failed on helper CPU and
    memory. Production `off`: total CPU 0.4112%, tree RSS peak 5,410,816 bytes,
    max children 0; all gates passed.

## Current candidate limitations and required evidence

- **Isolation and authority.** The staged candidate at
  `target/bloodstat-docker-socket` is not production code or release evidence.
  `./bloodstat` and the CLI adapter remain authoritative, and help,
  installation guidance, flags and config are unchanged. Socket I/O is
  worker-confined in staged code and package-level `ffi: Ffi {}` is staged-only,
  but Blood 0.0.26 requires that package FFI grant for `std.os.Libc`; it remains
  part of independent review. Cutover requires the exact-candidate manifest and
  [ticket 10](specs/tickets/2026-12-31-native-docker-10-cutover.md) review.
- **Independent security review not performed.** The earlier prototype review
  does not satisfy [ticket 07](specs/tickets/2026-12-31-native-docker-07-security.md).
  Reviewer/revision/findings/disposition, hostile-socket and staging
  regressions, and live `connect` tracing for trusted, disabled and rejected
  configurations remain required before adoption.
- **API and daemon coverage.** The candidate only accepts the tested API range
  1.41–1.56 and fails closed outside it. Cross-daemon-version testing and
  establishing tested bounds across supported Docker releases remain required.
- **Sequential requests, partial coverage and stale fields.** Stats/inspect are
  still sequential one-shot GETs with one connection per request and no
  connection reuse; on large or slow hosts the shared batch deadline can leave
  later containers unrefreshed or stale. The 256-row inventory cap is explicit
  (`partial_coverage`), stats/inspect rotate at most 64 rows per batch, and
  first-sample CPU remains null. Rotation/fairness behavior still needs
  verification under load and long runs.
- **Remaining acceptance and performance gates.** Independent verification of
  the exact candidate still requires both native architectures (ARM64 and
  x86-64), a real Linux/SSH unprivileged session with actual local Docker and
  off mode, recovery/failure-drill review, and the full 24-hour bounded-history
  soak with complete activity evidence. Local logs under ignored `target/` are
  not release evidence; no soak or release claim is made here.

## Historical gap list from the first prototype (superseded)

The list below describes the earlier isolated prototype revision, not the
current candidate. Several items were subsequently addressed in candidate
code (versioned API negotiation, partial-coverage reporting, rotating batches,
`EINPROGRESS` retry) and remain subject to verification; the current
limitations and required gates are listed above.

1. Both findings from the first security review are fixed and covered by
   tests, but independent security review of the current candidate is still
   required; this prototype is not wired into the production CLI and must not
   become the default without review.
2. The Docker Engine API version is unversioned (daemon latest). Pinning a
   supported API version path and validating against older/newer daemons is
   still needed.
3. Stats/inspect are per-container sequential GETs rather than one CLI call;
   the shared deadline bounds the whole batch, but a host with many containers
   can run out of time and retain stale fields. No connection reuse or
   pipelining is implemented.
4. First-sample CPU is null by design; if a two-sample daemon read is required
   for one-shot/watch parity, a bounded two-read stats stream would need
   separate review.
5. Config contents and non-default context definitions are not resolved.
   Every existing config file therefore requires explicit
   `DOCKER_CONTEXT=default` or a validated `DOCKER_HOST`; `DOCKER_CERT_PATH`,
   TLS variables and custom contexts remain unsupported.
6. Inventory silently stops at 256 rows, and help text still describes the
   local Docker CLI adapter rather than the prototype transport.
7. One-shot parity is inventory identity only (stats/inspect fields are null
   on both binaries in this prototype comparison).
8. `std.os.unix_connect_nonblocking` fails and closes the fd on `EINPROGRESS`
   in this toolchain path, so a full accept backlog becomes immediate
   `daemon_unreachable` rather than waiting out the deadline; local
   `docker.sock` normally connects immediately.
9. Only one native architecture (ARM64) and a short quick benchmark were run;
   full V2 protocol, x86-64, failure-drill acceptance and 24 h soak remain
   required elsewhere. No 24 h soak was started and no commit/push was made.
