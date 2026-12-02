from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import socket
import threading
import time
from typing import Any

from .config import BackendConfig, default_config_path, load_config, save_config
from .launchcontrol_mapping import (
    ARROW_CCS,
    ROW1_KNOB_CCS,
    ROW2_KNOB_CCS,
    TRACK_BUTTON_NOTES,
    arrow_key,
    knob_key,
    track_key,
)
from .network_midi import MidiShortMessage, NetworkMidiDevice


TRACK_NOTE_BY_KEY = {track_key(idx): note for idx, note in enumerate(TRACK_BUTTON_NOTES)}
TRACK_KEY_BY_NOTE = {note: key for key, note in TRACK_NOTE_BY_KEY.items()}
ARROW_CC_BY_KEY = {arrow_key(name): cc for name, cc in ARROW_CCS.items()}
ARROW_KEY_BY_CC = {cc: key for key, cc in ARROW_CC_BY_KEY.items()}
SLIDER_CC_BY_KEY = {
    **{knob_key(1, idx): cc for idx, cc in enumerate(ROW1_KNOB_CCS)},
    **{knob_key(2, idx): cc for idx, cc in enumerate(ROW2_KNOB_CCS)},
}
SLIDER_KEY_BY_CC = {cc: key for key, cc in SLIDER_CC_BY_KEY.items()}


class EffectBackendState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self.knob_values = {key: 0 for key in SLIDER_CC_BY_KEY}
        self.track_leds = {key: 0 for key in TRACK_NOTE_BY_KEY}
        self.arrow_leds = {key: 0 for key in ARROW_CC_BY_KEY}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "generation": self._generation,
                "knobs": dict(self.knob_values),
                "track_leds": dict(self.track_leds),
                "arrow_leds": dict(self.arrow_leds),
            }

    def set_slider(self, key: str, value: int) -> bool:
        value = _clamp_7bit(value)
        with self._lock:
            if self.knob_values.get(key) == value:
                return False
            self.knob_values[key] = value
            self._generation += 1
        return True

    def apply_feedback(self, message: MidiShortMessage, channel: int) -> bool:
        if message.channel != channel:
            return False

        changed = False
        with self._lock:
            if message.kind in (0x80, 0x90):
                velocity = 0 if message.kind == 0x80 or message.data2 == 0 else message.data2
                key = TRACK_KEY_BY_NOTE.get(message.data1)
                if key is not None and self.track_leds[key] != velocity:
                    self.track_leds[key] = velocity
                    changed = True
            elif message.kind == 0xB0:
                arrow_key_name = ARROW_KEY_BY_CC.get(message.data1)
                if arrow_key_name is not None and self.arrow_leds[arrow_key_name] != message.data2:
                    self.arrow_leds[arrow_key_name] = message.data2
                    changed = True
                slider_key = SLIDER_KEY_BY_CC.get(message.data1)
                if slider_key is not None and self.knob_values[slider_key] != message.data2:
                    self.knob_values[slider_key] = message.data2
                    changed = True

            if changed:
                self._generation += 1
        return changed


class LaunchPiBackend:
    def __init__(self, base_dir: Path, backend_cfg: BackendConfig | None = None) -> None:
        self.base_dir = base_dir
        self.config_path = default_config_path(base_dir)
        self.config = load_config(self.config_path)
        self.backend_cfg = backend_cfg or BackendConfig(
            bind_host=self.config.backend.bind_host,
            port=int(self.config.backend.port),
        )

        self._config_lock = threading.Lock()
        self._config_generation = 0

        self.effect_state = EffectBackendState()
        self.effect_device: NetworkMidiDevice | None = None
        self.effect_error = ""
        self.running = True

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.backend_cfg.bind_host, int(self.backend_cfg.port)))
        self.sock.settimeout(0.25)

        self._start_effect_device()

    def close(self) -> None:
        self.running = False
        try:
            self.sock.close()
        except OSError:
            pass
        if self.effect_device is not None:
            self.effect_device.close()

    def run(self) -> int:
        print(
            f"launch-pi-backend listening on {self.backend_cfg.bind_host}:{self.backend_cfg.port} "
            f"(effect_target={self.config.effect_device.target_host}:{self.config.effect_device.port})"
        )
        while self.running:
            try:
                packet, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break

            response: dict[str, Any] | None
            try:
                decoded = packet.decode("utf-8")
                msg = json.loads(decoded)
            except (UnicodeDecodeError, json.JSONDecodeError):
                response = self._error("invalid json")
            else:
                if not isinstance(msg, dict):
                    response = self._error("message must be a json object")
                else:
                    response = self._handle_message(msg)

            if response is None:
                continue
            try:
                self.sock.sendto(json.dumps(response).encode("utf-8"), addr)
            except OSError:
                break
        return 0

    def _start_effect_device(self) -> None:
        if self.effect_device is not None:
            self.effect_device.close()
            self.effect_device = None
        self.effect_error = ""
        try:
            self.effect_device = NetworkMidiDevice(self.config.effect_device, self._on_effect_feedback)
        except OSError as ex:
            self.effect_error = f"Effect bind failed: {ex}"

    def _on_effect_feedback(self, message: MidiShortMessage) -> None:
        self.effect_state.apply_feedback(message, self.config.effect_device.channel)

    def _handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        msg_type = str(msg.get("type", "poll"))
        if msg_type in {"poll", "ping"}:
            return self._snapshot()
        if msg_type == "set_slider":
            return self._handle_set_slider(msg)
        if msg_type == "button":
            return self._handle_button(msg)
        if msg_type == "set_config":
            return self._handle_set_config(msg)
        if msg_type == "reload_config":
            self._reload_config()
            return self._snapshot()
        if msg_type == "save_config":
            save_config(self.config, self.config_path)
            return self._snapshot()
        return self._error(f"unknown message type: {msg_type}")

    def _handle_set_slider(self, msg: dict[str, Any]) -> dict[str, Any]:
        key = str(msg.get("key", ""))
        if key not in SLIDER_CC_BY_KEY:
            return self._error(f"unknown slider key: {key}")

        try:
            value = _read_int(msg.get("value"), "value")
        except ValueError as ex:
            return self._error(str(ex))

        self.effect_state.set_slider(key, value)
        if self.effect_device is not None:
            self.effect_device.send_cc(SLIDER_CC_BY_KEY[key], _clamp_7bit(value))
        return self._snapshot()

    def _handle_button(self, msg: dict[str, Any]) -> dict[str, Any]:
        key = str(msg.get("key", ""))
        try:
            value = _read_int(msg.get("value"), "value")
        except ValueError as ex:
            return self._error(str(ex))

        if key in TRACK_NOTE_BY_KEY:
            if self.effect_device is not None:
                self.effect_device.send_note(TRACK_NOTE_BY_KEY[key], _clamp_7bit(value))
            return self._snapshot()

        if key in ARROW_CC_BY_KEY:
            if self.effect_device is not None:
                self.effect_device.send_cc(ARROW_CC_BY_KEY[key], _clamp_7bit(value))
            return self._snapshot()

        return self._error(f"unknown button key: {key}")

    def _handle_set_config(self, msg: dict[str, Any]) -> dict[str, Any]:
        path = str(msg.get("path", ""))
        value = msg.get("value")
        try:
            persist = _read_bool(msg.get("persist", False), "persist")
        except ValueError as ex:
            return self._error(str(ex))

        try:
            restart_effect = self._apply_config_value(path, value)
        except ValueError as ex:
            return self._error(str(ex))

        if restart_effect:
            self._start_effect_device()

        if persist:
            save_config(self.config, self.config_path)
        return self._snapshot()

    def _apply_config_value(self, path: str, value: Any) -> bool:
        restart_effect = False
        with self._config_lock:
            if path == "effect_device.target_host":
                self.config.effect_device.target_host = _read_host(value)
                restart_effect = True
            elif path == "effect_device.bind_host":
                self.config.effect_device.bind_host = _read_host(value)
                restart_effect = True
            elif path == "effect_device.port":
                self.config.effect_device.port = _read_int(value, path, 1, 65535)
                restart_effect = True
            elif path == "effect_device.channel":
                self.config.effect_device.channel = _read_int(value, path, 0, 15)
                restart_effect = True
            elif path == "effect_device.name":
                self.config.effect_device.name = _read_text(value, path)
                restart_effect = True
            elif path == "effect_device.heartbeat_name":
                self.config.effect_device.heartbeat_name = _read_text(value, path)
                restart_effect = True
            elif path == "effect_device.heartbeat_target_host":
                self.config.effect_device.heartbeat_target_host = _read_host(value)
                restart_effect = True
            elif path == "effect_device.heartbeat_port":
                self.config.effect_device.heartbeat_port = _read_int(value, path, 1, 65535)
                restart_effect = True
            elif path == "effect_device.heartbeat_interval_s":
                self.config.effect_device.heartbeat_interval_s = _read_float(value, path, 0.25, 60.0)
                restart_effect = True
            elif path == "effect_device.send_heartbeat":
                self.config.effect_device.send_heartbeat = _read_bool(value, path)
                restart_effect = True
            elif path == "preview.bind_host":
                self.config.preview.bind_host = _read_host(value)
            elif path == "preview.port":
                self.config.preview.port = _read_int(value, path, 1, 65535)
            elif path == "preview.net":
                self.config.preview.net = _read_int(value, path, 0, 255)
            elif path == "preview.cols":
                self.config.preview.cols = _read_int(value, path, 1, 256)
            elif path == "preview.rows":
                self.config.preview.rows = _read_int(value, path, 1, 256)
            elif path == "preview.use_sync":
                self.config.preview.use_sync = _read_bool(value, path)
            elif path == "preview.render_mode":
                mode = str(value).strip().lower()
                if mode not in {"image", "status"}:
                    raise ValueError("preview.render_mode must be 'image' or 'status'")
                self.config.preview.render_mode = mode
            elif path == "display.width":
                self.config.display.width = _read_int(value, path, 1, 8192)
            elif path == "display.height":
                self.config.display.height = _read_int(value, path, 1, 8192)
            elif path == "display.rotation":
                rotation = _read_int(value, path)
                if rotation not in {0, 90, 180, 270}:
                    raise ValueError("display.rotation must be one of 0, 90, 180, 270")
                self.config.display.rotation = rotation
            elif path == "display.fullscreen":
                self.config.display.fullscreen = _read_bool(value, path)
            elif path == "display.fps":
                self.config.display.fps = _read_int(value, path, 1, 240)
            elif path == "display.hide_mouse":
                self.config.display.hide_mouse = _read_bool(value, path)
            else:
                raise ValueError(f"unsupported config path: {path}")

            self._config_generation += 1
        return restart_effect

    def _reload_config(self) -> None:
        with self._config_lock:
            loaded = load_config(self.config_path)
            self.config = loaded
            self._config_generation += 1
        self._start_effect_device()

    def _snapshot(self) -> dict[str, Any]:
        state_snapshot = self.effect_state.snapshot()
        effect_status = self.effect_device.get_status() if self.effect_device is not None else {}
        return {
            "type": "snapshot",
            "ts": time.time(),
            "runtime": {
                "backend_bind_host": self.backend_cfg.bind_host,
                "backend_port": int(self.backend_cfg.port),
                "config_path": str(self.config_path),
                "effect_error": self.effect_error,
            },
            "generation": {
                "config": self._config_generation,
                "effect": state_snapshot["generation"],
            },
            "config": asdict(self.config),
            "effect": {
                "state": state_snapshot,
                "status": effect_status,
            },
        }

    def _error(self, message: str) -> dict[str, Any]:
        return {"type": "error", "ts": time.time(), "error": message}


def _clamp_7bit(value: int) -> int:
    return max(0, min(127, int(value)))


def _read_text(value: Any, field_name: str) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError(f"{field_name} must not be empty")
    return text


def _read_host(value: Any) -> str:
    return _read_text(value, "host")


def _read_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ValueError(f"{field_name} must be a boolean")


def _read_int(value: Any, field_name: str, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as ex:
        raise ValueError(f"{field_name} must be an integer") from ex
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{field_name} must be <= {maximum}")
    return parsed


def _read_float(value: Any, field_name: str, minimum: float | None = None, maximum: float | None = None) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as ex:
        raise ValueError(f"{field_name} must be a float") from ex
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{field_name} must be >= {minimum}")
    if maximum is not None and parsed > maximum:
        raise ValueError(f"{field_name} must be <= {maximum}")
    return parsed


def main(base_dir: Path | None = None, backend_cfg: BackendConfig | None = None) -> int:
    backend = LaunchPiBackend(base_dir or Path(__file__).resolve().parent.parent, backend_cfg)
    try:
        return backend.run()
    finally:
        backend.close()


if __name__ == "__main__":
    raise SystemExit(main())
