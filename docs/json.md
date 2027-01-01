# JSON and NDJSON contract (schema v1)

`bloodstat` renders automation output from the same frozen `LiveSnapshot` used
by the plain and interactive renderers. JSON rendering is pure and never reads
host state, consults TTY settings, emits ANSI escapes or prints progress text.

The machine-readable schema is [`schema-v1.json`](schema-v1.json) (JSON Schema
draft 2020-12). Additive fields are allowed within v1; changing a unit, type or
the meaning of an existing field requires a new `schema_version`.

## Public API

All items live in the `main` namespace in [`json.blood`](../json.blood):

```blood
pub fn json_record(
    live: LiveSnapshot,
    command: Command,
    limit: Option<u64>,
    sampled_at_ns: i64,
    config: Config
) -> str

pub fn json_line(
    live: LiveSnapshot,
    command: Command,
    limit: Option<u64>,
    sampled_at_ns: i64,
    config: Config
) -> str
```

- `json_record` returns one compact JSON object with no trailing newline.
- `json_line` appends exactly one `\n` for `--watch --json` NDJSON streaming.
- `sampled_at_ns` is the UTC wall-clock sample time in Unix epoch nanoseconds
  (for example `std.time.wall_ns()`). Monotonic source capture times are mapped
  relative to `live.snapshot.captured_ns` so every timestamp stays UTC RFC 3339
  and testable with frozen fixtures.
- Non-Docker sources use `config.refresh_ns * 2` as their freshness cutoff.
  Docker samples follow the scheduler's fixed 5 s cadence rather than the
  display refresh: a successful Docker source stays fresh through age
  `9,999,999,999` ns and becomes `stale` with reason `sample_overdue` at age
  `10,000,000,000` ns (twice the 5 s Docker cadence, matching the scheduler's
  `age >= cadence * multiplier` rule). This boundary does not move when
  `refresh` changes. For each source, an age above its cutoff marks it `stale`
  with reason `sample_overdue` even if its stored status was still `ok`;
  explicit failures, absent/disabled timestamps and per-field ages are
  preserved. (Reviewed contract correction: this bullet previously applied
  `config.refresh_ns * 2` to every source, which falsely marked 4–5 s Docker
  samples overdue at the default 2 s display refresh.)
- `limit` applies only to `.Processes`. Callers must reject `--limit 0` or a
  non-positive/non-integer value before rendering; invalid invocation produces
  no payload.
- `command` selects the requested section and only the relevant `sources`
  entries. The CLI routing expected by ticket 16/21 is:

| Invocation | `command` | Sections present | `sources` present | `scope.limit` |
|---|---|---|---|---|
| `--json` / `--watch --json` | `.Monitor` | `host`, `network`, `storage`, `processes`, `docker` | all | `null` |
| `processes --json [--limit N]` | `.Processes` | `processes` | `processes` | `N` or `null` |
| `docker --json` | `.Docker` | `docker` | `docker` | `null` |
| `storage --json` | `.Storage` | `storage` | `storage_mounts`, `storage_devices` | `null` |
| `diagnose --json` | `.Diagnose` | none | all | `null` |

Every record always includes `schema_version: 1`, `scope`, `sampled_at`,
`sources`, `diagnostics` and `coverage`. `diagnostics` and `coverage` are always
arrays; missing history or unavailable sources appear in `coverage` with
`fresh: false` and a safe `reason` code rather than an implied healthy result.

## Semantics

- **Null versus empty:** unknown/unavailable measurements are `null`. Empty
  arrays mean a successful empty collection (for example zero processes or
  containers). A disabled or never-successful source has `last_success: null`
  and `age_seconds: null`; a stale source retains its last success timestamp and
  growing age.
- **Units:** canonical numeric names carry explicit units:
  `usage_percent`, `*_percent`, `*_bytes`, `*_seconds`, `*_bytes_per_second`.
  Values retain collector precision and native JSON number formatting.
- **Identity:** processes use `process:<pid>:<start_time_ticks>`, interfaces
  `interface:<name>`, mounts `mount:<mount_point>`, devices `device:<name>` and
  containers `container:<name>`. Process records are sorted by CPU descending,
  RSS descending and PID ascending (missing CPU last) before `--limit` is
  applied; `processes.total` is the pre-limit count and `returned` is the number
  emitted. `DockerSource` keeps the stable `resource_id`, `name` and `status`
  fields; extended container detail is additive in v1. When the caller supplies
  `ContainerInput` evidence, containers also expose `id`, `state`, `health`,
  `restart_count`, `cpu_percent`, `memory_usage_bytes`, `memory_limit_bytes`,
  `captured_at`, `stats_observed_at` and `inspect_observed_at`. Unknown values
  are `null`; when explicit `state` is absent it is derived from the container
  status text, and `health` uses `unknown`, `none` (no health check), `healthy`,
  `starting` or `unhealthy`, so an absent health check is not reported as
  unhealthy.
- **Sanitization:** external strings (host identity, process/user names,
  interfaces, mount/device/docker names and status text, diagnostic resources)
  are passed through `sanitize` before JSON escaping. JSON output contains no
  raw ESC/control bytes, arguments, environment values or container logs.
- **Diagnostics:** each finding carries `code`, `severity`, `resource`, observed
  value/threshold/unit, required and observed windows in seconds, first
  observed and observation timestamps, `fresh`/`age_seconds`, safe state detail
  and a safe investigative `suggestion`. `coverage` exposes each evaluated rule's
  status, freshness, observed/required window and reason code. Sustained rules
  report `waiting` with `window_incomplete` until their required fresh history
  window is observed; a cold one-shot diagnose never reports them as evaluated
  healthy.

## Examples

Full one-shot record (`bloodstat --json` or one line of
`bloodstat --watch --json`):

```json
{
  "schema_version": 1,
  "scope": {"command": "monitor", "limit": null},
  "sampled_at": "2023-11-14T22:13:20Z",
  "sources": {
    "host": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null},
    "cpu": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null},
    "memory": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null},
    "disk": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null},
    "processes": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null},
    "network": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null},
    "storage_mounts": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null},
    "storage_devices": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null},
    "docker": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null}
  },
  "host": {
    "hostname": "test-host",
    "kernel": "6.8.0",
    "architecture": "x86_64",
    "logical_cores": 4,
    "uptime_seconds": 3600.0,
    "load_1m": 0.5,
    "load_5m": 0.4,
    "load_15m": 0.3,
    "cpu_usage_percent": 25.0,
    "cores": [{"name": "cpu0", "usage_percent": 25.0}, {"name": "cpu1", "usage_percent": null}],
    "memory": {
      "total_bytes": 8000000000,
      "available_bytes": 2000000000,
      "used_bytes": 6000000000,
      "used_percent": 75.0,
      "available_percent": 25.0
    },
    "swap": {
      "total_bytes": 1000000000,
      "free_bytes": 500000000,
      "used_bytes": 500000000,
      "used_percent": 50.0
    }
  },
  "network": {
    "aggregate_rx_bytes_per_second": 2048.0,
    "aggregate_tx_bytes_per_second": 1024.0,
    "interfaces": [
      {"id": "interface:eth0", "name": "eth0", "is_loopback": false, "rx_bytes_per_second": 2048.0, "tx_bytes_per_second": 1024.0},
      {"id": "interface:lo", "name": "lo", "is_loopback": true, "rx_bytes_per_second": 0.0, "tx_bytes_per_second": 0.0}
    ]
  },
  "storage": {
    "mounts": [
      {"id": "mount:/", "source": "/dev/sda1", "mount_point": "/", "fs_type": "ext4", "total_bytes": 1000, "used_bytes": 900, "available_bytes": 100, "used_percent": 90.0, "status": "ok"}
    ],
    "devices": [
      {"id": "device:sda", "name": "sda", "read_bytes_per_second": 2048.0, "write_bytes_per_second": 1024.0}
    ]
  },
  "processes": {
    "total": 3,
    "returned": 3,
    "records": [
      {"id": "process:10:100", "pid": 10, "start_time_ticks": 100, "name": "worker-a", "uid": 1000, "user": "ubuntu", "cpu_percent": 50.0, "rss_bytes": 300},
      {"id": "process:20:200", "pid": 20, "start_time_ticks": 200, "name": "worker-b", "uid": 1000, "user": "ubuntu", "cpu_percent": 50.0, "rss_bytes": 200},
      {"id": "process:30:300", "pid": 30, "start_time_ticks": 300, "name": "worker-c", "uid": 1000, "user": "ubuntu", "cpu_percent": 10.0, "rss_bytes": 100}
    ]
  },
  "docker": {
    "containers": [
      {
        "resource_id": "container:web",
        "name": "web",
        "status": "Up 2 hours",
        "id": "aaa111111111",
        "state": "running",
        "health": "healthy",
        "restart_count": 2,
        "cpu_percent": 1.5,
        "memory_usage_bytes": 13107200,
        "memory_limit_bytes": 104857600,
        "captured_at": "2023-11-14T22:13:20Z",
        "stats_observed_at": "2023-11-14T22:13:20Z",
        "inspect_observed_at": "2023-11-14T22:13:20Z"
      }
    ]
  },
  "diagnostics": [
    {
      "code": "CPU_USAGE_HIGH",
      "severity": "warning",
      "resource": "cpu:aggregate",
      "observed_value": 91.5,
      "threshold": 90.0,
      "unit": "percent",
      "window_seconds": 30.0,
      "observed_window_seconds": 30.0,
      "first_observed_at": "2023-11-14T22:13:15Z",
      "observed_at": "2023-11-14T22:13:20Z",
      "fresh": true,
      "age_seconds": null,
      "state_detail": "alert_warning",
      "suggestion": "Open the Processes view sorted by CPU usage"
    }
  ],
  "coverage": [
    {
      "code": "CPU_USAGE_HIGH",
      "resource": "cpu:aggregate",
      "status": "evaluated",
      "fresh": true,
      "observed_window_seconds": 30.0,
      "required_window_seconds": 30.0,
      "reason": "ok"
    }
  ]
}
```

Scoped process report sorted before limiting (`bloodstat processes --json --limit 2`):

```json
{
  "schema_version": 1,
  "scope": {"command": "processes", "limit": 2},
  "sampled_at": "2023-11-14T22:13:20Z",
  "sources": {
    "processes": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null}
  },
  "processes": {
    "total": 3,
    "returned": 2,
    "records": [
      {"id": "process:10:100", "pid": 10, "start_time_ticks": 100, "name": "worker-a", "uid": 1000, "user": "ubuntu", "cpu_percent": 50.0, "rss_bytes": 300},
      {"id": "process:20:200", "pid": 20, "start_time_ticks": 200, "name": "worker-b", "uid": 1000, "user": "ubuntu", "cpu_percent": 50.0, "rss_bytes": 200}
    ]
  },
  "diagnostics": [],
  "coverage": []
}
```

Successful empty collection (`bloodstat processes --json` with zero observed rows):

```json
{
  "schema_version": 1,
  "scope": {"command": "processes", "limit": null},
  "sampled_at": "2023-11-14T22:13:20Z",
  "sources": {
    "processes": {"status": "ok", "last_success": "2023-11-14T22:13:20Z", "age_seconds": 0.0, "fresh": true, "reason": null}
  },
  "processes": {"total": 0, "returned": 0, "records": []},
  "diagnostics": [],
  "coverage": []
}
```

Scoped Docker and storage reports include their selected source status:

```json
{
  "schema_version": 1,
  "scope": {"command": "docker", "limit": null},
  "sampled_at": "2023-11-14T22:13:20Z",
  "sources": {
    "docker": {"status": "disabled", "last_success": null, "age_seconds": null, "fresh": false, "reason": "disabled"}
  },
  "docker": {"containers": []},
  "diagnostics": [],
  "coverage": []
}
```

```json
{
  "schema_version": 1,
  "scope": {"command": "storage", "limit": null},
  "sampled_at": "2023-11-14T22:13:20Z",
  "sources": {
    "storage_mounts": {"status": "unavailable", "last_success": null, "age_seconds": null, "fresh": false, "reason": "df_unavailable"},
    "storage_devices": {"status": "unavailable", "last_success": null, "age_seconds": null, "fresh": false, "reason": "diskstats_unavailable"}
  },
  "storage": {"mounts": [], "devices": []},
  "diagnostics": [],
  "coverage": []
}
```

Stale/partial record (`bloodstat diagnose --json` without sufficient fresh history;
unknown values are `null` and stale evidence keeps its age):

```json
{
  "schema_version": 1,
  "scope": {"command": "diagnose", "limit": null},
  "sampled_at": "2023-11-14T22:13:20Z",
  "sources": {
    "host": {"status": "unavailable", "last_success": null, "age_seconds": null, "fresh": false, "reason": "source_unavailable"},
    "cpu": {"status": "unavailable", "last_success": null, "age_seconds": null, "fresh": false, "reason": "source_unavailable"},
    "memory": {"status": "unavailable", "last_success": null, "age_seconds": null, "fresh": false, "reason": "source_unavailable"},
    "disk": {"status": "unavailable", "last_success": null, "age_seconds": null, "fresh": false, "reason": "source_unavailable"},
    "processes": {"status": "stale", "last_success": "2023-11-14T22:13:12Z", "age_seconds": 8.0, "fresh": false, "reason": "proc_unavailable"},
    "network": {"status": "unavailable", "last_success": null, "age_seconds": null, "fresh": false, "reason": "source_unavailable"},
    "storage_mounts": {"status": "unavailable", "last_success": null, "age_seconds": null, "fresh": false, "reason": "df_unavailable"},
    "storage_devices": {"status": "unavailable", "last_success": null, "age_seconds": null, "fresh": false, "reason": "diskstats_unavailable"},
    "docker": {"status": "disabled", "last_success": null, "age_seconds": null, "fresh": false, "reason": "disabled"}
  },
  "diagnostics": [],
  "coverage": [
    {
      "code": "CPU_USAGE_HIGH",
      "resource": "cpu:aggregate",
      "status": "unavailable",
      "fresh": false,
      "observed_window_seconds": 0.0,
      "required_window_seconds": 30.0,
      "reason": "source_unavailable"
    }
  ]
}
```

## Validation

Focused tests in `json.blood` exercise full, scoped, empty and stale fixtures and
invoke Python to parse each record and every fenced example above, checking the
schema with `jsonschema` when available (and falling back to strict JSON parse
and required-envelope checks when it is not installed). To validate explicitly
with the schema locally:

```sh
python3 -c '
import json, re, sys, jsonschema
schema = json.load(open("docs/schema-v1.json"))
for block in re.findall(r"```json\n(.*?)\n```", open("docs/json.md").read(), re.S):
    jsonschema.validate(json.loads(block), schema)
print("schema examples ok")
'
```
