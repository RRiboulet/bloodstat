---
id: "cli-ux-07"
status: ready
blocked-by: ["cli-ux-06"]
---

# Apply approved presentation to Processes and inspection

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R4, R5, R6, R7, R8, R11

## Scope

After the recorded Overview gate approval, propagate the approved shared minimal header/footer/help-only-window and semantic styling/state primitives to Processes and make only view-specific presentation changes. Preserve process identity, user, CPU, RSS, search, sort, reverse, pause/resume, full-screen inspection, context preservation and disappeared-identity reporting. Keep inspection full-screen at every interactive width (80 and 120 columns) with no side-panel remnants and Esc returning to the prior list context. Processes keeps its full U3 identity/user/CPU/RSS list and inspection fields; the Overview mockup ceiling does not apply to the Processes body and must not be altered here. Keep header host/uptime once per screen, non-Overview view identity, minimal footer, and `?` help documenting every U4 key including `p`, `w`, Tab/Enter drill-down and detail access; do not reintroduce old footer action/window tokens or old fixed attention/counts layout. Sanitize hostile process names and truncate at display-cell boundaries; keep duplicate prefixes distinguishable by suffix or short ID with full identity in inspection. Add or update renderer fixtures and PTY checks for this view.

This is desktop work only. The phone counterpart merged in `47ae8ae`; preserve it under R11. Neither the merge nor the historical phone timing records replaces cli-ux-06.

**Excludes:** Overview body/ceiling, single-warning and degradation layout, and Docker/Network/Storage/System view bodies; collection/sampling/scheduler/diagnostic changes; CLI/JSON/plain output changes; new controls or views; and weakening U3/U4 checks.

## Acceptance criteria

Processes retains PID, name, user if accessible, CPU, RSS, search, sort, reverse and inspection at 80 and 120 columns; full-screen inspection replaces the full screen at 80 and 120 columns and Esc returns to the prior list context. Header/footer/help/styling changes do not hide required fields or add routine window/status metadata. Search accepts/cancels, treats printable shortcuts literally, preserves identity by PID/start time across reorder and reports a disappeared identity rather than retargeting. `w` cycles within retention with the current window observable in help; pause freezes displayed values while collection continues and resume shows the newest snapshot. All palettes preserve labels and hostile text never emits raw controls or exceeds cell bounds; duplicate prefixes remain distinguishable. After frames for Processes at 80×24, 120×36 and 160×48 show no width overflow, overlap or corruption. At 48×26 the corresponding phone content, state and controls remain visible without overflow.

## Validation

Run `blood test` and `python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/acceptance-pty.json`, including `U3.six-views`, inspection/controls and hostile-text checks. Manually audit the Processes after frames at all three R1 sizes and perform the key walkthrough for search, sort, reverse, inspect/Esc, pause/resume and `w` (observing the window via help); inspect the diff to confirm no check was weakened. Compare this surface with `47ae8ae` on the same 48×26 fixture in color and ASCII/no-color modes (R11); record any intentional difference.
