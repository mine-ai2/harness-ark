#!/usr/bin/env bash
# Add a customer's production harness to the deploy list (mine-capstone#1086):
# inserts `production-<customer>` into the deploy-prod matrix of
# .github/workflows/talos-deploy.yml. It only edits the file; you commit it
# and open the PR to main.
#
# A name in that list makes every talos-deploy run offer a job to that GitHub
# environment. If the environment does not exist yet, GitHub creates it on
# the next run WITHOUT protection: no reviewer, any branch. So this script
# first checks that production-<customer> exists, admits only the branch
# main and has a required reviewer, and refuses otherwise.
#
# Usage: add-deploy-env.sh <customer> [--skip-env-check] [--file PATH]
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null  # deploy/scripts/gh-env-lib.sh
. "$SCRIPT_DIR/gh-env-lib.sh"

HARNESS_REPO="mine-ai2/harness-ark"
WORKFLOW="$SCRIPT_DIR/../../.github/workflows/talos-deploy.yml"

die() {
    echo "add-deploy-env.sh: error: $*" >&2
    exit 1
}
note() {
    echo "add-deploy-env.sh: $*"
}
usage() {
    cat <<'EOF'
Usage:
  add-deploy-env.sh <customer> [--skip-env-check] [--file PATH]

Adds production-<customer> to the deploy-prod matrix in
.github/workflows/talos-deploy.yml. Running it again changes nothing. It only
edits the file: commit it and open a PR to main yourself.

<customer> is the customer slug, the same one given to provision.sh:
lowercase a-z, 0-9 and inner hyphens, at most 51 characters.

Options:
  --skip-env-check  do not ask GitHub whether production-<customer> exists
                    and is protected (branch main only, a required reviewer).
                    Only for working offline: a listed environment that does
                    not exist is created UNPROTECTED by the next deploy run.
  --file PATH       edit PATH instead of the repository's talos-deploy.yml
  -h, --help        show this help
EOF
}

SLUG=""
SKIP_CHECK=0
while (($#)); do
    case "$1" in
    -h | --help)
        usage
        exit 0
        ;;
    --skip-env-check) SKIP_CHECK=1 ;;
    --file)
        [[ $# -ge 2 && -n $2 ]] || die "--file needs a PATH"
        WORKFLOW="$2"
        shift
        ;;
    -*)
        usage >&2
        die "unknown option: $1"
        ;;
    *)
        [[ -z $SLUG ]] || die "one customer per run (got '$SLUG' and '$1')"
        SLUG="$1"
        ;;
    esac
    shift
done

# The same rules as provision.sh, so the two can never disagree on a name.
case "$SLUG" in
"")
    usage >&2
    die "missing customer slug"
    ;;
dev | prod | development | development-* | production | production-* | prod-* | harness | harness-*)
    die "'$SLUG' is an environment or droplet name, not a customer slug: use the bare slug (add-deploy-env.sh acme)"
    ;;
esac
[[ $SLUG =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] \
    || die "invalid customer slug '$SLUG': lowercase a-z, 0-9 and inner hyphens only"
((${#SLUG} <= 51)) || die "customer slug '$SLUG' is longer than 51 characters"
ENV_NAME="production-$SLUG"

[[ -f $WORKFLOW && -w $WORKFLOW ]] || die "$WORKFLOW is not a writable file"

# The matrix is one line: `environment: [production, production-acme]`.
LIST_RE='^([[:space:]]+environment: )\[([^]]*)\][[:space:]]*$'
matches="$(grep -cE "$LIST_RE" "$WORKFLOW" || true)"
[[ $matches == 1 ]] \
    || die "expected exactly one 'environment: [...]' matrix line in $WORKFLOW, found $matches: edit the file by hand"
line="$(grep -E "$LIST_RE" "$WORKFLOW")"
[[ $line =~ $LIST_RE ]] || die "could not read the matrix line in $WORKFLOW"
prefix="${BASH_REMATCH[1]}"
IFS=, read -r -a entries <<<"${BASH_REMATCH[2]}"
current=()
for entry in "${entries[@]}"; do
    entry="${entry#"${entry%%[![:space:]]*}"}"
    entry="${entry%"${entry##*[![:space:]]}"}"
    [[ $entry =~ ^production(-[a-z0-9]([a-z0-9-]*[a-z0-9])?)?$ ]] \
        || die "unexpected entry '$entry' in the matrix line of $WORKFLOW: edit the file by hand"
    current+=("$entry")
done
((${#current[@]})) || die "the matrix line in $WORKFLOW is empty: edit the file by hand"

for entry in "${current[@]}"; do
    if [[ $entry == "$ENV_NAME" ]]; then
        note "$ENV_NAME is already in the deploy list: nothing changed"
        exit 0
    fi
done

if ((SKIP_CHECK)); then
    note "WARNING: not checking that $ENV_NAME exists and is protected (--skip-env-check)"
else
    command -v gh >/dev/null 2>&1 || die "gh not found (or pass --skip-env-check when offline)"
    problem="$(gh_env_problem "$HARNESS_REPO" "$ENV_NAME")" \
        || die "$problem. Nothing was changed: a listed environment that is missing or unprotected would be open to any branch"
fi

current+=("$ENV_NAME")
joined="$(printf ', %s' "${current[@]}")"
new_line="${prefix}[${joined#, }]"
tmp="$(mktemp "$WORKFLOW.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
while IFS= read -r l || [[ -n $l ]]; do
    if [[ $l =~ $LIST_RE ]]; then
        printf '%s\n' "$new_line"
    else
        printf '%s\n' "$l"
    fi
done <"$WORKFLOW" >"$tmp"
cat "$tmp" >"$WORKFLOW"
note "added $ENV_NAME to the deploy list in $WORKFLOW"
note "next: python3 deploy/tests/check-talos-deploy.py, then commit that file and open a PR to main"
