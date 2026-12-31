# bloodstat

A small, read-only Linux terminal dashboard written in native Blood 0.0.26.
It answers what is under pressure, what evidence supports it, and how recent
that evidence is.

This repository currently contains an in-progress **v0.1.0 candidate** on
`feature/mobile-blood-dashboard`. It implements the interactive dashboard and
machine-readable JSON interface, but it is not yet a shipped release:
V1/V2/V3 release evidence is still pending (see
[Release status](#release-status)). For the target behavior and acceptance
gates, read the [v0.1.0 specification](docs/specs/v0.1.0.md); the
[roadmap](docs/roadmap.md) lists later work.

## Build and install

Requirements: Linux on x86-64 (`x86-64-v3`/AVX2) or ARM64 (`armv8.2-a` with
dot product and LSE atomics), glibc 2.27+, the Blood 0.0.26 toolchain
(Clang 16+), `/proc`, and POSIX `df`. Docker is optional.

Run from the repository root:

```sh
./scripts/check-blood-format.sh
blood check
blood lint
blood test
blood build --release -o ./bloodstat
install -m 0755 ./bloodstat ~/.local/bin/bloodstat
```

The build output `./bloodstat` is ignored and must not be committed.
`BLOOD_CPU=generic` lowers the CPU baseline at build time if needed.

Quick launch: run `./bloodstat` (or installed `bloodstat`) on a usable TTY for
the live dashboard; no service or configuration file is required.

## Usage

```text
bloodstat                     # interactive Overview on a usable TTY; otherwise one plain snapshot
bloodstat --once              # one plain snapshot even on a TTY; no escape sequences
bloodstat --watch             # refresh until interrupted; interactive on a TTY, separated plain reports otherwise
bloodstat --json              # one schema-v1 JSON object and newline
bloodstat --watch --json      # NDJSON, one complete JSON object per refresh
bloodstat processes --json [--limit N]
bloodstat docker --json
bloodstat storage --json
bloodstat diagnose --json     # diagnostics, evidence, coverage and freshness
bloodstat --help              # usage and data sources; performs no collection
```

The old prototype default of a one-shot plain report is now `--once`; a bare
invocation on a usable terminal opens the interactive dashboard. A usable
terminal requires both stdin and stdout TTYs and a cursor-capable `TERM`;
redirected input or `TERM=dumb` stays plain. JSON wins over TTY detection.

Options:

| Option | Meaning |
|---|---|
| `--refresh <duration>` | Sampling cadence, `100ms`..`1h` (default `2s`) |
| `--history <duration>` | In-memory retention: `1m`, `5m` or `15m` (default `5m`) |
| `--docker <auto\|off>` | Docker collection mode (default `auto`); `off` runs no Docker command |
| `--limit <n>` | Positive row limit for `processes` |

Quick controls: the compact phone footer shows `1-6 views`, `? help` and
`q quit` (and `Esc back` during inspection); wider layouts add applicable
focus, open/inspect, pause, window and search hints, and search shows
`Enter accept` / `Esc cancel`. `1`–`6` select Overview, Processes, Docker,
Network, Storage and System; Tab/Shift+Tab cycle focus; arrows or `j`/`k`
move; `g`/`G` first/last; Enter opens Overview panels or inspects selections;
Esc returns or clears a filter; `/` searches; `s` changes sort; `r` reverses;
`p` pauses/resumes; `w` cycles the history window (current value shown in
help); `?` shows contextual help; `q` quits. Ctrl-C, catchable termination
signals, SSH hangup and output failure stop collectors, cancel any in-flight
Docker helper, restore the terminal and exit promptly.

Responsive phone layout: at 48×26, all six views use a single-column compact
layout with a minimal header/footer, compact bars and labelled inline states;
the same compact shell applies across 40–48 columns and 24+ rows. Long
Processes and Docker lists page by rendered row capacity without skipped
entries, while help, pause/resume and inspection remain available; all rows
stay within the 26-row viewport with no horizontal scrolling. Below 40
columns, a compact text fallback is used.

Color fallback: interactive rendering selects truecolor, ANSI 256 or ANSI 16
from `COLORTERM`/`TERM`; `NO_COLOR` selects the plain ASCII palette, and
non-TTY output or `TERM=dumb` stays plain. ASCII styling emits no escape
sequences and `NO_COLOR` emits no color SGR. Severity and state always include
text labels, never color alone.

## Configuration

CLI overrides win over an optional TOML file, which wins over built-in
defaults. Resolution order is
`$XDG_CONFIG_HOME/bloodstat/config.toml`, then
`$HOME/.config/bloodstat/config.toml`, then defaults. A missing file is normal
and no configuration file is ever created by monitoring.

Supported keys are `[general] refresh` / `history`, `[collectors] docker`, and
the `[thresholds]` warning/critical percentages for disk, available memory and
CPU. Invalid configuration fails with the path, line/key context and a fixed
reason without echoing raw values. See [docs/config.md](docs/config.md).

## Metrics and data sources

- **Host:** `/proc/stat`, `/proc/loadavg`, `/proc/meminfo`, `/proc/uptime`,
  `/proc/net/dev`, `/proc/diskstats` and host identity/kernel/architecture
  where available. Rates use monotonic deltas; missing or reset counters yield
  unavailable rather than fabricated zero activity.
- **Processes:** `/proc/<pid>/comm`, `/proc/<pid>/status`, `/proc/<pid>/stat`
  and `/etc/passwd` (when readable) for names, users, RSS and CPU. Command
  lines and environments are never read. Identities are `(PID, start time)`,
  never row numbers.
- **Storage:** fixed-argument `df` plus block-device counters; root pressure
  uses unprivileged available space.
- **Docker:** optional local-only sampling of a forced `unix:///` endpoint
  through fixed-argument `docker context inspect`, `docker ps --all`,
  `docker stats --no-stream` and `docker inspect`. Remote endpoints and
  non-local schemes are rejected before container commands run. Child
  environment forces the validated local `DOCKER_HOST` and strips
  `DOCKER_CONTEXT` and TLS overrides. Missing Docker, denied access, empty
  inventories, timeouts and stale samples are distinct statuses with safe
  reason codes. `docker = "off"` invokes nothing.
- **Diagnostics and JSON:** shared normalized metrics feed the interactive
  views, plain output and schema-v1 JSON (`docs/schema-v1.json`, validated
  examples in [docs/json.md](docs/json.md)). Diagnostics carry stable codes,
  severity, observed value, threshold, observation window and freshness;
  insufficient history is reported as waiting/insufficient coverage, not health.

All externally sourced names and text are sanitized: terminal control
characters and escapes are removed or replaced, and display truncation happens
at display-cell boundaries. No environment dumps, command arguments, secrets
from configuration or container logs appear in reports or errors. Process,
container and interface names can themselves be sensitive; review reports
before sharing them.

## Testing and acceptance

```sh
python3 tests/acceptance_common.py
python3 tests/acceptance_cli.py --candidate ./bloodstat --report-json target/acceptance-cli.json
python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/acceptance-pty.json
python3 scripts/measure_performance.py --candidate ./bloodstat --quick
```

The acceptance harnesses are independent stdlib scripts that drive the public
executable with temporary PATH `df`/`docker` stubs, isolated XDG/HOME/work
directories and real pseudo-terminals. See [docs/validation.md](docs/validation.md)
for coverage and evidence requirements, and [docs/terminal.md](docs/terminal.md)
for terminal lifecycle details and recovery after uncatchable termination.

## Limitations

- Linux only; relies on `/proc`, POSIX `df` and Linux process/terminal APIs.
- Native CPU baselines are x86-64-v3/AVX2 and ARM64 armv8.2-a with dot
  product and LSE atomics; older CPUs need `BLOOD_CPU=generic` at build time.
- Process names come from the kernel's 15-character `comm`; command lines and
  arguments are intentionally never read. Memory and disk are point-in-time
  snapshots; history is bounded in memory and is not persisted.
- Docker requires permission to access the local daemon socket. `bloodstat`
  never escalates privileges, retries with `sudo`, contacts a remote daemon or
  mutates containers/files.
- The Docker CLI path is expensive: `docker stats --no-stream` takes about 2 s
  and ~30 MiB child RSS on the measured host, and the probe's projected
  steady-state Docker-enabled CPU exceeds the V2 `<1%` idle budget at the
  specification's 5 s cadence. The collector therefore uses the staggered
  inventory/stats/inspect fallback with async stale handling; see
  [docs/docker-probe.md](docs/docker-probe.md). This remains a known
  performance gap against V2 rather than a release claim.
- Monitoring uses no background service, mandatory writes or persistent
  storage. The interactive terminal cannot restore itself after `SIGKILL`,
  kernel crash or abrupt power/network loss; recovery steps are in
  [docs/terminal.md](docs/terminal.md).

## Release status

The candidate passes the local CLI/PTY acceptance suites on the development
host, but **V1/V2/V3 release gates are still pending**:

- **V1:** reproducible test matrix on both native architectures, real
  SSH/unprivileged Docker environment, full failure drill evidence and a
  24-hour bounded-history soak.
- **V2:** installed-release benchmark on ARM64 and x86-64, including Docker
  off/available modes; the Docker-enabled idle CPU budget is currently missed
  on the measured host.
- **V3:** release archives/checksums, changelog, real terminal recording and
  clean-host installation rehearsal.

No release artifacts are published and no release claim is made.
