# ROVOps API Contract

Single source of truth for the control-plane interface between the RMCS server,
pilot clients, and vehicle agents. Both `mars-rmcs` and `mars-gcs` track changes
against this document.

- Base URL (production): `https://rmcs.marsbot.kr`
- Base URL (local dev): `http://127.0.0.1:8080`
- Auth: JWT (HS256) for users; static device token for vehicles; session token
  for the pilot WebSocket.
- Control plane: JSON over REST + WebSocket. Binary MAVLink frames travel on the
  same WebSocket as raw bytes (separate from JSON text frames).

---

## 1. Authentication

### POST /api/auth/login

Request body (`LoginRequest`):

```json
{"username": "string", "password": "string"}
```

Response 200 (`LoginResponse`):

```json
{
  "token": "<jwt>",
  "user": "string",
  "role": "pilot" | "admin",
  "expires_in": 3600
}
```

Errors: `401 invalid credentials` (audited as `login_failed`).

JWT payload (`user` scope):

```json
{
  "sub": "<username>",
  "role": "pilot" | "admin",
  "scope": "user",
  "iat": <unix>,
  "exp": <unix>
}
```

### GET /api/me

Headers: `Authorization: Bearer <user-token>`.

Response 200:

```json
{"user": "string", "role": "pilot" | "admin", "exp": <unix>}
```

Errors: `401` (missing/invalid/wrong-scope token).

### Authorization header

All REST endpoints except `/healthz` and `/api/auth/login` require
`Authorization: Bearer <user JWT with scope=user>`.

---

## 2. Vehicles

### GET /api/vehicles

Headers: `Authorization: Bearer <user-token>`.

Response 200:

```json
{
  "vehicles": [
    {
      "id": "rov-01",
      "name": "BlueROV2 #1",
      "model": "BlueROV2 Heavy",
      "autopilot": "ArduSub",
      "site": "test-tank",
      "sysid": 1,
      "tags": ["tether", "blueos"],
      "online": true,
      "telemetry": {"mode": "STABILIZE", "...": "..."}
    }
  ]
}
```

Notes: device tokens are never returned. `online` reflects the live
`/ws/vehicle` connection. `telemetry` is the last snapshot pushed by the agent.

### GET /api/vehicles/{vehicle_id}

Same item shape as above (single object). `404` if unknown.

---


## 3. Sessions

### POST /api/sessions

Headers: `Authorization: Bearer <user-token>`.

Request body (`CreateSessionRequest`):

```json
{"vehicle_id": "rov-01"}
```

Response 200 (`CreateSessionResponse`):

```json
{
  "session_id": "<hex16>",
  "token": "<session jwt>",
  "ws_url": "/ws/pilot/{session_id}" ,
  "expires_at": <unix float>,
  "vehicle": { "...vehicle state..." },
  "command_ttl_ms": 500
}
```

Notes:
- One session per vehicle; repeated calls for the same vehicle/user reuse the
  existing session while it is alive.
- `token` is a `session`-scoped JWT bound to `sid=<session_id>` and
  `vid=<vehicle_id>`; it cannot be used for REST.
- `ws_url` is prefixed with `PUBLIC_WS_BASE` when configured.

Session JWT payload:

```json
{
  "sub": "<username>",
  "role": "pilot" | "admin",
  "scope": "session",
  "sid": "<session_id>",
  "vid": "<vehicle_id>",
  "iat": <unix>,
  "exp": <unix>
}
```

### Session lifetime

- A session lives `SESSION_TTL_S` (default 7200 s) after creation, and can be
  pushed out again with `POST /api/sessions/{session_id}/extend` (see below).
- The pilot console renders a live countdown from `expires_at` and, 10 minutes
  before expiry, shows an inline "extend?" prompt with a button instead of
  letting the session die silently. Expiry still happens if nobody extends —
  the sweeper remains the safety net for unattended sessions.
- Expiry is enforced by a sweeper running every `SESSION_SWEEP_S`
  (default 5 s). For each expired session it broadcasts
  `{"type":"error","code":"session_expired",...}`, sends a neutral burst when a
  lease was held, closes the pilot sockets (code 4001) and writes a
  `session_expired` audit record.
- `POST /api/sessions` for a vehicle whose session has already expired replaces
  it; the previous session's pilot sockets are closed (code 4001) too, so
  clients re-open a session instead of lingering on a dead one (a lingering
  socket would still be evaluated against the retired session's lease while
  receiving no further broadcasts).
- Pilot sockets are always disconnected whenever a session leaves the server —
  expiry, replacement or `DELETE` — so `state`, `telemetry` and the pilot list
  can never be served from a session the client can no longer join.

### GET /api/sessions/{session_id}

Headers: `Authorization: Bearer <user-token>`.

Response 200:

```json
{
  "session_id": "...",
  "vehicle_id": "rov-01",
  "created_at": <unix>,
  "expires_at": <unix>,
  "created_by": "demo",
  "lease_holder": "<pilot id or null>",
  "estop": false,
  "estop_by": null,
  "pilots": [{"id": "...", "user": "demo", "is_controller": false}],
  "vehicle": { "...vehicle state..." }
}
```

### DELETE /api/sessions/{session_id}

Headers: `Authorization: Bearer <user-token>`.

- Allowed for the session creator or an admin.
- On success broadcasts `{"type":"error","code":"session_closed",...}` to pilots,
  sends a neutral burst, closes pilot sockets (code 4001), and closes the session.

Response 200: `{"ok": true}`.

### POST /api/sessions/{session_id}/extend

Headers: `Authorization: Bearer <user-token>`.

Pushes the session's expiry out by a fresh `SESSION_TTL_S` from now. This is
the answer to the console's pre-expiry "extend?" prompt, so an operator is
never cut off mid-run by the sweeper without warning.

- Allowed for the session creator, a currently attached pilot, or an admin.
- Broadcasts `{"type":"state","reason":"session_extended","session":{...}}` to
  every pilot so all open consoles update their countdown.
- Writes a `session_extend` audit record.

Response 200: `{"ok": true, "session_id": "<id>", "expires_at": <unix float>}`.

Errors: `404` unknown/expired session, `403` not creator/pilot/admin.

### GET /api/sessions/{session_id}/audit

Headers: `Authorization: Bearer <user-token>`.

Query: `limit` (default 200, clamped 1..500).

Response 200: `{"events": [ ...audit records filtered by session_id... ]}`.

### GET /api/audit (admin only)

Headers: `Authorization: Bearer <admin-token>`.

Query: `limit` (default 200, clamped 1..500).

Response 200: `{"events": [ ...recent audit records... ]}`.

Errors: `403` if not admin.

---

## 4. Health

### GET /healthz

No auth.

Response 200:

```json
{
  "ok": true,
  "time": <unix float>,
  "vehicles_online": 0,
  "sessions": 0
}
```

---

## 5. WebSocket /ws/vehicle

Device WebSocket. Auth via `?token=<device-token>` (or `Authorization: Bearer`).

### Server -> vehicle: welcome

```json
{
  "type": "welcome",
  "protocol": 1,
  "server_time": <unix>,
  "vehicle_id": "rov-01",
  "command_ttl_ms": 500,
  "neutral_hz": 10.0
}
```

### Server -> vehicle: ping (every 5s)

```json
{"type": "ping", "ts": <unix>, "seq": <int>}
```

### Vehicle -> server: hello

```json
{
  "type": "hello",
  "sysid": 1,
  "compid": 1,
  "agent": {"name": "rovops-agent", "version": "...", "id": "...", "mavlink_endpoint": "..."},
  "video": {"whep_url": "...", "rtsp_url": "..."},
  "telemetry": {"mode": "STABILIZE", "armed": false, "...": "..."}
}
```

### Vehicle -> server: telemetry

```json
{"type": "telemetry", "data": {"mode": "...", "armed": false, "...": "..."}}
```

Server broadcasts to pilots: `{"type":"telemetry","vehicle_id":"rov-01","ts":<unix>,"data":{...}}`.

### Vehicle -> server: heartbeat

```json
{"type": "heartbeat", "data": {"mavlink_online": true, "estop": false, "mode": "...", "armed": false}}
```

Server broadcasts: `{"type":"vehicle_heartbeat","vehicle_id":"rov-01","ts":<unix>,"rtt_ms":<number>,"data":{...}}`.

### Vehicle -> server: pong

```json
{"type": "pong", "ts": <unix echo>}
```

### Vehicle -> server: log

```json
{"type": "log", "level": "info", "message": "..."}
```

### Vehicle -> server: estop_ack

```json
{"type": "estop_ack", "active": true, "ts": <unix>}
```

Server broadcasts to pilots: `{"type":"estop_ack","vehicle_id":"rov-01","ts":<unix>}`.

### Server -> vehicle: estop (JSON)

```json
{"type": "estop", "active": true, "by": "demo", "ts": <unix>}
```

Sent on E-stop latch and repeatedly while latched (every `ESTOP_REPEAT_S`).

### Server -> vehicle: raw binary MAVLink

Binary WebSocket frames carry MAVLink v2 frames (manual control, arm/disarm,
mode change, neutral). These are produced by the server from pilot commands.

### Vehicle -> server: raw binary MAVLink

Binary frames from the vehicle are broadcast to all pilots in the session
(telemetry passthrough).

---

## 6. WebSocket /ws/pilot/{session_id}

Auth via `?token=<session-jwt>` (or `Authorization: Bearer`). The token must have
`scope=session` and `sid=<session_id>`.

### Server -> pilot: session_state (on connect)

```json
{
  "type": "session_state",
  "session": {
    "session_id": "...",
    "vehicle_id": "rov-01",
    "you": "<pilot id>",
    "user": "demo",
    "lease_holder": null,
    "you_have_lease": false,
    "estop": false,
    "estop_by": null,
    "pilots": [{"id": "...", "user": "demo", "is_controller": false}],
    "expires_at": <unix>,
    "command_ttl_ms": 500
  },
  "vehicle": { "...vehicle state..." },
  "video": {"whep_url": "...", "rtsp_url": "..."},
  "server_time": <unix>
}
```

### Server -> pilot: pilot_joined / pilot_left

```json
{"type": "pilot_joined", "pilot": {"id": "...", "user": "demo"}}
{"type": "pilot_left", "pilot": {"id": "...", "user": "demo"}}
```

### Server -> pilot: state (broadcast)

```json
{
  "type": "state",
  "reason": "lease" | "arm" | "mode" | "estop" | "estop_reset" | "pilot_joined" | "pilot_left" | "pilot_disconnected",
  "session": { "...session state for this pilot..." }
}
```

### Server -> pilot: lease

```json
{"type": "lease", "granted": true, "holder": "<pilot id>", "you": "<pilot id>", "reason": null}
{"type": "lease", "granted": false, "holder": "<other pilot id>", "you": "<pilot id>", "reason": "held_by_another_pilot"}
{"type": "lease", "granted": false, "holder": null, "you": "<pilot id>", "reason": "released"}
{"type": "lease", "granted": false, "holder": null, "you": "<pilot id>", "reason": "not_holder"}
```

### Server -> pilot: estop

```json
{"type": "estop", "active": true, "by": "demo"}
{"type": "estop", "active": false, "by": null}
```

### Server -> pilot: telemetry / vehicle / vehicle_heartbeat (forwarded)

See section 5.

### Server -> pilot: error

```json
{"type": "error", "code": "<code>", "message": "<text>"}
```

Common codes: `bad_json`, `unknown_type`, `no_lease`, `estop_active`,
`rate_limited`, `vehicle_offline`, `bad_manual`, `bad_mode`, `session_closed`,
`session_expired`, `server_error`.

### Pilot -> server: JSON messages

- `{"type":"ping","ts":<any>}` -> `{"type":"pong","ts":<echo>,"server_time":<unix>}`.
- `{"type":"lease_acquire"}`: request the control lease.
- `{"type":"lease_release"}`: release the control lease (sends neutral burst).
- `{"type":"manual","x":int,"y":int,"z":int,"r":int,"buttons":int,"buttons2":int}`:
  manual control. Ranges: x,y,r in [-1000,1000]; z in [0,1000]; buttons in
  [0,65535]. Only the lease holder; blocked while E-stop latched.
- `{"type":"arm","arm":bool}`: arm/disarm. Arming blocked while E-stop latched;
  disarming always allowed for the lease holder.
- `{"type":"mode","mode":"STABILIZE"}`: set flight mode. Allowed modes:
  STABILIZE, ACRO, ALT_HOLD, AUTO, GUIDED, CIRCLE, SURFACE, POSHOLD, MANUAL,
  SURFTRAK.
- `{"type":"gripper","action":"open|close"}`: open (release) or close (grab)
  the ArduPilot servo gripper through `MAV_CMD_DO_GRIPPER`. Lease holder only;
  blocked while E-stop is latched. Requires `GRIP_ENABLE=1` on the autopilot.
- `{"type":"estop"}`: latch E-stop (any pilot in the session).
- `{"type":"estop_reset"}`: clear E-stop (lease holder only).

### Pilot -> server: raw binary MAVLink

Raw MAVLink frames are forwarded to the vehicle only if the sender holds the
lease. Rate-limited by `MAX_COMMAND_HZ`.

---

## 7. Lease semantics

- One session per vehicle; multiple pilots may join the same session.
- A single control lease per session. Only the lease holder may send motion,
  arm, or mode commands.
- `lease_acquire` grants the lease if it is free or already held by the
  requester; otherwise denied (`held_by_another_pilot`).
- Releasing or disconnecting as lease holder releases the lease and triggers a
  neutral burst.
- The server neutralizes automatically when no command arrives within
  `COMMAND_TTL_MS` (neutral watchdog), and on lease loss / disconnect / session
  close / expiry.

## 8. E-stop (latched) semantics

- Any pilot in the session may latch E-stop (`estop`).
- While latched: motion commands are rejected (`estop_active`); arming is
  rejected; disarming remains allowed.
- Only the lease holder may reset (`estop_reset`).
- While latched the server repeatedly sends neutral frames and re-asserts the
  E-stop flag to the vehicle (every `ESTOP_REPEAT_S`).
- The vehicle agent also enforces E-stop locally: motion dropped, hard-neutral
  sent continuously.

## 9. Neutral burst conditions

A neutral burst (MANUAL_CONTROL with x=y=r=0, z=500) is sent when:

- lease is released or its holder disconnects,
- session is closed or expires (if a lease was held),
- command TTL expires (neutral watchdog),
- E-stop is latched (continuously).

## 10. External access path

- Public hostname: `rmcs.marsbot.kr` (TLS via Caddy reverse proxy).
- Caddy terminates TLS and proxies to the uvicorn server (127.0.0.1:8080).
- Server runs under LaunchAgent `ai.openclaw.rmcs-server` (auto-start on boot,
  restart on crash), via `~/.openclaw/scripts/rmcs-server-start.sh`.
- Vehicle agents dial out to `wss://rmcs.marsbot.kr/ws/vehicle?token=...`.
- Pilots use `https://rmcs.marsbot.kr` (and `wss://.../ws/pilot/{session_id}`).
- CORS: only `https://rmcs.marsbot.kr` is allowed (configurable via
  `CORS_ORIGINS`).
- Secrets are injected via environment variables (LaunchAgent
  `EnvironmentVariables`); no default secrets in code.

## 11. Environment variables

See `.env.example`. Required: `JWT_SECRET`. User credentials
(`DEMO_USER`/`DEMO_PASSWORD`/`ADMIN_USER`/`ADMIN_PASSWORD`) have no defaults.
Device tokens are referenced via `token_env` in `vehicles.json`.

`PUBLIC_WS_BASE` — absolute WebSocket base URL advertised to pilots.
When set, `POST /api/sessions` returns `ws_url` as
`${PUBLIC_WS_BASE}/ws/pilot/{session_id}` (e.g. `wss://rmcs.marsbot.kr`);
otherwise the relative path `/ws/pilot/{session_id}` is returned. Clients
(MARSUB Remote Mode) must join a relative `ws_url` with the server base URL.
Behind a TLS terminator set `PUBLIC_WS_BASE=wss://<host>`.

## 12. Audit log retention policy

- Source of truth: append-only JSONL at `AUDIT_FILE` (default `data/audit.jsonl`);
  records are also kept in a bounded in-memory ring for recent queries.
- **Minimum retention (production):** keep audit logs for at least 90 days online
  and 1 year in durable/archive storage (or per applicable safety/regulatory
  policy if stricter). Do not delete or rewrite log lines in place.
- **Rotation/archival:** rotate by day or size (recommended: daily or >=100 MB)
  with compressed archives (e.g. `audit.YYYY-MM-DD.jsonl.gz`), preserve ordering,
  and ship copies to tamper-evident durable storage (S3/object lock, WORM, or
  centralized log backend) outside the host.
- **Access/control:** restrict read access to authorized operators/admins; treat
  logs as sensitive operational data. Monitor ingest/ship failures and alert.
- **Verification:** `GET /api/audit` (admin) and
  `GET /api/sessions/{session_id}/audit` expose recent records; long-term review
  must use the archived/shipped copies.

---

## 13. BlueOS extension remote access (extension relay)

Remote extension install/operate, added so the Pi companion's extension menu
works from a remote operator instead of only in local mode. **RMCS is a relay
only.** The controlling authority is the Pi onboard host (BlueOS companion
API; planned `http://192.168.2.2:8096` — *planned, not yet confirmed on the
vehicle*). In local mode the operator talks to the onboard host directly; in
remote mode RMCS translates/forwards. The agent-side placement of the relay
client (BlueOS Extension vs. any other host process) is **deliberately undecided
in this revision** (`rovops_agent` placement is a separate decision); only the
RMCS <-> onboard-host boundary below is normative.

### Responsibility boundary (who owns what)

| Concern | Pi onboard host (8096 예정) | Vehicle agent (on Pi, placement TBD) | RMCS server (this repo) |
|---|---|---|---|
| Extension install/uninstall/start/stop semantics, registry of installed extensions | **Owner** (BlueOS API) | Translates RMCS `extension_command` -> onboard host API calls; no local policy | Forwards verbatim; records audit only |
| Artifact bytes, checksum verification before install | Verifies/installs | Downloads via RMCS, checks recorded SHA-256, hands to host | Stores uploads under `EXTENSION_DIR`, records SHA-256/size, serves download |
| Installed-extension list/status (source of truth) | **Owner** | Pushes advertisement to RMCS | Stores latest per vehicle, serves to GCS, rebroadcasts to session pilots |
| Rollback trigger | **Owner** (revert to previous version) | Forwards `rollback` action / artifact re-deploy | Forwards command; deletes artifacts only on explicit admin DELETE |
| Camera resolution get/set semantics (`:8092 /system/v1/camera/resolution`) | **Owner** (8092 service) | Translates RMCS `camera_resolution_get/set` -> 8092 REST calls; returns host result verbatim | Forwards verbatim over the face-1 command channel; records audit only |
| Auth to onboard host | Enforced by host (local credentials are the host's concern, out of scope here) | Holds whatever local credential the host requires | Never sees host credentials |

SFTP is not usable from the remote path, so artifact delivery always goes
through RMCS (face 2) instead of a direct file copy.

### Face 1 — extension command channel (host API translation relay)

`POST /api/vehicles/{vehicle_id}/extensions/commands` (user JWT, any role).

Request (`action` is opaque to RMCS — an onboard-host API verb such as
`install`, `uninstall`, `start`, `stop`, `restart`, `rollback`, or a
list/get verb; RMCS does not whitelist verbs, the agent/host do):

```json
{"action": "start", "payload": {"extension_id": "my-ext"}}
```

RMCS forwards on `/ws/vehicle` (server -> vehicle):

```json
{"type": "extension_command", "command_id": "<hex16>", "action": "start", "payload": {"extension_id": "my-ext"}, "by": "<username>", "ts": <unix>}
```

Vehicle -> server reply (`/ws/vehicle`):

```json
{"type": "extension_result", "command_id": "<same hex16>", "ok": true, "data": {"...host result..."}, "ts": <unix>}
```

Response 200: `{"command_id": "...", "action": "...", "result": { ...extension_result payload... }}`.

Errors: `404` unknown vehicle; `422` missing `action`; `503` vehicle offline
(or send failed); `504` no `extension_result` within
`EXTENSION_COMMAND_TIMEOUT_S` (default 30 s). Every command is audited
(`extension_command`, `extension_command_timeout`); replies with an unknown
`command_id` are dropped silently.

#### Face 1 note — camera resolution relay (Pi 8092)

The Pi camera-resolution service (`GET/POST /system/v1/camera/resolution` on
port `8092`) is reached through this same command channel; RMCS never calls
the Pi directly (same relay-only rule as faces 1-3, and the same reason:
the Pi sits behind the vehicle link, reachable only via the agent's
persistent `/ws/vehicle` connection).

- Get: `GET /api/vehicles/{vehicle_id}/camera/resolution` (user JWT) -> RMCS
  sends `extension_command` with `action: "camera_resolution_get"`,
  `payload: {}`. The agent calls `GET :8092/system/v1/camera/resolution` and
  replies with `extension_result` (`data` = the 8092 response body verbatim).
- Set: `POST /api/vehicles/{vehicle_id}/camera/resolution` (user JWT) with
  the resolution setting object as the request body (schema owned by the
  8092 service, e.g. `{"width": 1920, "height": 1080}`; forwarded verbatim,
  a non-empty object is required). Same channel with
  `action: "camera_resolution_set"`, `payload` = that body. The agent calls
  `POST :8092/system/v1/camera/resolution` with the same body.
- Response 200:
  `{"command_id": "...", "action": "camera_resolution_get|set", "origin": "8092", "result": { ...extension_result payload... }}`.
- Errors mirror face 1: `404` unknown vehicle; `503` vehicle offline;
  `504` no reply within `EXTENSION_COMMAND_TIMEOUT_S` (default 30 s);
  `422` (set only) empty/missing setting object. Audited as
  `camera_resolution_relay` / `camera_resolution_relay_timeout`.


#### Crash reports (GCS bug-report intake — Section 13 pattern)

Agent-facing (GCS desktop app) intake following the Face 3 REST-alternative
auth pattern: install-token header `x-extension-install-token`, vehicle id in
path. Payload is an **allowlist** — only `app{name,version,role}`,
`device{os,os_release,python,arch}`, `error{type,message,stack}`, `schema`,
`report_id`, `ts`, `source`. Secret-looking keys are rejected (422); unknown
keys are dropped; local paths/usernames are redacted server-side too.
No personal data or tokens are stored.

- `POST /api/vehicles/{vehicle_id}/crash-reports` (install token) -> `200 {"ok":true,"report_id":...,"vehicle_id":...,"type":...}`; `404` unknown vehicle; `413` > `CRASH_REPORT_MAX_BYTES` (default 256 KiB); `422` forbidden field; `503` token not configured. Audited as `crash_report`.
- `GET /api/vehicles/{vehicle_id}/crash-reports` (user JWT) -> `{"reports":[...]}` newest first.
- Client (marsub-gcs `crash_report.py`): global `sys.excepthook` +
  `threading.excepthook`, write-ahead on-disk queue under `data/crash-reports/`
  (max 50), background retry with exponential backoff (5s..300s), no token in payload.

### Face 2 — artifact delivery (upload / download / rollback trigger)

Upload (admin user JWT — the operator-side equivalent of copying a package
onto the vehicle; replaces SFTP in the remote path):

`POST /api/vehicles/{vehicle_id}/extensions/artifacts` (multipart field `file`).
Only `.tar.gz`/`.tgz`; size capped by `EXTENSION_ARTIFACT_MAX_BYTES`
(default 256 MiB, `413` beyond). Response 200 is the stored metadata:

```json
{"artifact_id": "<hex16>", "vehicle_id": "rov-01", "filename": "my-ext.tar.gz", "sha256": "<hex64>", "size_bytes": 12345, "uploaded_at": <unix>}
```

List: `GET /api/vehicles/{vehicle_id}/extensions/artifacts` -> `{"artifacts": [ ...metadata... ]}`.
Delete: `DELETE /api/vehicles/{vehicle_id}/extensions/artifacts/{artifact_id}`
(admin) -> `{"ok": true}`; `404` unknown.

Download (agent-facing, install-token auth — see Auth below):
`GET /api/vehicles/{vehicle_id}/extensions/artifacts/{artifact_id}/download`
returns the bytes (`application/gzip`). The agent MUST verify the SHA-256
from the metadata matches the downloaded bytes before handing the package to
the onboard host. Rollback is **not** a separate RMCS endpoint: it is a face-1
command (`action: "rollback"`, optionally naming a previously uploaded
`artifact_id` in `payload`), executed by the onboard host.

### Face 3 — extension registration advertisement

Vehicle -> server on `/ws/vehicle` (primary):

```json
{"type": "extension_advertisement", "extensions": [{"id": "my-ext", "name": "...", "version": "1.2.0", "status": "running"}]}
```

REST alternative (agent-facing, install-token auth):
`POST /api/vehicles/{vehicle_id}/extensions/advertisement` with
`{"extensions": [...]}`. Item schema beyond `id` is owned by the onboard
 host; RMCS stores items verbatim (non-list payloads are stored as `[]`).

Server -> pilot broadcast (to the active session, if any):
`{"type": "extension_advertisement", "vehicle_id": "rov-01", "extensions": [...], "ts": <unix>}`.

Read: `GET /api/vehicles/{vehicle_id}/extensions` (user JWT) ->
`{"vehicle_id": "...", "online": bool, "extensions": [...] | null, "advertised_at": <unix> | null, "artifacts": [ ... ]}`.
`extensions` is `null` until the vehicle first advertises. The latest
advertisement wins; RMCS keeps only the newest copy per vehicle (in-memory —
restart clears advertisements but not stored artifacts/metadata). Both pushes
audit as `extension_advertisement`.

### Auth for the extension relay

| Caller | Mechanism |
|---|---|
| Operator/GCS -> RMCS REST | Existing user JWT (`scope=user`); artifact upload/delete additionally require `admin` |
| Agent -> RMCS `/ws/vehicle` (faces 1 reply, 3 push) | Existing static device token, as for all vehicle traffic |
| Agent -> RMCS REST (face 2 download, face 3 REST push) | `X-Extension-Install-Token: <EXTENSION_INSTALL_TOKEN>` header, compared in constant time. No default value; endpoints answer `503` until the env var is set, `401` on mismatch |
| RMCS -> onboard host | **None.** RMCS never calls the host; the agent does, with host-local credentials that never leave the Pi |

New env vars: `EXTENSION_INSTALL_TOKEN`, `EXTENSION_DIR`
(default `data/extensions`), `EXTENSION_ARTIFACT_MAX_BYTES` (default
268435456), `EXTENSION_COMMAND_TIMEOUT_S` (default 30).
