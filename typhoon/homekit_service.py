"""User-scoped background service management for the Typhoon Home bridge.

Supports launchd on macOS and systemd user services on Linux.
Only ``pairing()`` returns the local setup secret. Status, enable, and disable
never include it. No function runs automatically at import time.
"""

import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from . import homekit
from .config import load_config
from .errors import TyphoonError

LABEL = "com.tuxpepe1893.typhoon.homekit"
SYSTEMD_UNIT = "typhoon-homekit.service"


def launch_agent_path():
    return Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def systemd_unit_path():
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_config) if xdg_config else Path.home() / ".config"
    return base / "systemd/user" / SYSTEMD_UNIT


def _service_target():
    return f"gui/{os.getuid()}/{LABEL}"


def _launchctl(*arguments, check=True):
    if sys.platform != "darwin":
        raise TyphoonError("launchctl is only available on macOS.")
    try:
        result = subprocess.run(["/bin/launchctl", *arguments], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise TyphoonError("macOS did not respond while managing the Typhoon Home bridge.") from None
    if check and result.returncode:
        raise TyphoonError("macOS could not update the Typhoon Home bridge service. Check Login Items in System Settings, then try again.")
    return result.returncode


def _systemctl(*arguments, check=True):
    if not sys.platform.startswith("linux"):
        raise TyphoonError("systemd user services are only available on Linux.")
    systemctl = shutil.which("systemctl") or "/usr/bin/systemctl"
    try:
        result = subprocess.run([systemctl, "--user", *arguments], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise TyphoonError("systemd did not respond while managing the Typhoon Home bridge.") from None
    if check and result.returncode:
        raise TyphoonError("systemd could not update the Typhoon Home bridge service. Check 'systemctl --user status typhoon-homekit.service', then try again.")
    return result.returncode


def _loaded():
    if sys.platform == "darwin":
        return _launchctl("print", _service_target(), check=False) == 0
    if sys.platform.startswith("linux"):
        return _systemctl("is-active", "--quiet", SYSTEMD_UNIT, check=False) == 0
    return False


def _installed_backend():
    if getattr(sys, "frozen", False):
        candidates = [Path(sys.executable)]
    else:
        candidates = [Path.home() / "Applications/Typhoon.app/Contents/Resources/typhoon-backend",
                      Path("/Applications/Typhoon.app/Contents/Resources/typhoon-backend")]
    for candidate in candidates:
        # Use the installed app, never a source checkout, transient PyInstaller
        # directory, interpreter, shell wrapper, or arbitrary executable.
        if (candidate.name == "typhoon-backend" and candidate.parent.name == "Resources"
                and candidate.parent.parent.name == "Contents"
                and candidate.parent.parent.parent.name == "Typhoon.app"
                and candidate.is_file() and os.access(candidate, os.X_OK)):
            return candidate.resolve()
    raise TyphoonError("Install Typhoon.app in Applications before enabling its automatic Home bridge.")


def _linux_backend_command():
    if getattr(sys, "frozen", False):
        return [str(Path(sys.executable).resolve())]
    for candidate in (Path.home() / ".local/bin/typhoon", Path(shutil.which("typhoon") or "")):
        if candidate.name == "typhoon" and candidate.is_file() and os.access(candidate, os.X_OK):
            return [str(candidate.resolve())]
    if sys.executable and os.access(sys.executable, os.X_OK):
        return [str(Path(sys.executable).resolve()), "-m", "typhoon"]
    raise TyphoonError("Install Typhoon before enabling its automatic Home bridge.")


def _write_file_atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".typhoon-homekit-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_plist(path, data):
    _write_file_atomic(path, plistlib.dumps(data, sort_keys=True))


def _render_systemd_unit(arguments: list[str], folder: Path, error_log: Path) -> str:
    exec_start = " ".join(shlex.quote(arg) for arg in arguments)
    return (
        "[Unit]\n"
        "Description=Typhoon Apple Home Bridge\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        f"ExecStart={exec_start}\n"
        f"WorkingDirectory={folder}\n"
        "Restart=always\n"
        "RestartSec=10\n"
        "StandardOutput=null\n"
        f"StandardError=append:{error_log}\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def status():
    result = homekit.status()
    if sys.platform == "darwin":
        enabled = launch_agent_path().is_file()
    elif sys.platform.startswith("linux"):
        enabled = systemd_unit_path().is_file()
    else:
        enabled = False
    result.update(enabled=enabled, serviceLoaded=_loaded())
    return result


def enable():
    """Install and bootstrap only this user's Typhoon job; retain pairing keys."""
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        raise TyphoonError("The automatic Home bridge service requires macOS or Linux with systemd.")
    identity = load_config()
    if identity is None:
        raise TyphoonError("Connect to the local air conditioner in Typhoon before enabling Apple Home.")
    folder = homekit.state_directory()
    previous = homekit._read_settings(folder)
    if previous:
        pinned = previous.get("device", {})
        if (pinned.get("mac"), pinned.get("devtype")) != (identity.mac, identity.devtype):
            raise TyphoonError("The saved Home bridge belongs to another air conditioner. Restore its original Typhoon selection.")
    port_args = []
    if previous and previous.get("port", homekit.DEFAULT_PORT) != homekit.DEFAULT_PORT:
        port = previous["port"]
        if type(port) is not int or not 1024 <= port <= 65535:
            raise TyphoonError("The saved Home bridge port is invalid.")
        port_args = ["--port", str(port)]
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    error_log = folder / "bridge-error.log"
    fd = os.open(error_log, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    os.close(fd)

    if sys.platform.startswith("linux"):
        arguments = [*_linux_backend_command(), "--json", "homekit", "start", *port_args]
        unit_path = systemd_unit_path()
        unit_text = _render_systemd_unit(arguments, folder, error_log)
        old_unit = unit_path.read_text(encoding="utf-8") if unit_path.is_file() else None
        loaded = _loaded()
        _write_file_atomic(unit_path, unit_text.encode("utf-8"))
        _systemctl("daemon-reload")
        if loaded and old_unit != unit_text:
            _systemctl("restart", SYSTEMD_UNIT)
        elif not loaded:
            _systemctl("enable", "--now", SYSTEMD_UNIT)
        else:
            _systemctl("enable", SYSTEMD_UNIT)
        return status()

    executable = _installed_backend()
    path = launch_agent_path()
    arguments = [str(executable), "--json", "homekit", "start", *port_args]
    job = {"Label": LABEL, "ProgramArguments": arguments,
           "WorkingDirectory": str(folder), "RunAtLoad": True, "KeepAlive": True,
           "ThrottleInterval": 10, "ProcessType": "Background",
           "LimitLoadToSessionType": "Aqua", "LowPriorityIO": True,
           "StandardOutPath": "/dev/null", "StandardErrorPath": str(error_log),
           "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"}}
    old_job = None
    try:
        with path.open("rb") as stream:
            old_job = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException):
        pass
    loaded = _loaded()
    if loaded and old_job != job:
        _launchctl("bootout", _service_target())
        loaded = False
    _write_plist(path, job)
    _launchctl("enable", _service_target())
    if not loaded:
        # bootout may return before launchd finishes removing the old job.
        # Its immediate replacement then fails with EIO (5); retry briefly.
        for attempt in range(5):
            result = _launchctl("bootstrap", f"gui/{os.getuid()}", str(path), check=False)
            if result == 0:
                break
            if result != 5 or attempt == 4:
                raise TyphoonError("macOS could not start the Typhoon Home bridge service. Check Login Items in System Settings, then try again.")
            time.sleep(0.25 * (attempt + 1))
    return status()


def disable():
    """Stop/unregister our own login job; leave identity and pairing files alone."""
    if sys.platform.startswith("linux"):
        unit_path = systemd_unit_path()
        if _loaded() or unit_path.is_file():
            _systemctl("disable", "--now", SYSTEMD_UNIT, check=False)
        try:
            unit_path.unlink(missing_ok=True)
        except OSError:
            raise TyphoonError("The Home bridge stopped, but its systemd service file could not be removed.") from None
        _systemctl("daemon-reload", check=False)
        return status()
    if _loaded():
        _launchctl("bootout", _service_target())
    try:
        launch_agent_path().unlink(missing_ok=True)
    except OSError:
        raise TyphoonError("The Home bridge stopped, but its login item could not be removed.") from None
    return status()


def pairing():
    """Explicitly reveal the local Home pairing secret to this user."""
    public = status()
    if not public["running"]:
        raise TyphoonError("Start the Home bridge and wait for it to connect before showing its pairing code.")
    settings = homekit._read_settings(homekit.state_directory()) or {}
    pincode, uri = settings.get("pincode"), settings.get("setupURI")
    if not isinstance(pincode, str) or not re.fullmatch(r"\d{3}-\d{2}-\d{3}", pincode):
        raise TyphoonError("The Home bridge has not created a valid pairing code yet.")
    if not isinstance(uri, str) or not re.fullmatch(r"X-HM://[0-9A-Z]{13}", uri):
        raise TyphoonError("The Home bridge is still starting. Refresh and try showing its pairing code again.")
    return {**public, "pincode": pincode, "setupURI": uri}
