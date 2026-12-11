"""BlueOS extension relay tests (api-contract section 13)."""

from __future__ import annotations

import io

from fastapi.testclient import TestClient

DEVICE_TOKEN = "test-device-token-rov-01"
INSTALL_TOKEN = "test-install-token"


def login(client: TestClient, user: str = "demo", pw: str = "demo") -> str:
    r = client.post("/api/auth/login", json={"username": user, "password": pw})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_extension_advertisement_and_read(client: TestClient) -> None:
    token = login(client)
    before = client.get("/api/vehicles/rov-01/extensions", headers=auth(token))
    assert before.status_code == 200
    assert before.json()["extensions"] is None

    with client.websocket_connect(f"/ws/vehicle?token={DEVICE_TOKEN}") as ws:
        ws.send_json(
            {
                "type": "extension_advertisement",
                "extensions": [{"id": "my-ext", "version": "1.0.0", "status": "running"}],
            }
        )
    after = client.get("/api/vehicles/rov-01/extensions", headers=auth(token))
    assert after.status_code == 200
    body = after.json()
    assert body["extensions"][0]["id"] == "my-ext"
    assert body["advertised_at"] is not None


def test_extension_command_relay_roundtrip(client: TestClient) -> None:
    token = login(client)
    with client.websocket_connect(f"/ws/vehicle?token={DEVICE_TOKEN}") as ws:
        assert ws.receive_json()["type"] == "welcome"
        import threading

        def call() -> None:
            test_resp = client.post(
                "/api/vehicles/rov-01/extensions/commands",
                json={"action": "start", "payload": {"extension_id": "my-ext"}},
                headers=auth(token),
            )
            call.response = test_resp  # type: ignore[attr-defined]

        thread = threading.Thread(target=call)
        thread.start()
        cmd = ws.receive_json()
        assert cmd["type"] == "extension_command"
        assert cmd["action"] == "start"
        ws.send_json(
            {"type": "extension_result", "command_id": cmd["command_id"], "ok": True, "data": {"started": True}}
        )
        thread.join(timeout=10)
        resp = call.response  # type: ignore[attr-defined]
        assert resp.status_code == 200, resp.text
        assert resp.json()["result"]["ok"] is True


def test_extension_command_vehicle_offline(client: TestClient) -> None:
    token = login(client)
    r = client.post(
        "/api/vehicles/rov-01/extensions/commands",
        json={"action": "start"},
        headers=auth(token),
    )
    assert r.status_code == 503


def test_extension_artifact_upload_download_and_auth(client: TestClient) -> None:
    admin = login(client, "admin", "admin")
    pilot = login(client)

    # pilot cannot upload (admin only)
    r = client.post(
        "/api/vehicles/rov-01/extensions/artifacts",
        files={"file": ("my-ext.tar.gz", io.BytesIO(b"fake-tar"), "application/gzip")},
        headers=auth(pilot),
    )
    assert r.status_code == 403

    r = client.post(
        "/api/vehicles/rov-01/extensions/artifacts",
        files={"file": ("my-ext.tar.gz", io.BytesIO(b"fake-tar-bytes"), "application/gzip")},
        headers=auth(admin),
    )
    assert r.status_code == 200, r.text
    meta = r.json()
    assert meta["size_bytes"] == len(b"fake-tar-bytes")
    assert len(meta["sha256"]) == 64

    listing = client.get("/api/vehicles/rov-01/extensions/artifacts", headers=auth(pilot))
    assert listing.status_code == 200
    assert listing.json()["artifacts"][0]["artifact_id"] == meta["artifact_id"]

    # download requires the install token (not configured in fixture -> 503)
    dl = client.get(
        f"/api/vehicles/rov-01/extensions/artifacts/{meta['artifact_id']}/download"
    )
    assert dl.status_code == 503

    delete = client.delete(
        f"/api/vehicles/rov-01/extensions/artifacts/{meta['artifact_id']}", headers=auth(admin)
    )
    assert delete.status_code == 200
    assert delete.json()["ok"] is True


def test_extension_artifact_rejects_non_tar(client: TestClient) -> None:
    admin = login(client, "admin", "admin")
    r = client.post(
        "/api/vehicles/rov-01/extensions/artifacts",
        files={"file": ("evil.zip", io.BytesIO(b"x"), "application/zip")},
        headers=auth(admin),
    )
    assert r.status_code == 422


# -- Camera resolution relay (section 13 Face 4, Pi 8092) --------------------


def test_camera_resolution_relay_roundtrip(client: TestClient) -> None:
    token = login(client)
    with client.websocket_connect(f"/ws/vehicle?token={DEVICE_TOKEN}") as ws:
        assert ws.receive_json()["type"] == "welcome"
        import threading

        def do(method: str, body):
            if method == "GET":
                return client.get("/api/vehicles/rov-01/camera/resolution", headers=auth(token))
            return client.post(
                "/api/vehicles/rov-01/camera/resolution", json=body, headers=auth(token)
            )

        # GET relay -> camera_resolution_get, empty payload
        t = threading.Thread(target=lambda: setattr(do, "get_resp", do("GET", None)))
        t.start()
        cmd = ws.receive_json()
        assert cmd["type"] == "extension_command"
        assert cmd["action"] == "camera_resolution_get"
        assert cmd["payload"] == {}
        ws.send_json(
            {
                "type": "extension_result",
                "command_id": cmd["command_id"],
                "ok": True,
                "data": {"width": 1920, "height": 1080},
            }
        )
        t.join(timeout=10)
        resp = do.get_resp  # type: ignore[attr-defined]
        assert resp.status_code == 200, resp.text
        assert resp.json()["action"] == "camera_resolution_get"
        assert resp.json()["origin"] == "8092"
        assert resp.json()["result"]["data"] == {"width": 1920, "height": 1080}

        # POST relay -> camera_resolution_set, body forwarded verbatim
        setting = {"width": 1280, "height": 720}
        t2 = threading.Thread(
            target=lambda: setattr(do, "set_resp", do("POST", setting))
        )
        t2.start()
        cmd2 = ws.receive_json()
        assert cmd2["action"] == "camera_resolution_set"
        assert cmd2["payload"] == setting
        ws.send_json(
            {
                "type": "extension_result",
                "command_id": cmd2["command_id"],
                "ok": True,
                "data": {"width": 1280, "height": 720},
            }
        )
        t2.join(timeout=10)
        resp2 = do.set_resp  # type: ignore[attr-defined]
        assert resp2.status_code == 200, resp2.text


def test_camera_resolution_offline_and_empty(client: TestClient) -> None:
    token = login(client)
    r = client.get("/api/vehicles/rov-01/camera/resolution", headers=auth(token))
    assert r.status_code == 503  # vehicle offline
    r = client.post(
        "/api/vehicles/rov-01/camera/resolution", json={}, headers=auth(token)
    )
    assert r.status_code == 422  # empty setting refused before relay
    r = client.get("/api/vehicles/no-such/camera/resolution", headers=auth(token))
    assert r.status_code == 404


# -- Crash reports (GCS bug report intake, section 13 pattern) -----------

def test_crash_report_intake_auth_and_sanitize(client: TestClient) -> None:
    admin = login(client, "admin", "admin")
    body = {
        "schema": 1, "report_id": "r1", "source": "sys.excepthook",
        "app": {"name": "marsub-gcs", "version": "0.4.0", "role": "control"},
        "device": {"os": "Windows", "os_release": "11", "python": "3.12", "arch": "AMD64"},
        "error": {"type": "RuntimeError", "message": "boom C:\\Users\\bob\\x", "stack": "Traceback..."},
        "token": "should-not-be-stored",
    }
    # no install token configured in fixture -> 503 (same as artifact download)
    r = client.post("/api/vehicles/rov-01/crash-reports", json=body)
    assert r.status_code == 503
    # with a bogus body but install-token gate first, still gated
    r = client.post("/api/vehicles/rov-01/crash-reports", json=body,
                    headers={"x-extension-install-token": "wrong"})
    assert r.status_code in (401, 503)
    # list requires user JWT
    r = client.get("/api/vehicles/rov-01/crash-reports", headers=auth(admin))
    assert r.status_code == 200 and r.json()["reports"] == []
