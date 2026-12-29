# bloodstat

A small, read-only Linux terminal dashboard written in native Blood 0.0.26.

It shows aggregate CPU utilization, memory, root filesystem usage, the top
processes by RSS (names only), and running Docker containers. One-shot output is
a clean aligned report; `--watch` refreshes about every 2 seconds until Ctrl-C.

This README describes the current prototype. See the [v0.1.0 release specification](docs/specs/v0.1.0.md) for the target behavior and the [roadmap](docs/roadmap.md) for planned work.

## Build and install

Requires the Blood 0.0.26 toolchain (Clang 16+) and standard Linux `/proc` plus
`df`. Docker is optional.

Run from the repository root:

```sh
blood check
blood test
blood build -o ./bloodstat
install -m 0755 ./bloodstat ~/.local/bin/bloodstat
```

## Usage

```text
bloodstat            # one-shot report
bloodstat --watch    # live refresh ~2s; Ctrl-C to quit
bloodstat --help     # options and data sources
```

Output is plain when stdout is piped, and ANSI color/unicode bars are used on a
TTY (disabled by `NO_COLOR` or `TERM=dumb`).

## Metrics and data sources

- **CPU**: aggregate `cpu` line from `/proc/stat`; utilization is computed from
  the delta of busy versus total jiffies (user, nice, system, idle, iowait, irq,
  softirq, steal), not from load average. One-shot samples over 250 ms; watch
  uses the elapsed interval between frames.
- **Memory**: `/proc/meminfo` `MemTotal` and `MemAvailable`; used is
  `MemTotal - MemAvailable`.
- **Disk /**: `df -P -k /` (fixed argv, no shell), showing used, total, and free.
- **Processes**: `/proc/<pid>/comm` and `VmRSS` from `/proc/<pid>/status`, sorted
  by RSS descending (pid tie-break), top 5. Command lines and arguments are
  never read.
- **Docker**: `docker ps --format '{{.Names}}\t{{.Status}}'` (fixed argv, no
  sudo, 1.5 s timeout). Missing Docker, a non-zero exit, or a timeout is shown
  as `unavailable` without failing the dashboard.

All externally sourced names and statuses are sanitized: terminal control
characters (C0, DEL, C1 including ESC) become `?`, and long text is truncated to
keep rows within 80 columns.

## Limitations

- Linux only (relies on `/proc` and POSIX `df`).
- Process names come from the kernel's 15-character `comm`, not full command
  lines; names only, by design.
- Memory and disk are point-in-time snapshots of `/proc/meminfo` and root `df`.
- Docker requires permission to access the daemon socket; `bloodstat` never
  escalates privileges and never retries with `sudo`.
- Watch mode exits on Ctrl-C (default SIGINT) and does not persist history.
- No extra packages or runtime dependencies beyond the Blood binary, `/proc`,
  `df`, and optional Docker.
