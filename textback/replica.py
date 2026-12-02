"""Google Cloud Storage replica management for SQLite.
Supports cold-start restore and continuous background sync using Google Application Default Credentials (ADC)
or Cloud Run / GCE instance metadata.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("textback.replica")


def get_gcs_token() -> str | None:
    """Obtain a Google OAuth2 access token via Cloud Run metadata server or local ADC."""
    # 1. Cloud Run / GCE metadata server
    try:
        req = urllib.request.Request(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
        )
        with urllib.request.urlopen(req, timeout=1) as resp:
            data = json.loads(resp.read().decode())
            return data.get("access_token")
    except Exception:
        pass

    # 2. Local Application Default Credentials (ADC)
    candidates = [
        os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", ""),
        os.path.expandvars(r"%APPDATA%\gcloud\application_default_credentials.json"),
        os.path.expanduser("~/.config/gcloud/application_default_credentials.json"),
    ]
    for p in candidates:
        if p and os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    adc = json.load(f)
                if "refresh_token" in adc:
                    params = urllib.parse.urlencode({
                        "client_id": adc["client_id"],
                        "client_secret": adc["client_secret"],
                        "refresh_token": adc["refresh_token"],
                        "grant_type": "refresh_token",
                    }).encode("utf-8")
                    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=params, method="POST")
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        res = json.loads(resp.read().decode())
                        return res.get("access_token")
            except Exception as exc:
                log.debug("ADC candidate %s failed: %s", p, exc)
    return None


def restore_from_gcs(db_path: str | Path, bucket: str, object_name: str = "snapshots/textback.sqlite3") -> bool:
    """Restore SQLite database from GCS on cold start if local file is missing.
    Returns True if a replica was restored, False otherwise.
    """
    path = Path(db_path)
    if path.exists() and path.stat().st_size > 0:
        log.info("[REPLICA] Local database already exists at %s; skipping cold-start restore.", path)
        return False

    token = get_gcs_token()
    if not token:
        log.warning("[REPLICA] No Google credentials available to restore from gs://%s/%s", bucket, object_name)
        return False

    dl_url = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{urllib.parse.quote(object_name, safe='')}?alt=media"
    req = urllib.request.Request(dl_url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read()
            if not data:
                return False
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_target = path.with_suffix(".restoring.tmp")
            tmp_target.write_bytes(data)
            # Remove any stale shm/wal sidecars
            for sidecar in (path.with_name(path.name + "-shm"), path.with_name(path.name + "-wal")):
                if sidecar.exists():
                    try:
                        sidecar.unlink()
                    except OSError:
                        pass
            if path.exists():
                path.unlink()
            tmp_target.replace(path)
            log.info(
                "[REPLICA] Cold start restore complete: restored %d bytes from gs://%s/%s to %s",
                len(data),
                bucket,
                object_name,
                path,
            )
            print(f"[REPLICA] Cold start restore complete: restored {len(data)} bytes from gs://{bucket}/{object_name}")
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            log.info("[REPLICA] No existing replica at gs://%s/%s (fresh first start).", bucket, object_name)
            return False
        log.warning("[REPLICA] Failed to download replica from GCS (HTTP %d): %s", exc.code, exc)
        return False
    except Exception as exc:
        log.warning("[REPLICA] Unexpected error downloading replica from GCS: %s", exc)
        return False


def sync_to_gcs(db_path: str | Path, bucket: str, object_name: str = "snapshots/textback.sqlite3") -> bool:
    """Atomically snapshot local SQLite database and upload to GCS replica."""
    path = Path(db_path)
    if not path.exists():
        return False

    token = get_gcs_token()
    if not token:
        log.warning("[REPLICA] No Google credentials available to sync to gs://%s/%s", bucket, object_name)
        return False

    # Create a consistent online backup using SQLite backup API to avoid reading partial WAL writes
    tmp_backup = path.with_suffix(".sync_snapshot.tmp")
    try:
        src = sqlite3.connect(str(path))
        dst = sqlite3.connect(str(tmp_backup))
        src.backup(dst)
        dst.close()
        src.close()
        payload = tmp_backup.read_bytes()
    except Exception as exc:
        log.warning("[REPLICA] Failed to create consistent online backup: %s", exc)
        return False
    finally:
        if tmp_backup.exists():
            try:
                tmp_backup.unlink()
            except OSError:
                pass

    upload_url = f"https://storage.googleapis.com/upload/storage/v1/b/{bucket}/o?uploadType=media&name={urllib.parse.quote(object_name, safe='')}"
    req = urllib.request.Request(
        upload_url,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            log.info("[REPLICA] Synced %d bytes to gs://%s/%s (HTTP %d)", len(payload), bucket, object_name, resp.status)
            return True
    except Exception as exc:
        log.warning("[REPLICA] Failed to upload replica to GCS: %s", exc)
        return False


class ReplicationManager:
    """Manages periodic and on-demand syncing to GCS in the background."""

    def __init__(self, db_path: str | Path, bucket: str, object_name: str = "snapshots/textback.sqlite3") -> None:
        self.db_path = Path(db_path)
        self.bucket = bucket
        self.object_name = object_name
        self._lock = threading.Lock()
        self._pending = False
        self._closed = False
        self._thread: threading.Thread | None = None

    def trigger_sync(self) -> None:
        """Schedule an asynchronous sync."""
        with self._lock:
            self._pending = True
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._worker, daemon=True)
                self._thread.start()

    def sync_now(self) -> bool:
        """Perform an immediate synchronous sync (e.g. before shutdown)."""
        with self._lock:
            self._pending = False
            return sync_to_gcs(self.db_path, self.bucket, self.object_name)

    def _worker(self) -> None:
        while True:
            time.sleep(1.0)  # Debounce rapid writes
            with self._lock:
                if not self._pending:
                    break
                self._pending = False
            sync_to_gcs(self.db_path, self.bucket, self.object_name)
