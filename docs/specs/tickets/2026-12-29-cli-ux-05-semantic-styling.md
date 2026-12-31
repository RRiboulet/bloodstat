---
id: "cli-ux-05"
status: ready
blocked-by: ["cli-ux-01"]
---

# Stage safe semantic styling primitives on Overview

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R6, R11

## Scope

Stage shared semantic styling primitives and apply them to the Overview within the hard mockup ceiling (header, footer, warning slot/inline states, bars, sparklines, thin rules and process rows) without redesigning non-Overview view bodies. At the primary mobile **48×26** size keep compact bars/warnings within 48 cells with no horizontal scroll and preserve palette/ASCII/NO_COLOR semantics; preserve the merged Blood styling without changing desktop gates. Encode severity, freshness, stale/missing/zero states, selection and focus with explicit text labels in addition to any styling; color never carries meaning alone. Restrained palette: crimson brand/selection, amber warning, critical red, dim muted/stale and no normal-value color across truecolor, ANSI256, ANSI16, monochrome, `NO_COLOR` and ASCII. Use Unicode thin rule/bar/sparkline glyphs in Unicode palettes and ASCII equivalents (`-`, `#`, `_.-~^`) in ASCII; `NO_COLOR`/monochrome emit no color SGR and ASCII emits no ESC. Style from structured semantic roles, never by matching untrusted text such as a process/container name containing `CRIT` or `WARN`. Strip unsafe ESC/OSC/C0/C1 controls from all external strings before rendering/styling and truncate at display-cell boundaries including UTF-8 wide/combining text in header, footer, warning, rules, names and values. Keep duplicate container names/prefixes distinguishable by suffix or short ID with full identity in inspection. Coordinate rule/bar/sparkline widths and mockup glyphs with cli-ux-04 without owning body layout.

**Excludes:** Overview body row layout/ceiling/degradation/single-warning placement (cli-ux-04), header/footer/controls/window behavior (cli-ux-03), post-gate non-Overview view body redesign (cli-ux-07–11), new themes/theme editor/fonts, collection/CLI/JSON/plain output changes, new dependencies, and weakening checks to accept raw controls or severity spoofing.

## Acceptance criteria

All palettes preserve the same labels, meanings, mockup ceiling and layout; healthy Overview stays within the ceiling in every palette and at 48×26 compact single-column bounds with no horizontal scroll. Hostile ESC/OSC/C0/C1 strings and seeded severity words emit no raw controls, never spoof severity styling and never exceed cell bounds; header, footer, warning, rules, names and values are sanitized. Duplicate prefixes remain distinguishable by suffix or short ID with full identity in inspection. `NO_COLOR`/monochrome have no color SGR; ASCII has no ESC; thin rules, bars and sparklines follow palette/ASCII bounds and never exceed cell width. Structured roles prevent external names from changing semantic styling. At 48×26 the corresponding phone content, state and controls remain visible without overflow.

## Validation

Run `blood test` and `python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/acceptance-pty.json`, including `U1.hostile` and raw-output escape checks. Inspect all palette renderings (truecolor, ANSI256, ANSI16, monochrome, `NO_COLOR`, ASCII) manually in the R1 audit and verify renderer fixtures cover hostile text, seeded severity words, UTF-8 cell boundaries, duplicate prefixes and glyph/cell bounds. Compare this surface with `47ae8ae` on the same 48×26 fixture in color and ASCII/no-color modes (R11); record any intentional difference.
