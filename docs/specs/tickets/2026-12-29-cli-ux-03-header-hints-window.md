---
id: "cli-ux-03"
status: ready
blocked-by: ["cli-ux-01"]
---

# Compact header, minimal footer, help-only window and controls

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R4, R8, R11

## Scope

Stage the approved shared header/footer/controls primitives with the Overview (shared primitives may appear on non-Overview views, but do not redesign their view bodies). At the primary mobile **48×26** size keep header/footer minimal and compact with no horizontal scroll/wrapping and all controls available. Preserve the merged phone shell; it does not replace desktop approval. Healthy Overview header matches the mockup: `bloodstat` left and `<host> • <uptime>` once on the right; no `[N Title]` on default Overview, no normal `LIVE`, frame counter, window token, status/debug/freshness/age metadata or repeated host. When paused show explicit `PAUSED`; host/uptime appear once per screen (Overview header or System content, never both). Non-Overview headers keep brand where it fits, `[N Title]` and optional `PAUSED`, subject to the R2 decision on final non-Overview header composition; host/uptime are never duplicated with System content. At 40 and 32 columns preserve host identity/uptime (truncating at display cells if needed), PAUSED and view/recovery identity by dropping nonessential brand before state.

Footer is minimal: normal views `1-6 views  ? help  q quit` (narrow `1-6 ? q`); inspection `Esc back  ? help  q quit`; help `Esc close  ? help  q quit`; active search input `/<query>_  Enter accept  Esc cancel` (safety exception without quit shortcuts). Normal footer must not advertise pause, window, sort, search, process/container actions or normal status. Help (`?`) documents every U4 key including `p`, `w`, Tab/Enter drill-down and detail access; conditional/minimal hints never disable a key.

Window observability is help-only: `w` cycles 1m/5m/15m within configured retention on every applicable view; the selected window is visibly observable in `?` help before and after `w` changes it (close/reopen help if help consumes input), without adding routine window metadata to the healthy Overview or footer. Pause freezes the displayed snapshot while collection continues; resume selects the newest frame and removes PAUSED. Update renderer and PTY helpers to locate header/state/window semantically rather than line index, exact spacing, `frame N` or old footer tokens, preserving search accept/cancel, filter, sort/reverse, identity-disappearance, `w`, resize, hostile-text, `NO_COLOR`, pressure and terminal-restore checks.

**Excludes:** Overview body ceiling/single warning/inline states/responsive body layout (cli-ux-04), palette/glyph/sanitization primitives (cli-ux-05), post-gate non-Overview view body redesign (cli-ux-07–11), collection/CLI/plain/JSON/diagnostic/schema changes, new controls or views, weakening assertions to non-empty screen checks, and removal of any U1–U5, P1/P2 or V2 check.

## Acceptance criteria

At 80×24, 120×36, 160×48, 40×16 and 32×12, the healthy Overview header contains the mockup identity (brand where it fits, host and uptime once), no normal LIVE/frame/status/freshness/age metadata, no `[N Title]` and no host duplication within the screen; paused shows `PAUSED`. Non-Overview headers preserve readable view identity without host/uptime duplication. The footer shows only applicable minimal hints with quit, help, navigation/back and active accept/cancel keys visible where required; no pause/window/sort/search/actions in the normal footer. Switching views, search, help, inspection, pausing and narrow widths do not trap the user or remove documented controls. `w` advances through available windows with observable current-window text in help and unchanged retention bounds. While paused, displayed values/warning stay frozen as collection continues; resuming shows the newest snapshot. Updated PTY helpers keep contract-level assertions without `frame N` or incidental spacing. At 48×26 the minimal header/footer stay compact with no horizontal scroll/wrapping; desktop benchmark/approval and other gates remain unchanged. At 48×26 the corresponding phone content, state and controls remain visible without overflow.

## Validation

Run `blood test` and `python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/acceptance-pty.json`. Perform the manual key walkthrough (view switch, search accept/cancel, help, inspection, pause/resume, `w`, narrow widths) and inspect the test diff to confirm no meaningful check was weakened. Compare header/footer/help states against the mockup and R4/R8 acceptance in `docs/specs/2026-12-29-cli-ux.md`. Compare this surface with `47ae8ae` on the same 48×26 fixture in color and ASCII/no-color modes (R11); record any intentional difference.
