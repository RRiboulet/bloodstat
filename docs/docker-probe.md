# Docker probe: local-only sampling limits

Status: evidence for ticket [v0.1.0-04](specs/tickets/v0.1.0-04-docker-probe.md), supporting requirements P2, M3 and V2. This probe is a measurement and verification harness for the v0.1.0 Docker collector, not the production collector itself.

The probe lives at [`scripts/probe-docker.py`](../scripts/probe-docker.py). It performs only read-only local Docker CLI metadata, inventory, stats and inspect calls. It never changes host configuration, never uses sudo or escalates privileges, never modifies containers, never reads container logs and never emits raw CLI stderr or environment contents.

## How to run

```sh
# Measure local CLI costs (default: 20 inventory, 10 stats, 20 inspect, 10 context, 30 host samples)
python3 scripts/probe-docker.py measure --json

# Measure the host-only Docker-off baseline without invoking Docker
python3 scripts/probe-docker.py measure --docker-off --json

# Verify endpoint policy, timeouts, cancellation and helper cleanup with stubs
python3 scripts/probe-docker.py verify
python3 scripts/probe-docker.py verify --json
```

The probe requires Python 3 (standard library only), Linux `/proc`, and optionally `strace` for the connection-trace checks. Exit status is 0 for a valid measurement or passing verification, 3 for a rejected remote endpoint, 2 for usage errors, and 1 when verification fails.

## Local-only endpoint policy

The effective endpoint is resolved once and cached for the monitoring process:

1. If `DOCKER_HOST` is set and non-empty, validate it directly without spawning Docker.
2. Otherwise resolve the current Docker context by running the local metadata command
   `docker context inspect --format '{{.Endpoints.docker.Host}}'`.
   This reads Docker client context metadata; it does not contact the daemon. It honors `DOCKER_CONTEXT`, `DOCKER_CONFIG` and the configured `currentContext`.
3. Accept only an absolute `unix:///...` socket path with no whitespace or NUL bytes.
   - `tcp://`, `http://`, `https://`, `ssh://` -> reject with `remote_endpoint_rejected`.
   - Any other scheme (for example `npipe://` or `fd://`) -> reject with `unsupported_endpoint_rejected`.
   - Malformed unix paths -> reject with `invalid_local_endpoint`.
4. A rejected endpoint exits 3 with an empty stdout and a safe stderr reason. The rejected endpoint string is never echoed because it may contain credentials (`tcp://user:password@host`).
5. After acceptance, Docker child processes run with fixed argument arrays and a sanitized environment: `DOCKER_HOST=<validated unix endpoint>` is forced, while `DOCKER_CONTEXT`, `DOCKER_TLS`, `DOCKER_TLS_VERIFY` and `DOCKER_CERT_PATH` are removed. No shell is used and no user-supplied Docker flags are interpolated.
6. Missing CLI, missing permission, unreachable daemon and hung helpers are reported by safe reason codes only: `cli_missing`, `context_timeout`, `context_invalid`, `timeout`, `output_limit`, `permission_denied`, `daemon_unreachable`, `nonzero_exit`, `spawn_error`, `remote_endpoint_rejected`, `unsupported_endpoint_rejected`, `invalid_local_endpoint`, and `disabled`.

Some Docker CLI commands needed for the production collector should remain fixed argument arrays too. The probe's measured commands are:

| Purpose | Command arguments |
|---|---|
| Context metadata (startup only) | `docker context inspect --format '{{.Endpoints.docker.Host}}'` |
| Inventory | `docker ps --all --no-trunc --format '{{.ID}}\t{{.Names}}\t{{.State}}\t{{.Status}}'` |
| Resource stats | `docker stats --no-stream --no-trunc --format '{{.ID}}\t{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}'` |
| State, restart count | `docker inspect --type container --format '{{.Id}}\t{{.Name}}\t{{.State.Status}}\t{{.RestartCount}}' <container IDs...>` |

The inspect command passes container IDs obtained from inventory as separate argv elements and is capped to 64 IDs in the probe to bound argument and output size. Container IDs are not included in the probe's reported command template.

## Proposed deadlines and cadence

Deadlines were chosen from the measured target-VPS distribution, with headroom for host contention:

| Source | Proposed deadline | Rationale |
|---|---|---|
| Context metadata | 1.0 s | Max observed 27.2 ms; run once at startup and cached, never per refresh |
| Inventory (`docker ps`) | 1.5 s | p95 213.8 ms, max 214.6 ms; ~7x headroom |
| Stats (`docker stats --no-stream`) | 4.0 s | Median 2028 ms, max 2200 ms; fixed daemon-side sampling takes about 2 s, so 4 s leaves headroom while staying below a 5 s cadence |
| Inspect (`docker inspect`) | 2.0 s | p95 42.4 ms, max 43.1 ms for 9 containers; generous for larger container sets |

All child processes run in their own process group with a hard deadline, a 1 MiB output cap, `SIGTERM` followed by a 0.25 s grace period and then `SIGKILL` to the process group, and blocking `wait4` reaping. `SIGINT`, `SIGTERM` and `SIGHUP` cancel the active process group, reap it, and exit with `128 + signal`. This prevents orphaned helpers and keeps a hung Docker CLI from blocking host sampling or input.

## Measured evidence

Measured on the target VPS on 2026-12-29T13:18:39Z with `python3 scripts/probe-docker.py measure --json` and `--docker-off --json`.

Host profile recorded by the probe:

- Architecture: `aarch64`
- CPU: ARM Neoverse-N1 (`CPU implementer 0x41`, `CPU part 0xd0c`), 2 logical CPUs
- OS/kernel: Ubuntu 24.04.5 LTS, `7.0.0-1016-oracle`
- Memory: 12,504,469,504 bytes (~11.65 GiB)
- Docker CLI: 29.9.2, endpoint `unix:///var/run/docker.sock` (resolved from context metadata)
- Containers at measurement time: 9 in inventory (8 running, 1 exited); `docker stats` reports the 8 running containers

### Per-command latency and child cost

Child CPU and `ru_maxrss` are from `wait4` for the direct Docker CLI child. `maxrss` is KiB; 1024 KiB is shown below as MiB to relate to the memory budget.

| Command | Samples | Wall min / median / p95 / max (ms) | Child CPU mean / median / max (ms) | Child maxrss median / max (KiB) | Errors/timeouts |
|---|---:|---|---|---|---|
| Context metadata | 10 | 20.70 / 22.41 / 27.20 / 27.20 | 20.98 / 21.06 / 21.43 | 27,652 / 28,068 | 0 / 0 |
| Inventory `ps --all --no-trunc` | 20 | 107.01 / 147.19 / 213.77 / 214.61 | 24.71 / 24.59 / 28.56 | 29,092 / 30,144 | 0 / 0 |
| Stats `stats --no-stream --no-trunc` | 10 | 2022.44 / 2028.27 / 2200.40 / 2200.40 | 31.91 / 32.74 / 37.11 | 30,386 / 31,044 | 0 / 0 |
| Inspect (9 container IDs) | 20 | 33.63 / 37.94 / 42.36 / 43.05 | 31.36 / 31.29 / 33.61 | 30,252 / 30,508 | 0 / 0 |

Raw stdout was successfully parsed every time; median output sizes were 28 B for context metadata, 1081 B for inventory, 941 B for stats and 955 B for inspect. Note that `docker stats --no-stream` has an inherent ~2.0 s wall time even on an idle 2-vCPU host, and its child RSS is ~30 MiB while running.

### Docker off comparison

Measured with `measure --docker-off --json` (host `/proc` baseline only; no Docker subprocess):

- Docker child invocations per 5 s: **0**
- Docker child CPU per 5 s: **0.0 ms**
- Docker child maxrss: **0 KiB**
- Docker child wall time per 5 s: **0.0 ms**
- Host `/proc` baseline: 6 aggregate files plus 258 `/proc/<pid>/comm` entries per frame; process CPU mean 3.04 ms/frame (median 3.005, max 3.661), wall median 3.006 ms

For a 2 s host frame and 5 s Docker cadence, the probe's steady-state projection is (1% of one core = 50 ms CPU per 5 s):

| Schedule | Projected CPU (% of one core) | CPU ms per 5 s |
|---|---:|---:|
| Docker off: host `/proc` baseline only | 0.151% | 7.555 |
| Docker on: inventory only every 5 s | 0.645% | 32.26 |
| Docker on: inventory + stats every 5 s | 1.284% | 64.17 |
| Docker on: inventory + stats + inspect every 5 s | 1.911% | 95.53 |
| Staggered fallback: inventory 10 s, stats 15 s, inspect 30 s | 0.715% | 35.77 |

Context metadata is a one-time startup cost of ~21 ms CPU / ~27 ms wall. If repeated at 5 s it would add roughly 0.42% of one core, so the production collector must cache it.

## Fallback decision

The measured full set at the specification's 5 s cadence exceeds the V2 idle dashboard CPU budget of `<1% of one core`: inventory + stats is already 1.284%, and adding inspect reaches 1.911%, even before any other collectors. The `docker stats` wall time is ~2.0 s, far above the 300 ms first-frame budget and the 100 ms input budget, so it must never run synchronously on the first frame or on the input/render path.

**Decision recorded for v0.1.0:** do not poll all three Docker CLI commands at 5 s. Use the staggered fallback: inventory every 10 s, stats every 15 s, inspect every 30 s, with at most one Docker child in flight, context metadata cached once at startup, 4 s stats deadline and stale-with-age handling on timeout. On the measured host this projects to 0.715% of one core including the host `/proc` baseline, leaving about 0.28 percentage points of headroom under the `<1%` gate. Stopped containers are represented from inventory; only running containers receive stats and absent stats must not be treated as zero activity.

If the 5 s cadence for all Docker fields is treated as non-negotiable, the options are a reviewed specification change documenting a budget miss, or the deferred direct local socket API from M3 in a later ticket. The probe does not silently claim 5 s all-in-one CLI sampling fits the `<1%` budget. Docker disabled (`docker = "off"`) must execute no Docker command and has zero child CPU/RSS overhead, as measured by the Docker-off baseline. Child RSS of ~27–30 MiB must be reported separately from the application's resident memory, per V2; it is transient while a helper runs and applies once per in-flight Docker child.

## Stub verification and safety checks

`python3 scripts/probe-docker.py verify --json` runs 12 synthetic checks. Verification result: **12/12 PASS** (about 11 s wall). The checks cover:

- Local recording stub: exact fixed argv for context metadata, inventory, stats and inspect; child environment forced to the validated local `unix://` endpoint with `DOCKER_CONTEXT`/TLS variables removed; a planted secret environment marker absent from stdout/stderr.
- Empty inventory succeeds distinctly as `available_empty` with `container_count: 0`, separate from unavailable/denied.
- Missing Docker CLI returns `unavailable` with `cli_missing`, not a crash or false zero.
- Denied stub returns `unavailable` with `permission_denied`; the raw stderr secret marker is not echoed.
- Remote `DOCKER_HOST=tcp://user:supersecret@127.0.0.1:9` exits 3 with zero stub invocations, no credential in output, and no `AF_INET`/`AF_INET6` syscalls under `strace -f -e trace=network`.
- Remote context metadata (`ssh://operator@203.0.113.10:22`) invokes only `context inspect` and rejects before `ps`/`stats`/`inspect`; no endpoint is echoed and no network syscall occurs.
- A temporary real `DOCKER_CONFIG` with `currentContext` pointing at `tcp://127.0.0.1:9` is rejected before daemon contact; the strace trace contains no network-related `AF_INET`/`AF_INET6` syscalls and the endpoint is not echoed.
- Hanging stub for inventory, inspect and stats (stub spawns `/bin/sleep 300` in the same process group): bounded at the proposed deadline; process tree records show `probe -> stub docker (new session/process group) -> sleep`, and every recorded PID is gone after cleanup (`alive_after_cleanup: []`). Latest recorded elapsed times: inventory 1.812 s (limit 2.25 s), inspect 2.462 s (limit 2.75 s), stats 4.397 s (limit 6.5 s; stats deadline is 4.0 s plus overhead).
- Cancellation: SIGTERM to the probe during a hanging inventory call exits 143 in 0.293 s; stub and spawned sleep are both gone.
- Real local measurement under strace: only `socket(AF_UNIX, ...)` and `connect(..., {sa_family=AF_UNIX, sun_path="/var/run/docker.sock"})` are present; `AF_INET` count is 0.

Example process-tree evidence from the last verification run:

```text
hanging-stats: probe pid 912375 -> stub docker pid 912411 (pgid 912411) -> /bin/sleep pid 912414
after timeout/cleanup: alive_after_cleanup = []
```

Connection-trace evidence from a real local measurement:

```sh
strace -f -e trace=network -o /tmp/probe-docker-local.strace \
  python3 scripts/probe-docker.py measure --json --host-iterations 1 \
  --context-iterations 1 --iterations 1 --stats-iterations 0 --inspect-iterations 1
grep -E 'socket\(|connect\(' /tmp/probe-docker-local.strace
# socket(AF_UNIX, SOCK_STREAM|SOCK_CLOEXEC|SOCK_NONBLOCK, 0) = 3
# connect(3, {sa_family=AF_UNIX, sun_path="/var/run/docker.sock"}, 23) = 0
# ... no AF_INET/AF_INET6 entries (AF_INET count: 0)
```

## Findings and limitations

- `docker stats --no-stream` takes ~2.0 s and ~30 MiB child RSS on this host; its latency variance and timeout handling must be asynchronous with stale status, never a blocking frame or input delay.
- Docker 29.9.2's Go template treats a missing `.State.Health` map entry as an error on containers without a health check (the probe's attempted `.State.Health` template failed). The production collector must represent absent health checks as "not unhealthy"/unknown, for example from `docker ps` status or full JSON `inspect`, rather than assuming health is present.
- `docker ps --all --no-trunc` includes stopped containers (9 here) while `docker stats` only reports running containers (8 here); merge by full container ID and keep stopped/absent stats distinct from zero.
- Inspect cost scales with the number of container IDs; the probe caps at 64 IDs. Revisit the 2.0 s inspect deadline on hosts with very large container counts.
- The measurements are from one 2-vCPU ARM64 host and one Docker CLI/daemon version. Re-run the probe on x86-64 and clean release hosts; do not treat these numbers as a universal budget claim.
- The probe does not modify host configuration and only creates temporary stub/config directories under its temp directory during `verify`, which it removes on exit. No containers are started, stopped, inspected for logs, or changed.
