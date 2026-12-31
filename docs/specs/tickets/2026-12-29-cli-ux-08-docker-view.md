---
id: "cli-ux-08"
status: ready
blocked-by: ["cli-ux-06"]
---

# Apply approved presentation to Docker and inspection

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R4, R5, R6, R7, R8, R11

## Scope

After the recorded Overview gate approval, propagate the approved shared minimal header/footer/help-only-window and semantic styling/state primitives to Docker and make only view-specific presentation changes. Preserve distinguishable container identity (duplicate names/prefixes distinguished by suffix or short ID, full identity in inspection), state, health and available resource/restart evidence; no health check is not unhealthy. Keep missing Docker access distinct from an empty valid-zero inventory, and show stale/unavailable/disabled/collecting states with correct freshness semantics: stale carries age and retained counts marked explicit `stale <age>` and last totals, while unavailable/disabled/collecting have no fabricated age or zero and disabled never implies zero. Use the accepted Docker count mapping: `running` = exact `running`; `stopped` = exact `exited` including normalized `exited (code)`; any other state (`created`, `paused`, `restarting`, `removing`, `dead`, unknown) is `other` and appears only when nonzero as `· N other`, never folded into zero or stopped (resolve `dead` grouping at the R2 gate). Preserve filter/search, selection, pause/resume, full-screen inspection and Esc return to prior list context at every interactive width; keep header host once, view identity, minimal footer and help documenting all U4 keys. Sanitize hostile container names/IDs and truncate at display-cell boundaries.

This is desktop work only. The phone counterpart merged in `47ae8ae`; preserve it under R11. Neither the merge nor the historical phone timing records replaces cli-ux-06.

**Excludes:** Overview body/ceiling and Processes/Network/Storage/System view bodies; collection/Docker probe changes; CLI/JSON/plain output or diagnostic changes; new controls or views; and weakening U3/U4 checks.

## Acceptance criteria

Docker retains distinguishable identity, state, health and available resource/restart evidence at 80 and 120 columns; duplicate names/prefixes remain distinguishable within cell bounds and full identity remains in full-screen inspection; missing access is distinct from empty inventory and never shown as a fabricated zero or age; stale/unavailable/disabled/collecting states are distinct and follow the specified count mapping including nonzero `other`. Inspection replaces the full screen at 80 and 120 columns and Esc returns to the prior list context. Header/footer/help/styling changes do not hide required evidence or add routine window/status metadata. Filtering, selection, `w` observable via help, pause/resume and disappeared-identity/context behavior remain intact; all palettes preserve labels and hostile text never emits raw controls or overflows. After frames for Docker at 80×24, 120×36 and 160×48 show no width overflow, overlap or corruption. At 48×26 the corresponding phone content, state and controls remain visible without overflow.

## Validation

Run `blood test` and `python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/acceptance-pty.json`, including `U3.six-views`, inspection/filter/control and stale/unavailable/disabled/collecting Docker checks. Manually audit the Docker after frames at all three R1 sizes with duplicate-prefix, stale-Docker, disabled and valid-zero fixtures; inspect the diff to confirm no check was weakened. Compare this surface with `47ae8ae` on the same 48×26 fixture in color and ASCII/no-color modes (R11); record any intentional difference.
