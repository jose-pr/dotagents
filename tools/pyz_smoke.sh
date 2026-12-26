#!/usr/bin/env bash
# Smoke-test a built dotagents.pyz. CI tooling: run by the Test workflow on a
# fresh build and by the Release workflow on the artifact it is about to ship.
#
#   bash tools/pyz_smoke.sh <dotagents.pyz> <overlays-dir>
#
# <overlays-dir> holds the example overlays (`overlays/` of an agent-overlays
# checkout). PYTHON picks the interpreter (default: python).
#
# The main thing guarded is flag fidelity: duho reads each flag's spelling and
# help from its module's source, which inside a zipapp it reaches through the
# zip importer rather than a file on disk, so a regression degrades `--from FROM`
# to a name-derived `--from-` and drops help text -- in bundled command modules,
# in discovered ones, and in a base class from another module. Every run happens
# in a scratch HOME and working directory.
set -euo pipefail

usage() { echo "usage: $0 <dotagents.pyz> <overlays-dir>" >&2; exit 2; }
[ $# -eq 2 ] || usage
[ -f "$1" ] && [ -d "$2" ] || usage

# shellcheck source=tools/smoke_lib.sh
. "$(dirname "$0")/smoke_lib.sh"
PYZ=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
OVERLAYS=$(cd "$2" && pwd)

# Run the pyz; CRs stripped (Python on Windows writes CRLF to a pipe).
pyz() { "$PYTHON" "$(native "$PYZ")" "$@" | tr -d '\r'; }

new_home
OVL=$(native "$OVERLAYS")

echo "pyz_smoke: $PYZ (overlays: $OVERLAYS)"

# The repo's tools/ is CI tooling and never ships in the artifact.
members=$("$PYTHON" -c "import sys, zipfile; print('\n'.join(zipfile.ZipFile(sys.argv[1]).namelist()))" "$(native "$PYZ")" | tr -d '\r')
if grep -qE '^(dotagents/)?_?tools/|(^|/)(audit\.py|cloud-setup\.sh|pyz_smoke\.sh)$' <<<"$members"; then
    fail "repo tooling shipped in the pyz"
fi
has "$members" "dotagents/_overlay/dotagents/templates/AGENTS.md"
if grep -qE '(^|/)CLAUDE|\.local\.' <<<"$members"; then
    fail "private files shipped in the pyz"
fi

# A declared flag keeps its spelling (--from FROM, not --from-).
h=$(pyz init --help)
has "$h" "--from FROM"
lacks "$h" "--from-"
has_re "$h" "$(flag --agents)"

# The shipped command surface: the built-in commands and the two bundled command
# modules, findings and launch; no audit (repo CI tooling).
h=$(pyz --help)
has "$h" "{about,build-pyz,context,env,findings,hook,init,launch,mcp,overlays,path}"
lacks "$h" "audit"

# `about`: the CLI first, then what build-pyz vendored.
a=$(pyz about)
has_re "$(head -1 <<<"$a")" "^dotagents-cli "
has_re "$a" "^duho "
has_re "$a" "^pathapi "
a=$(pyz about --json)
"$PYTHON" -c "import sys, json; d = json.load(sys.stdin); assert d['bundle'] and 'duho' in d['packages'], d" <<<"$a"

# launch (bundled command module): positional, declared flags and help.
h=$(pyz launch --help)
has "$h" "[agent]"
has "$h" "--command COMMAND"
lacks "$h" "--command-"
has_re "$h" "$(flag --no-context)"
has_re "$h" "$(flag --dry-run)"
has "$h" "Which agent to start"
# A dry run assembles env + context and prints the command line; the program
# need not exist (a warning, not an error, under --dry-run).
o=$(pyz launch claude --dry-run -g -- -p hi)
has_re "$o" "claude.* -p hi"

# A DISCOVERED command module keeps its flags, help and positional through the
# zipapp, and so does what it INHERITS from a base class inside the archive: if
# DotAgentsArgs' source is not read from there, -g vanishes and --global degrades
# to --global-scope.
mkdir -p "$HOME/.agents/dotagents/cmds"
cat > "$HOME/.agents/dotagents/cmds/greet.py" <<'PY'
from dotagents.cli import DotAgentsArgs


class Greet(DotAgentsArgs):
    """Greet someone."""

    _parsername_ = "greet"

    whom: str = "world"
    "Who to greet."
    ("whom",)

    as_: str = "hello"
    "The word to greet with."
    ("--as",)

    def __call__(self) -> int:
        print("%s %s global=%s" % (self.as_, self.whom, self.global_scope))
        return 0
PY
has "$(pyz --help)" "greet"
h=$(pyz greet --help)
has "$h" "--as AS"
lacks "$h" "--as-"
has "$h" "Who to greet."
has "$h" "The word to greet with."
has "$h" "--global, -g"
lacks "$h" "--global-scope"
has_re "$(pyz greet you --as hi -g)" "^hi you global=True$"

# context: flags and help survive, including -g/--agents-dir inherited from
# DotAgentsArgs, a base class in ANOTHER module.
h=$(pyz context --help)
has "$h" "--format FORMAT"
has_re "$h" "$(flag --agents)"
has "$h" "Output format: markdown"
has "$h" "--agents-dir AGENTS_DIR"
lacks "$h" "--agents-dir-"
has "$h" "--global, -g"
has "$h" "out"
# context --format json emits parseable JSON.
o=$(pyz context --format json --agents claude -g)
"$PYTHON" -c "import sys, json; json.load(sys.stdin)" <<<"$o"
# Bare context prints to stdout once there is a store. init -g writes claude's
# include and context subtracts what a harness already loads, so use codex.
pyz init -g >/dev/null 2>&1
o=$(pyz context -g --agents codex 2>/dev/null)
[ -n "$o" ] || fail "context -g --agents codex printed nothing"

# env: flags and help survive the zipapp too.
h=$(pyz env --help)
has "$h" "--format FORMAT"
has_re "$h" "$(flag --diff)"
has "$h" "Output format. Default 'auto'"
has "$h" "--agents-dir AGENTS_DIR"
lacks "$h" "--agents-dir-"
has "$h" "--global, -g"
# path: its flags survive, and it lists the user store's bin first.
h=$(pyz path --help)
has_re "$h" "$(flag --lib)"
has "$h" "--format FORMAT"
has "$h" "--global, -g"
o=$(pyz path -g --format json)
"$PYTHON" -c "import sys, json; d = json.load(sys.stdin); assert d and d[0].endswith('bin'), d" <<<"$o"
# A store pinned with $AGENTS_HOME is actually walked.
store="$SCRATCH/pinned"
mkdir -p "$store"
printf 'export FROM_PINNED_STORE=yes\n' > "$store/env"
o=$(AGENTS_HOME="$(native "$store")" pyz env --format export -g)
has "$o" "FROM_PINNED_STORE"
o=$(pyz env --diff --format json -g)
"$PYTHON" -c "import sys, json; json.load(sys.stdin)" <<<"$o"
# Each shell format emits its own syntax, for a variable the smoke sets itself
# (identity vars like AGENT are stamped only inside a harness, so a runner has
# none), and --diff so a failure prints the change set, not the environment.
pinned_env() { AGENTS_HOME="$(native "$store")" pyz env --diff "$@" -g; }
has "$(pinned_env --format export)" "export FROM_PINNED_STORE='yes'"
has "$(pinned_env --format powershell)" "\${env:FROM_PINNED_STORE} = 'yes'"
has "$(pinned_env --format cmd)" 'set "FROM_PINNED_STORE=yes"'
has_re "$(pinned_env --format dotenv)" "^FROM_PINNED_STORE=yes$"
has "$(pinned_env)" "FROM_PINNED_STORE"
# Run from a .pyz, env names it in AGENTS_PYLIB, and the vendored duho imports
# from it by zipimport: what an overlay built on duho (the net overlay's curl
# fallback) relies on when AGENTS_PYTHON has no duho of its own.
has_re "$(pyz env --diff --format dotenv -g)" "^AGENTS_PYLIB=.*\.pyz"
# -S -E: no site-packages, no PYTHONPATH -- a runner that has duho installed
# must still prove the archive alone provides it.
"$PYTHON" -S -E -c "import sys; sys.path.insert(0, sys.argv[1]); import duho; assert '.pyz' in duho.__file__, duho.__file__" "$(native "$PYZ")"

# overlays add: positional and aliased flags.
h=$(pyz overlays add --help)
has_re "$h" "$(flag --repo)"
lacks "$h" "--repo-"
has_re "$h" "$(flag --no-setup)"
lacks "$h" "--no-setup-"

# Project-scope init writes the project store.
pinit="$SCRATCH/pinit"
mkdir -p "$pinit"
(cd "$pinit" && pyz init >/dev/null 2>&1)
[ -f "$pinit/.agents/AGENTS.md" ] || fail "project-scope init wrote no $pinit/.agents/AGENTS.md"

# An overlay's command is a launcher that `env` puts on PATH, run by the store's own
# interpreter: it works from a .pyz install too.
pyz overlays add python --repo "$OVL" -g >/dev/null
[ -f "$HOME/.agents/overlays/python/kb/PYTHON.md" ] || fail "python overlay not installed"
(
    eval "$(pyz env -g --format export 2>/dev/null)"
    has "$(pyvenv --help)" "create"
    pyvenv create -g >/dev/null
    has_re "$(pyvenv run -g -- -c 'print(1)' | tr -d '\r')" "^1$"
)

# OVERLAY.md: its YAML front matter is read inside the archive (the YAML reader is vendored),
# and its body is the overlay's context.
omd="$SCRATCH/omd"
mkdir -p "$omd/notes"
printf -- '---\nname: notes\ndescription: Notes from the smoke test\npriority: 300\n---\nRead the notes first.\n' \
    > "$omd/notes/OVERLAY.md"
pyz overlays add notes --repo "$omd" -g >/dev/null
o=$(pyz overlays show notes -g)
has "$o" "Notes from the smoke test"
has_re "$o" "context: +OVERLAY.md"
has "$(pyz context -g)" "Read the notes first."

echo "pyz_smoke: PASS"
