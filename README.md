# laminarforge-imaging-pi

Raspberry Pi 5 deployment bundle for the **in-incubator imaging gantry** Pi,
co-located with the `chip_incubator_v2` thermal container. Implements the
acquisition daemon, health server, nightly ML inference timer, and a
reproducible one-shot bootstrap.

This Pi is the compute node sitting on the shelf below the container and
drives the 2-axis gantry described in artifact A-07C2AA94 (In-Incubator
Imaging System Architecture spec) for ticket T-FB0E1362.

## Hardware bill of materials

| Qty | Part | Notes |
|----:|------|-------|
| 1 | Raspberry Pi 5 (8 GB) | CM5/Pi 5 both supported; firmware >= 2026-02 |
| 1 | Pi 5 27 W USB-C PSU | Official PSU required for PCIe power budget |
| 1 | Pimoroni NVMe Base / Pineberry HAT top | PCIe Gen3 x1, 1 TB NVMe SSD |
| 1 | Samsung 980 1 TB NVMe (or equivalent) | Image hot storage; 30-day retention |
| 1 | Raspberry Pi HQ Camera (IMX477) | Backup / development optic |
| 1 | Basler daA1920-30um over USB3 | Production optic (mono, colorimetric) |
| 1 | Cat6 Ethernet cable to lab switch | Tailscale fallback / wired reliability |
| 1 | 16 mm IP65 cable gland | For chamber wall pass-through |

## Software prerequisites

- Raspberry Pi OS **Bookworm 64-bit** (2026-02 or newer)
- Raspberry Pi firmware flashed via `rpi-imager`
- SSH enabled (either imager "advanced options" or `touch /boot/ssh`)
- A **Tailscale auth key** with tag `tag:imaging-pi` pre-approved
- Network access to the MQTT broker on the Mac Mini (`100.119.87.128:1883`)
- An AWS profile named `laminarforge-dev` provisioned on the Pi (for S3 rotation)

## Installation

```bash
# 1. Flash Pi OS Bookworm 64-bit via rpi-imager, boot, ssh in as pi
ssh pi@<local-ip>

# 2. Clone this repo
git clone https://github.com/laminarforge-nonprofit/laminarforge-imaging-pi.git
cd laminarforge-imaging-pi

# 3. Export the Tailscale auth key (one-time, ephemeral key preferred)
export TAILSCALE_AUTH_KEY=tskey-auth-xxxxxxxxxxxx

# 4. Run the bootstrap (idempotent; safe to re-run)
./bootstrap.sh
```

The bootstrap installs apt packages, Tailscale, Docker, a Python venv at
`/opt/laminarforge/venv`, copies config and systemd units, then enables
and starts `imaging-capture.service`, `imaging-health.service`, and the
`imaging-inference.timer`.

## Configuration

After the first bootstrap run, edit `/etc/laminarforge/config.yml`:

```yaml
mqtt:
  host: 100.119.87.128
  port: 1883
  username: lf-imaging
  password: CHANGE_ME
  subscribe_topic: gantry/position
  publish_topic: imaging/new-frame

camera:
  driver: picamera2       # or 'basler' on production
  still_width: 4056
  still_height: 3040
  exposure_us: 500000
  gain: 1.0

storage:
  image_root: /var/lib/laminarforge/images
  manifest_db: /var/lib/laminarforge/manifest.db
  max_disk_pct: 80
  s3_bucket: laminarforge-chipfarm-images
  s3_prefix: imaging/
  aws_profile: laminarforge-dev

health:
  listen_host: 0.0.0.0
  listen_port: 8889
```

Then restart the services:

```bash
sudo systemctl restart imaging-capture.service imaging-health.service
```

## Verification

```bash
# Capture daemon running
sudo systemctl status imaging-capture.service

# Tail live logs
sudo journalctl -u imaging-capture.service -f

# Health endpoint
curl -s http://localhost:8889/health | jq
# {
#   "status": "ok",
#   "camera_ok": true,
#   "disk_pct": 12,
#   "last_frame_ts": 1776836644,
#   "mqtt_connected": true,
#   "tailscale_ok": true
# }

# Prometheus metrics
curl -s http://localhost:8889/metrics

# Verify inference timer
systemctl list-timers | grep imaging-inference
```

## Update procedure

This repo is designed to be pulled in-place:

```bash
cd ~/laminarforge-imaging-pi
git pull
./bootstrap.sh          # idempotent — updates services and venv
```

For unattended OS updates, the bootstrap configures `unattended-upgrades`
for security patches only. Kernel upgrades still require an operator reboot
(we do not want surprise reboots during a 96-hour kinetic run).

For the ML container, the `imaging-inference.timer` pulls
`ghcr.io/laminarforge-nonprofit/imaging-ml:latest` before each nightly run.

## Disaster recovery: rebuild a Pi from scratch in 30 minutes

1. Flash Pi OS Bookworm 64-bit to a fresh NVMe (5 min)
2. Boot, `ssh pi@...`, `git clone` this repo (2 min)
3. `export TAILSCALE_AUTH_KEY=...`; `./bootstrap.sh` (20 min apt + venv)
4. `scp` the latest `config.yml` from the Mac Mini's secret vault (1 min)
5. `sudo systemctl restart imaging-*` (< 10 s)
6. Curl the health endpoint; confirm `camera_ok`, `mqtt_connected`, `tailscale_ok` (1 min)

Images already captured up to the point of failure live in S3
(`s3://laminarforge-chipfarm-images/imaging/`) — nothing is lost if the
NVMe dies, because rotation pushes everything older than 30 days to S3
and the SQLite manifest is replicated nightly via `s3 sync`.

## Troubleshooting

### Camera not detected

```bash
libcamera-hello --list-cameras   # should show IMX477 on CSI-2
v4l2-ctl --list-devices          # should list /dev/video0
```

If empty: check CSI ribbon orientation, run `sudo raspi-config` >
Interface Options > Camera = enabled, reboot.

### MQTT disconnected

```bash
mosquitto_sub -h 100.119.87.128 -p 1883 -u lf-imaging -P '<pw>' -t 'gantry/#' -v
```

If this hangs: Tailscale is down (`sudo tailscale status`) or the broker
ACL does not yet include `lf-imaging` (add it on the Mac Mini).

### Tailscale down

```bash
sudo tailscale status
sudo tailscale up --authkey=tskey-... --hostname=laminarforge-imaging-$(hostname)
```

### Disk full

Rotation should kick in at 80 % but if it fails:

```bash
sudo -u laminarforge /opt/laminarforge/venv/bin/python \
  /opt/laminarforge/src/imaging_capture.py --rotate-now
```

## Layout

```
laminarforge-imaging-pi/
├── README.md                  # this file
├── bootstrap.sh               # one-shot install on fresh Pi 5
├── ansible/                   # Ansible playbook (fleet-scale alternative)
│   ├── site.yml
│   └── roles/
│       ├── base/
│       ├── tailscale/
│       ├── docker/
│       └── imaging/
├── services/                  # systemd units
│   ├── imaging-capture.service
│   ├── imaging-inference.service
│   ├── imaging-inference.timer
│   └── imaging-health.service
├── src/
│   ├── imaging_capture.py     # MQTT-driven camera daemon
│   ├── imaging_health.py      # /health + /metrics HTTP server
│   └── config.example.yml
├── docker-compose.yml         # optional containerised deploy
├── .github/workflows/ci.yml   # shellcheck, yamllint, pytest, systemd-analyze
└── .env.example
```

## Related artifacts and tickets

- **A-07C2AA94** — In-Incubator Imaging System Architecture spec (Option A gantry)
- **A-BCBDCDC3** — MQTT Broker + Telemetry Pipeline deployment on the Mac Mini
- **T-FB0E1362** — Imaging gantry CAD + architecture (parent)
- **T-DB0EA365** — MQTT broker
- **T-FC2C49F6** — this ticket (Pi 5 deployment bundle)

## License

Proprietary — LaminarForge nonprofit. See `LICENSE` if present; otherwise
contact ops@laminarforge.org.
