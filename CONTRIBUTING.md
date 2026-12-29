# Contributing to bloodstat

## Prerequisites

To build and run `bloodstat` locally you need:

- Linux on a supported native architecture: x86-64 or ARM64 (`aarch64`).
- glibc 2.27 or newer. The Ubuntu 24.04 build and CI images provide glibc 2.39.
- Clang 16+ and the standard native linker/build tools (`clang --version`).
- Blood 0.0.26. The repository pins it with `toolchain: "0.0.26"` in
  `package.blood`; CI installs the official 0.0.26 archive and verifies it
  before use.
- A mounted `/proc` and POSIX `df` (both used by the dashboard at runtime).
- Docker is optional. `bloodstat` reports Docker as unavailable when the CLI is
  missing or the daemon socket is not accessible; it never escalates privileges.

Install the pinned compiler locally with the official Blood installer:

```sh
curl -fsSL https://blood-lang.org/install.sh | sh -s -- --version 0.0.26
export PATH="$HOME/.blood/bin:$PATH"
blood --version   # should report blood 0.0.26
```

### Supported CPU baseline and libc

Blood 0.0.26 compiles native binaries for these baselines:

- **x86-64:** `x86-64-v3` (AVX2), which needs an Intel Haswell or AMD Zen CPU or
  newer.
- **Linux ARM64:** `armv8.2-a` with dot product and LSE atomics, which needs an
  AWS Graviton2, Raspberry Pi 5 or newer CPU.

Set `BLOOD_CPU=generic` at build time to target older CPUs, and document any
change to the shipped baseline. The runtime C library requirement is glibc
2.27+ on both architectures.

### CI toolchain pin

The CI workflow downloads the official Blood 0.0.26 archive for the runner's
native architecture from
`https://github.com/anomalyco/blood/releases/download/v0.0.26/` and verifies
the hardcoded SHA-256 before extracting it:

- `blood-0.0.26-linux-arm64.tar.gz`:
  `5dfb7513c951b806aa32caf6c2bfedefd07e509571634624f5f27062ad219870`
- `blood-0.0.26-linux-x86_64.tar.gz`:
  `48d8559540831112ae35d5699db990eec5176566eee8e3ac29505fd34e62c1e6`

Do not replace the archive check with an unpinned installer or a floating
version.

## Local checks

Run these from the repository root with Blood 0.0.26:

```sh
./scripts/check-blood-format.sh
blood check
blood lint
blood test
blood build --release -o bloodstat
./bloodstat --help
./bloodstat
```

The build output `./bloodstat` is ignored and must not be committed.

**Formatting:** Blood 0.0.26 has no official formatter. `blood fmt` reports
`formatting is not implemented yet` and `blood format` is an unknown command
(both exit 2). CI therefore enforces a limited, deterministic repo-local check
instead: `scripts/check-blood-format.sh`. By default it checks only tracked
`.blood` files from `git ls-files`, so untracked and generated files are
ignored. It fails on:

- CR bytes or non-LF line endings
- a missing final newline
- trailing whitespace
- tab indentation (use spaces)

Pass explicit paths to the script to check other files or fixtures. This is a
conservative line-hygiene policy, not a Blood parser or formatter: it does not
verify expression layout, wrapping, or canonical spacing. Keep new code
consistent with existing style, rely on `blood lint` and `blood check` for code
checks, and add a full formatter gate when a pinned Blood release provides
one.

## Continuous integration

`.github/workflows/ci.yml` runs on pull requests to `dev` and `main` and on
pushes to `dev` and `main`. It uses `permissions: contents: read`, checks out
with `actions/checkout` pinned to a full commit SHA and
`persist-credentials: false`, uses no secrets, and runs a native matrix:

- GitHub-hosted `ubuntu-24.04-arm` (native ARM64)
- GitHub-hosted `ubuntu-24.04` (native x86-64)

Both jobs verify the runner architecture, install and hash-check the pinned
Blood 0.0.26 archive, log the Blood compiler, C compiler, CPU model/baseline
and libc, and run the repo-local `.blood` formatting check
(`scripts/check-blood-format.sh`), `blood check`, `blood lint`, `blood test`,
`blood build --release -o bloodstat`, `./bloodstat --help` and a one-shot
`./bloodstat` execution. Every command is its own step so an error fails the
job visibly; the formatting check is a hard failure, not a skipped step. The
format step enforces the limited line-hygiene policy above, not full Blood
formatting, because Blood 0.0.26 has no official formatter. CI verifies builds
only; it does not publish archives or claim release readiness.

## Branch and pull request rules

- Cut short-lived branches from `dev`; do not commit directly to `dev` or
  `main`.
- Open pull requests against `dev`. Include the related issue or ticket in the
  PR description (for example, `Refs #2`) and keep each PR scoped to its ticket.
- Use Conventional Commits (`feat:`, `fix:`, `docs:`, `ci:`, `test:`,
  `refactor:`, `chore:`) with an imperative summary. Add detail in the body
  when needed, and do not add sign-off trailers.
- Do not commit secrets, tokens, credentials, generated binaries or unrelated
  changes. Keep diffs small and preserve existing behavior unless the ticket
  changes it.
- Both native CI jobs must pass before a PR to `dev` is merged. Review and
  squash-merge feature PRs to `dev`, then delete the branch.
- Changes reach `main` only through a reviewed release PR from `dev`, after
  the release gates in the v0.1.0 specification pass. Do not merge a release PR
  early or delete `dev` when merging it.
