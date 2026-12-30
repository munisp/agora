# Vendored tinyasr

Source: https://github.com/dkaraush/tinyasr
Pinned rev: `c2e03f26442ab2e4b9e14c3919a85eede2f86d84` (2026-12-29, the
Apache-2.0 relicensing commit).
License: Apache-2.0 — see `LICENSE` in this directory (vendored verbatim).

## Why vendored (SPEC-W120)

The upstream Git repository carries the model binaries (`models/`, ~5 GB of
git history). A cargo git dependency would clone all of it at build time.
The crate's own `include` field (`src/**`, `include/**`, `Cargo.toml`,
`README.md`, `LICENSE`) defines exactly what is needed to build — this
directory is that subset, byte-identical to the pinned rev, fetched via
`raw.githubusercontent.com` (verified against the API tree listing).

## Contents

- `Cargo.toml`, `README.md`, `LICENSE` — verbatim from the pinned rev.
- `src/` (incl. `src/lid/`) — the full library source.
- `include/` — the C API headers (reference; the sidecar uses the Rust API).

## Updating

Bump the rev: re-fetch every file above at the new rev, keep `LICENSE` in
sync, and record the new rev here and in `services/tinyasr-stt/Cargo.toml`.
