# shellcheck shell=bash
# What check.sh and pyz_smoke.sh share; sourced, never run. The sourcing script has `set -euo pipefail`.
#
# Output is captured before it is matched, so a crashing command fails the run (set -e) instead of
# a grep passing or failing on half its output, and every negative check is an explicit `if`
# (bash's errexit ignores `! pipeline`).

PYTHON=${PYTHON:-python}

fail() { printf '%s: FAIL: %s\n' "$(basename "$0" .sh)" "$*" >&2; exit 1; }
# A path as the (possibly Windows) Python sees it.
native() { if command -v cygpath >/dev/null 2>&1; then cygpath -w "$1"; else printf '%s' "$1"; fi; }
# has <text> <fixed string> / has_re <text> <ERE> / lacks <text> <fixed string>
has() { grep -qF -- "$2" <<<"$1" || fail "expected '$2' in:"$'\n'"$1"; }
has_re() { grep -qE -- "$2" <<<"$1" || fail "expected /$2/ in:"$'\n'"$1"; }
lacks() { if grep -qF -- "$2" <<<"$1"; then fail "unexpected '$2' in:"$'\n'"$1"; fi; }
# A flag exactly as argparse lists it: followed by a space, a comma or the end.
flag() { printf -- '%s([[:space:],]|$)' "$1"; }
is_file() { [ -f "$1" ] || fail "no file $1"; }
absent() { if [ -e "$1" ] || [ -L "$1" ]; then fail "unexpected $1"; fi; }

# Every run is under $SCRATCH, removed at exit, so neither the real store nor the checkout is touched.
SCRATCH=$(mktemp -d)
trap 'rm -rf "$SCRATCH"' EXIT

# A Rust toolchain is the machine's, not the user's configuration: rustup finds it through the real HOME.
if [ -d "$HOME/.rustup" ]; then export RUSTUP_HOME=${RUSTUP_HOME:-$HOME/.rustup}; fi
if [ -d "$HOME/.cargo" ]; then export CARGO_HOME=${CARGO_HOME:-$HOME/.cargo}; fi

# new_home: a fresh HOME (and USERPROFILE, which is what Path.home() reads on Windows) with a git
# identity, no scope inherited from the caller's session, and an empty working directory.
new_home() {
    HOME=$(mktemp -d "$SCRATCH/home.XXXXXX")
    export HOME
    if command -v cygpath >/dev/null 2>&1; then
        USERPROFILE=$(cygpath -w "$HOME")
        export USERPROFILE
    fi
    local name
    for name in $(compgen -e | grep -E '^(AGENTS_|DOTAGENTS_|CLAUDE_|[A-Z0-9_]+_OVERLAY_ROOT$)' || true); do
        unset "$name"
    done
    git config --global user.email ci@example.invalid
    git config --global user.name CI
    git config --global init.defaultBranch main
    mkdir -p "$HOME/work"
    cd "$HOME/work"
}
