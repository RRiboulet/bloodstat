# Native Docker socket collector prototype

Status: **isolated prototype, not production code and not release evidence**.
Ticket [v0.1.0-13](specs/tickets/v0.1.0-13-docker.md) excludes direct socket
implementation from the production CLI, so this prototype leaves the
production executable surface, flags, configuration and Docker CLI adapter
unchanged pending security review. No default switch is made and no new
public CLI flag or environment variable is introduced.

## Security review status

Two security-review findings against the first isolated prototype revision are
fixed in this revision:

1. **Unbounded Docker config read / unused deadline — fixed.** The prototype no
   longer opens or reads `config.json` at all. Resolution only checks path
   presence with `exists`/stat. An implicit default context is accepted only
   when the config path is provably absent; if `config.json` exists (regular
   file, directory, FIFO or symlink) or its absence cannot be determined,
   resolution fails closed with the fixed reason `context_explicit_required`
   and requires explicit `DOCKER_CONTEXT=default` or a validated `DOCKER_HOST`.
   A FIFO config path therefore cannot block and file contents cannot cause
   unbounded allocation. The unused `context_deadline_ns` field was removed.
2. **Build-script stage guard — fixed.** The builder no longer accepts custom
   `--stage-dir` or `--output` options. Stage and output are fixed under the
   repository `target/` directory; the repository target, stage directory,
   entries inside an existing stage tree, and output path are rejected when
   they are symlinks or not real directories/files before any deletion, copy
   or build.

Both fixes have scratch-directory regression tests. Independent re-review is
still required before any production adoption decision; this prototype remains
unwired and is not release evidence.

## Files and build isolation

| File | Purpose |
|---|---|
| `prototype/docker_socket.blood.template` | Native socket collector implementation and its fake-socket/config tests. The `.template` suffix keeps the production package from compiling it. |
| `scripts/build-docker-socket-prototype.py` | Stages a temporary source copy at the fixed path `target/docker-socket-prototype-src`, enables `ffi: Ffi {}` there (needed for `std.os.unix_connect_nonblocking`), copies the template as `docker_socket.blood`, and swaps `DockerCollector` only in the staged `main.blood`/`workers.blood`. Builds the fixed path `target/bloodstat-docker-socket`. Only `--check-only` remains. |
| `tests/test_docker_socket_prototype.py` | Scratch-repository regression tests for removed custom path options, symlink rejection before deletion/copy/build, and fixed `target/` staging. |

Nothing under the repository root changes for production builds. The
prototype binary has the same CLI, help text, config, JSON schema and worker
cadence as `./bloodstat`; only the Docker source transport changes. Removing
the prototype files, its test and this document reverses the change
completely.

## How to run

```sh
# Stage, type-check and build the isolated prototype (fixed paths only)
python3 scripts/build-docker-socket-prototype.py

# Build-script path/symlink regression tests (scratch repositories)
python3 -m unittest tests/test_docker_socket_prototype.py -v

# Run prototype-specific fake-socket + config/FIFO tests in the staged copy
(cd target/docker-socket-prototype-src && blood test -k "socket prototype")

# Live local Docker comparison. Hosts with ~/.docker/config.json or
# $DOCKER_CONFIG/config.json require explicit default (or DOCKER_HOST).
DOCKER_CONTEXT=default ./target/bloodstat-docker-socket docker --json

# Integrated quick benchmark (not V2 release evidence)
DOCKER_CONTEXT=default python3 scripts/measure_performance.py \
  --candidate target/bloodstat-docker-socket \
  --docker both --quick --revision prototype-native-socket \
  --report-json target/prototype-performance.json
```

`target/` is gitignored. Do not commit `target/`.

## Transport and safety policy

- **Local endpoint only.** Uses the default local socket `/var/run/docker.sock`
  when `DOCKER_HOST` is unset and `DOCKER_CONTEXT` is explicit `default` or
  implicit default is provably config-free. `DOCKER_HOST` is validated with the
  production endpoint policy: only absolute `unix:///` paths up to the Linux
  `sun_path` limit are accepted; `tcp`, `http`, `https` and `ssh` return
  `remote_endpoint_rejected`; other schemes return
  `unsupported_endpoint_rejected`; malformed paths return
  `invalid_local_endpoint`. Rejected endpoint strings are never echoed.
- **Fail closed on contexts without reading config.** No Docker CLI is run,
  including for context startup, and Docker client config contents are never
  read. `DOCKER_CONTEXT` other than `default` returns `context_unsupported`.
  An implicit default (no `DOCKER_HOST` and no `DOCKER_CONTEXT`) checks only
  whether `$DOCKER_CONFIG/config.json` or `~/.docker/config.json` exists:
  - missing config is provably absent, so the default local socket is used;
  - existing config, a stat error, or no locatable config path (empty
    `DOCKER_CONFIG` and `HOME`) fails closed with `context_explicit_required`;
  - `DOCKER_CONTEXT=default` explicitly selects the default local socket
    without consulting config files.
  Existence checks never open the file, so a FIFO/special config cannot block
  resolution and no unbounded config read or context deadline is needed.
- **Nonblocking connect with absolute deadlines.** Uses
  `std.os.unix_connect_nonblocking` with `std.sys.Poll`/`std.sys.Net`, never a
  blocking connect. Inventory has a 1.5 s deadline; stats has one shared 4.0 s
  absolute deadline across its requests; inspect has one shared 2.0 s absolute
  deadline. Poll slices are 10 ms and cancellation is checked between slices
  and before every request. Deadlines are anchored to live `Clock.now()` at
  collection start.
- **Allowlisted GET only.** Requests are fixed `GET` targets:
  `/containers/json?all=1`, `/containers/<64-hex-id>/json`, and
  `/containers/<64-hex-id>/stats?stream=false&one-shot=true`. IDs are exactly
  64 hexadecimal characters; short IDs and path injections are rejected both
  in inventory parsing and target construction. A defense-in-depth target
  allowlist also checks every request target before connecting.
- **No redirects, bounded replies.** Any 3xx status returns
  `redirect_rejected` and is never followed. Raw response bytes are capped at
  1 MiB (`output_limit`) and headers at 64 KiB. Conflicting chunked and
  content-length framing is rejected. Non-200 statuses map to safe reasons:
  401/403 `permission_denied`, 404 `not_found`, 408/504 `timeout`, others
  `http_error`. Response bodies, headers, daemon stderr and endpoint values are
  never emitted in reasons or output.
- **Hard caps.** Inventory is capped at 256 rows, and stats/inspect issue at
  most 64 per-container requests per collection. Extra containers keep their
  prior fields rather than producing unbounded requests.
- **Descriptors and cleanup.** Every request closes its socket and poller on
  all paths, including timeout, cancellation, redirect, parse failure and
  output-limit errors. A fake-socket test checks repeated requests do not grow
  `/proc/self/fd` (allowing one transient descriptor from the test runner).
- **No raw secrets.** Only sanitized container name/status, state, health,
  restart count, CPU and memory fields reach the existing metrics model.
  Full inspect bodies, environment, arguments, logs and labels are not
  retained or rendered.

## Build-script path policy

- Stage is fixed to `target/docker-socket-prototype-src`; output is fixed to
  `target/bloodstat-docker-socket`. Custom destructive `--stage-dir` and
  `--output` flags were removed and are rejected by argparse.
- The repository root, repository `target/`, stage directory, output path and
  every entry inside an existing stage tree are checked. Symlinks or path
  escapes outside the real `target/` directory abort before the stage tree is
  deleted, source files are copied, or the build is started.
- Existing stage trees are only removed after the symlink scan; files are then
  staged into a newly created real directory under `target/`.

## Data semantics

- Inventory parses `Id`, `Names[0]`, `State` and `Status` from
  `/containers/json?all=1`. Container names and status strings are sanitized;
  health is derived from status text `(healthy)`, `(unhealthy)` and
  `(health: starting)`, matching the production CLI adapter.
- Inspect parses `Id` (must equal the requested full ID), `State.Status`,
  `State.Health.Status` when present, and `RestartCount`. Absent health checks
  remain unknown/not unhealthy. A mismatched or malformed inspect response is
  `invalid_response` and does not overwrite rows; HTTP 404 marks that
  container's inspect evidence absent rather than globally healthy/zero.
- Stats parses `cpu_stats` and `precpu_stats`, `memory_stats.usage`,
  `memory_stats.limit`, and cgroup `inactive_file`/`total_inactive_file`
  memory cache subtraction. CPU percentage uses Docker's
  `(cpu_delta / system_delta) * online_cpus * 100` formula. Docker's
  one-shot stats endpoint can return zeroed `precpu_stats`, so the prototype
  keeps the previous full sample per container and computes from it when
  needed. The first stats sample therefore leaves `cpu_percent` null rather
  than reporting zero; it becomes available on the next stats collection.
  Missing memory fields stay null, never zero.
- Cadence, scheduler coordination, off/denied/stale/unavailable/collecting
  state rules, stale age, worker channel, worker cancellation and `--docker
  off` behavior are inherited unchanged from the production collector
  orchestrator (inventory 10 s, stats 15 s, inspect 30 s, scheduler Docker
  cadence 5 s, stale at twice cadence).

## Validation run for this prototype

Run on the current ARM64 host with Blood 0.0.26 and local Docker 29.9.2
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

## Known gaps before any adoption decision

1. Both findings from the first security review are fixed and covered by
   tests, but independent security re-review is still required; this
   prototype is not wired into the production CLI and must not become the
   default without review.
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
