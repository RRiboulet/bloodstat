# Candidate validation harness (v0.1.0-22 and v0.1.0-23)

This document describes the independent candidate-validation harness for
tickets [v0.1.0-22](specs/tickets/v0.1.0-22-integration.md) and
[v0.1.0-23](specs/tickets/v0.1.0-23-budgets.md). It is a measurement and
acceptance tool, not release evidence by itself.

**Current status: harness implemented and self-checked with temporary fixtures.**
A smoke run against the then-current workspace `./bloodstat` found two
candidate gaps (see "Observed candidate smoke run" below). No 24-hour soak was
run and no release claim is made. Both native architectures, a compliant
integrated candidate and the remaining evidence at the bottom are still
required before release gates can pass.

## Files

| File | Purpose |
|---|---|
| `tests/acceptance_common.py` | Stdlib-only shared helpers: PTY session driver, minimal ANSI screen model, temporary PATH `df`/`docker` stubs, call/pid logging, output/marker hygiene, strict JSON parser and dependency-free validator for the subset of JSON Schema draft 2020-12 used by `docs/schema-v1.json`. |
| `tests/acceptance_cli.py` | Candidate executable checks for CLI invocation/channels/exit behavior, config precedence and errors, schema-v1 JSON scoped/streamed records, same-fixture storage/diagnose/plain parity, and synthetic secret/remote-Docker privacy probes. |
| `tests/acceptance_pty.py` | Real Linux pseudo-terminal checks for TTY mode selection, 80×24 pressure warning/inspect/return and JSON parity, hostile/duplicate container rendering with `NO_COLOR`, resize sequence, six views and full-screen inspection, search/sort/pause/identity disappearance, lifecycle restoration on quit/Ctrl+C/signals/disconnect, the Docker-stall + bounded-CPU + resize failure drill, and prompt shutdown/cancellation of hung Docker helpers. |
| `scripts/measure_performance.py` | Installed-candidate overhead probe for V2: binary size, host profile, isolated no-write check, PTY first-useful-frame and input latencies, idle CPU/RSS with application and child helpers reported separately, `/proc` tree and `wait4` subprocess accounting, FDs/writable FDs, Docker off/available mode probes, optional bounded soak with leak flags, and raw sample evidence. |

All scripts use only the Python standard library and the public executable
surface. They do not import Blood implementation modules or require the Blood
toolchain.

## Running

All scripts accept `--candidate PATH` (default `./bloodstat` or
`$BLOODSTAT_CANDIDATE`), emit human PASS/FAIL lines, and can write a
machine-readable report with raw evidence:

```sh
# Harness self-checks (temporary fixtures; no final executable needed)
python3 tests/acceptance_common.py
python3 tests/acceptance_cli.py --self-check
python3 tests/acceptance_pty.py --self-check
python3 scripts/measure_performance.py --self-check

# Final candidate acceptance (once the executable is integrated)
python3 tests/acceptance_cli.py --candidate /path/to/bloodstat \
  --report-json target/acceptance-cli.json
python3 tests/acceptance_pty.py --candidate /path/to/bloodstat \
  --report-json target/acceptance-pty.json

# V2 measurement protocol on a clean installed release, both Docker modes
python3 scripts/measure_performance.py --candidate /path/to/bloodstat \
  --docker both --warmup 30 --duration 600 \
  --launches 30 --key-events 100 \
  --revision "$(git rev-parse HEAD)" \
  --report-json target/performance.json

# Short smoke only (explicitly NOT V2/24h evidence)
python3 scripts/measure_performance.py --candidate /path/to/bloodstat --quick

# Optional bounded soak probe (does not count as 24h evidence unless 86400s)
python3 scripts/measure_performance.py --candidate /path/to/bloodstat \
  --docker off --soak-seconds 86400 --soak-interval 5 \
  --report-json target/soak.json
```

Any `FAIL` or `SKIP` in an acceptance suite makes the script exit nonzero.
Measurement exits nonzero when a measured gate fails or a mandatory Docker mode
has incomplete evidence. Every report sets `"release_claim": false`.

## Fixtures and independence

- **Temporary PATH stubs** (`df`, `docker`) live in a per-test temporary
  directory with isolated `HOME`, `XDG_CONFIG_HOME` and working directory. The
  `df` stub returns deterministic capacity data (for example 90% root usage) so
  pressure tests do not fill or exhaust a shared host. The `docker` stub logs
  argv and selected Docker environment metadata, records child PIDs, and
  supports `ok`, `empty`, `denied`, `hostile`, `hang`/`stall`, `hang-ps`,
  `hang-stats` and `remote-context` modes.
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
| M4/V1 soak | `scripts/measure_performance.py` soak mode | Bounded/in-memory soak samples FDs, child count, RSS and writes and flags trends; short soak is labeled not-24h. Actual 24-hour run is still required. |
| V2 | `scripts/measure_performance.py` | Binary size (<2,000,000 bytes), host profile/revision/compiler, idle CPU (<1% of one core, app/children/total), RSS (<20,000,000 bytes app and concurrent tree peak), first useful frame (<300ms, p95 plus every miss flagged), input (<100ms, p95 plus every miss flagged), responsive exit, no writes, Docker off/available, subprocess helper costs, raw samples. |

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
  is explicitly marked bounded and not 24h evidence; leak flags compare early
  and late medians of memory, tree memory, FDs, tree FDs and children. The
  actual 24-hour run and its review are still required.
- **Docker modes:** the harness runs `docker --json --docker off|auto` as a
  probe. `off` must not spawn a helper; `auto` evidence is complete only when
  the candidate reports Docker source `ok` with reachable local Docker. Run
  both modes on a host where Docker is actually available, with a recorded
  container count.
- **Self-check scope:** `--self-check` uses only temporary synthetic drivers and
  fixtures to prove schema validation, PTY lifecycle, stubs, child accounting,
  latency paths and soak sampling work. It is labeled
  `evidence_eligible`/`protocol: self-check` and is never candidate evidence.

## Self-check results (this implementation pass)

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

## Observed candidate smoke run (harness verification, not release evidence)

After the harness self-checks, a smoke run was made against the workspace
candidate `./bloodstat` while other implementation work was in progress:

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

Failures observed at that moment (candidate may have changed since):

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

The smoke run did pass TTY fallbacks, 80×24 disk pressure/inspect/return with
JSON parity, resize sequence, search/sort/pause/identity disappearance,
lifecycle restoration, CLI/config/JSON scoped/privacy checks and docs schema
examples. Those remain smoke results for one architecture and do not replace
the release-evidence requirements below.

## Evidence still required (not claimed by this work)

1. **Final integrated executable.** Re-run both acceptance suites after the
   candidate is finalized and the observed gaps above are resolved (cold
   diagnose coverage must expose insufficient history instead of `evaluated`;
   interactive Docker must sample independently and become stale with age).
2. **Both native architectures.** Run the CLI/JSON/PTY suites and V2 measurements
   natively on Linux ARM64 and x86-64, recording separate host profiles,
   revisions and raw results; do not merge architectures into one number.
3. **Real Linux/SSH and Docker environment.** Run acceptance on an installed
   candidate as an unprivileged user over a real SSH session, with actual
   local Docker available and disabled modes, recording container/process
   counts and confirming the remote context is never contacted. The current
   `df` stub fixture assumption must be confirmed or adapted if candidate
   storage uses filesystem APIs.
4. **Failure-drill confirmation on the final dashboard.** Confirm the stall/
   stale age, bounded CPU, resize and secret checks against the integrated
   dashboard, plus helper cleanup and Ctrl-C/disconnect behavior.
5. **24-hour bounded-history soak.** Not run here. Record 24h FD, child, RSS and
   write samples, flag every miss, and retain raw evidence; a short bounded soak
   is not a substitute.
6. **Full V2 protocol evidence.** Run the proposed 30s warmup + 10min
   measurement, 30 fresh launches, 100 key events, Docker off and available,
   helper CPU/RSS costs, binary byte counts for each executable, latency
   distributions with outliers and every budget miss flagged.
7. **V1 evidence review and release approval.** Attach passing `blood test`,
   fixture/PTY/CLI results, this measurement evidence and the failure drill to
   the release PR; the architecture/checksum/clean-host rehearsal (V3) is
   outside this harness. No release claim is made here.
