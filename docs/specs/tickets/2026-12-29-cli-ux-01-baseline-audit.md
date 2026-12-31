---
id: "cli-ux-01"
status: done
blocked-by: []
---

# Verify historical captures and complete the desktop baseline

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R1, R3

## Scope

Capture the pre-change baseline at `4daa423` before desktop implementation. Preserve the existing cli-ux-01 historical artifacts under `target/cli-ux/baseline/` unchanged (manifest, 18 view/size raw frames and screenshots, old R3 80×24 session note `manual-r3-20261229T201034317318Z.json` and the separate assistant rubric assessment): that historical capture and timing (112.28757 s, over the retired 5.0-second criterion; human grading pending; no approval claimed) remain historical evidence only, but its old fixture and old attention layout are not sufficient for the revised R1 healthy-mockup or R3 pressure/inline-state comparison. Treat `target/cli-ux/candidate/` as historical only.

Existing automated baseline frames in `target/cli-ux/audit-01/` suffice for the desktop R1 baseline and the matched R3 pressure fixture. The user explicitly accepted replacing the CLI UX five-second requirement with untimed human visual review, so **no timed or human preimplementation baseline is required** and no timer/elapsed-time threshold is used. Do not run a timed participant session.

Inventory existing artifacts first; supplement only missing automated desktop evidence.
- Use one deterministic, sanitized snapshot fixture for before and after with fixed values, clock/time, host and fixture names including hostile text, duplicate prefixes, pressure, stale, unavailable, disabled, optional-absent, valid-zero and healthy cases; record font, palette and capture method.
- Capture healthy Overview baseline frames at `4daa423` at 80×24, 120×36 and 160×48 from the fixture's healthy case, in addition to the retained 18 view/size baseline frames, so the after candidate can be compared against a matching healthy baseline and checked against the hard 80×24 mockup ceiling. Record raw visible frames, hashes, font, palette and method. Audit-01 has captured these automated frames.
- Prepare the revised 80×24 R3 pressure fixture with a fresh pressure warning, a visible contributor/evidence path (for example the affected row and `5 Storage`/Enter drill-down) and an attention/freshness state (a stale or unavailable optional source alongside the fresh pressure finding, plus a valid-zero contrast where useful). Audit-01 has captured the matching baseline frame at `frames/r3-revised/80x24/overview.txt` using the shared fixture, time and method. It is the matched before frame for the untimed R3 human visual review at R2; no human baseline task or elapsed-time measurement is required.

The independent 48×26 human baseline was historically recorded (412.367 s), followed by an after session (17.578 s), both over the then-active 5.0-second limit with manual grading pending. Those records are preserved as historical evidence only under the accepted untimed visual-review amendment and no timed phone task is required. Preserve the original real-PTY healthy and pressure frames, runner, manifests and notes under `target/cli-ux/minimal/{phone,phone-after}/`. Document truncated baseline evidence as `not visible`. Never substitute these records for desktop results or the merged-build comparison in cli-ux-13.

**Excludes:** Any product or test-helper change, implementation of phone or desktop redesign (R4–R10), post-change captures, automated substitution for the human untimed R3 visual review, timed sessions/participants or elapsed-time thresholds, size spoofing/80-column clipping for the 48×26 baseline, overwriting or altering historical/80×24 baseline artifacts/notes/runners, and browser replay that exposes a shell, attaches a real terminal/session, accepts remote input or becomes a product feature.

## Acceptance criteria

The historical baseline artifacts remain intact and attributable to `4daa423`; their captures and timing are retained as historical evidence only. The revised automated baseline additionally has healthy Overview raw frames at all three sizes (80×24, 120×36, 160×48) and a matched 80×24 R3 pressure fixture frame, all using the recorded shared fixture, font, palette and method. No timed or human preimplementation baseline is required. Verify both phone records against the parent spec, preserving their actual build provenance and historical over-limit results. Report missing artifacts rather than recreating participant data. The reviewed amendment is a separate decision.

## Validation

Verify the retained historical manifest/notes and record hashes without recapturing (`target/cli-ux/baseline/scripts/capture_baseline.py --verify-only` and `task.py --self-test` where available), noting legacy verifier caveats below. Capture and inspect the supplemental healthy Overview frames at all three sizes and the matched R3 pressure fixture in a real PTY (or local-only xterm.js replay of captured sanitized frame text), recording hashes, font, palette and capture method. Keep raw historical R3 notes and screenshot, confirming human grading/approval are recorded separately and not fabricated; do not run a timed participant session or require elapsed time. Verify phone baseline with `python3 scripts/cli_ux_phone_baseline.py --verify-only`, `python3 scripts/cli_ux_phone_task.py --self-test`, exact 48x26 PTY display/no-scroll/bottom-row, <48x26 guard, Ctrl-C cancellation and original desktop verifier/task self-test; confirm 80x24 artifacts/runners and historical captures are unchanged. Confirm `git diff` contains no product changes and that the optional replay path has no shell, live session, remote input or product dependency.

## Evidence note (audit-01, 2026-12-31; complete for automated baseline scope)

All new automated audit artifacts are confined to `target/cli-ux/audit-01/`
(no writes to historical or shared directories; no commits).

- **Inventory/historical verification:** `target/cli-ux/baseline/` manifest
  `53397aa1…` is unchanged; all 18 required + 4 extra frames and 22 screenshots
  match manifest hashes; product source is `4daa423` (`dashboard.blood`
  `4304aca7…`). Historical R3 note `manual-r3-20261229T201034317318Z.json`
  (`1b60077b…`) remains **112.28757199505344 s** (historical over-limit result
  under the retired 5.0-second criterion), `manual_grading` `pending`; separate
  assistant assessment `8bbebcc0…` is not human grading or approval. `capture_baseline.py --verify-only` reports only the pre-existing
  tracked `docs/specs/v0.1.0.md` modification; artifact checks pass.
  `baseline/task.py --self-test` passes and writes nothing.
- **Supplemental desktop baseline:** captured in `target/cli-ux/audit-01/` from
  `git archive` of `4daa423` (never dirty worktree) with the shared
  deterministic fixture/time/font/palette/real-PTY method (see
  `target/cli-ux/audit-01/manifest.json` and `README.md`):
  - healthy Overview at 80x24 (`d10b26bb…` frame / `114db9b0…` PNG),
    120x36 (`fda1134c…` / `2b2b2a68…`), 160x48 (`aa2c4ac5…` / `754260f2…`);
  - revised 80x24 R3 fixture/frame `frames/r3-revised/80x24/overview.txt`
    (`127e96d4…` / `ec50d8d2…` PNG): fresh
    `WARN DISK_USAGE_HIGH disk:/ 92.0% >= 80.0% w=0s first=3m ago fresh age 3.0s`,
    visible contributor row `Disk / 92.0% WARN used 92.0GiB/100.0GiB free 8.0GiB`,
    stale optional Docker source `stale age 17.0s` (5 containers, including
    duplicate-prefix and hostile/valid-zero names), and valid-zero contrasts
    (`/mnt/empty`, `swap none`, `fixture-zero-container`). Frames are the OLD
    `4daa423` layout intentionally, matching the existing minimal baseline
    hashes.
  `audit-01/scripts/capture_baseline.py --verify-only` and
  `audit-01/task.py --self-test` pass; `task.py` guards verified (below 80x24
  exits 3; Ctrl-C exits 130; notes unchanged).
- **Phone records verified:** baseline 2 frames/2 screenshots hash-match,
  exact 48x26/no-scroll/bottom-row preserved, old 48-column truncation
  documented with `not_visible_allowed` true, and the 80x24 preservation
  snapshot matches current; after 2 frames/2 screenshots hash-match and
  preserved originals match. Historical human phone baseline is
  **412.3671458619647 s** and historical phone after is
  **17.577672156970948 s** (both over the retired 5.0-second limit), both with
  `manual_grading` `pending`; these are historical evidence only, neither
  passes R3 under the untimed visual-review criterion or substitutes for desktop.
  `scripts/cli_ux_phone_baseline.py --verify-only` reports only the workspace
  HEAD mismatch (`47ae8ae` vs `4daa423`); all artifact checks pass.
  `scripts/cli_ux_phone_task.py --self-test`,
  `minimal/phone/task.py --self-test`, and
  `minimal/phone-after/task.py --self-test` pass. Independent real-PTY 48x26
  probes confirmed both phone frames (26 rows, max 48 cells, header row 0,
  footer below, blank bottom row, no scroll, restored terminal); 47x26 guard
  exits 3 and Ctrl-C exits 130 with notes unchanged.
- **Scope/replay:** `git diff --name-only -- '*.blood' tests scripts` is empty
  (no product changes); all historical roots were unchanged during the audit.
  No optional xterm.js/Playwright replay path exists or was used; captures and
  probes are real PTYs only, with no shell/live session/remote input or
  product dependency.
- **Machine-readable audit and logs:**
  `target/cli-ux/audit-01/verification-report.json` and
  `target/cli-ux/audit-01/logs/*.log`.
- **Legacy check caveats and completion:** `verification-report.json` records
  `verification_ok_for_automated_scope: true`. `baseline/capture_baseline.py
  --verify-only` fails only on the pre-existing tracked modification
  `docs/specs/v0.1.0.md`; `minimal/baseline` and phone baseline verify-only fail
  only on workspace HEAD mismatch (`47ae8ae` vs expected baseline `4daa423`).
  All retained artifact hashes, bounds, controls and lifecycle checks pass.
  The matched human timed R3 baseline is no longer required because the user
  accepted untimed human visual review and no timed or human preimplementation
  baseline is required. `target/cli-ux/audit-01/notes/` contains no human
  record; no timed session was started and no answers/time/grading/approval
  were invented or substituted. Historical timed records remain preserved
  unchanged. The R3 untimed visual review of the desktop candidate, R2
  approval and reviewed-amendment decision remain part of cli-ux-06.
