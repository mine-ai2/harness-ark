#!/usr/bin/env bash
# One-time, idempotent host setup for the Ark harness (see deploy/README.md).
#
# What it does: service user, venv + deps at /opt/harness-ark/.venv, the
# agent toolchain run_command uses (apt packages + /opt/talos-tools/.venv),
# data volume permissions, systemd unit install + enable.
# What it does NOT do: create/mount the data volume (#469), render
# config.json from the template (render-config.sh / deploy-remote.sh), or
# start the service.
set -Eeuo pipefail

# Explicit umask: this script creates system-wide resources (the venv the
# `ark` user executes, the systemd unit) and must not inherit a restrictive
# caller umask — deploy-remote.sh runs under umask 077 for its secret temp
# files, which once produced a root-only venv and a 203/EXEC crashloop.
umask 022

APP_DIR=/opt/harness-ark
DATA_DIR=/mnt/harness-data
SERVICE_USER=ark
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

die() {
    echo "install.sh: error: $*" >&2
    exit 1
}

warn() {
    echo "install.sh: warning: $*" >&2
}

# --- Preflight ---------------------------------------------------------------

[[ $EUID -eq 0 ]] || die "must run as root (sudo)"
[[ -f $APP_DIR/requirements.txt ]] \
    || die "no $APP_DIR/requirements.txt — clone the repo to $APP_DIR first"
command -v python3 >/dev/null 2>&1 || die "python3 not found"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
    || die "python3 >= 3.10 required, found $(python3 --version)"
command -v systemctl >/dev/null 2>&1 || die "systemd not found"

# Stock Ubuntu cloud images ship python3 without the venv/ensurepip module.
if ! python3 -c 'import ensurepip' >/dev/null 2>&1; then
    echo "installing python3-venv..."
    apt-get update -qq
    apt-get install -y -qq python3-venv
fi

# Deploys render config.json with envsubst (render-config.sh); guarantee it.
if ! command -v envsubst >/dev/null 2>&1; then
    echo "installing gettext-base (envsubst)..."
    apt-get update -qq
    apt-get install -y -qq gettext-base
fi

# --- Service user ------------------------------------------------------------

# Real shell + home directory: agents run subprocesses as this user and tools
# expect $HOME to exist (caches, dotfiles).
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --create-home --home-dir "/home/$SERVICE_USER" \
        --shell /bin/bash "$SERVICE_USER"
    echo "created service user $SERVICE_USER"
fi

# --- Venv + dependencies -----------------------------------------------------

# Code and venv stay root-owned: deploys replace them as root, and the agent
# (running as $SERVICE_USER) cannot self-modify the server code.
if [[ ! -x $APP_DIR/.venv/bin/python ]]; then
    python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

# --- Agent toolchain (what run_command finds on PATH) ------------------------

# Talos reads and builds documents with the shell — PDF, DOCX, PPTX, XLSX,
# LaTeX — and unpacks archives. The 2026-12 chat review found a bare host: no
# pip, no unzip, no TeX, so the model bootstrapped its own venv and
# hand-wrote a LaTeX-to-ReportLab converter. apt runs only when a package is
# missing, so a deploy that changes nothing does no apt-get update.
AGENT_APT_PACKAGES=(
    unzip zip pandoc
    texlive-latex-recommended texlive-fonts-recommended latexmk
)
missing=()
for pkg in "${AGENT_APT_PACKAGES[@]}"; do
    # shellcheck disable=SC2016  # ${Status} is dpkg-query's format, not bash
    dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q 'install ok installed' \
        || missing+=("$pkg")
done
if ((${#missing[@]})); then
    echo "installing agent toolchain packages: ${missing[*]}..."
    # Lock timeout: unattended-upgrades may hold dpkg on a fresh droplet.
    apt-get -o DPkg::Lock::Timeout=300 update -qq
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 \
        install -y -qq --no-install-recommends "${missing[@]}"
fi

# The Python packages run_command sees: a root-owned (read-only for
# $SERVICE_USER) venv built from the pinned agent-tools-requirements.txt,
# first on PATH in ark.service. One folder per requirements hash, swapped in
# through the .venv symlink — a venv cannot be moved after it is built, and
# the swap keeps the old one whole until the new one is complete.
TOOLS_DIR=/opt/talos-tools
TOOLS_REQ="$SCRIPT_DIR/agent-tools-requirements.txt"
[[ -f $TOOLS_REQ ]] || die "missing $TOOLS_REQ"
tools_hash="$(sha256sum "$TOOLS_REQ" | cut -c1-12)"
tools_venv="$TOOLS_DIR/venv-$tools_hash"
if [[ ! -f $tools_venv/.complete ]]; then
    echo "building the agent tools venv ($tools_venv)..."
    rm -rf "$tools_venv"
    mkdir -p "$TOOLS_DIR"
    python3 -m venv "$tools_venv"
    "$tools_venv/bin/pip" install --quiet --upgrade pip
    "$tools_venv/bin/pip" install --quiet -r "$TOOLS_REQ"
    touch "$tools_venv/.complete"
fi
if [[ $(readlink "$TOOLS_DIR/.venv" 2>/dev/null) != "venv-$tools_hash" ]]; then
    ln -sfn "venv-$tools_hash" "$TOOLS_DIR/.venv.next"
    mv -Tf "$TOOLS_DIR/.venv.next" "$TOOLS_DIR/.venv"
    echo "agent tools venv -> venv-$tools_hash"
fi
find "$TOOLS_DIR" -mindepth 1 -maxdepth 1 -type d -name 'venv-*' \
    ! -name "venv-$tools_hash" -exec rm -rf {} +

# --- Data volume permissions -------------------------------------------------

# Only permissions here; creating and mounting the volume is provisioning's
# job. Non-recursive on purpose: serve-time bootstrap creates subdirectories
# as $SERVICE_USER.
if mountpoint -q "$DATA_DIR"; then
    chown "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR"
    chmod 0750 "$DATA_DIR"
else
    warn "$DATA_DIR is not a mounted volume — ark.service will refuse to start until it is"
fi

# --- Systemd unit ------------------------------------------------------------

install -m 0644 "$SCRIPT_DIR/systemd/ark.service" /etc/systemd/system/ark.service
systemctl daemon-reload
systemctl enable ark

# --- Next steps --------------------------------------------------------------

cat <<EOF
install.sh: done. Next steps:
  1. Render the config template (export the variables documented in
     deploy/README.md, then):
       $APP_DIR/deploy/render-config.sh > /tmp/config.json
       install -o $SERVICE_USER -g $SERVICE_USER -m 0600 /tmp/config.json $DATA_DIR/config.json
       rm /tmp/config.json
  2. systemctl start ark
  3. curl -fsS http://127.0.0.1:7777/health
EOF
