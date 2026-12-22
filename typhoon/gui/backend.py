"""Toolkit-agnostic backend client and models shared by the GTK and Qt frontends."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


class BackendError(RuntimeError):
    """Readable error returned by the Typhoon JSON CLI boundary."""


@dataclass(frozen=True)
class ACDevice:
    host: str
    mac: str
    devtype: str | None = None
    name: str | None = None
    locked: bool | None = None
    port: int | None = None
    cloud_id: str | None = None
    transport: str | None = None

    @property
    def id(self) -> str:
        return self.cloud_id or self.mac

    @property
    def is_cloud(self) -> bool:
        return self.transport == "cloud"

    @property
    def control_identity(self) -> str | None:
        if self.is_cloud:
            return f"cloud:{self.cloud_id}" if self.cloud_id else None
        return "local:" + self.mac.lower().replace("-", ":")

    @property
    def title(self) -> str:
        return self.name.strip() if self.name and self.name.strip() else "Tornado air conditioner"

    @classmethod
    def from_dict(cls, data: dict) -> "ACDevice":
        raw_devtype = data.get("devtype")
        if isinstance(raw_devtype, int):
            devtype = f"0x{raw_devtype:04x}"
        elif isinstance(raw_devtype, str):
            devtype = raw_devtype
        else:
            devtype = None
        return cls(
            host=str(data["host"]),
            mac=str(data["mac"]),
            devtype=devtype,
            name=data.get("name"),
            locked=data.get("locked"),
            port=data.get("port"),
            cloud_id=data.get("id"),
            transport=data.get("transport"),
        )


@dataclass(frozen=True)
class ACState:
    power: bool
    temperature: float
    ambient_temperature: float | None
    mode: str
    fan: str
    display: bool | None
    swing: bool | None

    @classmethod
    def from_dict(cls, data: dict) -> "ACState":
        return cls(
            power=bool(data["power"]),
            temperature=float(data["temperature"]),
            ambient_temperature=(
                float(data["ambientTemperature"]) if data.get("ambientTemperature") is not None else None
            ),
            mode=str(data["mode"]),
            fan=str(data["fan"]),
            display=data.get("display"),
            swing=data.get("swing"),
        )


@dataclass(frozen=True)
class HomeKitBridgeState:
    configured: bool
    running: bool
    paired: bool
    available: bool
    enabled: bool
    service_loaded: bool
    port: int
    address: str | None
    state_directory: str
    last_seen: float | None
    pincode: str | None
    setup_uri: str | None
    device_name: str | None

    @classmethod
    def from_dict(cls, data: dict) -> "HomeKitBridgeState":
        device = data.get("device")
        if isinstance(device, dict):
            device_name = device.get("name") or "Tornado air conditioner"
        elif isinstance(device, str):
            device_name = device
        else:
            device_name = None
        return cls(
            configured=bool(data.get("configured", False)),
            running=bool(data.get("running", False)),
            paired=bool(data.get("paired", False)),
            available=bool(data.get("available", False)),
            enabled=bool(data.get("enabled", False)),
            service_loaded=bool(data.get("serviceLoaded", False)),
            port=int(data.get("port", 51826)),
            address=data.get("address"),
            state_directory=str(data.get("stateDirectory", "")),
            last_seen=data.get("lastSeen"),
            pincode=data.get("pincode"),
            setup_uri=data.get("setupURI"),
            device_name=device_name,
        )


def format_degrees(value: float) -> str:
    return str(int(round(value))) if abs(value - round(value)) < 1e-6 else f"{value:.1f}"


def mode_title(mode: str) -> str:
    return {
        "cool": "Cooling",
        "heat": "Heating",
        "dry": "Dehumidifying",
        "fan": "Fan only",
        "auto": "Auto mode",
    }.get(mode, mode.capitalize())


def state_matches(state: ACState, key: str, value: str) -> bool:
    if key == "power":
        return state.power == (value == "on")
    if key == "temperature":
        try:
            return abs(state.temperature - float(value)) < 0.1
        except ValueError:
            return False
    if key == "mode":
        return state.mode == value
    if key == "fan":
        return state.fan == value
    if key == "display":
        return state.display == (value == "on")
    if key == "swing":
        return state.swing == (value == "on")
    return False


def resolve_backend_command() -> list[str]:
    """Locate the Typhoon JSON CLI command to execute for backend operations."""
    if raw := os.environ.get("TYPHOON_BACKEND_CMD"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and parsed and all(isinstance(x, str) for x in parsed):
                return parsed
        except ValueError:
            pass
    if getattr(sys, "frozen", False):
        return [sys.executable]
    project_root = Path(__file__).resolve().parents[2]
    venv_python = project_root / ".venv/bin/python"
    if venv_python.is_file() and os.access(venv_python, os.X_OK) and (project_root / "typhoon").is_dir():
        return [str(venv_python), "-m", "typhoon"]
    local_bin = Path.home() / ".local/bin/typhoon"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return [str(local_bin)]
    if installed := shutil.which("typhoon"):
        return [installed]
    return [sys.executable, "-m", "typhoon"]


def run_backend(arguments: list[str], *, input_data: bytes | None = None, timeout: float = 60.0) -> dict:
    """Invoke the Typhoon CLI with --json and return the decoded response dict."""
    if input_data is not None and len(input_data) > 16_384:
        raise BackendError("The sign-in details are too long. Check the email and password fields.")
    cmd = [*resolve_backend_command(), "--json", *arguments]
    try:
        result = subprocess.run(
            cmd,
            input=input_data,
            stdin=None if input_data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise BackendError(
            "The connection did not answer in time. Check the air conditioner is online, then refresh."
        ) from None
    except OSError as exc:
        raise BackendError(f"Could not start the Typhoon backend: {exc}") from None

    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BackendError(
            f"The controller returned an unreadable response (exit {result.returncode}). "
            "Check your Typhoon installation and try again."
        ) from None

    if not isinstance(payload, dict):
        raise BackendError("The controller returned an invalid response.")
    if not payload.get("ok") or result.returncode != 0:
        raise BackendError(payload.get("error") or "The air conditioner could not complete this request.")
    return payload


def _backend_python_executable() -> str:
    cmd = resolve_backend_command()
    first = Path(cmd[0])
    if first.name.startswith("python") and first.is_file():
        return str(first)
    sibling = first.resolve().parent / "python"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    project_venv = Path(__file__).resolve().parents[2] / ".venv/bin/python"
    if project_venv.is_file() and os.access(project_venv, os.X_OK):
        return str(project_venv)
    return sys.executable


def generate_qr_matrix(uri: str) -> list[list[bool]]:
    """Build a 2D boolean QR module matrix (True=dark, False=light) with quiet zone."""
    try:
        import pyqrcode  # type: ignore[import-not-found]
        text = pyqrcode.create(uri, error="M").text(quiet_zone=2)
    except ImportError:
        python_exe = _backend_python_executable()
        result = subprocess.run(
            [python_exe, "-c", "import pyqrcode, sys; print(pyqrcode.create(sys.argv[1], error='M').text(quiet_zone=2))", uri],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return []
        text = result.stdout
    lines = [line for line in text.splitlines() if line.strip()]
    return [[ch == "1" for ch in line] for line in lines]


def bundled_fonts_dir() -> Path | None:
    """Return the path to bundled David Mono fonts if present."""
    candidates = [
        Path("/app/share/typhoon/Fonts"),
        Path(__file__).resolve().parents[2] / "packaging/Fonts",
        Path.home() / ".local/share/typhoon/Fonts",
        Path("/usr/share/typhoon/Fonts"),
    ]
    for folder in candidates:
        if folder.is_dir() and any(folder.glob("*.ttf")):
            return folder
    return None
