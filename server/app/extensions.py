"""BlueOS extension remote-access relay (api-contract section 13).

RMCS is a *relay only* for extensions: the controlling authority is the Pi
onboard host (BlueOS companion API, planned port 8096). Three faces:

1. command relay -- REST calls are translated onto the vehicle WebSocket as
   ``extension_command`` JSON and the vehicle's ``extension_result`` reply is
   returned to the caller. RMCS never interprets the action; the agent on the
   Pi translates it to the onboard host API.
2. artifact delivery -- the operator uploads an extension package (``.tar.gz``)
   here instead of SFTP; the vehicle agent downloads it over this relay and
   verifies the recorded SHA-256 before handing it to the onboard host.
3. registration advertisement -- the vehicle pushes its installed-extension
   list/status (``extension_advertisement`` over the vehicle WebSocket, or an
   equivalent REST POST with the device token); RMCS stores the latest copy
   per vehicle and serves it to users (and forwards it to session pilots).

The agent-side placement (BlueOS Extension vs. other) is deliberately not
decided here; only the RMCS <-> onboard-host responsibility boundary lives in
this module and in ``docs/api-contract.md``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ARTIFACT_SUFFIXES = (".tar.gz", ".tgz")


class ExtensionStore:
    """In-memory advertisement/command state plus on-disk artifacts."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # vehicle_id -> {"extensions": [...], "ts": float}
        self._advertisements: dict[str, dict[str, Any]] = {}
        # command_id -> Future resolved by the vehicle's extension_result
        self._pending: dict[str, asyncio.Future] = {}

    # -- advertisements -----------------------------------------------------

    def record_advertisement(self, vehicle_id: str, extensions: Any) -> dict[str, Any]:
        if not isinstance(extensions, list):
            extensions = []
        entry = {"extensions": extensions, "ts": time.time()}
        self._advertisements[vehicle_id] = entry
        return entry

    def advertisement(self, vehicle_id: str) -> dict[str, Any] | None:
        return self._advertisements.get(vehicle_id)

    # -- command relay --------------------------------------------------------

    def register_command(self, command_id: str) -> asyncio.Future:
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[command_id] = fut
        return fut

    def resolve_command(self, command_id: str, payload: dict[str, Any]) -> bool:
        fut = self._pending.pop(command_id, None)
        if fut is None or fut.done():
            return False
        fut.set_result(payload)
        return True

    def drop_command(self, command_id: str) -> None:
        self._pending.pop(command_id, None)

    # -- artifacts --------------------------------------------------------------

    def _vehicle_dir(self, vehicle_id: str) -> Path:
        # vehicle_id comes from the provisioned registry, but never let a
        # path segment escape the store root.
        safe = "".join(c for c in vehicle_id if c.isalnum() or c in "-_") or "vehicle"
        path = self.root / safe
        path.mkdir(parents=True, exist_ok=True)
        return path

    def save_artifact(self, vehicle_id: str, filename: str, data: bytes) -> dict[str, Any]:
        artifact_id = secrets.token_hex(8)
        suffix = ".tar.gz" if filename.endswith(".tar.gz") else ".tgz"
        target = self._vehicle_dir(vehicle_id) / f"{artifact_id}{suffix}"
        target.write_bytes(data)
        meta = {
            "artifact_id": artifact_id,
            "vehicle_id": vehicle_id,
            "filename": filename,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "uploaded_at": time.time(),
        }
        (self._vehicle_dir(vehicle_id) / f"{artifact_id}.json").write_text(
            json.dumps(meta), encoding="utf-8"
        )
        return meta

    def list_artifacts(self, vehicle_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for meta_file in sorted(self._vehicle_dir(vehicle_id).glob("*.json")):
            try:
                out.append(json.loads(meta_file.read_text(encoding="utf-8")))
            except Exception:
                log.warning("ignoring unreadable artifact metadata %s", meta_file)
        return out

    def artifact_meta(self, vehicle_id: str, artifact_id: str) -> dict[str, Any] | None:
        for meta in self.list_artifacts(vehicle_id):
            if meta.get("artifact_id") == artifact_id:
                return meta
        return None

    def artifact_path(self, vehicle_id: str, artifact_id: str) -> Path | None:
        meta = self.artifact_meta(vehicle_id, artifact_id)
        if meta is None:
            return None
        for suffix in ARTIFACT_SUFFIXES:
            candidate = self._vehicle_dir(vehicle_id) / f"{artifact_id}{suffix}"
            if candidate.exists():
                return candidate
        return None

    # -- crash reports (GCS bug reports, section 13 pattern) -------------
    # Sanitized payloads only (stack/version/coarse device). Stored per
    # vehicle as JSON files; RMCS validates + strips unknown/secret keys.

    def save_crash_report(self, vehicle_id: str, report: dict[str, Any]) -> dict[str, Any]:
        from .crash_reports import sanitize_report
        clean = sanitize_report(report)
        report_id = clean.get("report_id") or secrets.token_hex(8)
        clean["report_id"] = report_id
        clean["vehicle_id"] = vehicle_id
        clean["received_at"] = time.time()
        target = self._vehicle_dir(vehicle_id) / f"crash-{report_id}.json"
        target.write_text(json.dumps(clean, ensure_ascii=False))
        return {"report_id": report_id, "vehicle_id": vehicle_id, "type": clean["error"]["type"]}

    def list_crash_reports(self, vehicle_id: str) -> list[dict[str, Any]]:
        out = []
        for f in sorted(self._vehicle_dir(vehicle_id).glob("crash-*.json"), reverse=True):
            try: out.append(json.loads(f.read_text(encoding="utf-8")))
            except Exception: log.warning("ignoring unreadable crash report %s", f)
        return out

    def delete_artifact(self, vehicle_id: str, artifact_id: str) -> bool:
        meta_file = self._vehicle_dir(vehicle_id) / f"{artifact_id}.json"
        if not meta_file.exists():
            return False
        for suffix in ARTIFACT_SUFFIXES:
            (self._vehicle_dir(vehicle_id) / f"{artifact_id}{suffix}").unlink(missing_ok=True)
        meta_file.unlink(missing_ok=True)
        return True


def new_command_id() -> str:
    return secrets.token_hex(8)
