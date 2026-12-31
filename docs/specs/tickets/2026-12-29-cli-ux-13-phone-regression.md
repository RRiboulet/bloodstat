---
id: "cli-ux-13"
status: implemented (automated PTY pass; manual gaps recorded below)
blocked-by: []
---

# Verify all six merged phone views across shell breakpoints

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R11

## Scope

Establish a repeatable, untimed regression check independent of the desktop
redesign. Use `47ae8ae` as the phone reference, not the historical R1 baseline
`4daa423`. Record the build, fixture, clock, terminal size, palette and font.
Capture all six views using the same sanitized inputs on reference and candidate.
Reuse the existing phone renderer tests and PTY suite; document a repeatable
manual check for any interaction the suite does not exercise.

**Excludes:** Product redesign, timed participants (the five-second requirement
is replaced by untimed human visual review covered by R3 at R2), changes to
historical captures, desktop approval and release evidence.

## Acceptance criteria

- Keys 1–6 reach all views at 48×26. Titles or implicit Overview identity,
  required content or explicit unavailable states, and footer fit without
  wrapping or screen overflow. Help opens and closes, pause/resume is visible,
  and returning to Overview and quitting restores the terminal.
- With fixed multi-page Processes and Docker lists, page, inspect and return.
  Resize 48×26 → 49×26 → 48×26 → 48×23 → 48×26. Keep the selected identity
  visible when present and restore the phone layout without stale desktop rows.
- Compare color, ASCII and no-color frames. Focus and severity remain readable
  without color. Record expected differences by view; unexplained losses,
  clipped controls or missing evidence fail the check.

## Validation

Run `blood test`, `blood build --release -o ./bloodstat` and
`python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/phone-pty.json`
on each revision in separate checkouts. Repeat the interactions above in a real
PTY with the same fixed inputs; retain per-build frames and a comparison table
outside historical capture directories. The initial comparison may use the
merged build as both reference and control. Repeat against the staged and final
candidates in cli-ux-06 and cli-ux-12 respectively.


## Evidence (automated, 47ae8ae reference/control)

- Candidate: `target/phone-regression/build/bloodstat` (1,706,176 bytes), built from `47ae8ae` (used as both reference and control).
- Command: `PYTHONDONTWRITEBYTECODE=1 python3 tests/acceptance_pty.py --candidate target/phone-regression/build/bloodstat --report-json target/phone-regression/logs/final-pty.json`
- Result: 13 pass, 0 fail, 0 skip. New checks: `U3.phone-breakpoints` and `U3.phone-palettes`; expanded `U3.phone-views` (minimal footer, no LIVE on phone, explicit Docker disabled state) and `U3.phone-paging` (selected identity through page/inspect/return).
- Fixture/clock/terminal: df 90000/10000 KiB (root 90% WARN); 14 fixed Docker containers (`page-ctr-00..13`, one unhealthy); 9 probe processes for multi-page Processes; refresh 250ms, history 5m; sizes 48x26 → 49x26 → 48x26 → 48x23 → 48x26; palettes truecolor, ANSI256, ASCII (`NO_COLOR=1`) and no-color (`NO_COLOR=1` with `COLORTERM=truecolor`).
- Captured artifacts: `target/phone-regression/logs/final-pty.json`, `final-pty.log`, `final-pty-meta.txt`, `frame-comparison.md`, and 24 cell-text frames in `target/phone-regression/frames/` (`{mode}-{view}.txt`). Font is terminal-emulator/operator controlled and not representable in PTY cell-text captures.
- Expected palette differences by view (recorded in evidence and `frame-comparison.md`): Overview/Processes/Docker/Network/Storage/System keep the same semantic anchors, `>` focus/selection markers and severity words (`Warning:`, `WARN`, `unhealthy`); color modes add SGR only, while ASCII/NO_COLOR emit no color SGR and render Unicode bullets/separators/rules/bars/arrows/sparklines as ASCII equivalents.

## Remaining manual gaps / repeatable manual check

Not exercised by this PTY suite:
- Real SSH/ordinary-user session outside the test PTY, and real terminal-emulator font/glyph fallback, color contrast and legacy terminal quirks.
- Human visual review (covered untimed by R3 at R2, not by this regression ticket) and timed participants (retired criterion); desktop approval/release evidence.
- Repeat against staged/final candidates from `cli-ux-06` and `cli-ux-12` (only the `47ae8ae` reference/control build was available here). Historical captures were not modified.

Repeatable manual check for the gaps above: in a real SSH terminal at 48×26 with the fixed fixture, press keys 1–6 and verify title/implicit Overview identity, required content, no wrapped/overflowing rows and minimal footer; open/close help (`?`/`Esc`); pause/resume (`p`); on fixed 14-container/9-process fixtures page (`PgDn`/`PgUp`), inspect (`Enter`) and return (`Esc`) keeping the selected identity; resize 48×26→49×26→48×26→48×23→48×26 and confirm selected identity stays visible and phone layout returns without stale desktop rows; repeat with `NO_COLOR=1`, `COLORTERM=truecolor` and default 256-color, checking that focus (`>`) and severity words remain readable without color and that `q` restores the terminal.
