"""Session lifecycle: expiry sweeping and zombie-session prevention.

Regression coverage for the incident where several MARSUB clients showed
"connection lost" while another one still had control: an expired session used
to leave the session manager while its pilot sockets stayed open.  Those pilots
kept a stale session alive (commands still evaluated against its lease) but
never received another broadcast, so their participant list and telemetry
froze while video and the REST vehicle list kept working.
"""

from __future__ import annotations

import asyncio
import time

from fastapi.testclient import TestClient

from app import sessions as sessions_module
from app.sessions import PilotConn
from test_api import auth, create_session, login
from test_ws_control import recv_json


def pilot_url(session: dict) -> str:
    return f"/ws/pilot/{session['session_id']}?token={session['token']}"


def expire_current_session(client: TestClient, vehicle_id: str = "rov-01") -> None:
    """Push the vehicle's session past its TTL without waiting for the clock."""
    session = client.app.state.sessions.peek(vehicle_id)
    assert session is not None, "no session to expire"
    session.expires_at = time.time() - 1


def recv_close(pilot, limit: int = 50) -> dict:
    """Skip any queued frames and return the server-initiated close frame."""
    for _ in range(limit):
        message = pilot.receive()
        if message.get("type") == "websocket.close":
            return message
    raise AssertionError("socket was not closed by the server")


def wait_for_session_expired_audit(client: TestClient, admin_token: str, session_id: str) -> None:
    """The audit line is written right after the close frame, so poll for it."""
    for _ in range(40):
        events = client.get("/api/audit", headers=auth(admin_token)).json()["events"]
        if any(
            event["event"] == "session_expired" and event.get("session_id") == session_id
            for event in events
        ):
            return
        time.sleep(0.05)
    raise AssertionError(f"no session_expired audit written for {session_id}")


def test_replacing_an_expired_session_closes_its_pilot_sockets(client: TestClient) -> None:
    # Keep the sweeper out of the way: this exercises the lazy replacement path.
    client.app.state.settings.session_sweep_s = 3600.0

    token = login(client)["token"]
    session = create_session(client, token)

    with client.websocket_connect(pilot_url(session)) as pilot:
        recv_json(pilot, "session_state")
        expire_current_session(client)

        replacement = create_session(client, token)
        assert replacement["session_id"] != session["session_id"]

        assert recv_close(pilot)["code"] == 4001

    assert client.app.state.sessions.peek("rov-01").id == replacement["session_id"]


def test_expiry_sweeper_closes_pilot_sockets_and_writes_audit(client: TestClient) -> None:
    token = login(client)["token"]
    admin = login(client, "admin", "admin")["token"]
    session = create_session(client, token)

    with client.websocket_connect(pilot_url(session)) as pilot:
        recv_json(pilot, "session_state")
        expire_current_session(client)

        error = recv_json(pilot, "error", predicate=lambda m: m.get("code") == "session_expired")
        assert error["message"] == "session expired"
        assert recv_close(pilot)["code"] == 4001

    wait_for_session_expired_audit(client, admin, session["session_id"])


def test_expiry_sweeper_survives_a_failing_session(
    client: TestClient, monkeypatch
) -> None:
    """A failure while notifying one session must not stop the sweeper."""
    token = login(client)["token"]
    admin = login(client, "admin", "admin")["token"]
    manager = client.app.state.sessions
    original = manager.broadcast_json
    first = create_session(client, token)

    async def failing_broadcast(session, payload, _original=original):
        # Only the first session's expiry notification blows up.
        if session.id == first["session_id"] and payload.get("code") == "session_expired":
            raise RuntimeError("simulated broadcast failure")
        return await _original(session, payload)

    monkeypatch.setattr(manager, "broadcast_json", failing_broadcast)

    with client.websocket_connect(pilot_url(first)) as pilot:
        recv_json(pilot, "session_state")
        expire_current_session(client)
        # The error frame never made it out, but teardown must still happen.
        assert recv_close(pilot)["code"] == 4001
    wait_for_session_expired_audit(client, admin, first["session_id"])

    # The sweeper is still alive: the next expired session is swept as well.
    second = create_session(client, token)
    assert second["session_id"] != first["session_id"]
    with client.websocket_connect(pilot_url(second)) as pilot:
        recv_json(pilot, "session_state")
        expire_current_session(client)
        recv_json(pilot, "error", predicate=lambda m: m.get("code") == "session_expired")
        assert recv_close(pilot)["code"] == 4001
    wait_for_session_expired_audit(client, admin, second["session_id"])


class _RecordingSocket:
    """Minimal stand-in for a pilot WebSocket."""

    def __init__(self, send_error: Exception | None = None, stall: bool = False) -> None:
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self._send_error = send_error
        self._stall = stall

    async def send_json(self, payload) -> None:
        if self._stall:
            await asyncio.sleep(3600)
        if self._send_error is not None:
            raise self._send_error

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.close_code = code
        self.close_reason = reason


def test_pilot_that_stops_reading_is_disconnected(monkeypatch) -> None:
    """A send must be time-bounded: a wedged peer cannot hold the send lock."""
    socket = _RecordingSocket(stall=True)
    pilot = PilotConn(id="deadbeef", user="demo", ws=socket)
    monkeypatch.setattr(sessions_module, "PILOT_IO_TIMEOUT_S", 0.05)

    asyncio.run(pilot.send_json({"type": "state"}))

    assert socket.close_code == 4001


def test_pilot_with_a_broken_socket_is_disconnected() -> None:
    socket = _RecordingSocket(send_error=RuntimeError("connection reset"))
    pilot = PilotConn(id="cafebabe", user="demo", ws=socket)

    asyncio.run(pilot.send_json({"type": "state"}))

    assert socket.close_code == 4001


# ---------------------------------------------------------------------------
# Extension: the console asks "extend?" instead of being cut off silently
# ---------------------------------------------------------------------------


def test_creator_can_extend_their_session(client: TestClient) -> None:
    token = login(client)["token"]
    session = create_session(client, token)
    before = client.app.state.sessions.get(session["session_id"]).expires_at

    response = client.post(
        f"/api/sessions/{session['session_id']}/extend", headers=auth(token)
    )

    assert response.status_code == 200, response.text
    after = response.json()["expires_at"]
    assert after > before
    assert after >= time.time() + client.app.state.settings.session_ttl_s - 5


def test_extending_writes_audit_and_rearms_sweeper(client: TestClient) -> None:
    token = login(client)["token"]
    admin = login(client, "admin", "admin")["token"]
    session = create_session(client, token)

    # Almost expired: without extension the sweeper would close it within a tick.
    live = client.app.state.sessions.get(session["session_id"])
    live.expires_at = time.time() + 0.3

    response = client.post(
        f"/api/sessions/{session['session_id']}/extend", headers=auth(token)
    )
    assert response.status_code == 200, response.text

    time.sleep(0.7)  # sweeper interval is 0.2s in tests
    assert client.app.state.sessions.get(session["session_id"]) is not None

    events = client.get("/api/audit", headers=auth(admin)).json()["events"]
    assert any(
        e["event"] == "session_extend" and e.get("session_id") == session["session_id"]
        for e in events
    )


def test_pilots_receive_the_extended_expiry(client: TestClient) -> None:
    token = login(client)["token"]
    session = create_session(client, token)

    with client.websocket_connect(pilot_url(session)) as pilot:
        recv_json(pilot, "session_state")
        response = client.post(
            f"/api/sessions/{session['session_id']}/extend", headers=auth(token)
        )
        assert response.status_code == 200, response.text
        state = recv_json(
            pilot, "state", predicate=lambda m: m.get("reason") == "session_extended"
        )
        assert state["session"]["expires_at"] == response.json()["expires_at"]


def test_extending_is_denied_for_outsiders(client: TestClient) -> None:
    """Neither a stranger nor an unattached user may extend someone's session."""
    admin = login(client, "admin", "admin")["token"]
    session = create_session(client, admin)  # created by admin

    # demo is signed in but is neither the creator nor attached as a pilot.
    demo = login(client)["token"]
    response = client.post(
        f"/api/sessions/{session['session_id']}/extend", headers=auth(demo)
    )
    assert response.status_code == 403

    missing = client.post(
        "/api/sessions/0000000000000000/extend", headers=auth(demo)
    )
    assert missing.status_code == 404

    # The denied attempts never moved the deadline.
    assert (
        client.app.state.sessions.get(session["session_id"]).created_by == "admin"
    )
