---
id: "cli-ux-11"
status: ready
blocked-by: ["cli-ux-06"]
---

# Apply approved presentation to System

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R4, R5, R6, R7, R8, R11

## Scope

After the recorded Overview gate approval, propagate the approved shared minimal header/footer/help-only-window and semantic styling/state primitives to System and make only view-specific presentation changes. Preserve host, kernel, architecture, uptime, per-core usage, load, RAM and swap at all U3 sizes. Show host identity once per screen in System content and do not repeat it in the header (confirm the final non-Overview header composition at the R2 gate); avoid host/uptime duplication anywhere on the screen. Keep memory semantics as RAM used = total - available and swap used = total - free with binary units, and keep missing/unavailable, stale, disabled and valid-zero swap/memory/load states distinct with age only for stale. Sanitize hostile host/OS strings and truncate at display-cell boundaries. Keep view identity, minimal footer and help documenting all U4 keys; do not reintroduce old footer window/action tokens or old fixed attention/counts layout. Preserve applicable navigation, help, pause/resume, `w` window cycling observable via help and any view inspection state, with full-screen inspection and Esc return where the view provides it. Add or update renderer fixtures and PTY checks for this view.

This is desktop work only. The phone counterpart merged in `47ae8ae`; preserve it under R11. Neither the merge nor the historical phone timing records replaces cli-ux-06.

**Excludes:** Overview body/ceiling and Processes/Docker/Network/Storage view bodies; collection/host sampling changes; CLI/JSON/plain output changes; new controls or views; and weakening U3/U4 checks.

## Acceptance criteria

System retains host, kernel, architecture, uptime, per-core usage, load, RAM and swap at 80 and 120 columns, with the host shown once per screen in System content and not duplicated in the header. Header/footer/help/styling changes do not hide required fields or add routine window/status metadata. Stale, unavailable, disabled and valid-zero states are distinct with no fabricated ages or zeros. Controls (view switching, help, pause/resume, `w` observable through help, and any inspection/Esc) work without trapping the user; all palettes preserve labels and hostile host/OS text never emits raw controls or exceeds cell bounds. After frames for System at 80×24, 120×36 and 160×48 show no width overflow, overlap or corruption. At 48×26 the corresponding phone content, state and controls remain visible without overflow.

## Validation

Run `blood test` and `python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/acceptance-pty.json`, including `U3.six-views`, hostile-host and System/control checks. Manually audit the System after frames at all three R1 sizes with hostile-host, stale/unavailable/valid-zero and short-height fixtures; inspect the diff to confirm no check was weakened. Compare this surface with `47ae8ae` on the same 48×26 fixture in color and ASCII/no-color modes (R11); record any intentional difference.
