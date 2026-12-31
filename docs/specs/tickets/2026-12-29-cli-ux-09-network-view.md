---
id: "cli-ux-09"
status: ready
blocked-by: ["cli-ux-06"]
---

# Apply approved presentation to Network

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R4, R5, R6, R7, R8, R11

## Scope

After the recorded Overview gate approval, propagate the approved shared minimal header/footer/help-only-window and semantic styling/state primitives to Network and make only view-specific presentation changes. Preserve per-interface receive/transmit rates and trends and the clearly labelled aggregate excluding loopback at all U3 sizes, using `↓` receive and `↑` transmit consistently, binary `KiB/s`/`MiB/s`/`GiB/s` per M2 and valid zero `0 B/s`. Keep interface identity sanitized and distinguishable, and keep missing/unavailable/stale/disabled and valid-zero values distinct with age shown only for stale. Keep header host once, view identity, minimal footer and help documenting all U4 keys; do not reintroduce old footer window/action tokens or old fixed attention/counts layout. Preserve applicable navigation, help, pause/resume, `w` window cycling observable via help and any view inspection state, with full-screen inspection and Esc return where the view provides it. Truncate at display-cell boundaries without overlap and add or update renderer fixtures and PTY checks for this view.

This is desktop work only. The phone counterpart merged in `47ae8ae`; preserve it under R11. Neither the merge nor the historical phone timing records replaces cli-ux-06.

**Excludes:** Overview body/ceiling and Processes/Docker/Storage/System view bodies; collection/network sampling changes; CLI/JSON/plain output changes; new controls or views; and weakening U3/U4 checks.

## Acceptance criteria

Network retains per-interface rates/trends and the labelled aggregate at 80 and 120 columns with correct receive/transmit direction and binary units; interface names are sanitized and distinguishable; stale/missing/unavailable/disabled and valid-zero states are distinct and never imply fabricated health or age. Header/footer/help/styling changes do not hide required fields or add routine window/status metadata. Controls (view switching, help, pause/resume, `w` observable through help, and any inspection/Esc) work and do not trap the user; all palettes preserve labels and hostile text never emits raw controls or exceeds cell bounds. After frames for Network at 80×24, 120×36 and 160×48 show no width overflow, overlap or corruption. At 48×26 the corresponding phone content, state and controls remain visible without overflow.

## Validation

Run `blood test` and `python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/acceptance-pty.json`, including `U3.six-views` and Network/control checks. Manually audit the Network after frames at all three R1 sizes with stale, unavailable and zero-rate fixtures; inspect the diff to confirm no check was weakened. Compare this surface with `47ae8ae` on the same 48×26 fixture in color and ASCII/no-color modes (R11); record any intentional difference.
