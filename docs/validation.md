# Candidate validation harness (v0.1.0-22 and v0.1.0-23)

This document describes the independent candidate-validation harness for
tickets [v0.1.0-22](specs/tickets/v0.1.0-22-integration.md) and
[v0.1.0-23](specs/tickets/v0.1.0-23-budgets.md). It is a measurement and
acceptance tool, not release evidence by itself.

**Current status: harness includes legacy CLI and native-socket paths plus the
opt-in native activity observer; no release claim is made.** Harness
self-checks use temporary or synthetic fixtures only. The smoke run recorded
below is a historical snapshot of an earlier workspace `./bloodstat`, not
current candidate status or release evidence. The isolated native candidate
(`target/bloodstat-docker-socket`) is not cut over; production CLI remains
authoritative and independent security review, both native architectures, full
acceptance/V2 and the 24-hour soak are still required.

## Files

| File | Purpose |
|---|---|
| `tests/acceptance_common.py` | Stdlib-only shared helpers: PTY session driver, minimal ANSI screen model, temporary PATH `df`/`docker` stubs, optional native recording Unix-socket fixture, call/pid logging, output/marker hygiene, strict JSON parser and dependency-free validator for the subset of JSON Schema draft 2020-12 used by `docs/schema-v1.json`. |
| `tests/acceptance_cli.py` | Candidate executable checks for CLI invocation/channels/exit behavior, config precedence and errors, schema-v1 JSON scoped/streamed records, same-fixture storage/diagnose/plain parity, and synthetic secret/remote-Docker privacy probes. With `--native-docker` (alias `--native-socket`) it drives the native socket collector against a recording synthetic Unix socket and adds `N1.endpoint-matrix`, `N1.config-matrix` and `N3.parity`. |
| `tests/acceptance_pty.py` | Real Linux pseudo-terminal checks for TTY mode selection, 80×24 pressure warning/inspect/return and JSON parity, hostile/duplicate container rendering with `NO_COLOR`, resize sequence, six views and full-screen inspection, search/sort/pause/identity disappearance, lifecycle restoration on quit/Ctrl+C/signals/disconnect, the Docker-stall + bounded-CPU + resize failure drill, and prompt shutdown/cancellation of hung Docker helpers. With `--native-docker` it adds `N3.pty-parity` and `N4.recovery-drill` and asserts stalled socket requests are cancelled. |
| `tests/native_docker_fixture.py` | Recording synthetic Unix-socket HTTP/1.1 server for versioned `/version`, inventory, inspect and one-shot stats responses; drives deterministic data files and records sanitized request metadata without contacting real Docker. |
| `scripts/measure_performance.py` | Installed-candidate overhead probe for V2: binary size, host profile, isolated no-write check, PTY first-useful-frame and input latencies, idle CPU/RSS with application and child helpers reported separately, `/proc` tree and `wait4` subprocess accounting, FDs/writable FDs, Docker off/available mode probes, optional bounded soak with anchored slot scheduling, measured monotonic duration, invalid-time/gap/truncation/early-exit/interval/write guards and leak flags, and raw sample evidence. `--native-docker-observer` adds a bounded read-only local proxy for native activity evidence (N5). |
| `tests/test_native_performance.py` | Unit/synthetic integration tests for observer bounds and fail-closed upstream resolution, native N5 activity evaluation, and soak evidence behavior (anchored slots/drift, invalid times, sparse/gapped including both ends, missed slots, truncated, early exit, raw sample writes, release interval and retained guards); uses temporary fixtures only. |

All scripts use only the Python standard library and the public executable
surface. They do not import Blood implementation modules or require the Blood
toolchain.

## Running

All scripts accept `--candidate PATH` (default `./bloodstat` or
`$BLOODSTAT_CANDIDATE`), emit human PASS/FAIL lines, and can write a
machine-readable report with raw evidence:

```sh
# Harness self-checks (temporary/synthetic fixtures; no final executable needed)
python3 tests/acceptance_common.py
python3 tests/acceptance_cli.py --self-check
python3 tests/acceptance_pty.py --self-check
python3 scripts/measure_performance.py --self-check

# Isolated staged native socket build, staged Blood tests and harness tests
python3 scripts/build-docker-socket-prototype.py
(cd target/docker-socket-prototype-src && blood test)
python3 -m unittest tests.test_docker_socket_prototype tests.test_native_performance
python3 tests/native_docker_fixture.py

# Legacy CLI candidate acceptance (production-authoritative path)
python3 tests/acceptance_cli.py --candidate /path/to/bloodstat \
  --report-json target/acceptance-cli.json
python3 tests/acceptance_pty.py --candidate /path/to/bloodstat \
  --report-json target/acceptance-pty.json

# Native staged candidate acceptance against the recording Unix-socket fixture
python3 tests/acceptance_cli.py --candidate target/bloodstat-docker-socket \
  --native-docker --report-json target/acceptance-cli-native.json
python3 tests/acceptance_pty.py --candidate target/bloodstat-docker-socket \
  --native-docker --report-json target/acceptance-pty-native.json

# V2 measurement protocol on a clean installed release, both Docker modes
python3 scripts/measure_performance.py --candidate /path/to/bloodstat \
  --docker both --warmup 30 --duration 600 \
  --launches 30 --key-events 100 \
  --revision "$(git rev-parse HEAD)" \
  --report-json target/performance.json

# Native candidate measurement: explicit trusted local context + harness-only observer
DOCKER_CONTEXT=default python3 scripts/measure_performance.py \
  --candidate target/bloodstat-docker-socket \
  --docker both --warmup 30 --duration 600 \
  --launches 30 --key-events 100 --soak-seconds 86400 \
  --native-docker-observer --revision "$(git rev-parse HEAD)" \
  --report-json target/m8-native-arm64.json

# Native quick smoke only (explicitly NOT V2/24h evidence)
DOCKER_CONTEXT=default python3 scripts/measure_performance.py \
  --candidate target/bloodstat-docker-socket --docker both --quick \
  --native-docker-observer --report-json target/m8-native-quick.json

# Optional bounded soak probe (does not count as 24h evidence unless 86400s)
python3 scripts/measure_performance.py --candidate /path/to/bloodstat \
  --docker off --soak-seconds 86400 --soak-interval 5 \
  --report-json target/soak.json
```

`--native-docker` (also accepted as `--native-socket`) selects the synthetic
Unix-socket fixture transport. `--native-docker-observer` is a harness-only
opt-in for native measurement: it requires an explicit trusted local endpoint
(`DOCKER_CONTEXT=default` or a validated `DOCKER_HOST=unix:///...`), is never
passed to the candidate, and fails closed as incomplete when no such upstream
is set. Use it only for native candidate runs; legacy CLI commands stay direct
and must be invoked without native options. With an explicit host, for example
`DOCKER_HOST=unix:///run/docker.sock`, substitute that validated path for
`DOCKER_CONTEXT=default`.

Any `FAIL` or `SKIP` in an acceptance suite makes the script exit nonzero.
Measurement exits nonzero when a measured gate fails or a mandatory Docker mode
has incomplete evidence. Every report sets `"release_claim": false`.

## CI fixture checks and trusted long-running validation

Every pull request and push to `dev`/`main` runs both native jobs (ARM64 on
`ubuntu-24.04-arm` and x86-64 on `ubuntu-24.04`). The pinned Blood 0.0.26
archive checksum and the legacy format, `blood check`, `blood lint`, `blood
test`, release build, `--help` and one-shot gates are preserved. Both jobs also
run the Python staging/harness unit tests and native fixture self-check, stage
the isolated socket prototype and run `blood test` inside
`target/docker-socket-prototype-src`, build `target/bloodstat-docker-socket`,
and run `tests/acceptance_cli.py --candidate target/bloodstat-docker-socket
--native-docker` plus `tests/acceptance_pty.py --candidate
target/bloodstat-docker-socket --native-docker` against the recording synthetic
Unix-socket fixture only (`tests/native_docker_fixture.py`).

After checkout and trusted tool installation (bubblewrap, iproute2, Clang and
the pinned Blood 0.0.26 archive), every repo-controlled command in both native
jobs runs through one generated `bwrap` wrapper: formatting, `blood
check`/`lint`/`test`, release and staged builds, Python unit tests, harness
self-check, CLI/PTY `--native-docker` fixture acceptance and the legacy
`./bloodstat` smoke. The wrapper creates an isolated network namespace, then
launches `bwrap` which unshares user/pid/ipc/uts namespaces, mounts the host
root read-only, uses a private `/proc`, private writable tmpfs `/tmp` and
`/run` (hiding host `/run/docker.sock` and `/var/run/docker.sock`), masks
`/boot` and `/snap` with tmpfs when present on the host (so unrelated host
mounts such as `/boot/efi` do not crowd the sandbox storage view), clears and
sets a minimal environment (no Docker host/context config), masks `sudo`/`su`,
and limits writable mounts to the workspace, a private home/tmpfs under
`/tmp` (including the compiler cache at `/tmp/home/.cache`), private `/run`
and the device/PTY mounts needed by the PTY tests (private devpts from
`--dev /dev`, not host `/dev/pts`). It keeps the non-root runner: a trusted,
constant setup script runs via `sudo /usr/bin/unshare --net` in the private
network namespace, brings up `lo` and creates and brings up an isolated dummy
`eth0` with `/usr/sbin/ip` (giving the PTY P1 and palette checks a
non-loopback interface with no external links), then drops to the original
runner uid/gid with `/usr/bin/setpriv --reuid ... --regid ... --clear-groups`
before executing `bwrap`. `bwrap` no longer unshares the network and keeps
`--cap-drop ALL` along with all other isolation; runner arguments are only
passed positionally to `bwrap`, never evaluated by the root setup script. A
preflight inside that wrapper verifies the sandbox uid is nonzero,
effective/permitted/inheritable/ambient capabilities are zero in
`/proc/self/status`, that only `lo` and the up dummy `eth0` exist, private
`/run`, cache/home/tmp writes, PTY allocation and the exact nested `bwrap`
fixture bind of a temporary synthetic Unix socket over `/run/docker.sock`; a
failure stops CI before repo code runs. No hosted Docker service is stopped or
masked by the workflow.

This is a defense-in-depth fixture boundary, not an absolute security guarantee:
the sandbox shares the host kernel and device/PTY support, the workspace and private
tmp/cache mounts are writable by untrusted code, tool installation and the
constant private-network setup run outside the `bwrap` boundary before dropping
to the runner uid/gid, and nested `bwrap` depends on the runner permitting
unprivileged user namespaces (verified by the preflight, which fails closed). Fixture runs set a
temporary recording `DOCKER_HOST` with Docker config/context removed, CI does
not run live-daemon measurement or `measure_performance.py --docker auto`, and
a green CI run is build/fixture acceptance only, never release evidence, using
only read permissions and no secrets.

Trusted long-running native validation is separate and is not dispatched by PR
CI. Once authorized long-lived ARM64 and x86-64 hosts are approved (no x86-64
host is approved yet) and a controlled nonempty Docker workload is defined, an
operator on the trusted host runs the installed/staged candidate with an
explicit trusted local endpoint (`DOCKER_CONTEXT=default` or validated
`DOCKER_HOST=unix:///...`) and `--native-docker-observer` for the 30s warmup +
600s V2 modes and the 24h soak. Keep native architectures separate, record the
exact candidate digest/inputs, host profile, raw samples, sanitized observer
activity evidence, leak flags, writes, measured monotonic duration, sample
continuity, exit behavior and responsive shutdown. Reconcile the manifest,
samples, activity, leaks, writes and exit before review; never splice runs,
count emulation or joined short jobs as native 24h evidence, or treat a live
PID/timer as success. Missing, truncated, gapped or early-exit evidence stays
blocked.

## Fixtures and independence

- **Temporary PATH stubs** (`df`, `docker`) live in a per-test temporary
  directory with isolated `HOME`, `XDG_CONFIG_HOME` and working directory. The
  `df` stub returns deterministic capacity data (for example 90% root usage) so
  pressure tests do not fill or exhaust a shared host. The `docker` stub logs
  argv and selected Docker environment metadata, records child PIDs, and
  supports `ok`, `empty`, `denied`, `hostile`, `hang`/`stall`, `hang-ps`,
  `hang-stats` and `remote-context` modes.
- **Native Docker fixture** (`--native-docker` / `--native-socket`) uses
  `tests/native_docker_fixture.py`: a bounded threaded Unix-socket HTTP/1.1
  recorder serving `/version`, versioned inventory, inspect and one-shot stats
  from the same tab-separated deterministic data files. It sets the fixture's
  `DOCKER_HOST=unix://<temp socket>` and removes `DOCKER_CONTEXT`/`DOCKER_CONFIG`,
  records exact request targets and connections, and fails checks if any
  `docker` CLI trap is invoked. It never contacts a real daemon or CLI.
- **Fixture assumption to re-check:** pressure/storage fixtures currently rely
  on the candidate invoking fixed-argument `df` (permitted by M2). If the
  final candidate switches to filesystem APIs instead, the harness needs a
  deterministic fixture hook or equivalent update before these PTY/CLI checks
  can claim to cover injected pressure.
- **PTY** uses a real Linux pseudo-terminal (`pty.openpty` + termios), checks
  `stty -g`, line discipline echo, alternate-screen/cursor leave sequences and
  process-group/child cleanup. `VirtualScreen` reconstructs visible text from
  cursor addressing and clears so assertions are made against what a user sees,
  not just raw bytes.
- **Simulated load** in the failure drill is bounded to at most two short-lived
  worker processes (about four seconds), never an attempt to saturate a shared
  host. Sustained threshold windows remain covered by the deterministic Blood
  fixture tests (`blood test`).
- **Secret/privacy probes** place synthetic markers in environment variables,
  invalid config values and child environments, and use a synthetic remote
  `DOCKER_HOST` / `DOCKER_CONTEXT`. Outputs, errors and parsed records are
  scanned for markers and remote endpoint exposure; Docker stub logs verify no
  non-context helper invocation used a remote host.

## Coverage map

| Ticket / §7 ID | Harness checks | What is verified |
|---|---|---|
| C1 | `acceptance_cli.py` (`C1.help`, `C1.plain`, `C1.watch`), `acceptance_pty.py` (`C1.tty`) | Help documents modes/commands/sources without collection; non-TTY bare and `--once` emit one plain ANSI-free snapshot; `--once` on TTY, redirected stdin and `TERM=dumb` stay plain; bare TTY stays interactive; plain watch repeats and stops on SIGINT/broken pipe. |
| C2 | `C2.errors`, `C2.missing-docker` | Invalid flags/commands/limits/conflicts fail nonzero with empty stdout and useful stderr; missing Docker yields a valid report with explicit unavailable source and null success/age. |
| C3 | `C3.config-absent`, `C3.config-valid`, `C3.config-errors` | Missing config is normal and never generated; valid TOML applies thresholds/collectors; CLI overrides win; XDG wins over HOME; malformed/unknown/duplicate/inverted/out-of-range values and invalid overrides include path/key detail without echoing secret values; `docker="off"` never invokes the recording stub. |
| J1 | `J1.monitor-json`, `J1.watch-json`, `J1.processes`, `J1.docker`, `J1.diagnose-cold`, `J1.docs-examples` | One-line schema-v1 records, scoped source sets, three independent NDJSON lines, sorting before limit, stable process IDs, empty vs denied/disabled Docker, sanitized hostile names, insufficient-history coverage on cold diagnose, published examples. |
| M1 (integration portion) | `M1.storage-parity`, `acceptance_pty.py` (`P1.pressure-parity`) | Deterministic disk fixture agrees between PTY screen, plain `--once`, `--json` storage and `diagnose --json`; frozen-snapshot renderer parity remains in `blood test`. |
| M3 (failure drill) | `acceptance_pty.py` (`M3.failure-drill`), `M3.hung-docker-shutdown`, `acceptance_cli.py` (`M3.watch-hung-docker`) | Docker stall becomes visibly stale/unavailable while host frames/values keep advancing under bounded CPU load, 160→40 resize stays usable and responsive, quit works, secret marker absent, Docker stub PIDs reaped. A hung Docker stats/ps helper is cancelled promptly on interactive quit, SIGTERM, PTY disconnect and watch broken pipe, with terminal restoration before join and no surviving helper. No-overlap/backoff unit math remains in `blood test`. |
| P1 | `P1.pressure-parity` | At 80×24 the injected disk warning and host essentials are visible; Storage view shows the `/` contributor; returning restores context; JSON report agrees on value and code. |
| P2 | `P2.markers`, `M3.failure-drill` | Synthetic env/config/argv/remote-context markers are absent from stdout/stderr/JSON and brokered helper calls use only local endpoints; isolated temp dirs are unchanged. Real process/I/O tracing of an SSH session is still required. |
| U1 | `U1.hostile` | Container duplicate prefixes remain distinct, injected terminal escapes are not emitted raw, `NO_COLOR` emits no color SGR; plain ASCII `--once` checked in CLI. Renderer fixtures and UTF-8 widths remain in Blood renderer tests. |
| U2 | `U2.resize` | 120×40→80×24→40×16→32×12→80×24 plus height-only 80×12→80×24 keeps essentials, warning count/fallback and input usable. |
| U3 | `U3.six-views` | Keys 1–6 show required Overview/Processes/Docker/Network/Storage/System content; process inspection is full-screen at 120 columns and Esc returns. |
| U4 | `U4.input-identity` | Search/filter/reverse/pause/resume; frame frozen while paused and advance after resume; inspection returns with filter intact; removed inspected identity reports disappearance instead of retargeting. Exact PID-reuse unit fixture remains in `navigation` tests. |
| U5 | `U5.lifecycle`, `C1.tty` | `stty -g`/echo/canonical/ISIG/alternate-screen/cursor restored after quit, Ctrl+C key, external SIGINT/SIGTERM/SIGHUP and PTY disconnect; no process/process-group survivors; plain modes do not touch the terminal. Uncathable signals are documented in `docs/terminal.md`. |
| M4/V1 soak | `scripts/measure_performance.py` soak mode | Bounded/in-memory soak samples FDs, child count, RSS and raw sample writes and flags trends. Sampling uses absolute slots anchored at start (no polling-latency drift); missed slots are skipped without bursts and fail closed, while an in-tolerance due slot is still sampled. Duration is measured monotonic time excluding shutdown; invalid (nonfinite/negative/duplicate/out-of-window) sample times, sparse samples, internal or leading/trailing gaps, missing sample reads, truncated windows, early exit, non-sane release intervals, missing/malformed raw write evidence (including `app_fds` null), raw `write_bytes`/writable-FD writes and existing leak/FD/child/exit guards fail closed with explicit `evidence_reasons`. `evidence_complete_for_24h` is true only when `is_24h` and `evidence_reasons` is empty. Short soak is labeled not-24h. Native soak also requires complete activity evidence. Actual 24-hour run is still required. |
| V2 | `scripts/measure_performance.py` | Binary size (<2,000,000 bytes), host profile/revision/compiler, idle CPU (<1% of one core, app/children/total), RSS (<20,000,000 bytes app and concurrent tree peak), first useful frame (<300ms, p95 plus every miss flagged), input (<100ms, p95 plus every miss flagged), responsive exit, no writes, Docker off/available, subprocess helper costs, raw samples. |
| N1 | `acceptance_cli.py --native-docker` (`N1.endpoint-matrix`, `N1.config-matrix`) | Explicit `DOCKER_HOST` precedence, off bypass, empty inventory, rejected/missing/denied/regular sockets, empty CLI PATH, exact versioned fixture requests and no CLI trap; config file/FIFO/symlink/dangling/dir fail closed without contact or blocking, explicit default and provably absent implicit default work. |
| N3 | `N3.parity` (CLI), `N3.pty-parity` (PTY) | Deterministic JSON/plain/PTY parity on identity, health/restart fields, second-sample CPU/memory and observed ages; stopped rows receive no stats requests; versioned socket targets are asserted. |
| N4 | `N4.recovery-drill` (PTY), native variants of `M3.*` | Healthy source under bounded CPU pressure stalls, resize 160→40 keeps host fresh and input responsive, source recovers with one collector/no duplicate rows, and quit/signal/disconnect cancel stalled socket requests and restore terminal state. Exact fairness/rotation/backoff math remains in staged Blood tests. |
| N5 | `scripts/measure_performance.py --native-docker-observer` | Harness-only read-only local proxy requires explicit trusted `DOCKER_CONTEXT=default`/validated `DOCKER_HOST`, is opt-in only (legacy runs stay direct), and fails closed without an explicit upstream. Native activity requires advancing same-process inventory/stats/inspect requests plus a nonempty running workload; off trap must see no traffic; standalone probe, frozen observations, empty inventory and connect-only evidence are rejected. |

## Measurement definitions and limitations

- **Units:** CPU is percent of one logical core. Size/RSS gates use decimal MB
  (`1 MB = 1,000,000 bytes`). Durations are seconds; latencies are milliseconds
  from a local PTY using monotonic timestamps (SSH network latency is not
  included).
- **CPU accounting:** the sampler reads `/proc/<pid>/stat` for the candidate and
  all live descendants, summing `utime + stime + cutime + cstime` so reaped
  helper CPU is not silently dropped. Application CPU is root `utime + stime`;
  helper CPU is tree total minus application. `wait4` rusage is also recorded.
  Sampling misses a helper only if it is both born and reaped between samples
  and its parent's `cutime` disappears with the parent; the raw series and
  limitation are retained. The idle gate is evaluated on total (application +
  helpers) so Docker overhead is not hidden.
- **RSS:** application peak uses `max(sampled RSS, VmHWM)`; concurrent tree RSS
  sums root and live descendants at each sample. Shared pages can be
  double-counted in the tree sum, which is conservative; both application and
  tree peaks are gated and reported separately.
- **Latency:** first useful frame requires the actual host name plus a numeric
  metric value visible on the emulated screen (not a pending shell/spinner).
  The protocol calls for 30 fresh launches and 100 key events; p95 is gated and
  every sample over budget or on timeout is listed in `misses`. Cold-start
  outliers are never hidden.
- **Writes:** isolated HOME/XDG_CONFIG_HOME/work trees are compared before and
  after; writable regular-file FDs observed in `/proc/<pid>/fd` with write
  flags are flagged; `/proc/<pid>/io` `write_bytes` delta must be zero when
  available. `wchar` is recorded but includes terminal output. File/fd
  snapshots catch application files in the isolated trees; kernel trace-level
  I/O audit is still required for full release confidence.
- **Soak:** default `--soak-seconds 0` performs no soak. A nonzero shorter run
  is explicitly marked bounded and not 24h evidence. `duration_seconds` reports
  the measured monotonic sampling window excluding quit/shutdown and
  `requested_duration_seconds` keeps the request. Sampling is scheduled on
  absolute slots anchored at start; a slot missed beyond tolerance is skipped
  without catch-up bursts and recorded in `missed_slots` as a failure. Release-
  eligible 24h evidence requires measured duration >= 86,400 s, `is_24h`, empty
  `evidence_reasons`, sample continuity for the configured interval with valid
  monotonic in-window times (rejecting nonfinite, negative, duplicate,
  out-of-window, sparse, internal or leading/trailing gaps, missing
  `sample_tree` reads, truncated windows or early exit), a sane sampling
  interval (1–60 s; default 5 s), clean responsive exit, no leak/file flags,
  complete readable raw write evidence for every sample (`app_io.write_bytes`,
  `app_fds` and `app_writable_regular_fds`; missing `app_fds`/I/O or malformed
  keys fail closed as `missing_raw_write_evidence`, not only isolated directory
  snapshots), no writes observed in those raw keys, and complete observer
  activity evidence. `evidence_complete_for_24h` is exactly
  `is_24h and not evidence_reasons`. Leak flags compare early and late medians
  of memory, tree memory, FDs, tree FDs and children. Records produced by the
  older harness (requested duration and only two samples) remain historical and
  cannot be treated as current 24h evidence. The actual 24-hour run and its
  review are still required.
- **Docker modes and activity evidence:** the harness runs a `docker --json`
  probe in `off` and `auto` modes. For legacy CLI candidates, `off` must not
  spawn a helper and `auto` needs correlated interactive helper/request
  evidence with a nonempty running workload; a standalone successful probe is
  insufficient. For the native candidate, run with `--native-docker-observer`
  and an explicit trusted local `DOCKER_CONTEXT=default` or validated
  `DOCKER_HOST=unix:///...`: the harness creates a bounded read-only proxy and
  redirects only the measured session to it while the probe stays direct.
  Missing/invalid explicit upstream fails closed and marks the mode incomplete
  (no implicit rerouting); `off` uses a trap and must observe no socket traffic
  or child. Accepted events retain sanitized metadata only (no bodies, headers
  or endpoints). Native `auto`/soak activity is complete only when the measured
  process issues advancing inventory, stats and inspect requests for a nonempty
  running workload; empty inventory, connect-only, frozen observations or a
  no-op dashboard are rejected. The report records `observer_kind` and raw
  activity evidence; observer tracing is outside the timed candidate process.
  Legacy CLI runs stay direct and must not pass the native observer option.
- **Self-check scope:** `--self-check` uses only temporary synthetic drivers and
  fixtures to prove schema validation, PTY lifecycle, stubs, child accounting,
  latency paths and soak sampling work. It is labeled
  `evidence_eligible`/`protocol: self-check` and is never candidate evidence.

## Self-check results (historical snapshot from an earlier harness pass)

The transcript below is retained from an earlier harness implementation pass
and predates the native acceptance/observer additions; it is not current
candidate or release evidence. Re-run the commands above to verify the current
harness.

Run from the repository root:

```text
$ python3 tests/acceptance_common.py
PASS [common] schema validates 6 docs/json.md examples
PASS [common] schema validator rejects invalid envelopes and non-finite JSON
PASS [common] VirtualScreen handles addressing, clears, UTF-8, resize and modes
PASS [common] ANSI/control/marker scanners detect leaks
PASS [common] PTY session drives, resizes, restores termios/screen and reaps children
PASS [common] temporary PATH stubs and call/path logging work
ok: acceptance_common self-check passed

$ python3 tests/acceptance_cli.py --self-check
... common PASS lines ...
PASS [SELF.help] synthetic --help path (23.5 ms): help exits 0 without collection or config writes
PASS [SELF.errors] synthetic error channel path (23.8 ms): error channel capture works
ok: acceptance_cli self-check passed

$ python3 tests/acceptance_pty.py --self-check
... common PASS lines ...
PASS [self-check] PTY fixture, resize, key handling and teardown work against synthetic driver
ok: acceptance_pty self-check passed

$ python3 scripts/measure_performance.py --self-check
... common PASS lines ...
PASS [self-check] performance report structure, gates and evidence-required notes
PASS [self-check] /proc tree accounting detects auto helper and off-mode no helper
PASS [self-check] PTY latency, soak sampling and no-write gates execute with temporary fixtures
PASS [self-check] child CPU attribution works on a controlled busy child
ok: measure_performance self-check passed
```

These are harness self-checks with synthetic fixtures only. They do not replace
any candidate acceptance or performance evidence.

## Observed candidate smoke run (historical; superseded)

This smoke run was made against the then-current workspace `./bloodstat` while
other implementation work was in progress, before the native candidate and
native harness paths were added. It is retained as historical context only;
the failures below may have been superseded and are not current candidate
status or release evidence. Re-run the relevant suite against the exact
candidate before drawing conclusions.

```sh
python3 tests/acceptance_cli.py --candidate ./bloodstat --report-json /tmp/acceptance-cli.json
# 15 PASS, 1 FAIL
python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json /tmp/acceptance-pty.json
# 5 PASS, 3 FAIL
python3 scripts/measure_performance.py --candidate ./bloodstat --docker off --quick   --report-json /tmp/perf-off.json
# completed; quick protocol is not V2 evidence; all measured off-mode gates passed
# on this host (ARM64, 1.182 MB binary, ~0.40% total CPU, ~5.4 MB sampled RSS,
# ~15 ms first frame, ~1 ms input, zero write_bytes)
```

Failures observed at that moment (historical; candidate changed since):

- `J1.diagnose-cold`: cold `diagnose --json` reported
  `LOAD_PER_CORE_HIGH` with `status=evaluated`, `fresh=true`, `reason=ok` even
  though `observed_window_seconds=0.0` and `required_window_seconds=60.0`.
  This is the candidate bug the check is intended to catch, not a harness
  skip.
- `U1.hostile`, `U3.six-views`, `M3.failure-drill`: the interactive dashboard
  stayed on `Docker: collecting` / `Docker collecting (no sample yet)`; the
  Docker source was not sampled on the interactive path during that run, so
  Docker view, duplicate-prefix rendering and the Docker-stall drill could not
  pass.

That historical smoke run recorded passes for TTY fallbacks, 80×24 disk
pressure/inspect/return with JSON parity, resize sequence, search/sort/pause/
identity disappearance, lifecycle restoration, CLI/config/JSON scoped/privacy
checks and docs schema examples. Those were smoke observations for one
architecture at that time; they do not replace the release-evidence
requirements below.

## Native Docker candidate (M8)

**Status:** isolated staged candidate at `target/bloodstat-docker-socket`, built
from `prototype/docker_socket.blood.template` by the fixed-path staging script.
It is not production code or release evidence; `./bloodstat` and its Docker CLI
adapter remain authoritative, and no public candidate flag or environment
variable is added (`--native-docker` and `--native-docker-observer` are harness
options only). Full endpoint, API, data and safety policy plus current
limitations are in [docker-socket-prototype.md](docker-socket-prototype.md).

- **Endpoint and API policy:** local Unix sockets only, with explicit
  `DOCKER_HOST=unix:///...` precedence and fail-closed config/context handling
  that never reads `config.json`; `/version` discovery selects the highest
  common version in the tested API 1.41–1.56 range; only fixed GET targets
  (`/version`, versioned inventory/inspect/one-shot stats with 64-hex IDs) are
  allowed; 3xx/remote/non-local rejected; responses capped at 1 MiB/64 KiB
  headers with 1 s/1.5 s/4 s/2 s phase deadlines, 4 s attempt deadline and
  cancellable nonblocking I/O; 256-row inventory cap reports `partial_coverage`
  and stats/inspect rotate at most 64 rows per batch; first CPU sample is null;
  no CLI fallback and no version outside the tested range is guessed.
- **Harness integration:** CLI/PTY `--native-docker` runs use the recording
  synthetic Unix socket (`tests/native_docker_fixture.py`), including N1
  endpoint/config matrices, N3 CLI/PTY parity and N4 recovery/cancellation.
  Measurement with `--native-docker-observer` requires an explicit trusted
  `DOCKER_CONTEXT=default` or validated `DOCKER_HOST=unix:///...`; the observer
  is harness-only, never passed to the candidate, fails closed without an
  explicit upstream, and records sanitized local GET metadata. N5 activity is
  complete only for advancing same-process inventory/stats/inspect requests for
  a nonempty running workload; off must show no traffic or child and legacy
  CLI runs stay direct.
- **CI isolation and trusted long-run plan:** both hosted native CI jobs run
  only fixture-based staged/native CLI and PTY checks (`--native-docker`)
  against temporary synthetic Unix sockets, with no real daemon/socket and no
  secrets, while preserving pinned Blood 0.0.26 and the legacy gates. Live
  daemon and 24h native validation is a separate trusted, long-lived runner
  task on approved ARM64 and x86-64 hosts with a controlled nonempty workload;
  no x86-64 host is approved yet. See
  [CI fixture checks and trusted long-running validation](#ci-fixture-checks-and-trusted-long-running-validation).
- **Current limitations / remaining gates:** independent security review of
  the exact candidate (ticket 07) is not done and the earlier prototype review
  does not satisfy it. Both native architectures (ARM64 and x86-64), full
  V2/acceptance on installed releases, real Linux/SSH unprivileged sessions,
  live daemon `connect` tracing, cross-version daemon API bounds, recovery
  under stall/load, and the 24-hour bounded-history soak with complete
  activity evidence remain required. Sequential per-container GETs have no
  connection reuse, so large/slow hosts can hit batch deadlines and retain
  partial/stale fields. Local ignored `target/` logs are not release evidence.

## Evidence still required (not claimed by this work)

1. **Final integrated executable and exact candidate verification.** Re-run the
   relevant CLI/PTY/performance suites against the exact finalized candidate
   (including the native staged candidate and, after any cutover, `./bloodstat`)
   with recorded revision, build inputs and digest. Historical smoke failures
   must be rechecked; cold diagnose coverage must expose insufficient history
   and interactive Docker must sample independently and become stale with age.
2. **Independent security review (native candidate ticket 07).** Review the
   exact candidate's endpoint precedence, FFI capabilities, parser limits,
   cancellation, secret handling and staging path guards; record reviewer,
   revision, findings and dispositions, hostile-socket/symlink/FIFO regressions,
   and separate live `connect` tracing for trusted, disabled and rejected
   configurations. The prior prototype review is not sufficient.
3. **Both native architectures.** Run the CLI/JSON/PTY suites and V2 measurements
   natively on Linux ARM64 and x86-64, recording separate host profiles,
   revisions and raw results; do not merge architectures into one number.
4. **Real Linux/SSH and Docker environment.** Run acceptance on an installed
   candidate as an unprivileged user over a real SSH session, with actual
   local Docker available and disabled modes, recording container/process
   counts and confirming the remote context is never contacted. Run native
   candidate measurements with explicit trusted context and observer on a
   nonempty workload, and confirm or adapt the `df` stub fixture assumption if
   candidate storage uses filesystem APIs.
5. **Failure-drill and recovery confirmation.** Confirm stall/recovery timing,
   stale age, bounded CPU, resize, secret checks and helper/socket cancellation
   plus terminal restoration against the current dashboard and native candidate.
6. **24-hour bounded-history soak.** Not run here. Record 24h FD, child, RSS and
   write samples, flag every miss, retain raw evidence, and require complete
   native activity evidence where applicable; a short bounded soak is not a
   substitute.
7. **Full V2 protocol evidence.** Run the proposed 30s warmup + 10min
   measurement, 30 fresh launches, 100 key events, Docker off and available,
   helper CPU/RSS costs, binary byte counts for each executable, latency
   distributions with outliers and every budget miss flagged, with explicit
   trusted context and observer for native candidates.
8. **V1 evidence review, cutover and release approval.** Attach passing
   `blood test`, fixture/PTY/CLI results, this measurement evidence and failure
   drills to the release review; reconcile M2/ticket 13, help, installation and
   validation docs at cutover. The architecture/checksum/clean-host rehearsal
   (V3) is outside this harness. No release claim is made here.

## ARM64 M8 baseline (2026-12-31, #24)

Baseline at clean `dev` `f9c1237` (`f9c123760f8ebc96e9d3c1a9e30cd829b1469245`); not release evidence.

- **Build and command:** `blood build --release -o bloodstat` -> 1,640,640 bytes
  (1.6406 decimal MB, <2 MB pass), sha256
  `b2ce84c047ce9dc5ac3812f191a083427eceb4533129a1092bd8dbbbe0ca505a`.
  Run `python3 scripts/measure_performance.py --candidate ./bloodstat --docker both --warmup 30 --duration 600 --launches 30 --key-events 100 --report-json target/m8-arm64-full.json`.
- **Local raw evidence (ignored, not published):** `target/m8-arm64-full.json`
  (3,498,854 bytes, sha256 `2c895e7790fb7e242653507212ad295a2b87a3019faa89b132ee726c43b262c3`)
  and `target/m8-arm64-full.log` (sha256
  `42e428804c6e5d4f82f5135e955a8b90a1278c26d0773cff93df66c7bc0b5ca8`);
  `target/` is gitignored. Numbers below were checked in Python against the
  report and its 2,463 (auto) / 2,474 (off) raw idle samples.
- **Host/settings:** ARM64 `aarch64`, host `pi-agent-server`, Ubuntu 24.04.5 LTS,
  kernel `7.0.0-1016-oracle`, CPU `0xd0c`, 2 cores, 12,504,469,504 B RAM,
  glibc 2.39, Blood 0.0.26 (`#be87d287`), 80x24 PTY (`tmux-256color`), 238
  processes at start; Docker `/usr/bin/docker` auto probe 4 containers (`ok`),
  off `disabled`. Protocol `custom`: 30s warmup, 600s measurement, 0.25s
  sampling, 30 launches, 100 key events, `soak_seconds=0`.
- **CPU (mean % of one core):** auto app 0.6986 / children 0.5169 / total
  1.2154 (FAIL <1%); off app 0.5219 / children 0.075 / total 0.5969 (PASS).
- **RSS (decimal MB):** auto app peak 12.075 (12,075,008 B, PASS <20), tree
  peak 43.581 (43,581,440 B, FAIL <20); at that tree peak (t=406.4s) app RSS
  was 11.833 MB and the Docker child contributed 31.748 MB (31,748,096 B,
  1 child). Off app peak 11.342 and tree peak 11.178 (PASS; app peak includes
  VmHWM, tree peak is sampled RSS).
- **Latency (ms, zero misses):** first frame auto p50 16.062 / p95 18.944 /
  max 23.288 (30 launches), off p50 25.176 / p95 48.799 / max 60.973; input
  auto p50 0.783 / p95 1.146 / max 2.528 (100 keys), off p50 0.821 /
  p95 2.359 / max 2.953; exit p95 auto 47.967 / max 49.230 (quit 46.138),
  off 48.415 / max 49.026 (quit 46.833). All launch/input/idle exit codes
  were 0 with no survivors.
- **Writes/FDs:** both modes had `write_bytes` delta 0, unchanged isolated
  dirs, no changed temp dirs and no writable regular FDs; `wchar` deltas
  (772,898 auto / 643,224 off) are terminal output. Max FDs: auto app 10 /
  tree 17; off 6 / 6.
- **Gate outcome:** off passed all measured gates; auto failed
  `idle_cpu_under_1_percent` and `rss_under_20_mb`, so
  `all_measured_gates_pass=false` and measurement exited 1 (`MEASURE_EXIT=1`);
  `complete_evidence_for_mode=true` for both.

**Caveats:** This is a 10-minute custom-protocol baseline, not full V2:
`protocol=custom`, no soak (`performed=false`, `is_24h=false`,
`evidence_complete_for_24h=false`), `measurement_complete_for_v2=false`.
Incomplete evidence includes x86-64 measurements, the 24h bounded-history
soak and V1 release review/approval (`release_claim=false`). App RSS rose in
this short window (auto 7.25 to 11.96 MB, off 5.54 to 11.18 MB), an observed
in-run trend, not a proven leak; soak leak flags were not collected. The
auto-mode CPU/RSS misses need a reviewed design solution for Docker helper
cost, not a cadence change alone; no budget, protocol or scope change is made.
