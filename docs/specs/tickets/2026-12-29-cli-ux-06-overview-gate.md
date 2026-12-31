---
id: "cli-ux-06"
status: ready
blocked-by: ["cli-ux-03","cli-ux-04","cli-ux-05","cli-ux-13"]
---

# Gate Overview review, reset approval and untimed human R3 visual review

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R1, R2, R3, R11

## Local staging decision — 2026-12-31

The user reviewed the live desktop Overview at `target/cli-ux/stage-review/bloodstat`, said “it works and it looks outstanding”, then answered “go ahead” when asked about extending the design to the five desktop views. This authorizes local staging of 07–11. Preserve the pre-extension review packet at `target/cli-ux/overview-review/review-packet.md` for comparison.

This is visual approval of the live layout, **not** a recorded matched-fixture R3 result. The formal gate remains open pending the human pressure/evidence/freshness comparison and decision record. The reviewed v0.1.0 amendment is still pending. Do not mark the gate or release accepted based on staging.

## Scope

Assemble the first review artifact for the Overview only, after the cli-ux-03/04/05 implementation. The gate is reset: any review or approval of the earlier draft or historical candidate is void. The 2026-12-29 design acceptance records the design direction only; it is not reviewed-PR acceptance, R2 candidate approval or an R3 result. Record the scoped v0.1.0 amendment's reviewed-PR status explicitly alongside R2; if the reviewed PR rejects the amendment, conflicting mockup elements cannot ship and the spec must be revised rather than quietly weakening v0.1.0. Resolve and record the outstanding decisions from the spec before approval: final non-Overview header composition; exact minimal footer strings and help/search/input wording (including whether `Enter open` is help-only or navigation); exact warning wording/path hint and whether the diagnostic code appears in the single Overview warning or only in detail views; wide layout measure/rule/bar/sparkline widths and ASCII/Unicode glyph set; Docker `other` token and `dead` grouping plus process MEM formatting/unit boundaries; and untimed R3 matched-fixture review/recording details.

The artifact contains: Overview before/after frames at 80×24, 120×36 and 160×48 using the shared cli-ux-01 fixture, time, font, palette and capture method, including the healthy Overview before/after frames at all three sizes proving the hard mockup ceiling; an **untimed** human R3 visual review of the rendered Overview candidate at 80×24 using matched healthy and pressure before/after frames (existing cli-ux-01 automated baseline frames, no human preimplementation baseline and no timers), checking readable pressure, evidence, and freshness versus valid zero; independent **48×26 phone** Overview before/after healthy + pressure frames and the R11 regression checks (the earlier timed phone baseline 412.367s and after 17.578s records remain historical over-limit evidence with pending grades, separate from desktop evidence); an R2 diff-scope review confirming no desktop non-Overview view body redesign appears before the gate (shared header/footer/styling primitives may appear on other views); the recorded resolution of the outstanding decisions and the reviewed-PR status; and explicit human reviewer approval recorded by reviewer, date and decision before any cli-ux-07 through cli-ux-11 work begins.

**Excludes:** Non-Overview view body changes, automated substitution for the human untimed R3 visual review, timed sessions/participants or elapsed-time thresholds, claiming approval without a recorded human decision, treating design acceptance or the merged phone implementation as R2 or R3 approval, product work beyond cli-ux-03 through cli-ux-05, publication and spec edits.

## Acceptance criteria

The artifact contains the Overview before/after frames at all three R1 sizes (including healthy mockup ceiling frames), the matched R3 **untimed** visual-review result, the scoped amendment's reviewed-PR status, the resolved remaining decisions and the R2 diff-scope review. It also contains the independent 48×26 phone before/after healthy + pressure frames (single column, minimal header/footer, compact bars, warning, no horizontal scroll, all 26 rows visible) and R11 regression checks; the historical timed phone records do not pass R3. No desktop non-Overview view body redesign appears before the gate; all required Overview elements and amended U2 sizes pass (exact 80×24 mockup ceiling, wide whitespace, single warning/inline states, top four, degradation and palettes). The R3 untimed visual review passes only if the human reviewer confirms on the rendered after candidate, with no regression against matched healthy and pressure before frames, that all three are readable and correct without help: pressure severity/finding; contributor/evidence path; and attention/freshness state including stale/unavailable/valid-zero distinction. Wrong or missing answers, generic-label guessing, or confusing stale/unavailable with valid zero fail. No timer, elapsed-time threshold or participant timing applies. Explicit human approval (reviewer, date, decision) and the reviewed-PR status are recorded before cli-ux-07 through cli-ux-11 start; every post-gate ticket remains blocked until the approval record exists. Pending reviewed PR is distinct from R2 candidate approval and from the R3 untimed human result; neither is implied by design acceptance or the phone merge.

Attach a passing cli-ux-13 rerun against the staged Overview. Keep the gate closed if the R3 untimed visual review is missing or failed, even with reviewer sign-off. No timed sessions or timers are required or used; no implicit change to the untimed visual-review criterion.

## Validation

Manually review `git diff` (confirming earlier-draft assumptions and non-Overview view body redesign are absent) and the Overview before/after evidence against the hard ceiling and all three sizes. Then run `blood test`, `blood build --release -o ./bloodstat`, `python3 tests/acceptance_pty.py --candidate ./bloodstat --report-json target/acceptance-pty.json`, `python3 scripts/cli_ux_phone_baseline.py --verify-only` and `python3 scripts/cli_ux_phone_task.py --self-test`. Perform the untimed manual R3 visual review on the matched fixture with raw observations/answers, before/after screens and binary rubric result (no timer or elapsed-time measurement), and compare with the matched cli-ux-01 baseline frames. Record reviewed-PR status and outstanding-decision resolutions in or with the review artifact. Confirm each post-gate ticket is blocked until the approval record exists; no automation substitutes for the human review.
