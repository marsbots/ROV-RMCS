"""Thin MAVLink helpers for the control server.

The server does not inspect the vehicle's full telemetry stream (the vehicle
agent already reduces that to JSON for the dashboard).  It only needs to
*encode* the small set of commands a pilot is allowed to send, and to decode
raw frames for legacy passthrough clients and tests.

Using a single codec object per process keeps the MAVLink sequence number
monotonic.  A lock makes the object safe to use from multiple coroutines.
"""

from __future__ import annotations

import threading
from typing import Any

from pymavlink.dialects.v20 import common as mavlink2

MAV_CMD_COMPONENT_ARM_DISARM = 400
MAV_CMD_DO_SET_MODE = 176
MAV_CMD_DO_GRIPPER = 211
MAV_MODE_FLAG_CUSTOM_MODE_ENABLED = 1

# ArduSub custom mode numbers.  Keep this list in sync with the vehicle's
# firmware; unknown names are rejected instead of guessed.
ARDUSUB_MODES: dict[str, int] = {
    "STABILIZE": 0,
    "ACRO": 1,
    "ALT_HOLD": 2,
    "AUTO": 3,
    "GUIDED": 4,
    "CIRCLE": 7,
    "SURFACE": 9,
    "POSHOLD": 16,
    "MANUAL": 19,
    "SURFTRAK": 21,
}

NEUTRAL = {"x": 0, "y": 0, "z": 500, "r": 0, "buttons": 0, "buttons2": 0}


class MavlinkError(ValueError):
    pass


class MavlinkCodec:
    def __init__(self, source_system: int = 255, source_component: int = 190) -> None:
        self._mav = mavlink2.MAVLink(None, srcSystem=source_system, srcComponent=source_component)
        self._lock = threading.Lock()

    def _pack(self, message: Any) -> bytes:
        with self._lock:
            return message.pack(self._mav)

    def heartbeat(self, *, vehicle_type: int = 2, autopilot: int = 3) -> bytes:
        msg = mavlink2.MAVLink_heartbeat_message(
            type=vehicle_type,
            autopilot=autopilot,
            base_mode=0,
            custom_mode=0,
            system_status=4,
            mavlink_version=3,
        )
        return self._pack(msg)

    def manual_control(
        self,
        target_system: int,
        *,
        x: int = 0,
        y: int = 0,
        z: int = 500,
        r: int = 0,
        buttons: int = 0,
        buttons2: int = 0,
    ) -> bytes:
        msg = mavlink2.MAVLink_manual_control_message(
            target=target_system,
            x=x,
            y=y,
            z=z,
            r=r,
            buttons=buttons,
            buttons2=buttons2,
        )
        return self._pack(msg)

    def arm(self, target_system: int, *, arm: bool, target_component: int = 1) -> bytes:
        msg = mavlink2.MAVLink_command_long_message(
            target_system=target_system,
            target_component=target_component,
            command=MAV_CMD_COMPONENT_ARM_DISARM,
            confirmation=0,
            param1=1.0 if arm else 0.0,
            param2=0.0,
            param3=0.0,
            param4=0.0,
            param5=0.0,
            param6=0.0,
            param7=0.0,
        )
        return self._pack(msg)

    def set_mode(self, target_system: int, mode: str, *, target_component: int = 1) -> bytes:
        custom_mode = ARDUSUB_MODES.get(mode.upper())
        if custom_mode is None:
            raise MavlinkError(f"unsupported ArduSub mode: {mode}")
        msg = mavlink2.MAVLink_command_long_message(
            target_system=target_system,
            target_component=target_component,
            command=MAV_CMD_DO_SET_MODE,
            confirmation=0,
            param1=float(MAV_MODE_FLAG_CUSTOM_MODE_ENABLED),
            param2=float(custom_mode),
            param3=0.0,
            param4=0.0,
            param5=0.0,
            param6=0.0,
            param7=0.0,
        )
        return self._pack(msg)

    def gripper(
        self,
        target_system: int,
        *,
        action: str,
        gripper_number: int = 1,
        target_component: int = 1,
    ) -> bytes:
        """Open/close the ArduPilot common servo gripper.

        ``action`` is ``"open"`` (release, param2=0) or ``"close"`` (grab,
        param2=1).  This uses MAV_CMD_DO_GRIPPER and therefore does not depend
        on joystick button mappings.
        """
        action_l = action.strip().lower()
        if action_l not in ("open", "close"):
            raise MavlinkError(f"unsupported gripper action: {action}")
        msg = mavlink2.MAVLink_command_long_message(
            target_system=target_system,
            target_component=target_component,
            command=MAV_CMD_DO_GRIPPER,
            confirmation=0,
            param1=float(gripper_number),
            param2=0.0 if action_l == "open" else 1.0,
            param3=0.0,
            param4=0.0,
            param5=0.0,
            param6=0.0,
            param7=0.0,
        )
        return self._pack(msg)

    def rc_channels_override(
        self,
        target_system: int,
        channel: int,
        value: int,
        *,
        target_component: int = 1,
    ) -> bytes:
        """Override a single RC input channel (1..18).

        ``value`` is the PWM value to set (0..65535; 65535 means "no override").
        Used for lights (RC7 / RC8) which are mapped to RC channel options
        214 / 213 on the autopilot.
        """
        if not (1 <= channel <= 18):
            raise MavlinkError(f"invalid RC channel: {channel}")
        if not (0 <= value <= 65535):
            raise MavlinkError(f"invalid RC override value: {value}")
        kwargs = {f"chan{i}_raw": 65535 for i in range(1, 19)}
        kwargs[f"chan{channel}_raw"] = value
        msg = mavlink2.MAVLink_rc_channels_override_message(
            target_system=target_system,
            target_component=target_component,
            **kwargs,
        )
        return self._pack(msg)


def decode_frames(data: bytes) -> list[Any]:
    """Best-effort decode of one or more MAVLink frames.

    Returns an empty list for unsupported dialects or malformed data.  This is
    used by tests and by the optional raw-passthrough path, never on the hot
    telemetry path.
    """

    parser = mavlink2.MAVLink(None)
    try:
        return parser.parse_buffer(data) or []
    except Exception:
        return []
