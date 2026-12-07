#!/usr/bin/env bash
# Provision one harness environment on DigitalOcean (mine-capstone#469,
# #1085).
#
# Runs on an operator machine with authenticated `doctl` (flat deploy/*.sh
# scripts run ON the VM; deploy/scripts/*.sh run from outside). Creates,
# per environment: tag, cloud firewall (22+443 only), deploy SSH keypair,
# block-storage volume, droplet (cloud-init from
# deploy/cloud-init/user-data.tmpl.yml), and a DNS A record. No two
# environments share anything: dev, prod, and one production harness per
# customer (Ark session/project ids only mean something on the harness that
# created them, so a harness is never re-pointed at another app).
#
# Idempotent converge: safe to re-run after a partial failure — existing
# resources are verified and kept, missing ones created. The droplet's
# cloud-init only runs on FIRST boot; to reapply it, delete the droplet and
# re-run (the data volume survives: mkfs is guarded on the volume being
# blank).
#
# A customer harness lives in the CUSTOMER'S OWN DigitalOcean team, next to
# that customer's app (mine-capstone#1077). Run it with that team's API token
# in DO_TOKEN: every doctl call then uses only that token, isolated from the
# operator's saved doctl logins, and the script shows the team behind the
# token before it creates anything. In such a team the main team's network,
# its SSH key ids and (usually) the DNS zone do not exist, so for a customer
# the droplet goes into the region's default network, root access keys are
# imported from public key files (or root gets the deploy key), and the DNS
# record is written with a second token or printed for the operator to add.
# dev and prod are unchanged: they live in the main team and use its saved
# doctl login, network and key ids.
#
# The token is never an argument and never printed. Do not run this with
# `set -x` / `bash -x`.
#
# Usage: provision.sh <dev|prod|<customer>> [--gh-env NAME] [--apply-github] [--dry-run]
#        (provision.sh --help for the details)
set -Eeuo pipefail
set +x

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null  # deploy/scripts/gh-env-lib.sh
. "$SCRIPT_DIR/gh-env-lib.sh"

HARNESS_REPO="mine-ai2/harness-ark"

# Secrets handed in through the environment are moved into shell variables and
# removed from the environment at once, so no child process (ssh, ssh-keygen,
# gh, a saved-login doctl) inherits them. doctl gets its token back through
# doctl_with below; gh gets a model key on stdin.
DO_TOKEN_VALUE="${DO_TOKEN:-}"
DNS_TOKEN_VALUE="${DNS_DO_TOKEN:-}"
OPENAI_KEY_VALUE="${OPENAI_API_KEY:-}"
OPENROUTER_KEY_VALUE="${OPENROUTER_API_KEY:-}"
TAVILY_KEY_VALUE="${TAVILY_API_KEY:-}"
BRAVE_KEY_VALUE="${BRAVE_SEARCH_API_KEY:-}"
unset DO_TOKEN DNS_DO_TOKEN OPENAI_API_KEY OPENROUTER_API_KEY TAVILY_API_KEY BRAVE_SEARCH_API_KEY

# Overridable via environment.
DO_REGION="${DO_REGION:-nyc3}"
# The main team's network and root break-glass SSH key ids ("Main",
# "milo-agent"): the defaults for dev and prod only. They do not exist in a
# customer's team, so a customer run never falls back to them (see below).
MAIN_TEAM_VPC_UUID="1f34ca52-40ac-48e2-9daf-0870e0599847" # mineai-internal
MAIN_TEAM_BREAK_GLASS_KEYS="53862425,55334748"
DO_VPC_UUID="${DO_VPC_UUID:-}"
BREAK_GLASS_KEYS="${BREAK_GLASS_KEYS:-}"
# Comma-separated paths of SSH PUBLIC key files to give root access: each is
# imported into the team when a key with its fingerprint is not there yet.
BREAK_GLASS_PUBKEY_FILES="${BREAK_GLASS_PUBKEY_FILES:-}"
# The exact name of the DigitalOcean team this run must land in.
DO_TEAM="${DO_TEAM:-}"
DROPLET_SIZE="${DROPLET_SIZE:-s-2vcpu-4gb}"
DROPLET_IMAGE="${DROPLET_IMAGE:-ubuntu-24-04-x64}"
VOLUME_SIZE="${VOLUME_SIZE:-10GiB}"
DNS_ZONE="${DNS_ZONE:-mine.ai}"
DNS_TTL="${DNS_TTL:-300}"

die() {
    echo "provision.sh: error: $*" >&2
    exit 1
}

note() {
    echo "provision.sh: $*"
}

usage() {
    cat <<'EOF'
Usage:
  provision.sh dev          harness-dev        -> GitHub environment development
  provision.sh prod         harness-prod       -> GitHub environment production
  provision.sh <customer>   harness-<customer> -> GitHub environment production-<customer>

<customer> is the customer slug: lowercase a-z, 0-9 and inner hyphens, at
most 51 characters (e.g. `provision.sh acme` -> harness-acme,
production-acme). development, production, harness (each also as "-..."),
and prod-... are refused: they are environment/droplet names, not slugs.

Options:
  --gh-env NAME   use NAME as the GitHub environment instead of the derived
                  one (same charset as a slug; development[-...] and
                  production[-...] only when equal to the derived name)
  --apply-github  customers only: instead of printing them, set the GitHub
                  environment values this run holds itself (the deploy SSH
                  key, DEPLOY_HOST, DEPLOY_USER, DEPLOY_DOMAIN,
                  SSH_KNOWN_HOSTS, and any model key exported as below), each
                  only when it is not set yet. Refuses unless production-<c>
                  exists, admits only the branch main and has a required
                  reviewer. Never sets the pairing secrets.
  --dry-run       print every derived name and the setup checklist, then exit
                  before the first doctl or gh call (same as PROVISION_DRY_RUN=1)
  -h, --help      show this help

Environment overrides: DO_REGION, DO_VPC_UUID, DROPLET_SIZE, DROPLET_IMAGE,
VOLUME_SIZE, DNS_ZONE, DNS_TTL, BREAK_GLASS_KEYS, and (customers only)
APP_HOST, the paired app's host (default <customer>.<DNS_ZONE>).

A customer harness lives in the customer's own DigitalOcean team:
  DO_TOKEN        API token of that team. Every doctl call then uses only
                  this token (never a saved doctl login), and the team behind
                  it is shown before anything is created. Without it the
                  saved doctl login is used, as for dev and prod.
  DO_TEAM         the team's exact name: the run stops when the login belongs
                  to another team. With DO_TOKEN and no DO_TEAM the script
                  asks for a typed "yes" and needs a terminal for that.
  DO_VPC_UUID     customers: unset = the region's default network.
  BREAK_GLASS_KEYS, BREAK_GLASS_PUBKEY_FILES
                  root access keys: ids or fingerprints already in the team,
                  and/or comma-separated paths of public key files to import.
                  Customers with neither: root gets the deploy key.
  DNS_DO_TOKEN    API token of the team that manages DNS_ZONE, used only for
                  the A record, when the customer's team does not manage the
                  zone. Without it the record is printed for you to add.
  OPENAI_API_KEY, OPENROUTER_API_KEY, TAVILY_API_KEY, BRAVE_SEARCH_API_KEY
                  with --apply-github: set as environment secrets, over
                  stdin, when exported and not set yet.
Secrets are read from the environment only: never an argument, never printed.
EOF
}

# --- Arguments and derived names ---------------------------------------------

ENV_NAME=""
GH_ENV_OVERRIDE=""
APPLY_GITHUB=0
case "${PROVISION_DRY_RUN:-0}" in
0) DRY_RUN=0 ;;
1) DRY_RUN=1 ;;
*) die "PROVISION_DRY_RUN must be 0 or 1" ;;
esac
while (($#)); do
    case "$1" in
    -h | --help)
        usage
        exit 0
        ;;
    --dry-run) DRY_RUN=1 ;;
    --apply-github) APPLY_GITHUB=1 ;;
    --gh-env)
        [[ $# -ge 2 && -n $2 && $2 != -* ]] || die "--gh-env needs a NAME"
        GH_ENV_OVERRIDE="$2"
        shift
        ;;
    --gh-env=*)
        GH_ENV_OVERRIDE="${1#*=}"
        [[ -n $GH_ENV_OVERRIDE ]] || die "--gh-env needs a NAME"
        ;;
    -*)
        usage >&2
        die "unknown option: $1"
        ;;
    *)
        [[ -z $ENV_NAME ]] || die "one environment per run (got '$ENV_NAME' and '$1')"
        ENV_NAME="$1"
        ;;
    esac
    shift
done

IS_CUSTOMER=0
case "$ENV_NAME" in
"")
    usage >&2
    die "missing environment: dev, prod, or a customer slug"
    ;;
dev) GH_ENV=development ;;
prod) GH_ENV=production ;;
# Lookalikes: an operator pasting a GitHub environment (harness-ark
# production-<c>, mine-capstone prod-<c>) or droplet name instead of the
# slug would otherwise get production-production-acme / harness-prod-acme /
# harness-harness-acme, or a second "production" harness
# (harness-production) next to harness-prod that nothing deploys to.
development | development-* | production | production-* | prod-* | harness | harness-*)
    die "'$ENV_NAME' is an environment or droplet name, not a slug: use dev, prod, or the bare customer slug (provision.sh acme)"
    ;;
*)
    # ^[a-z0-9-]+$ without a leading/trailing hyphen: the slug becomes a DNS
    # label (harness-<c>.mine.ai) and DO resource names. 51 = the 64-char
    # cap on DO volume names minus "harness-" and "-data".
    [[ $ENV_NAME =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] \
        || die "invalid customer slug '$ENV_NAME': lowercase a-z, 0-9 and inner hyphens only"
    ((${#ENV_NAME} <= 51)) || die "customer slug '$ENV_NAME' is longer than 51 characters"
    GH_ENV="production-$ENV_NAME"
    IS_CUSTOMER=1
    ;;
esac

if [[ -n $GH_ENV_OVERRIDE ]]; then
    # Same charset as slugs: it lands in API paths and pasteable commands.
    [[ $GH_ENV_OVERRIDE =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] \
        || die "invalid --gh-env '$GH_ENV_OVERRIDE': lowercase a-z, 0-9 and inner hyphens only"
    # The printed setup commands overwrite the environment's SSH key and
    # DEPLOY_HOST: aiming this droplet at development, production or another
    # customer's production-<c> would re-point that environment's deploys.
    # Those names are only ever reachable as the derived name itself.
    if [[ $GH_ENV_OVERRIDE =~ ^(development|production)(-.*)?$ && $GH_ENV_OVERRIDE != "$GH_ENV" ]]; then
        die "--gh-env $GH_ENV_OVERRIDE is reserved: development/production[-*] can only be the derived name ($GH_ENV here)"
    fi
    GH_ENV="$GH_ENV_OVERRIDE"
fi

# Hostnames land in DNS records and pasteable commands: lowercase labels and
# dots only (no quotes, spaces or $), like mine-capstone's render-app-spec.sh.
HOST_RE='^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$'
[[ $DNS_ZONE =~ $HOST_RE ]] || die "invalid DNS_ZONE '$DNS_ZONE': expected a lowercase domain like mine.ai"

DROPLET="harness-$ENV_NAME"
VOLUME="$DROPLET-data"
FIREWALL="$DROPLET-fw"
FQDN="$DROPLET.$DNS_ZONE"
TAG_ENV="$DROPLET"
KEYFILE="$HOME/.ssh/$DROPLET-deploy"
# Customers pair with their own mine-capstone app (GitHub environment
# prod-<c> there). MINEAI_GATEWAY_URL / API_PUBLIC_BASE_URL are the app's
# host ROOT: Ark appends /api/agent-gateway/... itself.
APP_HOST="${APP_HOST:-$ENV_NAME.$DNS_ZONE}"
[[ $APP_HOST =~ $HOST_RE ]] \
    || die "invalid APP_HOST '$APP_HOST': a lowercase hostname without scheme or path (e.g. acme.mine.ai)"
APP_GH_ENV="prod-$ENV_NAME"

((!APPLY_GITHUB || IS_CUSTOMER)) \
    || die "--apply-github is for customer harnesses only (dev and prod are wired by hand, from the printed commands)"

# Network and root access keys. dev and prod live in the main team and keep
# its network and key ids. A customer's team has neither: no explicit network
# means the region's default one, and root access comes from keys named
# explicitly, from public key files, or (with neither) from the deploy key.
if ((!IS_CUSTOMER)); then
    DO_VPC_UUID="${DO_VPC_UUID:-$MAIN_TEAM_VPC_UUID}"
    BREAK_GLASS_KEYS="${BREAK_GLASS_KEYS:-$MAIN_TEAM_BREAK_GLASS_KEYS}"
fi
[[ -z $DO_VPC_UUID || $DO_VPC_UUID =~ ^[0-9a-f-]{36}$ ]] \
    || die "invalid DO_VPC_UUID: expected a network id like 1f34ca52-40ac-48e2-9daf-0870e0599847"
# Key ids (digits) or MD5 fingerprints (aa:bb:...), comma-separated.
[[ -z $BREAK_GLASS_KEYS || $BREAK_GLASS_KEYS =~ ^[0-9a-f:]+(,[0-9a-f:]+)*$ ]] \
    || die "invalid BREAK_GLASS_KEYS: comma-separated SSH key ids or fingerprints"
# A team name is free text chosen in the control panel; it is only ever
# compared and printed, but keep control characters out of the terminal.
[[ $DO_TEAM != *[[:cntrl:]]* ]] || die "invalid DO_TEAM: control characters"
PUBKEY_FILES=()
if [[ -n $BREAK_GLASS_PUBKEY_FILES ]]; then
    IFS=, read -r -a PUBKEY_FILES <<<"$BREAK_GLASS_PUBKEY_FILES"
    for f in "${PUBKEY_FILES[@]}"; do
        [[ $f == *.pub && -f $f && -r $f ]] \
            || die "BREAK_GLASS_PUBKEY_FILES: '$f' is not a readable .pub file (public keys only, never a private key)"
        [[ $(basename "$f" .pub) =~ ^[A-Za-z0-9._-]+$ ]] \
            || die "BREAK_GLASS_PUBKEY_FILES: '$f': the file name becomes the key's name, letters, digits, dot, dash and underscore only"
    done
fi

if [[ -n $DO_TOKEN_VALUE ]]; then
    LOGIN_DESC="the token in DO_TOKEN (saved doctl logins are not used)"
    if [[ -n $DO_TEAM ]]; then
        TEAM_DESC="must be \"$DO_TEAM\" (DO_TEAM), checked before anything is created"
    else
        TEAM_DESC="shown before anything is created; you type yes to continue"
    fi
else
    LOGIN_DESC="the saved doctl login"
    if [[ -n $DO_TEAM ]]; then
        TEAM_DESC="must be \"$DO_TEAM\" (DO_TEAM), checked before anything is created"
    else
        TEAM_DESC="not checked (set DO_TOKEN and DO_TEAM for a customer's own team)"
    fi
fi
if [[ -n $DO_VPC_UUID ]]; then
    NETWORK_DESC="$DO_VPC_UUID"
else
    NETWORK_DESC="the region's default network (no --vpc-uuid)"
fi
if [[ -n $BREAK_GLASS_KEYS || ${#PUBKEY_FILES[@]} -gt 0 ]]; then
    ROOT_DESC="${BREAK_GLASS_KEYS:+keys $BREAK_GLASS_KEYS}"
    if ((${#PUBKEY_FILES[@]})); then
        ROOT_DESC="${ROOT_DESC:+$ROOT_DESC + }${#PUBKEY_FILES[@]} public key file(s), imported when missing"
    fi
else
    ROOT_DESC="the deploy key (no break-glass key configured)"
fi
if [[ -n $DNS_TOKEN_VALUE ]]; then
    DNS_DESC="written by this run: with DNS_DO_TOKEN when this team does not manage $DNS_ZONE"
else
    DNS_DESC="written by this run when this team manages $DNS_ZONE; otherwise printed for you to add"
fi
if ((APPLY_GITHUB)); then
    GITHUB_DESC="set by this run, each value only when missing (--apply-github)"
else
    GITHUB_DESC="printed as commands for you to run"
fi

cat <<EOF
provision.sh: environment '$ENV_NAME'
  GitHub environment  $GH_ENV (mine-ai2/harness-ark)
  droplet             $DROPLET ($DROPLET_SIZE, $DROPLET_IMAGE, $DO_REGION)
  volume              $VOLUME ($VOLUME_SIZE)
  firewall            $FIREWALL (inbound tcp 22 + 443)
  tag                 $TAG_ENV (+ shared label harness)
  DNS                 $FQDN (A record in $DNS_ZONE, TTL $DNS_TTL)
  deploy keypair      $KEYFILE
EOF
if ((IS_CUSTOMER)); then
    cat <<EOF
  paired app          https://$APP_HOST (mine-capstone environment $APP_GH_ENV)
  DigitalOcean login  $LOGIN_DESC
  team                $TEAM_DESC
  network             $NETWORK_DESC
  root access         $ROOT_DESC
  DNS record          $DNS_DESC
  GitHub values       $GITHUB_DESC
EOF
fi

# --- doctl, isolated ----------------------------------------------------------

# Called inside a subshell, just before exec: drop every exported variable
# except the few any command-line tool needs.
bare_env() {
    local v
    for v in $(compgen -e); do
        case $v in
        PATH | HOME | LANG | LC_ALL | LC_CTYPE | TMPDIR | TERM | SSL_CERT_FILE | SSL_CERT_DIR | HTTPS_PROXY | https_proxy | NO_PROXY | no_proxy) ;;
        *) unset "$v" 2>/dev/null || true ;;
        esac
    done
}

# doctl with ONLY the given token. The private empty config and the default
# context are what make doctl honour the token: when a saved doctl config
# selects a named context, doctl uses THAT context's token and silently
# ignores both --access-token and DIGITALOCEAN_ACCESS_TOKEN (checked with
# doctl 1.186.0). --trace=false keeps response bodies off stderr. The token
# travels in the environment of this one process, never in its arguments.
doctl_with() {
    local token="$1"
    shift
    (
        bare_env
        export DIGITALOCEAN_ACCESS_TOKEN="$token"
        exec doctl --config /dev/null --context default --trace=false "$@"
    )
}

# Every DigitalOcean call of this run: the DO_TOKEN team when a token was
# given, otherwise the operator's saved doctl login (dev and prod).
dctl() {
    if [[ -n $DO_TOKEN_VALUE ]]; then
        doctl_with "$DO_TOKEN_VALUE" "$@"
    else
        doctl "$@"
    fi
}

# DNS calls only: the team that manages the zone, when that is another team.
DNS_MODE=account # account | other-token | manual
dns_dctl() {
    if [[ $DNS_MODE == other-token ]]; then
        doctl_with "$DNS_TOKEN_VALUE" "$@"
    else
        dctl "$@"
    fi
}

# Everything after provisioning: GitHub environment wiring, the
# operator-supplied secrets, and (customers) the app-side pairing. Reads the
# globals above plus IP and KNOWN_HOSTS. Prints names and commands only;
# never a secret value.
print_setup() {
    local ENV_BODY
    if [[ $ENV_NAME == dev ]]; then
        ENV_BODY='{"deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}'
    else
        # Production-class: every leg of the talos-deploy matrix waits for its
        # own environment's required reviewer.
        ENV_BODY='{"reviewers": [{"type": "User", "id": <reviewer-user-id>}],
 "deployment_branch_policy": {"protected_branches": false, "custom_branch_policies": true}}'
    fi

    cat <<EOF

Configure GitHub environment $GH_ENV (protection rules first):

EOF
    if [[ $ENV_NAME != dev ]]; then
        echo "  # <reviewer-user-id> below: gh api users/<login> --jq .id"
    fi
    cat <<EOF
  # Skip the PUT when $GH_ENV already exists: a re-run would replace its
  # protection rules (reviewer list). Check: gh api repos/mine-ai2/harness-ark/environments/$GH_ENV --jq '[.protection_rules[].type]'
  gh api -X PUT repos/mine-ai2/harness-ark/environments/$GH_ENV --input - <<'JSON'
$ENV_BODY
JSON
  gh api -X POST repos/mine-ai2/harness-ark/environments/$GH_ENV/deployment-branch-policies -f name=main -f type=branch
  gh secret set SSH_PRIVATE_KEY   --repo mine-ai2/harness-ark --env $GH_ENV < $KEYFILE
  gh variable set DEPLOY_HOST     --repo mine-ai2/harness-ark --env $GH_ENV --body "$IP"
  gh variable set DEPLOY_USER     --repo mine-ai2/harness-ark --env $GH_ENV --body "deploy"
  gh variable set DEPLOY_DOMAIN   --repo mine-ai2/harness-ark --env $GH_ENV --body "$FQDN"
  gh variable set SSH_KNOWN_HOSTS --repo mine-ai2/harness-ark --env $GH_ENV --body "\$(cat <<'KNOWN'
$KNOWN_HOSTS
KNOWN
)"

Still needed from the operator (values are never printed here; gh prompts):
  gh secret set OPENAI_API_KEY        --repo mine-ai2/harness-ark --env $GH_ENV
  gh secret set OPENROUTER_API_KEY    --repo mine-ai2/harness-ark --env $GH_ENV   # required by render-config.sh
  gh secret set TAVILY_API_KEY        --repo mine-ai2/harness-ark --env $GH_ENV   # optional: web search (or BRAVE_SEARCH_API_KEY)
EOF
    if ((IS_CUSTOMER)); then
        cat <<EOF
  ARK_AUTH_SECRET, MINEAI_GATEWAY_SECRET, MINEAI_GATEWAY_URL: the pairing block below

Pair with the mine-capstone app. PRECONDITION: the mine-capstone GitHub
environment $APP_GH_ENV exists (create it first, with its required reviewer
and deployment branches, per the mine-capstone new-customer runbook). The
block checks both environments before generating anything, so it never sets
one side only; on any failure re-run the WHOLE block (it regenerates and
overwrites both sides). Values go over stdin, never argv:

  if gh api repos/mine-ai2/mine-capstone/environments/$APP_GH_ENV --silent &&
     gh api repos/mine-ai2/harness-ark/environments/$GH_ENV --silent; then
    ARK=\$(openssl rand -hex 32); GW=\$(openssl rand -hex 32)
    printf '%s' "\$ARK" | gh secret set HARNESS_ARK_SECRET     --repo mine-ai2/mine-capstone --env $APP_GH_ENV &&
    printf '%s' "\$ARK" | gh secret set ARK_AUTH_SECRET        --repo mine-ai2/harness-ark   --env $GH_ENV &&
    printf '%s' "\$GW"  | gh secret set HARNESS_GATEWAY_SECRET --repo mine-ai2/mine-capstone --env $APP_GH_ENV &&
    printf '%s' "\$GW"  | gh secret set MINEAI_GATEWAY_SECRET  --repo mine-ai2/harness-ark   --env $GH_ENV &&
    gh secret set MINEAI_GATEWAY_URL --repo mine-ai2/harness-ark --env $GH_ENV --body "https://$APP_HOST" &&
    echo "paired: harness-ark $GH_ENV <-> mine-capstone $APP_GH_ENV" ||
    echo "PAIRING INCOMPLETE: re-run this whole block" >&2
    unset ARK GW
  else
    echo "nothing set: create mine-capstone env $APP_GH_ENV and harness-ark env $GH_ENV first" >&2
  fi

  App side, not secret (mine-capstone .do/customers/$ENV_NAME.vars):
    HARNESS_ARK_URL="https://$FQDN"
  The app's spec template derives API_PUBLIC_BASE_URL=https://$APP_HOST (host
  root, no /api); it must equal MINEAI_GATEWAY_URL above.

Then add $GH_ENV to the deploy-prod matrix in
.github/workflows/talos-deploy.yml (deploy/scripts/add-deploy-env.sh $ENV_NAME
makes the edit; PR to main). Once merged, every
talos-deploy run has a $GH_ENV leg that waits for its reviewer. Smoke:
  ARK_AUTH_SECRET=... deploy/scripts/smoke.sh $FQDN
EOF
    else
        cat <<EOF
  gh secret set ARK_AUTH_SECRET       --repo mine-ai2/harness-ark --env $GH_ENV   # openssl rand -hex 32, unique per env; = the app's HARNESS_ARK_SECRET
  gh secret set MINEAI_GATEWAY_URL    --repo mine-ai2/harness-ark --env $GH_ENV   # the app's host root https://<host> (no /api) = its API_PUBLIC_BASE_URL
  gh secret set MINEAI_GATEWAY_SECRET --repo mine-ai2/harness-ark --env $GH_ENV   # = the app's HARNESS_GATEWAY_SECRET

Then deploy (push to main or workflow_dispatch talos-deploy) and smoke:
  ARK_AUTH_SECRET=... deploy/scripts/smoke.sh $FQDN
EOF
    fi
}

# --- --apply-github ------------------------------------------------------------

# The model keys this run was handed, by GitHub secret name.
operator_key() {
    case "$1" in
    OPENAI_API_KEY) printf '%s' "$OPENAI_KEY_VALUE" ;;
    OPENROUTER_API_KEY) printf '%s' "$OPENROUTER_KEY_VALUE" ;;
    TAVILY_API_KEY) printf '%s' "$TAVILY_KEY_VALUE" ;;
    BRAVE_SEARCH_API_KEY) printf '%s' "$BRAVE_KEY_VALUE" ;;
    esac
}
OPERATOR_KEYS=(OPENAI_API_KEY OPENROUTER_API_KEY TAVILY_API_KEY BRAVE_SEARCH_API_KEY)

# note_still_needed <key> <a web-search key is there: 0|1>: remember the
# command for a model key this run was not given. Web search needs only one
# of its two keys, so it is offered (once) only when neither is there.
STILL_NEEDED=()
note_still_needed() {
    case "$1" in
    OPENAI_API_KEY) STILL_NEEDED+=("gh secret set $1 --repo $HARNESS_REPO --env $GH_ENV") ;;
    OPENROUTER_API_KEY) STILL_NEEDED+=("gh secret set $1 --repo $HARNESS_REPO --env $GH_ENV   # required by render-config.sh") ;;
    TAVILY_API_KEY)
        if [[ $2 == 0 ]]; then
            STILL_NEEDED+=("gh secret set $1 --repo $HARNESS_REPO --env $GH_ENV   # optional: web search (or BRAVE_SEARCH_API_KEY)")
        fi
        ;;
    esac
}

# What stays with the operator after --apply-github, and where the A record
# goes when this run could not write it. Reads IP, FQDN and STILL_NEEDED.
print_remaining() {
    local line
    echo
    echo "Still yours for $GH_ENV:"
    if ((${#STILL_NEEDED[@]})); then
        echo "  Model keys (values are never printed here; gh prompts):"
        for line in "${STILL_NEEDED[@]}"; do
            echo "    $line"
        done
    fi
    cat <<EOF
  Pairing (ARK_AUTH_SECRET, MINEAI_GATEWAY_SECRET, MINEAI_GATEWAY_URL here;
  HARNESS_ARK_SECRET, HARNESS_GATEWAY_SECRET on the app): NOT set by this
  run. mine-capstone's scripts/provision-customer.sh sets all five on both
  sides. Without it, run this script again without --apply-github: it prints
  the pairing block.
  App side, not secret (mine-capstone .do/customers/$ENV_NAME.vars):
    HARNESS_ARK_URL="https://$FQDN"
  Deploy list: deploy/scripts/add-deploy-env.sh $ENV_NAME, then a PR to main.
  Once merged, every talos-deploy run has a $GH_ENV leg that waits for its
  reviewer. Smoke:
    ARK_AUTH_SECRET=... deploy/scripts/smoke.sh $FQDN
EOF
}

# The one line an operator needs when this run could not write the A record.
print_manual_dns() {
    cat <<EOF

DNS: add this record in the zone $DNS_ZONE (it is not managed by this team):
  name $DROPLET   type A   value $IP   TTL $DNS_TTL
Caddy cannot get the certificate for $FQDN until the record resolves, and a
deploy's last step (the smoke test against that name) fails until then: add
the record before the first deploy.
EOF
}

if ((DRY_RUN)); then
    IP="<droplet-ip>"
    KNOWN_HOSTS="<ssh-keyscan -t ed25519 lines, captured after first boot>"
    if ((APPLY_GITHUB)); then
        have=()
        search=0
        [[ -z $TAVILY_KEY_VALUE$BRAVE_KEY_VALUE ]] || search=1
        for k in "${OPERATOR_KEYS[@]}"; do
            if [[ -n $(operator_key "$k") ]]; then
                have+=("$k")
            else
                note_still_needed "$k" "$search"
            fi
        done
        cat <<EOF

--apply-github: this run would first check that $GH_ENV exists in
$HARNESS_REPO, admits only the branch main and has a required reviewer, and
set nothing otherwise. Then, each only when it is not set yet:
  secret    SSH_PRIVATE_KEY   (from $KEYFILE, over stdin)
  variable  DEPLOY_HOST       (the droplet's IP)
  variable  DEPLOY_USER       (deploy)
  variable  DEPLOY_DOMAIN     ($FQDN)
  variable  SSH_KNOWN_HOSTS   (the droplet's host key, by IP and by name)
  secrets   ${have[*]:-(no model key is exported: none)}   (from the environment, over stdin)
A variable that is set to a different value is reported, never changed.
EOF
        print_remaining
    else
        print_setup
    fi
    note "dry run: nothing created, no doctl or gh call made"
    exit 0
fi

# --- Preflight ---------------------------------------------------------------

for cmd in doctl ssh-keygen ssh-keyscan envsubst; do
    command -v "$cmd" >/dev/null 2>&1 || die "$cmd not found"
done
if ((APPLY_GITHUB)); then
    command -v gh >/dev/null 2>&1 || die "gh not found (needed by --apply-github)"
fi

# Which team is this? A token for the wrong team would build one customer's
# harness inside another customer's account, so with a token (or a DO_TEAM to
# hold the saved login to) the team is read and checked before the first
# create. The saved login without DO_TEAM is the dev/prod path, as before.
if [[ -n $DO_TOKEN_VALUE || -n $DO_TEAM ]]; then
    TEAM="$(dctl account get --format Team --no-header 2>/dev/null)" \
        || die "doctl could not read the account: is this a valid DigitalOcean API token?"
    TEAM="${TEAM%"${TEAM##*[![:space:]]}"}"
    [[ -n $TEAM ]] || die "doctl did not report a team for this login"
    note "DigitalOcean team behind this login: $TEAM"
    if [[ -n $DO_TEAM ]]; then
        [[ $TEAM == "$DO_TEAM" ]] \
            || die "this login belongs to team '$TEAM' but DO_TEAM says '$DO_TEAM'. Nothing was created"
    elif [[ -t 0 ]]; then
        printf 'Create %s in this team? Type yes to continue: ' "$DROPLET"
        IFS= read -r answer || answer=""
        [[ $answer == yes ]] || die "not confirmed. Nothing was created"
    else
        die "DO_TOKEN is set without DO_TEAM and there is no terminal to confirm the team on: set DO_TEAM to the team's exact name. Nothing was created"
    fi
else
    doctl account get >/dev/null 2>&1 || die "doctl is not authenticated (doctl auth init)"
fi

# Where the A record goes. dev and prod need the zone in their own account,
# as before. A customer's team usually does not manage it: the record is then
# written with DNS_DO_TOKEN (the team that does), or left to the operator.
if ! dctl compute domain get "$DNS_ZONE" >/dev/null 2>&1; then
    if ((!IS_CUSTOMER)); then
        die "DNS zone $DNS_ZONE is not managed in this DO account"
    elif [[ -n $DNS_TOKEN_VALUE ]]; then
        doctl_with "$DNS_TOKEN_VALUE" compute domain get "$DNS_ZONE" >/dev/null 2>&1 \
            || die "DNS zone $DNS_ZONE is managed neither by this team nor by the team behind DNS_DO_TOKEN. Nothing was created"
        DNS_MODE=other-token
        note "DNS zone $DNS_ZONE is not managed by this team: the A record will be written with DNS_DO_TOKEN"
    else
        DNS_MODE=manual
        note "DNS zone $DNS_ZONE is not managed by this team: the A record is yours to add (printed at the end)"
    fi
fi

# With --apply-github, find out NOW whether the environment is fit to hold
# secrets, before anything billable exists.
if ((APPLY_GITHUB)); then
    problem="$(gh_env_problem "$HARNESS_REPO" "$GH_ENV")" \
        || die "--apply-github: $problem. Nothing was created or set. mine-capstone's scripts/provision-customer.sh creates and protects it; or run without --apply-github and use the protection commands this script prints"
fi

# --- Tags --------------------------------------------------------------------

for tag in harness "$TAG_ENV"; do
    dctl compute tag get "$tag" >/dev/null 2>&1 \
        || dctl compute tag create "$tag" >/dev/null
done

# --- Firewall (before the droplet, so it is covered from first boot) ---------

# 22: key-only SSH for deploys — GitHub-hosted runners have no stable
# egress CIDRs, so the port stays open to the world and sshd hardening is
# the control. 443: Caddy (TLS + ACME TLS-ALPN-01). Port 80 deliberately
# closed. Applied by tag so a rebuilt droplet is covered automatically.
if ! dctl compute firewall list --format Name --no-header | grep -qx "$FIREWALL"; then
    dctl compute firewall create \
        --name "$FIREWALL" \
        --tag-names "$TAG_ENV" \
        --inbound-rules "protocol:tcp,ports:22,address:0.0.0.0/0,address:::/0 protocol:tcp,ports:443,address:0.0.0.0/0,address:::/0" \
        --outbound-rules "protocol:icmp,address:0.0.0.0/0,address:::/0 protocol:tcp,ports:all,address:0.0.0.0/0,address:::/0 protocol:udp,ports:all,address:0.0.0.0/0,address:::/0" \
        >/dev/null
    note "created firewall $FIREWALL (inbound 22, 443)"
else
    note "firewall $FIREWALL exists — keeping"
fi

# --- Deploy SSH keypair ------------------------------------------------------

# No passphrase: the private half becomes the GH environment secret
# SSH_PRIVATE_KEY, consumed non-interactively by CI.
if [[ ! -f $KEYFILE ]]; then
    # A fresh operator machine (a Codespace, for one) has no ~/.ssh yet.
    keydir="$(dirname "$KEYFILE")"
    if [[ ! -d $keydir ]]; then
        mkdir -p "$keydir"
        chmod 700 "$keydir"
    fi
    ssh-keygen -t ed25519 -N '' -C "$DROPLET-deploy" -f "$KEYFILE" >/dev/null
    note "generated deploy keypair $KEYFILE"
else
    note "deploy keypair $KEYFILE exists — reusing"
fi
DEPLOY_PUBKEY="$(cat "$KEYFILE.pub")"

# --- Volume ------------------------------------------------------------------

# No --fs-type on purpose: cloud-init's format-if-blank guard is the single
# formatting authority, which is what makes rebuilding a droplet against an
# existing data volume safe.
VOLUME_ID="$(dctl compute volume list --format ID,Name,Region --no-header \
    | awk -v n="$VOLUME" '$2 == n {print $1; r=$3} END {if (r && r != "'"$DO_REGION"'") exit 1}')" \
    || die "volume $VOLUME exists in the wrong region"
if [[ -z $VOLUME_ID ]]; then
    VOLUME_ID="$(dctl compute volume create "$VOLUME" \
        --region "$DO_REGION" --size "$VOLUME_SIZE" \
        --tag "$TAG_ENV" --format ID --no-header)"
    note "created volume $VOLUME ($VOLUME_SIZE)"
else
    note "volume $VOLUME exists — keeping (data preserved)"
fi

# --- Droplet -----------------------------------------------------------------

# The MD5 fingerprint of a public key file, the form DigitalOcean lists keys by.
pubkey_fingerprint() {
    local fp
    fp="$(ssh-keygen -l -E md5 -f "$1" 2>/dev/null | awk '{print $2}')" || fp=""
    fp="${fp#MD5:}"
    [[ $fp =~ ^([0-9a-f]{2}:){15}[0-9a-f]{2}$ ]] \
        || die "$1 is not an SSH public key (ssh-keygen could not fingerprint it)"
    printf '%s' "$fp"
}

# ensure_team_key <fingerprint> <name> <public key file>: import the key into
# the team unless a key with that fingerprint is already there.
ensure_team_key() {
    local known
    known="$(dctl compute ssh-key list --format FingerPrint --no-header)" \
        || die "could not list the team's SSH keys"
    if grep -qxF -- "$1" <<<"$known"; then
        note "SSH key $2 is already in the team: keeping"
    else
        dctl compute ssh-key import "$2" --public-key-file "$3" >/dev/null \
            || die "could not import the public key $3 into the team"
        note "imported public key $2 into the team"
    fi
}

EXISTING_IP="$(dctl compute droplet list --format Name,PublicIPv4 --no-header \
    | awk -v n="$DROPLET" '$1 == n {print $2}')"
if [[ -z $EXISTING_IP ]]; then
    # Root access keys, resolved only when a droplet is really created.
    # DigitalOcean installs them for root; cloud-init keeps password login off.
    ROOT_KEYS="$BREAK_GLASS_KEYS"
    if ((${#PUBKEY_FILES[@]})); then
        for f in "${PUBKEY_FILES[@]}"; do
            fp="$(pubkey_fingerprint "$f")"
            ensure_team_key "$fp" "break-glass-$(basename "$f" .pub)" "$f"
            ROOT_KEYS="${ROOT_KEYS:+$ROOT_KEYS,}$fp"
        done
    fi
    if [[ -z $ROOT_KEYS ]]; then
        # Customers only (dev and prod always have the main team's key ids).
        # A droplet created with NO key gets a root password that DigitalOcean
        # emails to the account; giving root the deploy key avoids that. The
        # deploy key already has passwordless sudo through the deploy user, so
        # this adds no privilege.
        fp="$(pubkey_fingerprint "$KEYFILE.pub")"
        ensure_team_key "$fp" "$DROPLET-deploy" "$KEYFILE.pub"
        ROOT_KEYS="$fp"
        note "no break-glass key configured: root gets the deploy key (no root password is generated)"
    fi
    VPC_ARGS=()
    if [[ -n $DO_VPC_UUID ]]; then
        VPC_ARGS=(--vpc-uuid "$DO_VPC_UUID")
    fi
    userdata="$(mktemp)"
    trap 'rm -f "$userdata"' EXIT
    DOMAIN="$FQDN" VOLUME_NAME="$VOLUME" DEPLOY_PUBKEY="$DEPLOY_PUBKEY" \
        "$SCRIPT_DIR/render-user-data.sh" > "$userdata"
    note "creating droplet $DROPLET ($DROPLET_SIZE, $DROPLET_IMAGE, $DO_REGION)..."
    dctl compute droplet create "$DROPLET" \
        --region "$DO_REGION" \
        --size "$DROPLET_SIZE" \
        --image "$DROPLET_IMAGE" \
        ${VPC_ARGS[@]+"${VPC_ARGS[@]}"} \
        --ssh-keys "$ROOT_KEYS" \
        --volumes "$VOLUME_ID" \
        --tag-names "harness,$TAG_ENV" \
        --user-data-file "$userdata" \
        --wait >/dev/null
    IP="$(dctl compute droplet get "$DROPLET" --format PublicIPv4 --no-header)"
    note "droplet $DROPLET created at $IP"
else
    IP="$EXISTING_IP"
    note "droplet $DROPLET exists at $IP — skipping create (cloud-init only runs on first boot)"
fi
[[ -n $IP ]] || die "could not determine droplet IP"

# --- DNS ---------------------------------------------------------------------

if [[ $DNS_MODE == manual ]]; then
    note "DNS A record $FQDN -> $IP NOT written: this team does not manage $DNS_ZONE (the record to add is printed at the end)"
else
    RECORD_LINE="$(dns_dctl compute domain records list "$DNS_ZONE" \
        --format ID,Type,Name,Data --no-header \
        | awk -v n="$DROPLET" '$2 == "A" && $3 == n {print $1, $4}')"
    if [[ -z $RECORD_LINE ]]; then
        dns_dctl compute domain records create "$DNS_ZONE" \
            --record-type A --record-name "$DROPLET" \
            --record-data "$IP" --record-ttl "$DNS_TTL" >/dev/null
        note "created DNS A record $FQDN -> $IP"
    elif [[ "${RECORD_LINE#* }" != "$IP" ]]; then
        dns_dctl compute domain records update "$DNS_ZONE" \
            --record-id "${RECORD_LINE%% *}" --record-data "$IP" >/dev/null
        note "updated DNS A record $FQDN -> $IP (was ${RECORD_LINE#* })"
    else
        note "DNS A record $FQDN -> $IP already correct"
    fi
fi

# --- Host key scan (droplet active != sshd ready: retry) ---------------------

# ssh-keyscan may emit its "# host:port banner" comment on stdout (macOS
# does) — take the first real key line, never the comment.
HOSTKEY=""
for _ in $(seq 1 36); do
    HOSTKEY="$(ssh-keyscan -t ed25519 -T 5 "$IP" 2>/dev/null \
        | awk '!/^#/ && $2 == "ssh-ed25519" {print; exit}')" || true
    [[ -n $HOSTKEY ]] && break
    sleep 5
done
[[ -n $HOSTKEY ]] || die "ssh-keyscan never succeeded against $IP"
# Two known_hosts lines: the IP (what CI connects to) and the FQDN.
KNOWN_HOSTS="$HOSTKEY
$FQDN ${HOSTKEY#* }"

# --- Verify first-boot convergence ------------------------------------------

note "verifying first-boot configuration (cloud-init, mount, caddy)..."
knownfile="$(mktemp)"
trap 'rm -f "${userdata:-}" "$knownfile"' EXIT
printf '%s\n' "$KNOWN_HOSTS" > "$knownfile"
ssh -i "$KEYFILE" \
    -o UserKnownHostsFile="$knownfile" \
    -o StrictHostKeyChecking=yes \
    -o ConnectTimeout=10 \
    "deploy@$IP" \
    'sudo cloud-init status --wait >/dev/null && mountpoint -q /mnt/harness-data && systemctl is-active --quiet caddy' \
    || die "first-boot verification failed — inspect: ssh -i $KEYFILE deploy@$IP 'sudo cloud-init status --long; sudo journalctl -u caddy -n 50'"
note "verified: cloud-init done, /mnt/harness-data mounted, caddy active"

# --- Emit GitHub environment setup -------------------------------------------

echo
note "$DROPLET is ready."
if ((!APPLY_GITHUB)); then
    print_setup
    if [[ $DNS_MODE == manual ]]; then
        print_manual_dns
    fi
    exit 0
fi

# --- Apply the GitHub environment values (--apply-github) ----------------------

# Checked once more: minutes have passed since preflight, and nothing is set
# in an environment that is missing or open to other branches.
problem="$(gh_env_problem "$HARNESS_REPO" "$GH_ENV")" \
    || die "--apply-github: $problem. The droplet is ready but NOTHING was set in GitHub"
ENV_API="repos/$HARNESS_REPO/environments/$GH_ENV"
SECRET_NAMES="$(gh api "$ENV_API/secrets" --paginate --jq '.secrets[].name')" \
    || die "could not list the secrets of $GH_ENV: nothing was set. In a Codespace, sign in with 'gh auth login' and run with 'env -u GITHUB_TOKEN' in front"
VARIABLE_NAMES="$(gh api "$ENV_API/variables" --paginate --jq '.variables[].name')" \
    || die "could not list the variables of $GH_ENV: nothing was set"
has_name() { grep -qxF -- "$2" <<<"$1"; }

echo
note "GitHub environment $GH_ENV ($HARNESS_REPO): each value is set only when missing"

# The deploy key: the private half goes from the key file to gh's stdin.
if has_name "$SECRET_NAMES" SSH_PRIVATE_KEY; then
    note "secret SSH_PRIVATE_KEY is already set: kept. If this droplet was rebuilt with a new key file, update it: gh secret set SSH_PRIVATE_KEY --repo $HARNESS_REPO --env $GH_ENV < $KEYFILE"
else
    gh secret set SSH_PRIVATE_KEY --repo "$HARNESS_REPO" --env "$GH_ENV" <"$KEYFILE" >/dev/null \
        || die "could not set SSH_PRIVATE_KEY in $GH_ENV"
    note "set secret SSH_PRIVATE_KEY (from $KEYFILE)"
fi

# set_variable <name> <value>: variables are not secret and can be read back,
# so an existing one is compared. A different value is reported, not changed:
# it usually means the droplet was rebuilt, and the operator decides.
VARIABLE_MISMATCH=0
set_variable() {
    local name="$1" value="$2" current
    if has_name "$VARIABLE_NAMES" "$name"; then
        current="$(gh api "$ENV_API/variables/$name" --jq .value)" \
            || die "could not read the variable $name of $GH_ENV"
        if [[ $current == "$value" ]]; then
            note "variable $name is already set to this value: kept"
        else
            VARIABLE_MISMATCH=1
            note "WARNING: variable $name is already set to a DIFFERENT value: NOT changed (a rebuilt droplet?). Deploys keep using the old value until you update it"
        fi
    else
        printf '%s' "$value" | gh variable set "$name" --repo "$HARNESS_REPO" --env "$GH_ENV" >/dev/null \
            || die "could not set the variable $name in $GH_ENV"
        note "set variable $name"
    fi
}
set_variable DEPLOY_HOST "$IP"
set_variable DEPLOY_USER "deploy"
set_variable DEPLOY_DOMAIN "$FQDN"
set_variable SSH_KNOWN_HOSTS "$KNOWN_HOSTS"

# Model keys: from this run's environment when exported, over stdin.
search=0
if has_name "$SECRET_NAMES" TAVILY_API_KEY || has_name "$SECRET_NAMES" BRAVE_SEARCH_API_KEY \
    || [[ -n $TAVILY_KEY_VALUE$BRAVE_KEY_VALUE ]]; then
    search=1
fi
for k in "${OPERATOR_KEYS[@]}"; do
    if has_name "$SECRET_NAMES" "$k"; then
        note "secret $k is already set: kept"
    elif [[ -n $(operator_key "$k") ]]; then
        operator_key "$k" | gh secret set "$k" --repo "$HARNESS_REPO" --env "$GH_ENV" >/dev/null \
            || die "could not set $k in $GH_ENV"
        note "set secret $k (from the environment)"
    else
        note_still_needed "$k" "$search"
    fi
done

if ((VARIABLE_MISMATCH)); then
    cat <<EOF

To point $GH_ENV at THIS droplet, update the variables that differ:
  gh variable set DEPLOY_HOST     --repo $HARNESS_REPO --env $GH_ENV --body "$IP"
  gh variable set DEPLOY_DOMAIN   --repo $HARNESS_REPO --env $GH_ENV --body "$FQDN"
  gh variable set SSH_KNOWN_HOSTS --repo $HARNESS_REPO --env $GH_ENV --body "\$(cat <<'KNOWN'
$KNOWN_HOSTS
KNOWN
)"
EOF
fi
print_remaining
if [[ $DNS_MODE == manual ]]; then
    print_manual_dns
fi
