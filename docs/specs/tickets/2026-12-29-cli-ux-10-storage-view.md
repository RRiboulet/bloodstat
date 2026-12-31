---
id: "cli-ux-10"
status: ready
blocked-by: ["cli-ux-06"]
---

# Apply approved presentation to Storage

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R4, R5, R6, R7, R8, R11

## Scope

After the recorded Overview gate approval, propagate the approved shared minimal header/footer/help-only-window and semantic styling/state primitives to Storage and make only view-specific presentation changes. Preserve mount capacity, root pressure and device throughput/trends at all U3 sizes. Use the accepted pressure semantics and units: root pressure `used / (used + available)` with thresholds evaluated unrounded and exact `used/total` in accurate binary units beside capacity/percentage displays; device throughput follows binary units per M2 with valid zero distinct. Keep full-disk, stale, missing/unavailable, disabled and valid-zero states distinct with ages shown only for stale, and keep mount/device identities sanitized and distinguishable within cell bounds. Keep header host once, view identity, minimal footer and help documenting all U4 keys; do not reintroduce old footer window/action tokens or old fixed attention/counts layout. Preserve applicable navigation, help, pause/resume, `w` window cycling observable via help and any view inspection state, with full-screen inspection and Esc return where the view provides it. Add or update renderer fixtures and PTY checks for this view.

This is desktop work only. The phone counterpart merged in `47ae8ae`; preserve it under R11. Neither the merge nor the historical phone timing records replaces cli-ux-06.

**Excludes:** Overview body/ceiling and Processes/Docker/Network/System view bodies; collection/Storage sampling changes; CLI/JSON/plain output changes; new controls or views; and weakening U3/U4 checks.

## Acceptance criteria

Storage retains mount capacity, root pressure and device throughput/trends at 80 and 120 columns; root pressure stays visible at 80×24 and uses the specified pressure formula, binary used/total units and unrounded thresholds. Full-disk, stale, unavailable, disabled and valid-zero states are distinct and never shown as fabricated zero or age. Header/footer/help/styling changes do not hide required fields or add routine window/status metadata. Controls (view switching, help, pause/resume, `w` observable through help, and any inspection/Esc) work without trapping the user; all palettes preserve labels and hostile text never emits raw controls or exceeds cell bounds. After frames for Storage at 80×24, 120×36 and 160×48 show no width overflow, overlap or corruption. At 48×26 the corresponding phone content, state and controls remain visible without overflow.

## Validation

Run `blood test` and `python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/acceptance-pty.json`, including `U3.six-views` and Storage/control checks. Manually audit the Storage after frames at all three R1 sizes with full-disk, stale, disabled, unavailable and valid-zero fixtures; inspect the diff to confirm no check was weakened. Compare this surface with `47ae8ae` on the same 48×26 fixture in color and ASCII/no-color modes (R11); record any intentional difference.
