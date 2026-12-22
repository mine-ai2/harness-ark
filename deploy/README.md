# MineAI Harness Deployment

Production scaffold for the MineAI (mine-ai2) deployment of Ark. This is an
opinionated instantiation of the upstream guide's systemd option
([docs/deploy.md](../docs/deploy.md), "Option A") with a dedicated service
user instead of root.

Everything MineAI-specific lives in this directory (plus the `talos-*`
workflows under `.github/workflows/`) so that syncing the fork with upstream
(`druths/ark`) never conflicts.

## Layout contract

| Path | Role | Ownership | Lifecycle |
|---|---|---|---|
| `/opt/harness-ark` | Code + `.venv` | root | **Replaced wholesale on every deploy.** Never store state here. |
| `/mnt/harness-data` | `ARK_HOME` — all state | `ark:ark` | Persistent attached volume. Survives deploys and VM rebuilds. |

Inside `/mnt/harness-data`:

- `config.json` — rendered from [config/config.json.tmpl](config/config.json.tmpl), mode 0600
- `ark.db` (+ `-wal`, `-shm`) — sessions, messages, heartbeats, crons
- `agents/<name>/` — `session_context.md`, `heartbeat_prompt.md`, `workspace/`
  (including `workspace/uploads/`), `skills/`
- `skills/` — global skills
- `projects/` — shared project working directories

### Why the service can never silently run against the root disk

Three independent layers:

1. `RequiresMountsFor=/mnt/harness-data` in the unit — systemd fails the
   start if the volume's mount unit isn't active.
2. `AssertPathIsMountPoint=/mnt/harness-data` — fails the start loudly even
   if no mount unit exists and the path is a plain directory.
3. `python -m ark serve` exits nonzero when `$ARK_HOME/config.json` is
   missing, so an empty mountpoint directory can't bootstrap.

**Provisioning contract**: the volume must have an `/etc/fstab` entry (with
`nofail` so boot doesn't hang if the volume is detached) or an explicit
`.mount` unit. `RequiresMountsFor` needs that mount unit to exist; a raw
`mount` command at provision time is not enough across reboots.

## Provisioning (DigitalOcean)

Scripted-manual v1 (no Terraform precedent in this org):
[scripts/provision.sh](scripts/provision.sh) drives `doctl`, cloud-init does
first-boot configuration, and this section is the runbook. Script placement
rule: flat `deploy/*.sh` scripts run **on the VM**; `deploy/scripts/*.sh`
run **from outside it** (operator laptop or CI runner).

### What one environment is

The argument to `provision.sh` names the environment. No two environments
share **anything**:

| Argument | GitHub environment | Droplet / FQDN | Deployed by `talos-deploy` |
|---|---|---|---|
| `dev` | `development` | `harness-dev` / `harness-dev.mine.ai` | `deploy-dev`, on every push to `main` |
| `prod` | `production` | `harness-prod` / `harness-prod.mine.ai` | `deploy-prod` matrix leg `production`, required reviewer |
| `<c>`, a customer slug (e.g. `acme`) | `production-<c>` | `harness-<c>` / `harness-<c>.mine.ai` | `deploy-prod` matrix leg `production-<c>`, its own required reviewer |

Each customer gets its own production harness, paired with that customer's
mine-capstone app: Ark session/project ids stored in the app's database only
mean something on the harness that created them, so a harness is never
re-pointed at another app. A customer's harness is created **in that
customer's own DigitalOcean team**, next to its app, with that team's API
token; see [A customer harness in the customer's team](#a-customer-harness-in-the-customers-team).
`dev` and `prod` live in the main team.

Resources per environment:

| Resource | Name (dev shown) | Notes |
|---|---|---|
| Droplet | `harness-dev` | `s-2vcpu-4gb`, `ubuntu-24-04-x64`, region `nyc3`, VPC `mineai-internal` (a customer's: its team's default network) |
| Volume | `harness-dev-data` | 10 GiB block storage, ext4, mounted `/mnt/harness-data` |
| Firewall | `harness-dev-fw` | inbound tcp 22 + 443 only, applied by tag |
| DNS | `harness-dev.mine.ai` | A record in the DO-managed `mine.ai` zone, TTL 300 (the zone stays in the main team, also for customers) |
| Deploy keypair | `~/.ssh/harness-dev-deploy` | ed25519, no passphrase (CI consumes it) |
| Tag | `harness-dev` (+ shared label `harness`) | binds firewall to droplet |

Cost: ~$25/mo per environment.

### Provision an environment

Prerequisites: authenticated `doctl` and `gh`; the DO account's SSH keys
("Main", "milo-agent") act as root break-glass. That is `dev` and `prod`,
in the main team. For a customer, read the next section first.

```sh
deploy/scripts/provision.sh <dev|prod|<customer>>
deploy/scripts/provision.sh dev              # or: prod
deploy/scripts/provision.sh acme             # customer: harness-acme, GitHub env production-acme
deploy/scripts/provision.sh acme --dry-run   # print every derived name + the checklist; touches nothing
deploy/scripts/provision.sh --help
```

A customer slug is lowercase `a-z`, `0-9` and inner hyphens (`^[a-z0-9-]+$`,
no leading/trailing hyphen, at most 51 characters, since it becomes a DNS
label and DO resource names). `development`, `production`, `harness` (each
also as `-…`) and `prod-…` are refused: they are environment/droplet names,
so passing one means a pasted name, not a slug. `--gh-env NAME` overrides
the derived GitHub environment (same charset as a slug), but
`development[-…]`/`production[-…]` only when equal to the derived name: the
printed commands would otherwise overwrite another environment's SSH key and
host. `--dry-run` (or `PROVISION_DRY_RUN=1`) exits before the first `doctl`
call, so it runs anywhere. `APP_HOST` (default `<c>.mine.ai`; validated as a
lowercase hostname, like `DNS_ZONE`) is the paired app's host used in the
pairing block. [tests/test-provision.sh](tests/test-provision.sh) (run by
talos-test) pins all of this with `doctl`/`gh`/`ssh` stubbed.

Idempotent converge — safe to re-run after a partial failure; existing
resources are kept. The droplet's cloud-init
([cloud-init/user-data.tmpl.yml](cloud-init/user-data.tmpl.yml), rendered
by [scripts/render-user-data.sh](scripts/render-user-data.sh)) runs on
**first boot only**: it formats the volume *only if blank*, writes the
fstab entry (`nofail`), creates the `deploy` user, hardens sshd, and
installs Caddy with the environment's domain. To reapply cloud-init,
delete the droplet and re-run provision.sh — the data volume survives
because of the format-if-blank guard.

The script ends by verifying first boot over SSH (`cloud-init status`,
mountpoint, caddy active) and printing the exact `gh` commands that wire
the GitHub environment: its protection rules first (deployment branch
`main`; production environments also get a required reviewer; skip that
`PUT` when re-running against an existing environment, since it would
replace the reviewer list), then `SSH_PRIVATE_KEY`, `DEPLOY_HOST`,
`DEPLOY_USER`, `DEPLOY_DOMAIN`, `SSH_KNOWN_HOSTS`. Five secrets remain operator-supplied:
`ARK_AUTH_SECRET` (`openssl rand -hex 32`, unique per env), `OPENAI_API_KEY`,
`OPENROUTER_API_KEY`, `MINEAI_GATEWAY_URL`, `MINEAI_GATEWAY_SECRET`. For a
customer, three of them come from the pairing block below.

Until the first deploy runs, `https://<domain>/health` returns **502 —
this is expected**: Caddy is up (cert issuance takes 1–5 min once the DNS
record lands; watch `journalctl -u caddy`) but ark isn't installed yet.
The first talos-deploy run fixes that.

### A customer harness in the customer's team

A customer's harness is created in the customer's own DigitalOcean team, so
that team's bill and access cover everything of that customer and nothing of
theirs sits in the main team. The harness needs nothing from the main team's
network: its firewall admits 22 and 443 from anywhere and it reaches its app
over public HTTPS.

```sh
# the customer team's API token, typed without echo; never an argument
read -rs DO_TOKEN && export DO_TOKEN
DO_TEAM="<the team's exact name>" APP_HOST=acme.mine.ai \
  deploy/scripts/provision.sh acme --apply-github --dry-run   # then again without --dry-run
```

What is different from `dev` and `prod`:

| | `dev` / `prod` | a customer |
|---|---|---|
| DigitalOcean login | the saved `doctl` login | `DO_TOKEN`: every `doctl` call uses only that token, in a bare environment with an empty config, so a saved login can never be used by mistake. The token is never an argument and never printed |
| Team check | none | the team behind the token is shown before anything is created. With `DO_TEAM` set the run stops when it differs; without it you type `yes`, which needs a terminal |
| Network | the main team's VPC | the region's default network of the customer's team (set `DO_VPC_UUID` to choose one) |
| Root access keys | the main team's two key ids | see below |
| DNS record | written by the run | the `mine.ai` zone is not in the customer's team: see below |

**Root access keys.** The main team's key ids do not exist in another team.
Choose one:

- `BREAK_GLASS_PUBKEY_FILES=/path/a.pub,/path/b.pub`: each **public** key file
  is imported into the team when a key with its fingerprint is not there yet,
  and root gets those keys. This is the equivalent of the main team's setup.
- `BREAK_GLASS_KEYS=<ids or fingerprints>`: keys that are already in the team.
- Neither: root gets the **deploy key** (the script imports its public half as
  `harness-<c>-deploy`). Trade-off: there is then no separate break-glass key.
  You still get in with the deploy key file on the machine that provisioned
  (`ssh -i ~/.ssh/harness-<c>-deploy deploy@<ip>`, then `sudo`), or through
  the Droplet Console in the control panel where the team offers it. This
  adds no privilege, since the deploy user already has passwordless `sudo`.
  The script never creates a droplet with no key at all: DigitalOcean then
  generates a root password and emails it. cloud-init turns password login
  off for SSH, but an emailed root credential is one more secret to look
  after, for no benefit.

**DNS.** `harness-<c>.mine.ai` is an A record in the `mine.ai` zone, which
the main team manages. When the customer's team does not manage the zone:

- with `DNS_DO_TOKEN` (an API token of the team that manages the zone) the
  run writes the record with that token, used for the zone and nothing else;
- without it the run does not stop: it prints the record to add
  (`name harness-<c>  type A  value <ip>  TTL 300`).

Caddy cannot get its certificate until the record resolves. Deploys connect
to the droplet's IP, so the install itself does not wait for it, but the
deploy job's last step (the external smoke test against the name) fails
until the record resolves and the certificate is issued. Add the record
before the first deploy.

**`--apply-github`** (customers only). Without it the run prints the `gh`
commands for the harness's GitHub environment, as for `dev` and `prod`. With
it the run sets what it holds itself, each value only when it is not set
yet: the secret `SSH_PRIVATE_KEY` (from the key file, over stdin) and the
variables `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_DOMAIN`, `SSH_KNOWN_HOSTS`.
A model key (`OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `TAVILY_API_KEY`,
`BRAVE_SEARCH_API_KEY`) that is exported when the script starts is set as a
secret too, over stdin. Rules:

- It refuses, before anything is created, unless `production-<c>` exists,
  admits only the branch `main` and has a required reviewer. It never
  creates or changes the environment itself: mine-capstone's
  `scripts/provision-customer.sh` does, or use the protection commands the
  run prints without `--apply-github`.
- It never overwrites. An existing secret is kept. A variable that already
  holds a different value (a rebuilt droplet) is reported with the command
  that updates it, and left alone.
- It never sets the pairing secrets (next section): mine-capstone's script
  owns those.

**What remains by hand** after a run with `--apply-github`: the model keys
that were not exported, the DNS record when no `DNS_DO_TOKEN` was given, the
pairing (done by mine-capstone's script), and the deploy list:

```sh
deploy/scripts/add-deploy-env.sh acme   # adds production-acme to the deploy-prod matrix
python3 deploy/tests/check-talos-deploy.py
# commit .github/workflows/talos-deploy.yml and open a PR to main
```

`add-deploy-env.sh` edits only that one line, changes nothing on a second
run, and refuses unless `production-<c>` exists and is protected as above (a
listed environment that does not exist is created **unprotected** by the next
deploy run).

### Pair a customer harness with its app

A customer harness pairs with exactly one mine-capstone app, whose secrets
live in that repo's GitHub environment `prod-<c>`. **Precondition: create
`prod-<c>` in mine-capstone first** (its required reviewer and deployment
branches, per the mine-capstone new-customer runbook). Then generate the two
pairing secrets once and set them on **both** sides. `provision.sh <c>`
prints this block with the names filled in. It checks that both environments
exist before generating anything, so it never sets one side only; if any
step fails, re-run the whole block (it regenerates and overwrites both
sides). Values go over stdin, never argv:

```sh
if gh api repos/mine-ai2/mine-capstone/environments/prod-<c> --silent &&
   gh api repos/mine-ai2/harness-ark/environments/production-<c> --silent; then
  ARK=$(openssl rand -hex 32); GW=$(openssl rand -hex 32)
  printf '%s' "$ARK" | gh secret set HARNESS_ARK_SECRET     --repo mine-ai2/mine-capstone --env prod-<c> &&
  printf '%s' "$ARK" | gh secret set ARK_AUTH_SECRET        --repo mine-ai2/harness-ark   --env production-<c> &&
  printf '%s' "$GW"  | gh secret set HARNESS_GATEWAY_SECRET --repo mine-ai2/mine-capstone --env prod-<c> &&
  printf '%s' "$GW"  | gh secret set MINEAI_GATEWAY_SECRET  --repo mine-ai2/harness-ark   --env production-<c> &&
  gh secret set MINEAI_GATEWAY_URL --repo mine-ai2/harness-ark --env production-<c> --body "https://<host>" &&
  echo "paired: harness-ark production-<c> <-> mine-capstone prod-<c>" ||
  echo "PAIRING INCOMPLETE: re-run this whole block" >&2
  unset ARK GW
else
  echo "nothing set: create mine-capstone env prod-<c> and harness-ark env production-<c> first" >&2
fi
```

App side, not secret: `.do/customers/<c>.vars` in mine-capstone sets
`HARNESS_ARK_URL="https://harness-<c>.mine.ai"`, and the app's spec template
derives `API_PUBLIC_BASE_URL=https://<host>`. That is the host **root**, no
`/api` (Ark appends `/api/agent-gateway/...`), and it must equal the
harness's `MINEAI_GATEWAY_URL`. To rotate a pairing secret, set both sides,
deploy the harness first, then the app; agent calls get 401 in between.

Then add `production-<c>` to the `deploy-prod` matrix (see "Automated
deploys" below).

### Access model

- Day-to-day: `ssh -i ~/.ssh/harness-<env>-deploy deploy@<IP>` — the same
  key CI uses. NOPASSWD sudo (required by the deploy workflow's
  `--rsync-path='sudo rsync'` and deploy-remote.sh).
- Break-glass: key-only root SSH using the DO account keys
  (`PermitRootLogin prohibit-password`; password root login is off).
- Port 22 is open to 0.0.0.0/0 **by necessity**: GitHub-hosted runners
  have no stable egress CIDRs (thousands of ranges vs the DO firewall's
  ~50-rule cap). The control is key-only auth: password and interactive
  auth are disabled by the sshd drop-in, and only `root` and `deploy` may
  log in.

### Firewall

The DO cloud firewall is the single enforcement layer: inbound tcp 22 and
443, all outbound. Port 80 stays closed — Caddy is configured for the
443-only TLS-ALPN-01 ACME challenge (`disable_http_challenge`). ufw is
deliberately **not** enabled on the host (one source of truth; the only
listeners are caddy and key-only sshd — ark binds loopback). If you want
belt-and-suspenders anyway:

```sh
sudo ufw default deny incoming && sudo ufw allow 22/tcp && sudo ufw allow 443/tcp && sudo ufw enable
```

Caddy is the chosen proxy (automatic certs, WebSocket upgrades handled
natively, no default proxy read timeout so long-lived `/events` sockets
survive). If it ever needs replacing, the nginx fallback config —
including the WebSocket upgrade headers and `proxy_read_timeout` — is in
[docs/deploy.md](../docs/deploy.md); remember to open port 80 or keep
TLS-ALPN-01 for ACME.

### Smoke tests

[scripts/smoke.sh](scripts/smoke.sh) runs from an external network and
exercises DNS + TLS + the WebSocket proxy path: `/health` over TLS,
unauthenticated `/events` rejected, authenticated `/events` round-trip.
CI runs it after every deploy; run it manually with:

```sh
ARK_AUTH_SECRET=... deploy/scripts/smoke.sh harness-dev.mine.ai
ARK_AUTH_SECRET=... deploy/scripts/smoke.sh harness-dev.mine.ai --soak 330   # >5 min WS soak
```

(Needs `pip install 'websockets>=13.0'` locally.)

### Teardown / rebuild

Droplet-only rebuild (keeps all data — the volume is never formatted when
it already has a filesystem):

```sh
doctl compute droplet delete harness-dev
deploy/scripts/provision.sh dev      # recreates droplet, re-runs cloud-init
# then update DEPLOY_HOST + SSH_KNOWN_HOSTS in the GitHub environment and redeploy
```

Full teardown (destroys data; rotate the GH environment secrets after). For
a customer, first remove `production-<c>` from the `deploy-prod` matrix, or
every later push to `main` has a leg that fails at SSH:

```sh
doctl compute droplet delete harness-dev
doctl compute volume delete <id of harness-dev-data>
doctl compute firewall delete <id of harness-dev-fw>
doctl compute domain records delete mine.ai <id of harness-dev A record>
```

Note Let's Encrypt's duplicate-certificate limit (5/week) if repeatedly
tearing down and re-provisioning the same domain.

## Fresh VM bring-up

This is the **manual** path. On a provisioned droplet the CI deploy makes
it unnecessary: the workflow rsyncs the repo to `/opt/harness-ark` and runs
everything below itself — no on-VM clone required.

```sh
sudo git clone https://github.com/mine-ai2/harness-ark /opt/harness-ark
sudo /opt/harness-ark/deploy/install.sh
```

`install.sh` is idempotent (safe to re-run). It creates the `ark` service
user, builds the venv, installs dependencies, fixes data-volume permissions,
and installs + boot-enables the systemd unit. It does **not** render the
config or start the service.

It also installs the **agent toolchain** `run_command` uses: the apt
packages `unzip zip pandoc texlive-latex-recommended
texlive-fonts-recommended latexmk` (only the missing ones; the first deploy
after this change downloads a few hundred MB of TeX), and a root-owned venv
from the pinned [agent-tools-requirements.txt](agent-tools-requirements.txt)
at `/opt/talos-tools/venv-<hash>`, linked as `/opt/talos-tools/.venv` and
first on the unit's `PATH`. A change to the requirements file builds a new
venv folder and swaps the link; the old folder is removed. The `ark` user
cannot write to it: an agent that needs another package uses
`pip install --target ~/pylib` and `PYTHONPATH`. Check it with
`GET /tools/readiness` → `toolchain` (smoke check 5 fails on a gap).

Then render the config. Variables:

| Variable | Value |
|---|---|
| `ARK_HOST` | `127.0.0.1` — bearer token is the only auth; keep the port loopback-only behind the TLS proxy |
| `ARK_PORT` | `7777` |
| `ARK_AUTH_SECRET` | long random string: `openssl rand -hex 32` |
| `OPENAI_API_KEY` | OpenAI provider key (standby provider) |
| `OPENROUTER_API_KEY` | OpenRouter key (`providers.openrouter`; talos runs on `moonshotai/kimi-k3`) |
| `MINEAI_GATEWAY_URL` | MineAI gateway endpoint (rendered into the `tools.mineai_gateway` passthrough) |
| `MINEAI_GATEWAY_SECRET` | MineAI gateway credential |
| `BRAVE_SEARCH_API_KEY` | *optional* — Brave Search key for the `search_web` tool (`tools.brave_search`) |
| `TAVILY_API_KEY` | *optional* — Tavily key for `search_web` (`tools.tavily`); used when it is the only search key set |

```sh
export ARK_HOST=127.0.0.1 ARK_PORT=7777 \
       ARK_AUTH_SECRET="$(openssl rand -hex 32)" OPENAI_API_KEY=sk-... \
       OPENROUTER_API_KEY=... MINEAI_GATEWAY_URL=https://... MINEAI_GATEWAY_SECRET=...
/opt/harness-ark/deploy/render-config.sh > /tmp/config.json
sudo install -o ark -g ark -m 0600 /tmp/config.json /mnt/harness-data/config.json
rm /tmp/config.json
```

[render-config.sh](render-config.sh) owns the `envsubst` variable allowlist —
add new template variables there and nowhere else. The explicit list keeps
`envsubst` from touching any other `$`-looking content, and the script fails
if any required variable is unset instead of rendering it as `""` (the
`OPTIONAL_VARS` — the web-search keys — render as `""`, which leaves that
feature off; see [Web search](#web-search)). The unrendered
template is deliberately invalid JSON (`"port": ${ARK_PORT}` is unquoted),
so deploying it unrendered fails loudly at config load instead of
half-working.

Start and check:

```sh
sudo systemctl start ark
curl -fsS http://127.0.0.1:7777/health   # -> {"ok": true}
```

## Automated deploys (CI/CD)

[.github/workflows/talos-deploy.yml](../.github/workflows/talos-deploy.yml)
deploys on every push to `main` (and via manual `workflow_dispatch`, e.g.
after rotating a secret). The steps live once, in the reusable
[talos-deploy-env.yml](../.github/workflows/talos-deploy-env.yml)
(`workflow_call`, input `environment`); talos-deploy.yml calls it per
environment. GitHub environments are configured in repo settings →
Environments, all with deployment-branch policy `main`:

- **development** (`deploy-dev`) — auto-deploys on every push to `main`.
- **production** and one `production-<c>` per customer (`deploy-prod`,
  a matrix with one leg per environment) — same steps, but each leg waits
  for its own environment's required-reviewer approval, and via `needs:`
  only ever deploys a commit whose dev deploy already passed the health
  gate. `fail-fast: false`: one leg failing or being rejected never cancels
  another. Pending approvals accumulate one per push per leg; approve only
  the latest.

**The `deploy-prod` matrix list in talos-deploy.yml is where a new customer
is added**: after `provision.sh <c>`, the environment setup and the pairing
above, a PR to `main` adds `production-<c>` to
`strategy.matrix.environment` (`deploy/scripts/add-deploy-env.sh <c>` makes
the edit). The environment must already exist with its
required reviewer and branch policy `main` before that PR merges: a matrix
name with no environment behind it makes GitHub auto-create one
**unprotected** on the next run. (talos-test also rejects matrix entries
that are not `production` or `production-<slug>`.) Each leg runs in concurrency group
`deploy-<environment>` (never cancelled mid-flight), and the job's first
step names any missing secret or variable before the droplet is touched.

Per-environment **secrets**: `OPENAI_API_KEY`, `OPENROUTER_API_KEY`,
`ARK_AUTH_SECRET`, `MINEAI_GATEWAY_URL`, `MINEAI_GATEWAY_SECRET`, `SSH_PRIVATE_KEY` (dedicated
ed25519 deploy key per environment), plus the optional web-search key
(`TAVILY_API_KEY` or `BRAVE_SEARCH_API_KEY` — see [Web search](#web-search)).
Per-environment **variables**:
`DEPLOY_HOST` (droplet IP — SSH stays independent of DNS health),
`DEPLOY_USER` (the `deploy` user below), `DEPLOY_DOMAIN` (the environment's
FQDN, used by the post-deploy smoke test), `SSH_KNOWN_HOSTS` (output of
`ssh-keyscan -t ed25519 <host>`, captured at provision time — the workflow
pins it with `StrictHostKeyChecking=yes`). `provision.sh` emits all of
these ready to paste.

Each deploy: rsync the repo to `/opt/harness-ark` (excluding `.venv`, which
holds the live interpreter), then run
[deploy-remote.sh](deploy-remote.sh) as root, which re-runs `install.sh`,
renders and validates the config **before** replacing the live one, syncs
[agents/](agents/) into `$ARK_HOME/agents/` (never deleting — live
`workspace/` state survives; a skill removed from the repo lingers until
removed manually), restarts the unit, and fails the run unless `/health`
returns 200. Secrets travel to the VM over ssh stdin only — never argv,
never a persisted file — and the scripts never `set -x`.

### Web search

Talos's `search_web` tool needs a search-provider key. Without one the tool
stays in the manifest but every call answers "requires … api_key", and the
agent falls back to scraping a search engine's HTML through `fetch_url`
(mine-capstone#1422). The key is **optional** for a deploy: an environment
without it deploys green and reports "not configured".

One secret per GitHub environment (`development`, `production`, and any
per-customer `production-<c>`), whichever vendor you have an account with:

```sh
gh secret set TAVILY_API_KEY       --env <environment> -R mine-ai2/harness-ark   # https://app.tavily.com
# or
gh secret set BRAVE_SEARCH_API_KEY --env <environment> -R mine-ai2/harness-ark   # https://brave.com/search/api
```

Then re-run `talos-deploy` (`workflow_dispatch`, or the next push to `main`).
[render-config.sh](render-config.sh) picks the provider from the key that is
present — Tavily when it is the only one, otherwise Brave; export
`SEARCH_WEB_PROVIDER=brave|tavily` to force it on a manual render. Verify:

```sh
curl -fsS -H "Authorization: Bearer $ARK_AUTH_SECRET" https://<domain>/tools/readiness
# -> {"search_web": {"configured": true, "provider": "tavily"}}
```

`GET /tools/readiness` is authenticated, reads config only (no search is
run, no credits spent) and never returns the key. MineAI's Admin →
Environment page shows the same answer as the "Harness web search" row.

The same endpoint's `skills` entry is the **skill gate**: `deploy-remote.sh`
(phase 6, after `/health`) and `deploy/scripts/smoke.sh` (check 1b) fail when
an agent's `always_loaded_skills` entry did not load — for Talos,
`mineai_tools`, without which the model has no gateway tools. Other skill
import failures are printed, not fatal.

**VM contract** (satisfied by cloud-init at provision time — see
"Provisioning" above): a `deploy` user whose `authorized_keys` holds the
environment's deploy public key, with passwordless sudo
(`deploy ALL=(ALL) NOPASSWD:ALL` — needed for `--rsync-path='sudo rsync'`
and the remote script). Password root login is disabled; key-only root
remains as break-glass via the DO account keys.

**No rollback**: a failure after the restart leaves the new code live —
fix forward. A failure before then (including any render/validation error)
leaves the old code, config, and service untouched.

## Operations

- Logs: `journalctl -u ark -f` (live), `journalctl -u ark --since "1 hour ago"`.
- Restart semantics: `Restart=on-failure` restarts crashes, kills, and
  nonzero exits, but not a clean `systemctl stop`. Systemd's default
  start-rate limiting means a persistently failing start (e.g. missing
  config) lands in `failed` state rather than looping forever.
- The unit is boot-enabled; state (DB migrations, agent dirs) is
  re-bootstrapped idempotently on every start.
- The unit deliberately has **no** systemd sandbox hardening: agents get
  real shell access via `run_command` by design, and the unprivileged `ark`
  user is the security boundary. Don't "fix" this.

## Upstream sync

This repo is a fork: `origin = mine-ai2/harness-ark`, `upstream =
druths/ark` (the sync script adds the `upstream` remote if missing).

**Fork rules (additive-only):**

- MineAI-specific code lives **only** in `deploy/` and the `talos-*`
  workflows (plus the root `CONTRIBUTING.md` pointer). Nothing else in the
  tree may diverge from upstream.
- Any change under `ark/` core must be an upstream-PR candidate — written
  as if druths/ark would merge it, never a MineAI-only hack.
- Upstream has merged our real mid-turn cancel (druths/ark#6), session
  metadata (#7) and per-agent `max_output_tokens` (#8, renamed from our
  `max_tokens`); those are no longer fork extensions.
- The core extensions this fork still carries (last reconciled in the
  2026-12-08 sync, `sync/ark-2026-12-08`):
  - **Turn limits:** the configurable tool-loop ceiling
    (`max_iterations` / `max_iterations_ceiling`, session raise via
    effort/metadata, `done.iterations`, mine-capstone#1423) runs ALONGSIDE
    upstream's per-turn token budget — whichever trips first. Talos sets
    `max_turn_tokens` high so the ceiling is the limit normal turns hit.
  - **Context efficiency** (mine-capstone#697: named context blocks,
    tool-result elision incl. attachment bytes, prompt caching + cache
    telemetry, GET `/context`) — [druths/ark#4](https://github.com/druths/ark/pull/4).
  - **Mid-turn input** (`user_message_injected`, `done.undelivered`).
  - **Provider resilience:** 429/`upstream_unavailable` backoff, the
    `bad_request` bucket, partial-text save, read timeouts (#1413), and
    per-session model/effort overrides (#568).
  - **run_command detach refusal** (`shell_guard.py`, #1418), the Talos
    persona/skill hooks (#1420), and the project-root-first file root for
    project sessions (#602) — which `share_with_client` and `view_media`
    both use for relative paths.
  - **Sync fixes worth offering upstream:** the fork-database migration
    repair (`db._repair_fork_v5`, fork-only by nature), and one image
    follow-up per parallel tool-result run on the OpenAI/OpenRouter path.
  - Tool-result images use upstream's `attachments` (`view_media`); our
    in-band `__ark_images__` path (druths/ark#5) is retired.
  - **Session fork + rewind** (`ark/session_ops.py`, `POST …/rewind` and
    `…/fork`, `UserText.client_message_id`; mine-capstone Talos Retry and
    "Branch in new chat"). Generic — an upstream-PR candidate.

**Process:** run [scripts/sync-upstream.sh](scripts/sync-upstream.sh) from
any clean checkout. It fetches both remotes; if upstream is already
contained in `main` it says so and exits. Otherwise it creates
`sync/ark-YYYY-MM-DD` from `origin/main`, merges `upstream/main`, pushes,
and opens a PR — CI (talos-test) validates the merged tree before it can
land. Merge the PR like any other; never sync by pushing to `main`
directly.

**Conflicts** are now expected: the extensions above live in `ark/` core
(`runtime.py` above all), so a sync whose upstream side touches the turn
loop, provider adapters or config will conflict. The script leaves the
merge in progress on the sync branch. Prefer the upstream side for `ark/`
core unless the conflicting change is one of the extensions above; where
both sides changed the same lines, combine them (the 2026-12-08 sync's
merge commit message records how each area was combined). Run the full
suite — test fakes must accept every keyword the runtime passes to
`stream_turn` — then commit, push, and open the PR manually (the script
prints the commands). Check `ark/db.py` numbering against upstream's
before deploying: harness boxes keep their SQLite across deploys.

## Backups

Everything stateful is under `/mnt/harness-data`; see the Backups section of
[docs/deploy.md](../docs/deploy.md) (tar `ARK_HOME`; `sqlite3 ark.db
".backup"` for a clean snapshot).
