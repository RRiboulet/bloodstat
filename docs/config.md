# Configuration

`bloodstat` starts with built-in defaults and reads an optional TOML file. A
clean launch never creates or modifies a configuration file. Precedence is:

1. CLI overrides (when wired by the caller)
2. optional user configuration file
3. built-in defaults

The parser is implemented in [`config.blood`](../config.blood). Live reload and
an interactive settings editor are out of scope for v0.1.0-05.

## File location

The file is resolved in this order:

1. `$XDG_CONFIG_HOME/bloodstat/config.toml` when `XDG_CONFIG_HOME` is set and
   non-empty.
2. `$HOME/.config/bloodstat/config.toml` when `HOME` is set and non-empty.
3. Otherwise there is no configuration file and defaults apply.

A missing file is normal. An existing file that cannot be read, or that contains
an invalid setting, fails with a safe error. Errors include the resolved path,
1-based line number when applicable, the offending key (section-qualified where
possible), and a fixed reason. Raw values are never echoed, so secrets in bad
values do not appear in diagnostics. Control characters in paths or keys are
replaced with `?`.

## Supported keys

All sections and keys below are the minimal v0.1.0 spelling. Any other section,
key, duplicate key, malformed line, missing value or wrong value type is
rejected. Arrays, nested tables, inline tables, multi-line strings and TOML
features outside this small dialect are not accepted. Comments start with `#`
outside a double-quoted string; blank lines and leading/trailing whitespace are
ignored.

### `[general]`

| Key | Type | Default | Accepted range / values |
|---|---|---|---|
| `refresh` | quoted duration | `"2s"` | Positive integer plus `ms`, `s`, `m` or `h`; `100ms` through `1h` inclusive |
| `history` | quoted duration | `"5m"` | Retention exactly `1m`, `5m` or `15m` (equivalent durations `60s`, `300s`, `900s` are accepted) |

Durations are integers only: `"1.5s"` is rejected, as are zero, negative
values, values without a unit, unknown units and values that overflow
nanoseconds. `refresh` caps the sampling delay; `history` caps the in-memory
retention window.

### `[collectors]`

| Key | Type | Default | Accepted values |
|---|---|---|---|
| `docker` | quoted string | `"auto"` | `"auto"` or `"off"` (lowercase, exact) |

`docker = "off"` is the explicit disabled representation and must execute no
Docker command. Docker is optional; a missing or unavailable Docker CLI while in
`"auto"` mode is informational, not a recurring failure incident.

### `[thresholds]`

All percentage thresholds are unrounded finite numbers in the inclusive range
`0` through `100`. `NaN` and infinities are rejected.

| Key | Default | Meaning |
|---|---|---|
| `disk_warning` | `80` | Root filesystem usage percentage at or above which warning applies |
| `disk_critical` | `95` | Root filesystem usage percentage at or above which critical applies |
| `memory_available_warning` | `15` | Available memory percentage at or below which warning applies |
| `memory_available_critical` | `5` | Available memory percentage at or below which critical applies |
| `cpu_warning` | `90` | Aggregate CPU usage percentage at or above which warning applies |
| `cpu_critical` | `98` | Aggregate CPU usage percentage at or above which critical applies |

Threshold ordering is validated after the whole file is read, so a valid pair
may be written in either order:

- `disk_warning < disk_critical`
- `memory_available_critical < memory_available_warning`
- `cpu_warning < cpu_critical`

Equal or inverted pairs fail with a threshold-order error. Runtime comparisons
are inclusive and use unrounded values.

## CLI overrides (proposed spelling)

The loader accepts typed overrides mirroring the file keys:

| Override | Equivalent key |
|---|---|
| `--refresh <duration>` | `general.refresh` |
| `--history <duration>` | `general.history` |
| `--docker <auto\|off>` | `collectors.docker` |

CLI values use the same parsers and ranges as file values and win over the
file. Invalid CLI overrides fail with the override name (for example
`--refresh`) and the same fixed reason text, without echoing the supplied value.

## Proposed decisions recorded before freezing

- Keep the exact key spelling from the v0.1.0 specification; Docker disabling is
  spelled `"off"`, not `false` or `"disabled"`.
- Durations require an integer plus explicit `ms`/`s`/`m`/`h` unit. Fractional
  and unitless durations are not accepted.
- Retention is restricted to the three documented views (`1m`, `5m`, `15m`)
  rather than an arbitrary duration range.
- Percentage thresholds accept fractions and endpoint values `0` and `100` for
  testability near limits; ordering must remain strictly valid.
- Invalid configuration never echoes raw values. Error context is path, line,
  and key plus a fixed reason.

## Examples

```toml
# ~/.config/bloodstat/config.toml
[general]
refresh = "3s"   # sample cadence, must be 100ms..1h
history = "15m"  # one of 1m, 5m, 15m

[collectors]
docker = "off"   # never invoke Docker

[thresholds]
disk_warning = 75.5
disk_critical = 92
memory_available_warning = 20
memory_available_critical = 8
cpu_warning = 85
cpu_critical = 97.5
```

A clean zero-config launch resolves the path, sees no file and uses the defaults
above without writing anything.
