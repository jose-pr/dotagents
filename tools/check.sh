#!/usr/bin/env bash
# What the Test workflow checks besides the unit suite. The workflow runs this script and nothing
# of its own, so a local run answers what CI would.
#
#   bash tools/check.sh <agent-overlays checkout> [check...]
#
# Checks: audit overlays quickstart install private-sync cloud-setup pyz (default: all, in order).
# Run it with an environment that has `pip install -e ".[dev]"` of this checkout first on PATH, or
# name its interpreter in PYTHON. `quickstart` and package installs need the network.
set -euo pipefail

usage() { sed -n '2,10s/^# \{0,1\}//p' "$0" >&2; exit 2; }
[ $# -ge 1 ] && [ -d "$1/overlays" ] || usage

REPO=$(cd "$(dirname "$0")/.." && pwd)
OVERLAYS_REPO=$(cd "$1" && pwd)
OVERLAYS=$OVERLAYS_REPO/overlays
shift
# shellcheck source=tools/smoke_lib.sh
. "$REPO/tools/smoke_lib.sh"

dotagents() { "$PYTHON" -m dotagents "$@"; }
add_overlays() { dotagents overlays add "$@" --repo "$(native "$OVERLAYS")" -g; }
# What a session has: the overlays' launchers on PATH and their variables set.
load_env() { eval "$(dotagents env -g --format export 2>/dev/null)"; }

check_audit() {
    "$PYTHON" "$REPO/tools/audit.py" --root "$REPO" --overlays "$OVERLAYS_REPO"
    if "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
        "$PYTHON" "$REPO/tools/audit.py" --check-templates --root "$REPO" --overlays "$OVERLAYS_REPO"
    else
        echo "reference templates: not checked, they need Python 3.11"
    fi
}

# The example overlays' own tests, with what each lib/python/requirements.txt names: dotagents
# installs those for an overlay, and its tests import them.
check_overlays() {
    local req
    for req in "$OVERLAYS"/*/lib/python/requirements.txt; do
        if [ -f "$req" ]; then "$PYTHON" -m pip install -q -r "$req"; fi
    done
    # An empty config file keeps this repository's pytest settings out of the overlays' run.
    printf '[pytest]\n' > "$SCRATCH/pytest.ini"
    "$PYTHON" -m pytest -c "$SCRATCH/pytest.ini" --rootdir "$OVERLAYS" "$OVERLAYS" -q -rs -p no:cacheprovider
}

# The block between the quickstart markers of README.md and docs/index.md, as written. It clones the
# published agent-overlays repository, as a reader would.
check_quickstart() {
    local doc block
    for doc in README.md docs/index.md; do
        block=$SCRATCH/quickstart.sh
        sed -n '/<!-- quickstart:begin -->/,/<!-- quickstart:end -->/p' "$REPO/$doc" \
            | sed -n '/^```bash$/,/^```$/p' | sed '1d;$d' > "$block"
        [ -s "$block" ] || fail "$doc has no quickstart block"
        echo "--- $doc"; cat "$block"
        (new_home; bash -eu "$block")
    done
}

# init and overlays add / list / sync / remove / show.
check_install() {
    local out agents
    "$PYTHON" "$REPO/install.py" init -g --dry-run
    absent "$HOME/.agents/AGENTS.md"
    absent "$HOME/.claude"
    "$PYTHON" "$REPO/install.py" init -g
    agents=$HOME/.agents
    is_file "$agents/AGENTS.md"
    absent "$agents/dotagents"    # no dotagents/ until you add a command
    absent "$agents/flows"        # the base imposes no flows

    add_overlays engineering python
    is_file "$agents/AGENTS.md"
    is_file "$agents/overlays/engineering/flows/PLAN.md"
    is_file "$agents/overlays/python/kb/PYTHON.md"
    is_file "$agents/overlays/python/overlay.cfg"
    has "$(cat "$agents/AGENTS.md")" "kb/PYTHON.md"
    has "$(add_overlays engineering 2>&1)" "skip (exists)"

    has "$(dotagents overlays list -g)" "python"
    has "$(dotagents overlays list -g --json)" '"installed"'
    dotagents overlays sync 'py*' --repo "$(native "$OVERLAYS")" -g

    # Removing recomposes the managed block over what remains, so the routing it merged leaves too.
    dotagents overlays remove python -g
    absent "$agents/overlays/python"
    lacks "$(cat "$agents/AGENTS.md")" "kb/PYTHON.md"
    # show describes an overlay from the source when it is not installed.
    out=$(dotagents overlays show python --repo "$(native "$OVERLAYS")" -g)
    has "$out" "python (source)"
}

new_store() { new_home; "$PYTHON" "$REPO/install.py" init -g; add_overlays private-sync; load_env; }
new_project() { mktemp -d "$SCRATCH/$1.XXXXXX"; }
sync_offline() { private-sync sync --remote https://example.invalid/you/.agents.git --no-pull --no-push -m sync "$@"; }

# The private-sync overlay's command, from the launcher a session finds on PATH.
check_private_sync() {
    (check_link_and_sync)
    (check_checkout_is_left_alone)
    (check_copy_mode)
}

# A project's .agents is adopted into the store and linked; the store is bootstrapped as git.
check_link_and_sync() {
    local proj name
    new_store
    is_file "$HOME/.agents/overlays/private-sync/kb/PRIVATE_SYNC.md"
    is_file "$HOME/.agents/overlays/private-sync/hooks/private-sync-start.sh"
    proj=$(new_project linked); name=$(basename "$proj")
    mkdir -p "$proj/.agents/plans"
    echo seed > "$proj/.agents/plans/seed.md"
    printf '.agents\n' > "$proj/.gitignore"
    private-sync link "$proj"
    [ -L "$proj/.agents" ] || fail "$proj/.agents is not a symlink"
    is_file "$HOME/.agents/projects/$name/plans/seed.md"
    has "$(cat "$proj/.agents/plans/seed.md")" seed
    has "$(private-sync link "$proj" 2>&1)" "already"
    sync_offline
    has "$(git -C "$HOME/.agents" ls-files)" "projects/$name/plans/seed.md"
}

# A .agents that is itself a git checkout is never adopted or copied back.
check_checkout_is_left_alone() {
    local proj name
    new_store
    proj=$(new_project checkout); name=$(basename "$proj")
    printf '.agents\n' > "$proj/.gitignore"
    git init -q "$proj/.agents"
    echo checkout > "$proj/.agents/AGENTS.md"
    git -C "$proj/.agents" add -A
    git -C "$proj/.agents" commit -qm seed
    has "$(private-sync link "$proj" 2>&1)" "skip:"
    [ -d "$proj/.agents" ] && [ ! -L "$proj/.agents" ] || fail "$proj/.agents was replaced"
    absent "$HOME/.agents/projects/$name/AGENTS.md"
    has "$(sync_offline --project "$proj" 2>&1)" "skip copy-back"
    absent "$HOME/.agents/projects/$name/AGENTS.md"
    # --force backs the checkout up, git state intact, and links the store. The sync above made
    # ~/.agents a git repository, so .agents becomes a worktree on the project's branch.
    private-sync link "$proj" --force
    [ -d "$proj/.agents.bak/.git" ] || fail "the checkout was not backed up"
    [ "$(git -C "$proj/.agents" rev-parse --abbrev-ref HEAD)" = "$name" ] || fail "not on branch $name"
}

# --copy (no symlinks): a real directory, copied back on sync.
check_copy_mode() {
    local proj
    new_store
    proj=$(new_project copied)
    printf '.agents\n' > "$proj/.gitignore"
    private-sync link "$proj" --copy
    [ -d "$proj/.agents" ] && [ ! -L "$proj/.agents" ] || fail "--copy made no real directory"
    mkdir -p "$proj/.agents/plans"
    echo edit > "$proj/.agents/plans/local.md"
    sync_offline --project "$proj"
    is_file "$HOME/.agents/projects/$(basename "$proj")/plans/local.md"
}

# tools/cloud-setup.sh in a container that has nothing: it clones the store, installs private-sync,
# links the project and wires the hooks.
check_cloud_setup() {
    local remote proj out
    remote=$SCRATCH/agents.git
    git init -q --bare "$remote"
    git clone -q "$remote" "$SCRATCH/seed" 2>/dev/null
    echo "# mine" > "$SCRATCH/seed/AGENTS.md"
    git -C "$SCRATCH/seed" add -A
    git -C "$SCRATCH/seed" commit -qm seed
    git -C "$SCRATCH/seed" push -q origin HEAD:main
    proj=$(new_project cloud)
    git init -q "$proj"
    printf '.agents\n' > "$proj/.gitignore"
    out=$(AGENTS_REMOTE="$remote" AGENTS_OVERLAYS_REPO="$OVERLAYS" CLAUDE_PROJECT_DIR="$proj" \
          sh "$REPO/tools/cloud-setup.sh" 2>&1) || fail "cloud-setup.sh failed:"$'\n'"$out"
    echo "$out"
    has "$out" "cloud-setup: done"
    [ "$(git -C "$proj/.agents" rev-parse --abbrev-ref HEAD)" = "$(basename "$proj")" ] \
        || fail "the project is not linked"
    has "$(cat "$HOME/.claude/settings.json")" "SessionStart"
}

check_pyz() {
    dotagents build-pyz --out "$(native "$SCRATCH/dotagents.pyz")"
    PYTHON=$PYTHON bash "$REPO/tools/pyz_smoke.sh" "$SCRATCH/dotagents.pyz" "$OVERLAYS"
}

ALL="audit overlays quickstart install private-sync cloud-setup pyz"
[ $# -gt 0 ] || set -- $ALL
for check in "$@"; do
    case " $ALL " in *" $check "*) ;; *) usage ;; esac
done
for check in "$@"; do
    echo "=== $check"
    (new_home; "check_${check//-/_}")
done
echo "check: PASS ($*)"
