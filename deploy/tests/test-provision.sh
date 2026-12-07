#!/usr/bin/env bash
# Tests for deploy/scripts/provision.sh (mine-capstone#1085). Run by
# talos-test and locally: deploy/tests/test-provision.sh
#
# Every external tool provision.sh (or its printed pairing block) could call
# is stubbed first on PATH and logs each invocation, so:
#   - a dry run that reaches doctl/gh/ssh fails here (the log must stay empty);
#   - hostile input that slips past validation fails here (every case runs
#     with --dry-run, so acceptance means exit 0 and is caught);
#   - the printed pairing block is executed against the stubs to prove it sets
#     nothing, and generates nothing, unless both GitHub environments exist.
#
# Sections 4 onwards run provision.sh for real against a small simulation of
# doctl, gh, ssh and ssh-keyscan (ssh-keygen and envsubst are the real ones),
# to pin what a customer harness in the customer's own DigitalOcean team
# needs: the token never in an argument or in output and doctl isolated from
# saved logins, the team checked before the first create, no main-team
# network or key ids, the DNS record written with a second token or printed,
# and --apply-github setting only missing values in a protected environment.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
PROVISION="$ROOT/deploy/scripts/provision.sh"
WORK="$(mktemp -d)"
# TEST_PROVISION_KEEP=1 keeps the work directory (stubs, state, logs) for debugging.
trap '[[ -n ${TEST_PROVISION_KEEP:-} ]] && echo "kept: $WORK" >&2 || rm -rf "$WORK"' EXIT
mkdir -p "$WORK/bin" "$WORK/home"
export STUB_LOG="$WORK/calls.log"
: >"$STUB_LOG"

# Fail-closed stubs: log, then exit 1.
for tool in doctl ssh ssh-keygen ssh-keyscan envsubst curl; do
    cat >"$WORK/bin/$tool" <<'EOF'
#!/usr/bin/env bash
printf '%s %s\n' "$(basename "$0")" "$*" >>"$STUB_LOG"
exit 1
EOF
done
# gh: exits STUB_GH_EXIT (default 1), or 1 when its argv contains
# STUB_GH_FAIL. Drains stdin for a `secret set` without --body, as gh does
# (the value is never logged).
cat >"$WORK/bin/gh" <<'EOF'
#!/usr/bin/env bash
printf 'gh %s\n' "$*" >>"$STUB_LOG"
if [[ $* == *"secret set"* && $* != *"--body"* ]]; then cat >/dev/null; fi
if [[ -n ${STUB_GH_FAIL:-} && $* == *"$STUB_GH_FAIL"* ]]; then exit 1; fi
exit "${STUB_GH_EXIT:-1}"
EOF
cat >"$WORK/bin/openssl" <<'EOF'
#!/usr/bin/env bash
printf 'openssl %s\n' "$*" >>"$STUB_LOG"
echo 00000000000000000000000000000000
EOF
chmod +x "$WORK/bin/"*

failures=0
fail() {
    echo "FAIL: $*" >&2
    failures=$((failures + 1))
}

# Hermetic run: stubs first on PATH, throwaway HOME, no inherited overrides.
CLEAN_ENV=(-u APP_HOST -u DNS_ZONE -u PROVISION_DRY_RUN -u DO_TOKEN -u DNS_DO_TOKEN -u DO_TEAM
    -u DO_VPC_UUID -u BREAK_GLASS_KEYS -u BREAK_GLASS_PUBKEY_FILES -u DO_REGION
    -u OPENAI_API_KEY -u OPENROUTER_API_KEY -u TAVILY_API_KEY -u BRAVE_SEARCH_API_KEY
    -u DIGITALOCEAN_ACCESS_TOKEN)
run() {
    env "${CLEAN_ENV[@]}" PATH="$WORK/bin:$PATH" HOME="$WORK/home" "$@" 2>&1
}

no_calls() {
    if [[ -s $STUB_LOG ]]; then
        fail "$1: external tools were called: $(tr '\n' ';' <"$STUB_LOG")"
        : >"$STUB_LOG"
    fi
}

out=""
expect_ok() {
    local desc="$1" rc=0
    shift
    out="$(run "$@")" || rc=$?
    ((rc == 0)) || fail "$desc: exit $rc: $out"
    no_calls "$desc"
}

expect_output() {
    local desc="$1" needle
    shift
    for needle in "$@"; do
        grep -qF -- "$needle" <<<"$out" || fail "$desc: output lacks '$needle'"
    done
}

expect_refused() {
    local rc=0
    out="$(run "$@")" || rc=$?
    if ((rc == 0)); then
        fail "accepted: $*"
    elif ! grep -q '^provision.sh: error: ' <<<"$out"; then
        fail "refused without a validation error: $*: $out"
    fi
    no_calls "refused: $*"
}

# --- 0. The harness itself sees external calls --------------------------------
# Without --dry-run, provision.sh must reach `doctl account get` (stubbed to
# fail). If this ever logs nothing, the "no calls" checks below are vacuous.
rc=0
out="$(run "$PROVISION" acme)" || rc=$?
((rc != 0)) || fail "non-dry run against stubs exited 0"
grep -q '^doctl account get' "$STUB_LOG" || fail "stub log did not record doctl (PATH stubbing broken?)"
: >"$STUB_LOG"

# --- 1. Help and the three forms ----------------------------------------------
expect_ok "--help" "$PROVISION" --help
expect_output "--help" "provision.sh dev" "provision.sh prod" "provision.sh <customer>"

expect_ok "acme --dry-run" "$PROVISION" acme --dry-run
expect_output "acme --dry-run" \
    "GitHub environment  production-acme" "droplet             harness-acme " \
    "volume              harness-acme-data" "firewall            harness-acme-fw" \
    "DNS                 harness-acme.mine.ai" "/.ssh/harness-acme-deploy" \
    "mine-capstone environment prod-acme" "OPENROUTER_API_KEY" \
    "HARNESS_ARK_SECRET" "HARNESS_GATEWAY_SECRET" 'HARNESS_ARK_URL="https://harness-acme.mine.ai"' \
    "dry run: nothing created"
# The optional web-search key (mine-capstone#1422) is offered, per environment.
expect_output "acme --dry-run" \
    "gh secret set TAVILY_API_KEY        --repo mine-ai2/harness-ark --env production-acme   # optional: web search (or BRAVE_SEARCH_API_KEY)"
acme_out="$out"

expect_ok "PROVISION_DRY_RUN=1 acme" PROVISION_DRY_RUN=1 "$PROVISION" acme
expect_output "PROVISION_DRY_RUN=1 acme" "GitHub environment  production-acme" "dry run: nothing created"

expect_ok "dev --dry-run" "$PROVISION" dev --dry-run
expect_output "dev --dry-run" "GitHub environment  development " "droplet             harness-dev " \
    "environments/development/deployment-branch-policies"
grep -q 'reviewers' <<<"$out" && fail "dev --dry-run: development must not get a required reviewer"

expect_ok "prod --dry-run" "$PROVISION" prod --dry-run
expect_output "prod --dry-run" "GitHub environment  production " "droplet             harness-prod " \
    '"reviewers"'

expect_ok "51-char slug" "$PROVISION" "$(printf 'a%.0s' {1..51})" --dry-run
expect_ok "acme --gh-env customer-acme" "$PROVISION" acme --gh-env customer-acme --dry-run
expect_output "acme --gh-env customer-acme" "GitHub environment  customer-acme"
expect_ok "acme --gh-env=production-acme (= derived)" "$PROVISION" acme --gh-env=production-acme --dry-run
expect_ok "prod --gh-env production (= derived)" "$PROVISION" prod --gh-env production --dry-run
expect_ok "APP_HOST override" APP_HOST=ops.acme.example "$PROVISION" acme --dry-run
expect_output "APP_HOST override" 'https://ops.acme.example'

# --- 2. Hostile and mistaken input is refused ---------------------------------
expect_refused "$PROVISION" --dry-run
expect_refused "$PROVISION" ../x --dry-run
expect_refused "$PROVISION" ACME --dry-run
expect_refused "$PROVISION" Acme --dry-run
expect_refused "$PROVISION" acme- --dry-run
expect_refused "$PROVISION" -acme --dry-run
expect_refused "$PROVISION" ac_me --dry-run
expect_refused "$PROVISION" 'acme;id' --dry-run
# A valid hostname label sequence, so only the slug regex stops it.
expect_refused "$PROVISION" acme.example --dry-run
expect_refused "$PROVISION" "$(printf 'a%.0s' {1..52})" --dry-run
expect_refused "$PROVISION" production --dry-run
expect_refused "$PROVISION" production-acme --dry-run
expect_refused "$PROVISION" development --dry-run
expect_refused "$PROVISION" development-acme --dry-run
expect_refused "$PROVISION" prod-acme --dry-run
expect_refused "$PROVISION" harness --dry-run
expect_refused "$PROVISION" harness-acme --dry-run
expect_refused "$PROVISION" acme beta --dry-run
expect_refused "$PROVISION" acme --bogus --dry-run
expect_refused "$PROVISION" acme --gh-env production --dry-run
expect_refused "$PROVISION" acme --gh-env production-other --dry-run
expect_refused "$PROVISION" acme --gh-env=development --dry-run
expect_refused "$PROVISION" beta --gh-env production-acme --dry-run
expect_refused "$PROVISION" prod --gh-env production-acme --dry-run
expect_refused "$PROVISION" dev --gh-env production --dry-run
expect_refused "$PROVISION" acme --gh-env=-x --dry-run
expect_refused "$PROVISION" acme --gh-env=.. --dry-run
expect_refused "$PROVISION" acme --gh-env 'bad name' --dry-run
expect_refused "$PROVISION" acme --gh-env= --dry-run
expect_refused "$PROVISION" acme --dry-run --gh-env
expect_refused APP_HOST='acme.mine.ai"; id; "' "$PROVISION" acme --dry-run
# shellcheck disable=SC2016 # a literal $(...) must be refused, not expanded
expect_refused APP_HOST='$(id).mine.ai' "$PROVISION" acme --dry-run
expect_refused APP_HOST='https://acme.mine.ai' "$PROVISION" acme --dry-run
expect_refused APP_HOST='acme' "$PROVISION" acme --dry-run
expect_refused DNS_ZONE='mine.ai;id' "$PROVISION" acme --dry-run
expect_refused PROVISION_DRY_RUN=true "$PROVISION" acme --dry-run

# --- 3. The printed pairing block never pairs one-sided -----------------------
# Everything between "never argv:" and the block's closing `fi`.
block="$(sed -n '/never argv:$/,/^  fi$/p' <<<"$acme_out" | sed 1d)"
[[ -n $block ]] || fail "pairing block not found in acme --dry-run output"
check_line="$(grep -n 'environments/prod-acme --silent' <<<"$acme_out" | head -1 | cut -d: -f1 || true)"
rand_line="$(grep -n 'openssl rand' <<<"$acme_out" | head -1 | cut -d: -f1 || true)"
if [[ -z $check_line || -z $rand_line ]] || ((check_line >= rand_line)); then
    fail "pairing block generates secrets before checking the environments"
fi

pair() { # pair <STUB_GH_FAIL pattern or ''>: runs the block, sets $out
    # shellcheck disable=SC2016 # the appended check expands inside bash -c
    out="$(env PATH="$WORK/bin:$PATH" STUB_GH_EXIT=0 STUB_GH_FAIL="$1" \
        bash -c "$block"$'\n''[[ -z ${ARK+x} && -z ${GW+x} ]] || echo LEAKED' 2>&1 </dev/null)" || true
}
sets() { grep -c ' secret set ' "$STUB_LOG" || true; }

for missing in mine-capstone/environments/prod-acme harness-ark/environments/production-acme; do
    : >"$STUB_LOG"
    pair "$missing"
    grep -q 'nothing set' <<<"$out" || fail "pairing with $missing missing: no 'nothing set' message: $out"
    [[ $(sets) == 0 ]] || fail "pairing with $missing missing: secrets were set"
    grep -q '^openssl' "$STUB_LOG" && fail "pairing with $missing missing: secrets were generated"
done

: >"$STUB_LOG"
pair ""
grep -q '^paired: harness-ark production-acme <-> mine-capstone prod-acme' <<<"$out" \
    || fail "pairing with both environments present did not report success: $out"
[[ $(sets) == 5 ]] || fail "pairing set $(sets) secrets, expected 5"
[[ $(grep -c 'secret set .*--repo mine-ai2/mine-capstone --env prod-acme' "$STUB_LOG") == 2 ]] \
    || fail "pairing: expected 2 mine-capstone prod-acme secrets"
grep -q LEAKED <<<"$out" && fail "pairing block left ARK/GW set"

: >"$STUB_LOG"
pair "secret set MINEAI_GATEWAY_SECRET"
grep -q 'PAIRING INCOMPLETE' <<<"$out" || fail "mid-block failure not reported: $out"
grep -q 'secret set MINEAI_GATEWAY_URL' "$STUB_LOG" && fail "pairing continued after a failed secret set"
grep -q LEAKED <<<"$out" && fail "pairing block left ARK/GW set after a failure"
: >"$STUB_LOG"

# =============================================================================
# 4+. A customer harness in the customer's own DigitalOcean team
# =============================================================================
# The simulation lives next to the fail-closed stubs. It finds its state and
# the call log relative to its own path, not through the environment, because
# provision.sh runs doctl in a bare environment. Each doctl line records which
# token it was handed (by class, never the value), whether doctl was isolated
# from saved logins (iso) and whether the environment was bare.
SIM="$WORK/sim"
S="$WORK/state"
mkdir -p "$SIM"
MAIN_TOKEN="test-token-of-the-customer-team-0123456789"
DNS_TOKEN="test-token-of-the-zone-team-9876543210"
OPENROUTER_SENTINEL="test-sentinel-openrouter-11111111"
OPENAI_SENTINEL="test-sentinel-openai-22222222"
TAVILY_SENTINEL="test-sentinel-tavily-33333333"

cat >"$SIM/doctl" <<'EOF'
#!/usr/bin/env bash
W="$(cd -- "$(dirname -- "$0")/.." && pwd)"
S="$W/state"
tok=none
if [[ -n ${DIGITALOCEAN_ACCESS_TOKEN:-} ]]; then
    case "$DIGITALOCEAN_ACCESS_TOKEN" in
    "$(cat "$S/main-token")") tok=main ;;
    "$(cat "$S/dns-token")") tok=dns ;;
    *) tok=other ;;
    esac
fi
bare=1
[[ -n ${SIM_CANARY+x} ]] && bare=0
iso=0
if [[ ${1:-} == --config && ${2:-} == /dev/null && ${3:-} == --context && ${4:-} == default && ${5:-} == --trace=false ]]; then
    iso=1
    shift 5
fi
printf 'doctl[tok=%s iso=%s bare=%s] %s\n' "$tok" "$iso" "$bare" "$*" >>"$W/calls.log"
team="$S/team-main"
zone="$S/zone-in-main"
if [[ $tok == dns ]]; then
    team="$S/team-dns"
    zone="$S/zone-in-dns"
fi
case "$*" in
"account get --format Team --no-header") cat "$team" ;;
"account get") exit 0 ;;
"compute domain get "*) [[ -e $zone ]] || exit 1 ;;
"compute tag get "*) exit 1 ;;
"compute tag create "* | "compute firewall create "* | "compute domain records update "*) ;;
"compute firewall list "* | "compute volume list "*) ;;
"compute volume create "*) echo vol-1 ;;
"compute droplet list "*) [[ -e $S/droplet ]] && echo "$(cat "$S/droplet") 203.0.113.10" ;;
"compute droplet create "*) printf '%s' "$4" >"$S/droplet" ;;
"compute droplet get "*) echo 203.0.113.10 ;;
"compute ssh-key list "*) [[ -e $S/team-keys ]] && cat "$S/team-keys" ;;
"compute ssh-key import "*)
    ssh-keygen -l -E md5 -f "$6" | awk '{print $2}' | sed 's/^MD5://' >>"$S/team-keys"
    ;;
"compute domain records list "*) [[ -e $S/dns-record ]] && cat "$S/dns-record" ;;
"compute domain records create "*) echo "999 A $7 ${9}" >"$S/dns-record" ;;
*) exit 1 ;;
esac
exit 0
EOF

# gh: environment state in $S/gh. Emits the JSON GitHub returns and applies
# the caller's --jq expression with the real jq, so the expressions in
# gh-env-lib.sh and provision.sh are exercised too. Values arrive on stdin and
# are written to the state, never to the log. `leak` records whether a
# DigitalOcean token or a model key was inherited through the environment.
cat >"$SIM/gh" <<'EOF'
#!/usr/bin/env bash
W="$(cd -- "$(dirname -- "$0")/.." && pwd)"
G="$W/state/gh"
leak=0
[[ -n ${DO_TOKEN:-}${DNS_DO_TOKEN:-}${DIGITALOCEAN_ACCESS_TOKEN:-}${OPENAI_API_KEY:-}${OPENROUTER_API_KEY:-}${TAVILY_API_KEY:-}${BRAVE_SEARCH_API_KEY:-} ]] && leak=1
printf 'gh[leak=%s] %s\n' "$leak" "$*" >>"$W/calls.log"
expr=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
    [[ ${args[i]} == --jq ]] && expr="${args[i + 1]}"
done
emit() { if [[ -n $expr ]]; then jq -r "$expr"; else cat; fi; }
case "$1 ${2:-}" in
"api repos/"*)
    path="$2"
    case "$path" in
    */deployment-branch-policies) [[ -e $G/env.json ]] || exit 1; emit <"$G/policies.json" ;;
    */secrets)
        [[ -e $G/env.json ]] || exit 1
        jq -Rn '{secrets: [inputs | select(length > 0) | {name: .}]}' <"$G/secrets" | emit
        ;;
    */variables)
        [[ -e $G/env.json ]] || exit 1
        for f in "$G/vars"/*; do [[ -e $f ]] && basename "$f"; done \
            | jq -Rn '{variables: [inputs | select(length > 0) | {name: .}]}' | emit
        ;;
    */variables/*)
        [[ -e $G/vars/${path##*/} ]] || exit 1
        jq -n --arg n "${path##*/}" --rawfile v "$G/vars/${path##*/}" '{name: $n, value: $v}' | emit
        ;;
    *) [[ -e $G/env.json ]] || exit 1; emit <"$G/env.json" ;;
    esac
    ;;
"secret set")
    [[ $* == *"--body"* ]] && exit 1 # a secret must come over stdin
    cat >"$G/secretvals/$3"
    echo "$3" >>"$G/secrets"
    ;;
"variable set")
    [[ $* == *"--body"* ]] && exit 1
    cat >"$G/vars/$3"
    ;;
*) exit 1 ;;
esac
exit 0
EOF

cat >"$SIM/ssh" <<'EOF'
#!/usr/bin/env bash
W="$(cd -- "$(dirname -- "$0")/.." && pwd)"
leak=0
[[ -n ${DO_TOKEN:-}${DNS_DO_TOKEN:-}${DIGITALOCEAN_ACCESS_TOKEN:-}${OPENROUTER_API_KEY:-} ]] && leak=1
printf 'ssh[leak=%s] %s\n' "$leak" "$*" >>"$W/calls.log"
exit 0
EOF
cat >"$SIM/ssh-keyscan" <<'EOF'
#!/usr/bin/env bash
W="$(cd -- "$(dirname -- "$0")/.." && pwd)"
printf 'ssh-keyscan %s\n' "$*" >>"$W/calls.log"
echo "203.0.113.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItestHostKeyOnlyForTheSimulation"
EOF
chmod +x "$SIM/"*

# Everything a full run printed or called, kept for the final secret scan.
ALL="$WORK/everything"
: >"$ALL"

# reset_state [zone-in-main]: a fresh team with no harness. By default the
# customer's team does NOT manage the DNS zone (the zone team does).
reset_state() {
    cat "$STUB_LOG" >>"$ALL"
    : >"$STUB_LOG"
    rm -rf "$S"
    mkdir -p "$S/gh/vars" "$S/gh/secretvals"
    printf '%s' "$MAIN_TOKEN" >"$S/main-token"
    printf '%s' "$DNS_TOKEN" >"$S/dns-token"
    echo "Acme Team" >"$S/team-main"
    echo "Zone Team" >"$S/team-dns"
    : >"$S/zone-in-dns"
    : >"$S/gh/secrets"
    if [[ ${1:-} == zone-in-main ]]; then : >"$S/zone-in-main"; fi
}

# gh_env <protected|missing|no-reviewer|any-branch|extra-branch>
gh_env() {
    local reviewers='[{"type": "User", "reviewer": {"login": "a-reviewer"}}]' custom=true
    local policies='[{"id": 1, "name": "main", "type": "branch"}]'
    rm -f "$S/gh/env.json" "$S/gh/policies.json"
    case "$1" in
    missing) return 0 ;;
    protected) ;;
    no-reviewer) reviewers='[]' ;;
    any-branch) custom=false policies='[]' ;;
    extra-branch) policies='[{"id": 1, "name": "main", "type": "branch"}, {"id": 2, "name": "release/x", "type": "branch"}]' ;;
    esac
    if [[ $reviewers == '[]' ]]; then
        echo "{\"name\": \"production-acme\", \"protection_rules\": [{\"type\": \"branch_policy\"}], \"deployment_branch_policy\": {\"protected_branches\": false, \"custom_branch_policies\": $custom}}" >"$S/gh/env.json"
    else
        echo "{\"name\": \"production-acme\", \"protection_rules\": [{\"type\": \"required_reviewers\", \"reviewers\": $reviewers}, {\"type\": \"branch_policy\"}], \"deployment_branch_policy\": {\"protected_branches\": false, \"custom_branch_policies\": $custom}}" >"$S/gh/env.json"
    fi
    echo "{\"total_count\": 1, \"branch_policies\": $policies}" >"$S/gh/policies.json"
}

# Full run against the simulation: no terminal on stdin, a canary variable to
# prove doctl's environment is bare, a throwaway HOME.
sim() {
    env "${CLEAN_ENV[@]}" PATH="$SIM:$PATH" HOME="$WORK/home" SIM_CANARY=1 "$@" 2>&1 </dev/null
}
sim_ok() {
    local desc="$1" rc=0
    shift
    out="$(sim "$@")" || rc=$?
    printf '%s\n' "$out" >>"$ALL"
    ((rc == 0)) || fail "$desc: exit $rc: $out"
}
sim_refused() {
    local desc="$1" rc=0
    shift
    out="$(sim "$@")" || rc=$?
    printf '%s\n' "$out" >>"$ALL"
    if ((rc == 0)); then
        fail "$desc: accepted"
    elif ! grep -q '^provision.sh: error: ' <<<"$out"; then
        fail "$desc: refused without a provision.sh error: $out"
    fi
}
logged() { grep -qE -- "$2" "$STUB_LOG" || fail "$1: no call matching /$2/"; }
not_logged() { if grep -qE -- "$2" "$STUB_LOG"; then fail "$1: unexpected call matching /$2/: $(grep -E -- "$2" "$STUB_LOG" | head -3 | tr '\n' ';')"; fi; }
nothing_created() { not_logged "$1" ' (create|import|update) |secret set|variable set'; }
KEYFILE="$WORK/home/.ssh/harness-acme-deploy"
fp_of() { ssh-keygen -l -E md5 -f "$1" | awk '{print $2}' | sed 's/^MD5://'; }

# --- 4. dev is unchanged: saved login, main-team network and key ids ----------
reset_state zone-in-main
sim_ok "dev full run" "$PROVISION" dev
logged "dev full run" '^doctl\[tok=none iso=0 bare=0\] account get$'
logged "dev full run" '^doctl\[tok=none iso=0 bare=0\] compute droplet create harness-dev .*--vpc-uuid 1f34ca52-40ac-48e2-9daf-0870e0599847 --ssh-keys 53862425,55334748 '
logged "dev full run" 'compute domain records create mine.ai --record-type A --record-name harness-dev --record-data 203.0.113.10'
not_logged "dev full run" 'iso=1|tok=main|ssh-key (list|import)|account get --format|^gh'
expect_output "dev full run" "harness-dev is ready." "Configure GitHub environment development" "created DNS A record harness-dev.mine.ai -> 203.0.113.10"
grep -q 'DigitalOcean team behind' <<<"$out" && fail "dev full run: the saved-login path must not print a team"

reset_state # dev still needs the zone in its own account
sim_refused "dev without the zone" "$PROVISION" dev
expect_output "dev without the zone" "DNS zone mine.ai is not managed in this DO account"
nothing_created "dev without the zone"

# --- 5. Customer, token of the customer's team, zone elsewhere, no DNS token --
reset_state
sim_ok "acme in its own team" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" "$PROVISION" acme
if grep '^doctl' "$STUB_LOG" | grep -qv '^doctl\[tok=main iso=1 bare=1\] '; then
    fail "acme in its own team: a doctl call was not isolated with the customer token: $(grep '^doctl' "$STUB_LOG" | grep -v '^doctl\[tok=main iso=1 bare=1\] ' | head -3 | tr '\n' ';')"
fi
[[ $(grep -c '^doctl' "$STUB_LOG") -ge 10 ]] || fail "acme in its own team: suspiciously few doctl calls"
expect_output "acme in its own team" "DigitalOcean team behind this login: Acme Team" \
    "NOT written: this team does not manage mine.ai" \
    "DNS: add this record in the zone mine.ai" \
    "name harness-acme   type A   value 203.0.113.10   TTL 300" \
    "Caddy cannot get the certificate for harness-acme.mine.ai until the record resolves" \
    "root gets the deploy key" "Configure GitHub environment production-acme"
not_logged "acme in its own team" 'domain records (create|update)|--vpc-uuid|53862425|^gh'
logged "acme in its own team" "ssh-key import harness-acme-deploy --public-key-file $KEYFILE.pub\$"
logged "acme in its own team" "compute droplet create harness-acme .*--ssh-keys $(fp_of "$KEYFILE.pub") --volumes vol-1 "
logged "acme in its own team" '^ssh-keyscan .*203\.0\.113\.10'
logged "acme in its own team" '^ssh\[leak=0\] '
# The team is read before the first create.
team_line="$(grep -n 'account get --format Team' "$STUB_LOG" | head -1 | cut -d: -f1 || true)"
create_line="$(grep -nE ' (create|import) ' "$STUB_LOG" | head -1 | cut -d: -f1 || true)"
[[ -n $team_line && -n $create_line && $team_line -lt $create_line ]] || fail "acme in its own team: the team was not read before the first create"

# Re-run: the droplet exists, so no key is imported and nothing is created twice.
: >"$STUB_LOG"
sim_ok "acme re-run" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" "$PROVISION" acme
not_logged "acme re-run" 'droplet create|ssh-key import'
expect_output "acme re-run" "skipping create"

# --- 6. The team check stops a wrong or unconfirmed team before any create ----
reset_state
sim_refused "wrong team" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Some Other Team" "$PROVISION" acme
expect_output "wrong team" "belongs to team 'Acme Team' but DO_TEAM says 'Some Other Team'. Nothing was created"
nothing_created "wrong team"
[[ $(grep -c '^doctl' "$STUB_LOG") == 1 ]] || fail "wrong team: more than the account read was called"

reset_state
sim_refused "token without DO_TEAM and without a terminal" DO_TOKEN="$MAIN_TOKEN" "$PROVISION" acme
expect_output "token without DO_TEAM and without a terminal" "there is no terminal to confirm the team on" "Nothing was created"
nothing_created "token without DO_TEAM and without a terminal"

reset_state zone-in-main
sim_refused "saved login held to DO_TEAM" DO_TEAM="Some Other Team" "$PROVISION" acme
nothing_created "saved login held to DO_TEAM"
logged "saved login held to DO_TEAM" '^doctl\[tok=none iso=0 bare=0\] account get --format Team --no-header$'

# With a terminal, the team is shown and a typed "yes" is needed. `script`
# gives the run a pseudo-terminal; skipped where it is missing.
if command -v script >/dev/null 2>&1; then
    for answer in yes no; do
        reset_state
        rc=0
        out="$(printf '%s\n' "$answer" | env "${CLEAN_ENV[@]}" PATH="$SIM:$PATH" HOME="$WORK/home" SIM_CANARY=1 \
            DO_TOKEN="$MAIN_TOKEN" script -qec "$PROVISION acme" /dev/null 2>&1)" || rc=$?
        printf '%s\n' "$out" >>"$ALL"
        grep -q 'Create harness-acme in this team? Type yes to continue' <<<"$out" \
            || fail "terminal confirmation ($answer): the question was not asked: $out"
        if [[ $answer == yes ]]; then
            logged "terminal confirmation (yes)" 'compute droplet create harness-acme '
        else
            grep -q 'not confirmed. Nothing was created' <<<"$out" || fail "terminal confirmation (no): not refused: $out"
            nothing_created "terminal confirmation (no)"
        fi
    done
else
    echo "test-provision.sh: note: 'script' not found, terminal confirmation not exercised" >&2
fi

# --- 7. Network and root access keys ------------------------------------------
reset_state
sim_ok "explicit network and key ids" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" \
    DO_VPC_UUID=0a0a0a0a-1111-2222-3333-444444444444 BREAK_GLASS_KEYS=1234,5678 "$PROVISION" acme
logged "explicit network and key ids" 'droplet create harness-acme .*--vpc-uuid 0a0a0a0a-1111-2222-3333-444444444444 --ssh-keys 1234,5678 '
not_logged "explicit network and key ids" 'ssh-key (list|import)'

mkdir -p "$WORK/keys"
ssh-keygen -q -t ed25519 -N '' -C first -f "$WORK/keys/first" >/dev/null
ssh-keygen -q -t ed25519 -N '' -C second -f "$WORK/keys/second" >/dev/null
reset_state
fp_of "$WORK/keys/first.pub" >"$S/team-keys" # the first key is already in the team
sim_ok "public key files" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" \
    BREAK_GLASS_PUBKEY_FILES="$WORK/keys/first.pub,$WORK/keys/second.pub" "$PROVISION" acme
not_logged "public key files" 'ssh-key import break-glass-first|ssh-key import harness-acme-deploy'
logged "public key files" "ssh-key import break-glass-second --public-key-file $WORK/keys/second.pub\$"
logged "public key files" "droplet create harness-acme .*--ssh-keys $(fp_of "$WORK/keys/first.pub"),$(fp_of "$WORK/keys/second.pub") "
expect_output "public key files" "SSH key break-glass-first is already in the team: keeping" "imported public key break-glass-second"
: >"$STUB_LOG"
# A private key, a missing file and a hostile name are refused before any call.
expect_refused BREAK_GLASS_PUBKEY_FILES="$WORK/keys/first" "$PROVISION" acme --dry-run
expect_refused BREAK_GLASS_PUBKEY_FILES="$WORK/keys/none.pub" "$PROVISION" acme --dry-run
cp "$WORK/keys/first.pub" "$WORK/keys/bad name.pub"
expect_refused BREAK_GLASS_PUBKEY_FILES="$WORK/keys/bad name.pub" "$PROVISION" acme --dry-run
expect_refused BREAK_GLASS_KEYS='1;id' "$PROVISION" acme --dry-run
expect_refused DO_VPC_UUID='x;id' "$PROVISION" acme --dry-run
# A .pub file that is not a key stops the run at the fingerprint, before the droplet.
echo "not a key" >"$WORK/keys/junk.pub"
reset_state
sim_refused "junk public key file" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" \
    BREAK_GLASS_PUBKEY_FILES="$WORK/keys/junk.pub" "$PROVISION" acme
not_logged "junk public key file" 'droplet create|ssh-key import'

# --- 8. DNS: a second token, used for the record only --------------------------
reset_state
sim_ok "DNS with the zone team's token" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" DNS_DO_TOKEN="$DNS_TOKEN" "$PROVISION" acme
logged "DNS with the zone team's token" '^doctl\[tok=dns iso=1 bare=1\] compute domain records create mine.ai --record-type A --record-name harness-acme --record-data 203.0.113.10 --record-ttl 300$'
if grep '^doctl\[tok=dns' "$STUB_LOG" | grep -qv '^doctl\[tok=dns iso=1 bare=1\] compute domain '; then
    fail "DNS with the zone team's token: the DNS token was used for something other than the zone"
fi
not_logged "DNS with the zone team's token" 'tok=dns.* (droplet|volume|firewall|tag|ssh-key) '
logged "DNS with the zone team's token" '^doctl\[tok=main iso=1 bare=1\] compute droplet create harness-acme '
expect_output "DNS with the zone team's token" "the A record will be written with DNS_DO_TOKEN" "created DNS A record harness-acme.mine.ai -> 203.0.113.10"
grep -q 'DNS: add this record' <<<"$out" && fail "DNS with the zone team's token: a manual record was printed as well"

reset_state
rm -f "$S/zone-in-dns"
sim_refused "zone managed by neither team" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" DNS_DO_TOKEN="$DNS_TOKEN" "$PROVISION" acme
nothing_created "zone managed by neither team"

reset_state zone-in-main
sim_ok "zone in the customer's own team" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" DNS_DO_TOKEN="$DNS_TOKEN" "$PROVISION" acme
logged "zone in the customer's own team" '^doctl\[tok=main iso=1 bare=1\] compute domain records create '
not_logged "zone in the customer's own team" 'tok=dns'

# --- 9. --apply-github ----------------------------------------------------------
reset_state
gh_env protected
sim_ok "apply-github" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" OPENROUTER_API_KEY="$OPENROUTER_SENTINEL" \
    "$PROVISION" acme --apply-github
cmp -s "$KEYFILE" "$S/gh/secretvals/SSH_PRIVATE_KEY" || fail "apply-github: SSH_PRIVATE_KEY is not the deploy key file"
[[ $(cat "$S/gh/secretvals/OPENROUTER_API_KEY") == "$OPENROUTER_SENTINEL" ]] || fail "apply-github: OPENROUTER_API_KEY did not arrive over stdin"
[[ $(cat "$S/gh/vars/DEPLOY_HOST") == 203.0.113.10 ]] || fail "apply-github: DEPLOY_HOST"
[[ $(cat "$S/gh/vars/DEPLOY_USER") == deploy ]] || fail "apply-github: DEPLOY_USER"
[[ $(cat "$S/gh/vars/DEPLOY_DOMAIN") == harness-acme.mine.ai ]] || fail "apply-github: DEPLOY_DOMAIN"
[[ $(wc -l <"$S/gh/vars/SSH_KNOWN_HOSTS") == 1 && $(grep -c 'ssh-ed25519' "$S/gh/vars/SSH_KNOWN_HOSTS") == 2 ]] \
    || fail "apply-github: SSH_KNOWN_HOSTS is not the IP line plus the name line"
grep -q '^harness-acme.mine.ai ssh-ed25519 ' "$S/gh/vars/SSH_KNOWN_HOSTS" || fail "apply-github: SSH_KNOWN_HOSTS lacks the name line"
[[ $(sort "$S/gh/secrets" | tr '\n' ' ') == "OPENROUTER_API_KEY SSH_PRIVATE_KEY " ]] \
    || fail "apply-github: secrets set: $(tr '\n' ' ' <"$S/gh/secrets")"
not_logged "apply-github" 'ARK_AUTH_SECRET|MINEAI_GATEWAY|HARNESS_|--body|environments/production-acme -X|-X PUT|-X POST|^gh\[leak=1\]|^openssl'
logged "apply-github" '^gh\[leak=0\] secret set SSH_PRIVATE_KEY --repo mine-ai2/harness-ark --env production-acme$'
expect_output "apply-github" "set secret SSH_PRIVATE_KEY" "set variable DEPLOY_HOST" "set variable SSH_KNOWN_HOSTS" \
    "set secret OPENROUTER_API_KEY (from the environment)" \
    "gh secret set OPENAI_API_KEY --repo mine-ai2/harness-ark --env production-acme" \
    "gh secret set TAVILY_API_KEY --repo mine-ai2/harness-ark --env production-acme   # optional" \
    "NOT set by this" "deploy/scripts/add-deploy-env.sh acme" 'HARNESS_ARK_URL="https://harness-acme.mine.ai"' \
    "DNS: add this record in the zone mine.ai"
grep -q 'openssl rand\|Configure GitHub environment' <<<"$out" && fail "apply-github: the manual checklist or pairing block was printed as well"
grep -q 'gh secret set OPENROUTER_API_KEY' <<<"$out" && fail "apply-github: a key that was set is still listed as needed"
# The environment is checked before the first create, and again before the first set.
check_line="$(grep -n 'environments/production-acme --jq' "$STUB_LOG" | head -1 | cut -d: -f1 || true)"
create_line="$(grep -nE ' (create|import) ' "$STUB_LOG" | head -1 | cut -d: -f1 || true)"
[[ -n $check_line && -n $create_line && $check_line -lt $create_line ]] || fail "apply-github: the environment was not checked before the first create"
[[ $(grep -c 'environments/production-acme --jq' "$STUB_LOG" || true) == 2 ]] || fail "apply-github: the environment was not checked again before setting"

# Second run: everything is there, so nothing is set.
: >"$STUB_LOG"
before="$(cat "$S/gh/secretvals/SSH_PRIVATE_KEY" "$S/gh/vars/"* 2>/dev/null || true)"
sim_ok "apply-github re-run" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" OPENROUTER_API_KEY="another-value-that-must-not-be-written" \
    "$PROVISION" acme --apply-github
not_logged "apply-github re-run" 'secret set|variable set'
[[ -n $before && $(cat "$S/gh/secretvals/SSH_PRIVATE_KEY" "$S/gh/vars/"* 2>/dev/null || true) == "$before" ]] || fail "apply-github re-run: a value changed"
expect_output "apply-github re-run" "secret SSH_PRIVATE_KEY is already set: kept" "variable DEPLOY_HOST is already set to this value: kept" \
    "secret OPENROUTER_API_KEY is already set: kept"

# A variable that points somewhere else is reported, never changed.
reset_state
gh_env protected
printf '198.51.100.7' >"$S/gh/vars/DEPLOY_HOST"
echo SSH_PRIVATE_KEY >>"$S/gh/secrets"
echo "an-older-key" >"$S/gh/secretvals/SSH_PRIVATE_KEY"
sim_ok "apply-github never overwrites" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" OPENAI_API_KEY="$OPENAI_SENTINEL" TAVILY_API_KEY="$TAVILY_SENTINEL" \
    "$PROVISION" acme --apply-github
[[ $(cat "$S/gh/vars/DEPLOY_HOST") == 198.51.100.7 ]] || fail "apply-github never overwrites: DEPLOY_HOST was changed"
[[ $(cat "$S/gh/secretvals/SSH_PRIVATE_KEY") == an-older-key ]] || fail "apply-github never overwrites: SSH_PRIVATE_KEY was changed"
not_logged "apply-github never overwrites" 'secret set SSH_PRIVATE_KEY|variable set DEPLOY_HOST'
logged "apply-github never overwrites" 'variable set DEPLOY_DOMAIN'
expect_output "apply-github never overwrites" "variable DEPLOY_HOST is already set to a DIFFERENT value: NOT changed" \
    'gh variable set DEPLOY_HOST     --repo mine-ai2/harness-ark --env production-acme --body "203.0.113.10"' \
    "set secret OPENAI_API_KEY (from the environment)" "set secret TAVILY_API_KEY (from the environment)"
[[ $(cat "$S/gh/secretvals/OPENAI_API_KEY") == "$OPENAI_SENTINEL" ]] || fail "apply-github never overwrites: OPENAI_API_KEY"
grep -q 'gh secret set TAVILY_API_KEY\|gh secret set OPENAI_API_KEY ' <<<"$out" && fail "apply-github never overwrites: a key that was set is still listed"

# An environment that is missing or not protected: nothing is created, nothing is set.
for state in missing no-reviewer any-branch extra-branch; do
    reset_state
    gh_env "$state"
    sim_refused "apply-github, environment $state" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" OPENROUTER_API_KEY="$OPENROUTER_SENTINEL" \
        "$PROVISION" acme --apply-github
    expect_output "apply-github, environment $state" "--apply-github: GitHub environment production-acme" "Nothing was created or set"
    nothing_created "apply-github, environment $state"
done
: >"$STUB_LOG"
# dev and prod are wired by hand.
expect_refused "$PROVISION" dev --apply-github --dry-run
expect_refused "$PROVISION" prod --apply-github --dry-run

# --- 10. Dry run with everything set: says what it would do, calls nothing -----
cat "$STUB_LOG" >>"$ALL"
: >"$STUB_LOG"
rc=0
out="$(env "${CLEAN_ENV[@]}" PATH="$WORK/bin:$PATH" HOME="$WORK/home" DO_TOKEN="$MAIN_TOKEN" DO_TEAM="Acme Team" \
    DNS_DO_TOKEN="$DNS_TOKEN" OPENROUTER_API_KEY="$OPENROUTER_SENTINEL" BREAK_GLASS_PUBKEY_FILES="$WORK/keys/first.pub" \
    "$PROVISION" acme --apply-github --dry-run 2>&1)" || rc=$?
printf '%s\n' "$out" >>"$ALL"
((rc == 0)) || fail "full dry run: exit $rc: $out"
no_calls "full dry run"
expect_output "full dry run" "the token in DO_TOKEN (saved doctl logins are not used)" 'must be "Acme Team" (DO_TEAM)' \
    "the region's default network (no --vpc-uuid)" "1 public key file(s), imported when missing" \
    "with DNS_DO_TOKEN when this team does not manage mine.ai" "set by this run, each value only when missing (--apply-github)" \
    "would first check that production-acme exists" "secret    SSH_PRIVATE_KEY" "secrets   OPENROUTER_API_KEY" \
    "dry run: nothing created, no doctl or gh call made"
grep -q 'Configure GitHub environment\|openssl rand' <<<"$out" && fail "full dry run: --apply-github still printed the manual checklist"
expect_output "full dry run" "gh secret set OPENAI_API_KEY --repo mine-ai2/harness-ark --env production-acme" \
    "gh secret set TAVILY_API_KEY --repo mine-ai2/harness-ark --env production-acme   # optional"
grep -q 'gh secret set OPENROUTER_API_KEY' <<<"$out" && fail "full dry run: an exported key is listed as still needed"

# --- 11. add-deploy-env.sh ------------------------------------------------------
ADD="$ROOT/deploy/scripts/add-deploy-env.sh"
WF="$WORK/talos-deploy.yml"
add() { # add <args...>: sets $out and $rc
    rc=0
    out="$(env "${CLEAN_ENV[@]}" PATH="$SIM:$PATH" HOME="$WORK/home" "$ADD" "$@" --file "$WF" 2>&1 </dev/null)" || rc=$?
    printf '%s\n' "$out" >>"$ALL"
}
matrix() { grep -E '^[[:space:]]+environment: \[' "$WF" | sed 's/^[[:space:]]*//'; }

cp "$ROOT/.github/workflows/talos-deploy.yml" "$WF"
# The cases run against the repository's real deploy list, which grows with every
# customer: what is expected is that list plus the test slugs, not a fixed list.
LISTED="$(matrix | sed -E 's/^environment: \[(.*)\]$/\1/')"
[[ $LISTED == production* ]] || fail "add-deploy-env: could not read the deploy list of talos-deploy.yml: '$(matrix)'"
reset_state
gh_env protected
add acme
((rc == 0)) || fail "add-deploy-env acme: exit $rc: $out"
[[ $(matrix) == "environment: [$LISTED, production-acme]" ]] || fail "add-deploy-env acme: matrix is '$(matrix)'"
[[ $(diff <(grep -v 'environment: \[' "$ROOT/.github/workflows/talos-deploy.yml") <(grep -v 'environment: \[' "$WF") | wc -l) == 0 ]] \
    || fail "add-deploy-env acme: a line other than the matrix changed"
: >"$STUB_LOG"
add acme
((rc == 0)) || fail "add-deploy-env acme again: exit $rc"
grep -q 'already in the deploy list: nothing changed' <<<"$out" || fail "add-deploy-env acme again: $out"
[[ $(matrix) == "environment: [$LISTED, production-acme]" ]] || fail "add-deploy-env acme again: matrix changed"
no_calls "add-deploy-env acme again"
add beta
[[ $(matrix) == "environment: [$LISTED, production-acme, production-beta]" ]] || fail "add-deploy-env beta: matrix is '$(matrix)'"

for state in missing no-reviewer any-branch extra-branch; do
    cp "$ROOT/.github/workflows/talos-deploy.yml" "$WF"
    reset_state
    gh_env "$state"
    add acme
    ((rc != 0)) || fail "add-deploy-env with environment $state: accepted"
    grep -q '^add-deploy-env.sh: error: .*Nothing was changed' <<<"$out" || fail "add-deploy-env with environment $state: $out"
    cmp -s "$ROOT/.github/workflows/talos-deploy.yml" "$WF" || fail "add-deploy-env with environment $state: the file was changed"
done
reset_state
add acme --skip-env-check
((rc == 0)) || fail "add-deploy-env --skip-env-check: exit $rc: $out"
no_calls "add-deploy-env --skip-env-check"
[[ $(matrix) == "environment: [$LISTED, production-acme]" ]] || fail "add-deploy-env --skip-env-check: matrix is '$(matrix)'"

for bad in "" ../x ACME acme- -acme 'acme;id' acme.example production production-acme prod-acme harness-acme dev prod "$(printf 'a%.0s' {1..52})"; do
    cp "$ROOT/.github/workflows/talos-deploy.yml" "$WF"
    if [[ -z $bad ]]; then add --skip-env-check; else add "$bad" --skip-env-check; fi
    ((rc != 0)) || fail "add-deploy-env accepted the slug '$bad'"
    cmp -s "$ROOT/.github/workflows/talos-deploy.yml" "$WF" || fail "add-deploy-env '$bad': the file was changed"
done
# A file it does not understand is left alone.
printf '        environment: [production]\n        environment: [production]\n' >"$WF"
add acme --skip-env-check
((rc != 0)) || fail "add-deploy-env accepted a file with two matrix lines"
printf '        environment: [production, staging]\n' >"$WF"
add acme --skip-env-check
((rc != 0)) || fail "add-deploy-env accepted a matrix with a non-production entry"
: >"$STUB_LOG"

# --- 12. No secret anywhere: output, logged arguments, or a tool that inherits it
cat "$STUB_LOG" >>"$ALL"
for secret in "$MAIN_TOKEN" "$DNS_TOKEN" "$OPENROUTER_SENTINEL" "$OPENAI_SENTINEL" "$TAVILY_SENTINEL" "another-value-that-must-not-be-written"; do
    if grep -qF -- "$secret" "$ALL"; then
        fail "a secret value appeared in output or in an argument list: $(grep -F -- "$secret" "$ALL" | head -2 | cut -c1-160 | tr '\n' ';')"
    fi
done
# The private deploy key: no line of its body, anywhere.
while IFS= read -r key_line; do
    [[ $key_line == -----* || -z $key_line ]] && continue
    if grep -qF -- "$key_line" "$ALL"; then fail "a line of the private deploy key appeared in output or arguments"; fi
done <"$KEYFILE"
if grep -q 'leak=1' "$ALL"; then fail "gh or ssh inherited a token or model key through the environment"; fi
if grep -q '^doctl\[tok=\(main\|dns\|other\) iso=0' "$ALL"; then fail "a token reached doctl without the isolation flags"; fi
if grep -q '^doctl\[tok=\(main\|dns\) iso=1 bare=0' "$ALL"; then fail "doctl ran with a token in a non-bare environment"; fi
[[ $(grep -c '^doctl\[tok=main iso=1 bare=1\]' "$ALL") -ge 50 ]] || fail "the final scan saw too few isolated doctl calls to mean anything"


if ((failures)); then
    echo "test-provision.sh: $failures failure(s)" >&2
    exit 1
fi
echo "test-provision.sh: all checks passed"
