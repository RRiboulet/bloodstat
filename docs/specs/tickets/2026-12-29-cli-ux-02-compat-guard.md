---
id: "cli-ux-02"
status: done
blocked-by: []
---

# Preserve noninteractive output and privacy compatibility

Parent: [Reduce confusion and density in the interactive SSH terminal](../2026-12-29-cli-ux.md)\
Requirements: R10

## Scope

Independently of visual baseline work, guard the noninteractive compatibility baseline at `4daa423`: fixture `--once` plain text, `--json`/schema-v1/NDJSON, CLI parsing/errors and exit codes, config resolution, diagnostics/rules, measurement semantics, privacy/redaction and monitoring writes. Verified baseline evidence is preserved in `target/cli-ux/compat/`: `baseline-4daa423.json` with artifact copies/hashes (`once` stdout `65dc5504...`, `json` stdout `edcf5b49...`), `compare-report.json` status `match` on clean `4daa423`, `negative-report.json` (`negative-detected`) proving a mutated build is rejected, reusable `guard.py`, fixture, and current passing logs (`check`/`lint`/`test`/`format`/`build`/`acceptance`, exit 0; `logs/historical-stale-2026-12-29/` is historical only). Any added guard must be test/docs-only; do not alter product code.

**Excludes:** Interactive renderer changes, header/footer/attention/styling work, new CLI options or config keys, dependency changes, schema changes, collection changes, publication and spec edits.

## Acceptance criteria

Verified baseline evidence remains preserved and attributable to `4daa423`. Fixture `--once` and `--json` outputs are byte-for-byte unchanged for unchanged inputs against the recorded baseline hashes; existing CLI/JSON/schema/plain-output and parity tests pass without behavioral changes; P2 secret/privacy checks remain clean; exit codes and monitoring writes are unchanged. Any new guard is test/docs-only and does not change product output. Later candidate comparisons must still match this baseline (integration check in cli-ux-12).

## Validation

Verify the existing evidence: inspect `target/cli-ux/compat/baseline-4daa423.json`, artifact SHA-256 hashes, `compare-report.json` (`status: match`, `mismatches: []`), `negative-report.json` (`status: negative-detected`), and current logs (`check`/`lint`/`test`/`acceptance` exit 0; do not use the historical-stale logs as current). Re-run `blood check`, `blood lint`, `blood test` and `python3 tests/acceptance_cli.py --candidate ./bloodstat --report-json target/acceptance-cli.json`. Compare fixture `--once`/`--json` outputs with `python3 target/cli-ux/compat/guard.py compare --manifest target/cli-ux/compat/baseline-4daa423.json`, plus privacy/redaction checks, and review the diff to confirm no product behavior change.
