#!/usr/bin/env python3
"""
imaging_health.py — /health + /metrics HTTP server for the imaging Pi.

Reads the touch-files written by imaging_capture.py to infer liveness
without needing IPC between processes. Also directly checks Tailscale,
disk usage, and the camera node.

Endpoints:
  GET /health  -> JSON {status, camera_ok, disk_pct, last_frame_ts,
                         mqtt_connected, tailscale_ok}
  GET /metrics -> Prometheus text format

Run as a systemd service (see services/imaging-health.service).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

LOG = logging.getLogger("imaging_health")

DEFAULT_CONFIG_PATH = "/etc/laminarforge/config.yml"
STATE_DIR_CANDIDATES = [
    Path("/run/laminarforge"),
    Path("/tmp/laminarforge"),
]


def _state_dir() -> Path:
    for p in STATE_DIR_CANDIDATES:
        if p.exists():
            return p
    return STATE_DIR_CANDIDATES[0]


def _read_touch(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _bool_from_touch(path: Path) -> bool:
    v = _read_touch(path)
    return v == "1"


def check_tailscale() -> bool:
    """Return True if tailscale reports at least one connected peer."""
    try:
        r = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True, text=True, timeout=3,
        )
        if r.returncode != 0:
            return False
        data = json.loads(r.stdout)
        backend = data.get("BackendState", "")
        return backend == "Running"
    except (subprocess.SubprocessError, FileNotFoundError, json.JSONDecodeError):
        return False


def check_camera_node(cfg: dict) -> bool:
    """Check the /run touch-file first, then fall back to checking the device node."""
    state = _state_dir()
    if (state / "camera_ok").exists():
        return _bool_from_touch(state / "camera_ok")
    # Fall back to simply looking for /dev/video0
    return os.path.exists("/dev/video0")


def gather_health(cfg: dict) -> dict:
    state = _state_dir()
    image_root = cfg.get("storage", {}).get("image_root",
                                             "/var/lib/laminarforge/images")
    try:
        usage = shutil.disk_usage(image_root)
        disk_percent = int(100 * usage.used / usage.total)
    except (OSError, FileNotFoundError):
        disk_percent = -1

    last_frame_raw = _read_touch(state / "last_frame_ts")
    try:
        last_frame_ts = int(last_frame_raw) if last_frame_raw else None
    except ValueError:
        last_frame_ts = None

    mqtt_connected = _bool_from_touch(state / "mqtt_connected")
    camera_ok = check_camera_node(cfg)
    tailscale_ok = check_tailscale()

    status = "ok"
    if not camera_ok or not mqtt_connected or not tailscale_ok:
        status = "degraded"
    if disk_percent < 0 or disk_percent >= 95:
        status = "error"

    return {
        "status": status,
        "hostname": socket.gethostname(),
        "camera_ok": camera_ok,
        "disk_pct": disk_percent,
        "last_frame_ts": last_frame_ts,
        "last_frame_age_s": (int(time.time()) - last_frame_ts)
                            if last_frame_ts else None,
        "mqtt_connected": mqtt_connected,
        "tailscale_ok": tailscale_ok,
        "now": int(time.time()),
    }


def prometheus_metrics(h: dict) -> str:
    """Render a very small Prometheus exposition payload."""
    lines: list[str] = []

    def metric(name: str, value: float, typ: str = "gauge",
               help_text: str = "") -> None:
        if help_text:
            lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {typ}")
        lines.append(f"{name} {value}")

    def b(v: bool) -> int:
        return 1 if v else 0

    metric("laminarforge_imaging_up", 1,
           help_text="1 if the health server is responding")
    metric("laminarforge_imaging_camera_ok", b(h.get("camera_ok", False)),
           help_text="1 if the camera is detected and healthy")
    metric("laminarforge_imaging_mqtt_connected",
           b(h.get("mqtt_connected", False)),
           help_text="1 if the MQTT client is currently connected")
    metric("laminarforge_imaging_tailscale_ok",
           b(h.get("tailscale_ok", False)),
           help_text="1 if Tailscale reports BackendState=Running")
    if h.get("disk_pct", -1) >= 0:
        metric("laminarforge_imaging_disk_pct", h["disk_pct"],
               help_text="Image root filesystem usage percent")
    if h.get("last_frame_ts") is not None:
        metric("laminarforge_imaging_last_frame_ts", h["last_frame_ts"],
               help_text="Unix seconds of most recent frame capture")
    if h.get("last_frame_age_s") is not None:
        metric("laminarforge_imaging_last_frame_age_s", h["last_frame_age_s"],
               help_text="Seconds since most recent frame")
    return "\n".join(lines) + "\n"


# ---------- HTTP ----------

class HealthHandler(BaseHTTPRequestHandler):
    cfg: dict = {}

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        LOG.debug("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, code: int, text: str, ctype: str = "text/plain") -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            h = gather_health(self.cfg)
            code = 200 if h["status"] != "error" else 503
            self._send_json(code, h)
            return
        if self.path == "/metrics":
            h = gather_health(self.cfg)
            self._send_text(200, prometheus_metrics(h),
                            ctype="text/plain; version=0.0.4")
            return
        if self.path == "/":
            self._send_text(200, "laminarforge-imaging-pi health — see /health or /metrics\n")
            return
        self._send_text(404, "not found\n")


def serve(cfg_path: str, host: str | None = None, port: int | None = None) -> int:
    with open(cfg_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    host = host or raw.get("health", {}).get("listen_host", "0.0.0.0")
    port = port or int(raw.get("health", {}).get("listen_port", 8889))

    HealthHandler.cfg = raw
    server = ThreadingHTTPServer((host, port), HealthHandler)
    LOG.info("imaging-health listening on %s:%d", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("interrupt, shutting down")
    finally:
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="LaminarForge imaging health server")
    ap.add_argument("--config", default=os.environ.get("LF_CONFIG", DEFAULT_CONFIG_PATH))
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    return serve(args.config, args.host, args.port)


if __name__ == "__main__":
    sys.exit(main())
