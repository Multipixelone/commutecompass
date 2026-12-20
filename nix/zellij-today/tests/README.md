# Offline Zellij Today checks

These checks do not read anyone's Today cache or start Zellij. Run them from
`infra` with adjacent `commutecop` and `zjstatus` checkouts. No source staging is
needed: the Rust build uses a scratch archive and the Nix check imports a local
test file directly.

## Patched plugin (native Rust)

Use an already available native Cargo/Rust toolchain (1.95.0 in the pinned fork),
C linker, OpenSSL headers and libraries, and a Cargo cache populated from the
fork's `Cargo.lock`. Set `OPENSSL_INCLUDE_DIR` and `OPENSSL_LIB_DIR` if needed.
The explicit native target bypasses the fork's default WASI target; the native
Zellij dependency does not send host commands. The test uses the fork's existing
binary unit test runner, with the extra module attached only in the scratch tree:

```bash
set -euo pipefail
infra="$PWD"
widget="$infra/../commutecop/nix/zellij-today"
rev=$(jq -er '.zjstatus.rev' "$infra/.tack/pins.lock.json")
scratch=$(mktemp -d /tmp/opencode/zellij-today-test.XXXXXX)
trap 'rm -r -- "$scratch"' EXIT

git -C "$infra/../zjstatus" archive "$rev" | tar -xf - -C "$scratch"
git -C "$scratch" apply "$widget/today-widget.patch"
mkdir "$scratch/src/bin/test-support"
cp "$widget/tests/today_widget.rs" "$scratch/src/bin/test-support/today_widget.rs"
printf '\n#[cfg(test)]\n#[path = "test-support/today_widget.rs"]\nmod today_widget_tests;\n' \
  >> "$scratch/src/bin/zjstatus.rs"

cd "$scratch"
target=$(rustc -vV | sed -n 's/^host: //p')
CARGO_TARGET_DIR="$scratch/target" agent-run-long --label zellij-today-native --timeout 30m -- \
  cargo test --offline --locked --target "$target" --bin zjstatus today_widget_tests::
```

## Packaged adapter (Linux)

With infra's pinned package set already available locally, run from `infra`:

```bash
agent-run-long --label zellij-today-adapter --timeout 30m -- \
  nix build --offline --impure --no-link --print-build-logs --expr '
    let pkgs = import (import ./.tack).nixpkgs.outPath {};
    in import ../commutecop/nix/zellij-today/tests/adapter.nix { inherit pkgs; }
  '
```

Allow at least 1,860,000 ms for the outer tool timeout on either command. An
offline dependency miss is an environment blocker, not a behavior failure.

The Rust tests cover scheduling and result acceptance with injected times, the
real timeout handler, and rendering (including removal of styling and center
spacing). Successful completions are fed through the scheduler and plugin output
setter, not through Zellij's asynchronous host; the native harness does not
prove WASM loading, permissions, host command dispatch, or on-time result event
wiring. The independent adapter check uses a fake executable to verify command
I/O, status propagation and forced termination. It does not exercise the Today
CLI's cache handling or measure the precise timeout durations.
