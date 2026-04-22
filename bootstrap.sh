#!/usr/bin/env bash
# bootstrap.sh — One-shot install / update for the LaminarForge imaging Pi.
#
# Target: Raspberry Pi 5 (8 GB) running Raspberry Pi OS Bookworm 64-bit.
# Idempotent: safe to re-run after a `git pull` to pick up new service
# files, config updates, or Python deps.
#
# Required env:
#   TAILSCALE_AUTH_KEY   (skipped if Tailscale is already up)
#
# Optional env:
#   LF_USER              (default: current user)
#   LF_HOSTNAME_PREFIX   (default: laminarforge-imaging)
#   LF_VENV              (default: /opt/laminarforge/venv)
#   LF_CONFIG_DIR        (default: /etc/laminarforge)
#   LF_DATA_DIR          (default: /var/lib/laminarforge)
#   LF_SRC_DIR           (default: /opt/laminarforge/src)

set -euo pipefail

# ---------- Config ----------
LF_USER="${LF_USER:-${SUDO_USER:-$USER}}"
LF_HOSTNAME_PREFIX="${LF_HOSTNAME_PREFIX:-laminarforge-imaging}"
LF_VENV="${LF_VENV:-/opt/laminarforge/venv}"
LF_CONFIG_DIR="${LF_CONFIG_DIR:-/etc/laminarforge}"
LF_DATA_DIR="${LF_DATA_DIR:-/var/lib/laminarforge}"
LF_SRC_DIR="${LF_SRC_DIR:-/opt/laminarforge/src}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log() { printf '\033[1;36m[lf-bootstrap]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[lf-bootstrap]\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31m[lf-bootstrap]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- Preflight ----------
if [[ "$(uname -m)" != "aarch64" ]]; then
  warn "Host is not aarch64 (got $(uname -m)); proceeding anyway — some steps will fail on non-Pi hardware."
fi

if [[ $EUID -eq 0 ]]; then
  die "Do not run bootstrap.sh as root. It will call sudo internally."
fi

log "User: ${LF_USER}"
log "Repo: ${REPO_DIR}"
log "Venv: ${LF_VENV}"

# ---------- 1. System packages ----------
log "Stage 1/6: apt packages"
sudo apt-get update -y
sudo apt-get install -y --no-install-recommends \
  python3 python3-pip python3-venv \
  python3-libcamera python3-picamera2 \
  libcamera-apps libcamera-dev \
  docker.io docker-compose-plugin \
  git curl jq \
  unattended-upgrades apt-listchanges \
  build-essential pkg-config \
  libopenjp2-7 libtiff6 \
  ca-certificates gnupg \
  v4l-utils \
  sqlite3

# Add user to docker group (no-op if already added)
if ! id -nG "$LF_USER" | tr ' ' '\n' | grep -qx docker; then
  sudo usermod -aG docker "$LF_USER"
  warn "Added ${LF_USER} to docker group — you must re-login (or reboot) for this to take effect."
fi

# Enable unattended security upgrades
sudo dpkg-reconfigure -f noninteractive unattended-upgrades

# ---------- 2. Tailscale ----------
log "Stage 2/6: Tailscale"
if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi

# Only join if not already joined
if ! sudo tailscale status >/dev/null 2>&1; then
  if [[ -z "${TAILSCALE_AUTH_KEY:-}" ]]; then
    die "TAILSCALE_AUTH_KEY is not set and the host is not already on the tailnet."
  fi
  TS_HOSTNAME="${LF_HOSTNAME_PREFIX}-$(hostname)"
  log "Joining tailnet as ${TS_HOSTNAME}"
  sudo tailscale up \
    --authkey="${TAILSCALE_AUTH_KEY}" \
    --hostname="${TS_HOSTNAME}" \
    --ssh \
    --accept-routes
else
  log "Tailscale already joined: $(sudo tailscale status --peers=false --self=true | head -n1)"
fi

# ---------- 3. Python venv + deps ----------
log "Stage 3/6: Python venv at ${LF_VENV}"
sudo mkdir -p "$(dirname "${LF_VENV}")"
if [[ ! -d "${LF_VENV}" ]]; then
  # --system-site-packages lets us access apt-installed picamera2 / libcamera
  sudo python3 -m venv --system-site-packages "${LF_VENV}"
fi
sudo "${LF_VENV}/bin/pip" install --upgrade pip wheel
sudo "${LF_VENV}/bin/pip" install \
  "paho-mqtt>=2.0" \
  "opencv-python-headless>=4.8" \
  "numpy>=1.26" \
  "requests>=2.31" \
  "pyyaml>=6.0" \
  "tifffile>=2024.2.12" \
  "boto3>=1.34" \
  "prometheus_client>=0.20" \
  "flask>=3.0"

# ---------- 4. Config + data dirs ----------
log "Stage 4/6: Config + data layout"
sudo mkdir -p "${LF_CONFIG_DIR}" "${LF_DATA_DIR}/images" "${LF_SRC_DIR}"
if [[ ! -f "${LF_CONFIG_DIR}/config.yml" ]]; then
  sudo cp "${REPO_DIR}/src/config.example.yml" "${LF_CONFIG_DIR}/config.yml"
  sudo chmod 640 "${LF_CONFIG_DIR}/config.yml"
  warn "Installed default config at ${LF_CONFIG_DIR}/config.yml — EDIT THIS with your MQTT password before the services will work."
fi

# Sync source files
sudo install -m 0755 "${REPO_DIR}/src/imaging_capture.py" "${LF_SRC_DIR}/imaging_capture.py"
sudo install -m 0755 "${REPO_DIR}/src/imaging_health.py"  "${LF_SRC_DIR}/imaging_health.py"

# Permissions: data dir owned by LF_USER so the services (running as LF_USER) can write
sudo chown -R "${LF_USER}:${LF_USER}" "${LF_DATA_DIR}"

# ---------- 5. systemd services ----------
log "Stage 5/6: systemd units"
for unit in imaging-capture.service imaging-health.service \
            imaging-inference.service imaging-inference.timer; do
  # Render LF_USER into the unit file on the fly
  sudo bash -c "sed 's/@LF_USER@/${LF_USER}/g; s|@LF_VENV@|${LF_VENV}|g; s|@LF_SRC_DIR@|${LF_SRC_DIR}|g; s|@LF_CONFIG_DIR@|${LF_CONFIG_DIR}|g' \
    ${REPO_DIR}/services/${unit} > /etc/systemd/system/${unit}"
done

sudo systemctl daemon-reload
sudo systemctl enable imaging-capture.service imaging-health.service imaging-inference.timer
sudo systemctl restart imaging-capture.service imaging-health.service
sudo systemctl start imaging-inference.timer

# ---------- 6. Verify ----------
log "Stage 6/6: Verify"
sleep 2

if sudo systemctl is-active --quiet imaging-capture.service; then
  log "imaging-capture.service: active"
else
  warn "imaging-capture.service: NOT active — check 'sudo journalctl -u imaging-capture.service'"
fi

if sudo systemctl is-active --quiet imaging-health.service; then
  log "imaging-health.service: active"
else
  warn "imaging-health.service: NOT active — check 'sudo journalctl -u imaging-health.service'"
fi

if curl -fsS http://localhost:8889/health >/dev/null 2>&1; then
  log "Health endpoint: $(curl -s http://localhost:8889/health)"
else
  warn "Health endpoint on :8889 is not responding yet (may need ~5 s to settle)"
fi

log "Bootstrap complete."
log ""
log "Next steps:"
log "  1. Edit ${LF_CONFIG_DIR}/config.yml with real MQTT creds"
log "  2. sudo systemctl restart imaging-capture.service imaging-health.service"
log "  3. curl http://localhost:8889/health | jq"
log "  4. Watch logs: sudo journalctl -u imaging-capture.service -f"
