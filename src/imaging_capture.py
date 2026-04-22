#!/usr/bin/env python3
"""
imaging_capture.py — MQTT-driven camera daemon for the LaminarForge
in-incubator imaging Pi.

On `gantry/position` messages, capture a still via picamera2 (or Basler
on production), save as 16-bit TIFF to /var/lib/laminarforge/images/<chip>/,
record a row in the SQLite manifest, and publish `imaging/new-frame`.

Also handles automatic rotation to S3 when local disk exceeds the
configured threshold.

Run as a systemd service (see services/imaging-capture.service).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

import numpy as np
import yaml

# paho-mqtt is required; picamera2/boto3/tifffile are imported lazily so
# this module can be imported under tests that don't have them.
import paho.mqtt.client as mqtt

LOG = logging.getLogger("imaging_capture")

# ---------- Config ----------

DEFAULT_CONFIG_PATH = "/etc/laminarforge/config.yml"


@dataclass
class CaptureConfig:
    mqtt: dict
    camera: dict
    storage: dict
    health: dict
    logging_level: str

    @classmethod
    def load(cls, path: str) -> "CaptureConfig":
        with open(path, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        return cls(
            mqtt=raw.get("mqtt", {}),
            camera=raw.get("camera", {}),
            storage=raw.get("storage", {}),
            health=raw.get("health", {}),
            logging_level=(raw.get("logging", {}) or {}).get("level", "INFO"),
        )


# ---------- Camera drivers ----------

class CameraDriver:
    """Abstract camera interface; instantiate via get_driver(cfg)."""

    def capture(self) -> np.ndarray:
        raise NotImplementedError

    def close(self) -> None:
        pass

    @property
    def ok(self) -> bool:
        return False


class MockCamera(CameraDriver):
    """Deterministic test pattern — used in CI and when no camera is attached."""

    def __init__(self, cfg: dict):
        self.w = int(cfg.get("still_width", 640))
        self.h = int(cfg.get("still_height", 480))

    def capture(self) -> np.ndarray:
        # Ramp + noise; 16-bit so the TIFF writer stays happy
        x = np.linspace(0, 65535, self.w, dtype=np.uint16)
        frame = np.tile(x, (self.h, 1))
        return frame

    @property
    def ok(self) -> bool:
        return True


class Picamera2Driver(CameraDriver):
    """Pi HQ camera via picamera2."""

    def __init__(self, cfg: dict):
        from picamera2 import Picamera2  # type: ignore

        self.cam = Picamera2()
        config = self.cam.create_still_configuration(
            main={
                "size": (int(cfg.get("still_width", 4056)),
                         int(cfg.get("still_height", 3040))),
                "format": "RGB888",
            }
        )
        self.cam.configure(config)
        self.cam.set_controls({
            "ExposureTime": int(cfg.get("exposure_us", 500000)),
            "AnalogueGain": float(cfg.get("gain", 1.0)),
        })
        self.cam.start()
        time.sleep(0.2)

    def capture(self) -> np.ndarray:
        arr = self.cam.capture_array("main")
        # Convert 8-bit RGB to 16-bit luminance if the cfg asked for raw tiff
        if arr.dtype == np.uint8:
            # Rec.709 luma; keep 16-bit headroom
            luma = (0.2126 * arr[..., 0] + 0.7152 * arr[..., 1]
                    + 0.0722 * arr[..., 2]).astype(np.uint16) * 257
            return luma
        return arr

    def close(self) -> None:
        try:
            self.cam.stop()
            self.cam.close()
        except Exception:  # pragma: no cover
            pass

    @property
    def ok(self) -> bool:
        try:
            return bool(self.cam.camera_controls)
        except Exception:
            return False


class BaslerDriver(CameraDriver):  # pragma: no cover — hardware-only
    """Basler daA1920-30um over USB3 (production)."""

    def __init__(self, cfg: dict):
        from pypylon import pylon  # type: ignore
        self.pylon = pylon
        tlf = pylon.TlFactory.GetInstance()
        self.cam = pylon.InstantCamera(tlf.CreateFirstDevice())
        self.cam.Open()
        self.cam.ExposureTime.SetValue(float(cfg.get("exposure_us", 500000)))
        self.cam.Gain.SetValue(float(cfg.get("gain_db", 0.0)))
        self.cam.StartGrabbing(pylon.GrabStrategy_LatestImageOnly)

    def capture(self) -> np.ndarray:
        result = self.cam.RetrieveResult(2000, self.pylon.TimeoutHandling_ThrowException)
        try:
            if not result.GrabSucceeded():
                raise RuntimeError("Basler grab failed")
            arr = result.Array
        finally:
            result.Release()
        return arr

    def close(self) -> None:
        try:
            self.cam.StopGrabbing()
            self.cam.Close()
        except Exception:
            pass

    @property
    def ok(self) -> bool:
        try:
            return self.cam.IsGrabbing()
        except Exception:
            return False


def get_driver(cfg: dict) -> CameraDriver:
    name = (cfg.get("driver") or "mock").lower()
    if name == "picamera2":
        return Picamera2Driver(cfg)
    if name == "basler":
        return BaslerDriver(cfg)
    if name == "mock":
        return MockCamera(cfg)
    raise ValueError(f"Unknown camera driver: {name}")


# ---------- Storage ----------

def init_manifest(db_path: str) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS frames (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_utc        REAL NOT NULL,
                chip_id       TEXT NOT NULL,
                path          TEXT NOT NULL,
                s3_uri        TEXT,
                width         INTEGER,
                height        INTEGER,
                exposure_us   INTEGER,
                gain          REAL,
                gantry_x      REAL,
                gantry_y      REAL,
                gantry_z      REAL,
                mode          TEXT,
                rotated       INTEGER DEFAULT 0
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_frames_chip_ts ON frames(chip_id, ts_utc)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_frames_ts ON frames(ts_utc)")
        con.commit()
    finally:
        con.close()


def record_frame(db_path: str, row: dict) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            """
            INSERT INTO frames (ts_utc, chip_id, path, width, height,
                                exposure_us, gain, gantry_x, gantry_y,
                                gantry_z, mode)
            VALUES (:ts_utc, :chip_id, :path, :width, :height,
                    :exposure_us, :gain, :gantry_x, :gantry_y,
                    :gantry_z, :mode)
            """,
            row,
        )
        con.commit()
    finally:
        con.close()


def disk_pct(path: str) -> int:
    usage = shutil.disk_usage(path)
    return int(100 * usage.used / usage.total)


def rotate_to_s3(cfg: dict, db_path: str, logger: logging.Logger) -> int:
    """Move oldest un-rotated frames to S3 until disk < (max_disk_pct - 10)."""
    target_pct = max(0, int(cfg.get("max_disk_pct", 80)) - 10)
    image_root = cfg.get("image_root", "/var/lib/laminarforge/images")
    if disk_pct(image_root) <= target_pct:
        return 0

    try:
        import boto3  # type: ignore
    except ImportError:
        logger.warning("boto3 not installed; cannot rotate to S3")
        return 0

    bucket = cfg.get("s3_bucket")
    prefix = cfg.get("s3_prefix", "imaging/")
    profile = cfg.get("aws_profile")
    if not bucket:
        logger.warning("No S3 bucket configured; skipping rotation")
        return 0

    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    s3 = session.client("s3")

    rotated_count = 0
    con = sqlite3.connect(db_path)
    try:
        while disk_pct(image_root) > target_pct:
            cur = con.execute(
                "SELECT id, chip_id, path FROM frames WHERE rotated=0 "
                "ORDER BY ts_utc ASC LIMIT 1"
            )
            row = cur.fetchone()
            if row is None:
                break
            frame_id, chip_id, local_path = row
            if not os.path.exists(local_path):
                con.execute("UPDATE frames SET rotated=1 WHERE id=?", (frame_id,))
                con.commit()
                continue
            key = f"{prefix}{chip_id}/{os.path.basename(local_path)}"
            try:
                s3.upload_file(local_path, bucket, key)
            except Exception as exc:
                logger.error("S3 upload failed for %s: %s", local_path, exc)
                break
            s3_uri = f"s3://{bucket}/{key}"
            con.execute(
                "UPDATE frames SET rotated=1, s3_uri=? WHERE id=?",
                (s3_uri, frame_id),
            )
            con.commit()
            try:
                os.remove(local_path)
            except OSError:
                pass
            rotated_count += 1
    finally:
        con.close()
    logger.info("Rotated %d frames to S3", rotated_count)
    return rotated_count


# ---------- Capture orchestration ----------

class CaptureDaemon:
    def __init__(self, cfg: CaptureConfig):
        self.cfg = cfg
        self.driver = get_driver(cfg.camera)
        self.image_root = Path(cfg.storage.get("image_root",
                                               "/var/lib/laminarforge/images"))
        self.image_root.mkdir(parents=True, exist_ok=True)
        self.manifest_db = cfg.storage.get("manifest_db",
                                           "/var/lib/laminarforge/manifest.db")
        init_manifest(self.manifest_db)

        # State shared with health server via disk touch-files
        self.state_dir = Path("/run/laminarforge")
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            self.state_dir = Path("/tmp/laminarforge")
            self.state_dir.mkdir(parents=True, exist_ok=True)
        self.last_frame_path = self.state_dir / "last_frame_ts"
        self.mqtt_connected_path = self.state_dir / "mqtt_connected"
        self.camera_ok_path = self.state_dir / "camera_ok"

        # MQTT client
        mqc = cfg.mqtt
        client_id = mqc.get("client_id", "laminarforge-imaging-pi")
        # paho-mqtt v2 requires callback_api_version
        try:
            self.client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=client_id,
            )
        except AttributeError:
            self.client = mqtt.Client(client_id=client_id)
        if mqc.get("username"):
            self.client.username_pw_set(mqc["username"], mqc.get("password"))
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.subscribe_topic = mqc.get("subscribe_topic", "gantry/position")
        self.publish_topic = mqc.get("publish_topic", "imaging/new-frame")
        self.qos = int(mqc.get("qos", 1))

        self._stop = threading.Event()
        self._camera_ok_write(self.driver.ok)

    # ---- state helpers ----
    def _camera_ok_write(self, ok: bool) -> None:
        try:
            self.camera_ok_path.write_text("1" if ok else "0")
        except OSError:
            pass

    def _mqtt_connected_write(self, ok: bool) -> None:
        try:
            self.mqtt_connected_path.write_text("1" if ok else "0")
        except OSError:
            pass

    def _last_frame_write(self, ts: float) -> None:
        try:
            self.last_frame_path.write_text(str(int(ts)))
        except OSError:
            pass

    # ---- MQTT callbacks ----
    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        ok = int(getattr(reason_code, "value", reason_code)) == 0
        LOG.info("MQTT connected: rc=%s", reason_code)
        self._mqtt_connected_write(ok)
        if ok:
            client.subscribe(self.subscribe_topic, qos=self.qos)

    def _on_disconnect(self, client, userdata, *args, **kwargs):
        LOG.warning("MQTT disconnected")
        self._mqtt_connected_write(False)

    def _on_message(self, client, userdata, msg):
        LOG.info("MQTT message on %s: %d bytes", msg.topic, len(msg.payload))
        try:
            payload = json.loads(msg.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            LOG.error("Bad MQTT payload: %s", exc)
            return
        try:
            self.handle_gantry_position(payload)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("handle_gantry_position failed: %s", exc)

    # ---- capture logic ----
    def handle_gantry_position(self, payload: dict) -> dict:
        chip_id = str(payload.get("chip_id", "unknown"))
        ts = time.time()
        arr = self.driver.capture()
        self._camera_ok_write(self.driver.ok)

        # Ensure chip dir exists
        chip_dir = self.image_root / chip_id
        chip_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{int(ts * 1000)}.tif"
        fpath = chip_dir / fname

        # Write 16-bit TIFF
        try:
            import tifffile  # type: ignore
            tifffile.imwrite(str(fpath), arr.astype(np.uint16))
        except ImportError:
            # Fall back to raw numpy save — should never happen in prod
            np.save(str(fpath).replace(".tif", ".npy"), arr)
            fpath = Path(str(fpath).replace(".tif", ".npy"))

        row = {
            "ts_utc": ts,
            "chip_id": chip_id,
            "path": str(fpath),
            "width": int(arr.shape[1]),
            "height": int(arr.shape[0]),
            "exposure_us": int(self.cfg.camera.get("exposure_us", 0)),
            "gain": float(self.cfg.camera.get("gain", 1.0)),
            "gantry_x": float(payload.get("x", 0.0)),
            "gantry_y": float(payload.get("y", 0.0)),
            "gantry_z": float(payload.get("z", 0.0)),
            "mode": str(payload.get("mode", "brightfield")),
        }
        record_frame(self.manifest_db, row)
        self._last_frame_write(ts)

        # Publish downstream
        out = {
            "ts": ts,
            "chip_id": chip_id,
            "path": str(fpath),
            "width": row["width"],
            "height": row["height"],
            "mode": row["mode"],
        }
        self.client.publish(self.publish_topic, json.dumps(out), qos=self.qos)
        LOG.info("Captured %s -> %s", chip_id, fpath)

        # Rotate if needed
        if disk_pct(str(self.image_root)) >= int(self.cfg.storage.get("max_disk_pct", 80)):
            rotate_to_s3(self.cfg.storage, self.manifest_db, LOG)
        return out

    # ---- lifecycle ----
    def run(self) -> int:
        mqc = self.cfg.mqtt
        host = mqc.get("host", "127.0.0.1")
        port = int(mqc.get("port", 1883))
        keepalive = int(mqc.get("keepalive_sec", 30))

        LOG.info("Connecting to MQTT %s:%d as %s", host, port, mqc.get("username"))
        try:
            self.client.connect(host, port, keepalive=keepalive)
        except Exception as exc:  # noqa: BLE001
            LOG.error("MQTT connect failed: %s — will retry in loop", exc)
            self._mqtt_connected_write(False)
        self.client.loop_start()

        # Install signal handlers
        def _handle_stop(signum, frame):
            LOG.info("Signal %s received; shutting down", signum)
            self._stop.set()
        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)

        while not self._stop.is_set():
            time.sleep(1.0)

        LOG.info("Stopping MQTT loop + camera")
        self.client.loop_stop()
        self.client.disconnect()
        self.driver.close()
        return 0


# ---------- Entry point ----------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="LaminarForge imaging capture daemon")
    ap.add_argument("--config", default=os.environ.get("LF_CONFIG", DEFAULT_CONFIG_PATH))
    ap.add_argument("--rotate-now", action="store_true",
                    help="Force an S3 rotation pass and exit")
    args = ap.parse_args(argv)

    cfg = CaptureConfig.load(args.config)
    logging.basicConfig(
        level=getattr(logging, cfg.logging_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    if args.rotate_now:
        init_manifest(cfg.storage.get("manifest_db",
                                      "/var/lib/laminarforge/manifest.db"))
        n = rotate_to_s3(cfg.storage,
                         cfg.storage.get("manifest_db",
                                         "/var/lib/laminarforge/manifest.db"),
                         LOG)
        print(json.dumps({"rotated": n}))
        return 0

    daemon = CaptureDaemon(cfg)
    return daemon.run()


if __name__ == "__main__":
    sys.exit(main())
