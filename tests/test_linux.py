"""Tests for Linux platform support (XDG config, iproute2, Secret Service, systemd, GTK/Qt selection)."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from typhoon import config, discovery, homekit, homekit_service as service, keychain
from typhoon.config import DeviceIdentity
from typhoon.errors import TyphoonError
from typhoon.gui import backend as gui_backend, desktop, launcher
from typhoon.gui.desktop import detect_desktop, detect_toolkit, resolve_toolkit


def test_config_path_uses_xdg_on_linux(tmp_path, monkeypatch):
    # Restore real config_path (conftest patches it globally for isolation).
    import importlib
    import typhoon.config as cfg_mod
    real_config_path = importlib.reload(cfg_mod).config_path

    monkeypatch.delenv("TYPHOON_CONFIG_DIR", raising=False)
    monkeypatch.setattr(cfg_mod.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert real_config_path() == tmp_path / "xdg/typhoon/device.json"

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(cfg_mod.Path, "home", lambda: tmp_path / "home")
    assert real_config_path() == tmp_path / "home/.config/typhoon/device.json"

    monkeypatch.setattr(cfg_mod.sys, "platform", "darwin")
    assert real_config_path() == tmp_path / "home/Library/Application Support/Typhoon/device.json"

    # Re-apply test isolation for subsequent tests in this module.
    monkeypatch.setattr(config, "config_path", lambda: tmp_path / "Typhoon/device.json")


def test_linux_interfaces_from_iproute2(monkeypatch):
    sample = (
        "1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever\n"
        "2: wlp2s0    inet 10.100.102.115/24 brd 10.100.102.255 scope global dynamic wlp2s0\n"
        "3: eth0    inet 192.168.50.10/24 scope global eth0\n"
    )
    monkeypatch.setattr(discovery.sys, "platform", "linux")
    monkeypatch.setattr(discovery.shutil, "which", lambda name: "/usr/sbin/ip" if name == "ip" else None)
    monkeypatch.setattr(
        discovery.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(stdout=sample, returncode=0),
    )
    ifaces = discovery.local_interfaces()
    assert ifaces == [
        {"name": "wlp2s0", "address": "10.100.102.115", "broadcast": "10.100.102.255"},
        {"name": "eth0", "address": "192.168.50.10", "broadcast": "192.168.50.255"},
    ]


def test_linux_secret_service_roundtrip_never_puts_secret_in_argv(monkeypatch):
    monkeypatch.setattr(keychain.sys, "platform", "linux")
    monkeypatch.setattr(keychain.shutil, "which", lambda name: "/usr/bin/secret-tool" if name == "secret-tool" else None)
    store: dict[tuple[str, str], bytes] = {}
    recorded_cmds: list[list[str]] = []

    def fake_run(cmd, *, input=None, **kwargs):
        recorded_cmds.append(list(cmd))
        action = cmd[1]
        if action == "store":
            acct = cmd[cmd.index("account") + 1]
            svc = cmd[cmd.index("service") + 1]
            assert input is not None
            store[(svc, acct)] = input
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        if action == "lookup":
            acct = cmd[cmd.index("account") + 1]
            svc = cmd[cmd.index("service") + 1]
            if (svc, acct) in store:
                return SimpleNamespace(returncode=0, stdout=store[(svc, acct)], stderr=b"")
            return SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
        if action == "clear":
            acct = cmd[cmd.index("account") + 1]
            svc = cmd[cmd.index("service") + 1]
            store.pop((svc, acct), None)
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        raise AssertionError(f"unexpected secret-tool action {action}")

    monkeypatch.setattr(keychain.subprocess, "run", fake_run)

    secret_payload = {"token": "super-secret-value-123"}
    assert keychain.load_secret("cloud") is None
    keychain.save_secret("cloud", secret_payload)
    # Secret must never appear in argv.
    assert all("super-secret-value-123" not in " ".join(cmd) for cmd in recorded_cmds)
    assert keychain.load_secret("cloud") == secret_payload
    keychain.delete_secret("cloud")
    assert keychain.load_secret("cloud") is None


def test_linux_secret_service_error_is_redacted(monkeypatch):
    monkeypatch.setattr(keychain.sys, "platform", "linux")
    monkeypatch.setattr(keychain.shutil, "which", lambda name: "/usr/bin/secret-tool" if name == "secret-tool" else None)
    monkeypatch.setattr(
        keychain.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=1, stdout=b"", stderr=b"dbus internal error"),
    )
    with pytest.raises(TyphoonError, match="Linux Secret Service"):
        keychain.load_secret("cloud")


def test_linux_homekit_systemd_service_lifecycle(tmp_path, monkeypatch):
    folder = tmp_path / "config/typhoon/homekit"
    folder.mkdir(parents=True)
    unit = tmp_path / "config/systemd/user/typhoon-homekit.service"
    backend = tmp_path / "bin/typhoon"
    backend.parent.mkdir(parents=True)
    backend.write_text("#!/bin/sh\n")
    backend.chmod(0o755)

    identity = DeviceIdentity("192.0.2.50", "aa:bb:cc:dd:ee:ff")
    monkeypatch.setattr(homekit, "state_directory", lambda: folder)
    monkeypatch.setattr(service, "systemd_unit_path", lambda: unit)
    monkeypatch.setattr(service, "load_config", lambda: identity)
    monkeypatch.setattr(service, "_linux_backend_command", lambda: [str(backend)])
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl" if name == "systemctl" else None)

    state = {"active": False}
    commands = []

    def fake_run(cmd, **kwargs):
        assert cmd[:2] == ["/usr/bin/systemctl", "--user"]
        commands.append(cmd[2:])
        sub = cmd[2]
        if sub == "is-active":
            return SimpleNamespace(returncode=0 if state["active"] else 3, stdout="", stderr="")
        if sub == "enable" and "--now" in cmd:
            state["active"] = True
        if sub == "disable":
            state["active"] = False
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(service.subprocess, "run", fake_run)

    res = service.enable()
    assert unit.is_file()
    assert unit.stat().st_mode & 0o777 == 0o600
    text = unit.read_text()
    assert f"ExecStart={backend} --json homekit start" in text
    assert "StandardOutput=null" in text
    assert res["enabled"] is True and res["serviceLoaded"] is True

    # Pairing file survives disable
    pairing_bytes = b'{"paired_clients":{"a":"b"}}'
    (folder / "pairing.json").write_bytes(pairing_bytes)
    res2 = service.disable()
    assert not unit.exists()
    assert (folder / "pairing.json").read_bytes() == pairing_bytes
    assert res2["enabled"] is False and res2["serviceLoaded"] is False


@pytest.mark.parametrize(
    "env,expected_desktop,expected_toolkit",
    [
        ({"XDG_CURRENT_DESKTOP": "GNOME"}, "gnome", "gtk"),
        ({"XDG_CURRENT_DESKTOP": "ubuntu:GNOME"}, "gnome", "gtk"),
        ({"XDG_CURRENT_DESKTOP": "KDE"}, "kde", "qt"),
        ({"XDG_SESSION_DESKTOP": "plasma"}, "kde", "qt"),
        ({"DESKTOP_SESSION": "plasmawayland"}, "kde", "qt"),
        ({"KDE_FULL_SESSION": "true"}, "kde", "qt"),
        ({"KDE_SESSION_VERSION": "6"}, "kde", "qt"),
        ({"DESKTOP_SESSION": "/usr/share/wayland-sessions/plasma.desktop"}, "kde", "qt"),
        ({"XDG_CURRENT_DESKTOP": "GNOME-Classic:GNOME", "KDE_FULL_SESSION": "1"}, "gnome", "gtk"),
        ({"XDG_CURRENT_DESKTOP": "GNOME", "DESKTOP_SESSION": "plasma"}, "gnome", "gtk"),
        ({"XDG_CURRENT_DESKTOP": "KDE", "XDG_SESSION_DESKTOP": "gnome"}, "kde", "qt"),
        ({"XDG_SESSION_DESKTOP": "gnome-wayland", "KDE_SESSION_VERSION": "6"}, "gnome", "gtk"),
        ({"XDG_CURRENT_DESKTOP": "GNOME", "TYPHOON_GUI_BACKEND": "qt"}, "gnome", "qt"),
        ({"XDG_CURRENT_DESKTOP": "KDE", "TYPHOON_GUI_BACKEND": "gtk"}, "kde", "gtk"),
        ({"XDG_CURRENT_DESKTOP": "sway"}, "other", "gtk"),
        ({"XDG_CURRENT_DESKTOP": "sway", "QT_QPA_PLATFORMTHEME": "qt6ct"}, "other", "qt"),
    ],
)
def test_desktop_and_toolkit_detection(env, expected_desktop, expected_toolkit):
    assert detect_desktop(env) == expected_desktop
    assert detect_toolkit(env) == expected_toolkit
    assert resolve_toolkit("auto", env) == expected_toolkit


def test_resolve_toolkit_explicit_and_invalid():
    assert resolve_toolkit("gtk", {"XDG_CURRENT_DESKTOP": "KDE"}) == "gtk"
    assert resolve_toolkit("qt", {"XDG_CURRENT_DESKTOP": "GNOME"}) == "qt"
    with pytest.raises(ValueError, match="Unsupported toolkit"):
        resolve_toolkit("motif", {})


@pytest.mark.parametrize(
    "session,available,expected",
    [("KDE", {"qt", "gtk"}, "qt"), ("GNOME", {"qt", "gtk"}, "gtk"), ("KDE", {"gtk"}, "gtk")],
)
def test_launcher_selects_available_frontend(monkeypatch, session, available, expected):
    monkeypatch.setattr(launcher.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", session)
    monkeypatch.delenv("TYPHOON_GUI_BACKEND", raising=False)
    monkeypatch.setattr(launcher, "toolkit_available_in_current_python", available.__contains__)
    monkeypatch.setattr(launcher, "find_python_for_toolkit", lambda _: None)
    calls = []
    for name in ("gtk", "qt"):
        def run(*, background, name=name):
            calls.append((name, background))
            return 0

        module = SimpleNamespace(**{f"run_{name}_app": run})
        monkeypatch.setitem(launcher.sys.modules, f"typhoon.gui.{name}_app", module)

    assert launcher.launch(background=True) == 0
    assert calls == [(expected, True)]


def test_launcher_prefers_system_qt_over_venv_gtk(monkeypatch):
    monkeypatch.setattr(launcher.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.delenv("TYPHOON_GUI_BACKEND", raising=False)
    monkeypatch.delenv("TYPHOON_REEXEC", raising=False)
    monkeypatch.setattr(launcher, "toolkit_available_in_current_python", lambda name: name == "gtk")
    monkeypatch.setattr(launcher, "find_python_for_toolkit", lambda _: "/usr/bin/python3")
    calls = []
    monkeypatch.setattr(launcher, "_reexec_with_python", lambda *args: calls.append(args) or 0)
    assert launcher.launch() == 0
    assert calls == [("/usr/bin/python3", "qt", False)]


@pytest.mark.parametrize("requested,override", [("qt", ""), ("auto", "qt"), ("auto", "")])
def test_launcher_missing_bindings(monkeypatch, capsys, requested, override):
    monkeypatch.setattr(launcher.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    monkeypatch.setenv("TYPHOON_GUI_BACKEND", override)
    available = {"gtk"} if override or requested == "qt" else set()
    monkeypatch.setattr(launcher, "toolkit_available_in_current_python", available.__contains__)
    monkeypatch.setattr(launcher, "find_python_for_toolkit", lambda _: None)
    assert launcher.launch(toolkit=requested) == 1
    assert "Qt6 Python bindings" in capsys.readouterr().err


def test_breeze_icon_is_packaged():
    from xml.etree import ElementTree

    svg = ElementTree.parse(desktop.BREEZE_ICON).getroot()
    assert svg.tag == "{http://www.w3.org/2000/svg}svg"
    assert svg.get("viewBox") == "0 0 48 48"


def test_gui_backend_models_and_qr():
    dev = gui_backend.ACDevice.from_dict(
        {"host": "192.0.2.50", "mac": "AA-BB-CC-DD-EE-FF", "devtype": 0x4E2A, "name": "Living room"}
    )
    assert dev.devtype == "0x4e2a"
    assert dev.control_identity == "local:aa:bb:cc:dd:ee:ff"
    assert dev.title == "Living room"
    assert not dev.is_cloud

    st = gui_backend.ACState.from_dict(
        {
            "power": True,
            "temperature": 23.5,
            "ambientTemperature": 25.0,
            "mode": "cool",
            "fan": "medium",
            "display": True,
            "swing": False,
        }
    )
    assert gui_backend.format_degrees(23.5) == "23.5"
    assert gui_backend.format_degrees(24.0) == "24"
    assert gui_backend.mode_title("cool") == "Cooling"
    assert gui_backend.state_matches(st, "temperature", "23.5")
    assert gui_backend.state_matches(st, "power", "on")
    assert gui_backend.state_matches(st, "swing", "off")

    matrix = gui_backend.generate_qr_matrix("X-HM://012345678ABCD")
    assert matrix and len(matrix) == len(matrix[0]) and any(any(row) for row in matrix)


def test_gui_modules_compile_cleanly():
    gui_dir = Path(__file__).resolve().parents[1] / "typhoon/gui"
    for path in sorted(gui_dir.glob("*.py")):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")
