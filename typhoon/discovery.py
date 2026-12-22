"""Bounded Broadlink discovery, including shorter AUX discovery responses."""

import ctypes
import ctypes.util
import ipaddress
import re
import selectors
import shutil
import socket
import subprocess
import sys
import time

from broadlink.protocol import Datetime

from .config import DeviceIdentity, SUPPORTED_TYPE
from .errors import TyphoonError

DISCOVERY_PORTS = (80, 15001, 2415)


def _interfaces_from_ip() -> list[dict]:
    ip_bin = shutil.which("ip") or next((p for p in ("/usr/sbin/ip", "/sbin/ip", "/usr/bin/ip") if shutil.which(p)), None)
    if not ip_bin:
        return []
    try:
        output = subprocess.run([ip_bin, "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=3, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    result = []
    for line in output.splitlines():
        match = re.match(r"^\d+:\s+(\S+)\s+inet\s+(\d+(?:\.\d+){3})/(\d+)(?:.*?\bbrd\s+(\d+(?:\.\d+){3}))?", line.strip())
        if not match:
            continue
        name, addr, prefix, brd = match.groups()
        iface = ipaddress.IPv4Interface(f"{addr}/{prefix}")
        if iface.ip.is_loopback:
            continue
        broadcast = brd or str(iface.network.broadcast_address)
        result.append({"name": name, "address": addr, "broadcast": broadcast})
    return result


def _interfaces_from_ifconfig() -> list[dict]:
    ifconfig_bin = "/sbin/ifconfig" if sys.platform == "darwin" else (shutil.which("ifconfig") or "/sbin/ifconfig")
    try:
        output = subprocess.run([ifconfig_bin], capture_output=True, text=True, timeout=3, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    result = []
    name = ""
    for line in output.splitlines():
        if line and not line[0].isspace():
            name = line.split(":", 1)[0]
        match = re.search(r"\binet (\d+(?:\.\d+){3})\b.*?\bbroadcast (\d+(?:\.\d+){3})\b", line)
        if match and not ipaddress.IPv4Address(match[1]).is_loopback:
            result.append({"name": name, "address": match[1], "broadcast": match[2]})
    return result


def _interfaces_from_getifaddrs() -> list[dict]:
    """Pure-Python libc getifaddrs fallback (works inside Flatpak/containers without ip or ifconfig)."""
    if not sys.platform.startswith("linux"):
        return []
    libc_name = ctypes.util.find_library("c") or "libc.so.6"
    try:
        libc = ctypes.CDLL(libc_name)
    except OSError:
        return []

    class SockAddrIn(ctypes.Structure):
        _fields_ = [
            ("sin_family", ctypes.c_uint16),
            ("sin_port", ctypes.c_uint16),
            ("sin_addr", ctypes.c_ubyte * 4),
            ("sin_zero", ctypes.c_ubyte * 8),
        ]

    class IfAddrs(ctypes.Structure):
        pass

    IfAddrs._fields_ = [
        ("ifa_next", ctypes.POINTER(IfAddrs)),
        ("ifa_name", ctypes.c_char_p),
        ("ifa_flags", ctypes.c_uint),
        ("ifa_addr", ctypes.c_void_p),
        ("ifa_netmask", ctypes.c_void_p),
        ("ifa_ifu", ctypes.c_void_p),
        ("ifa_data", ctypes.c_void_p),
    ]

    libc.getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(IfAddrs))]
    libc.getifaddrs.restype = ctypes.c_int
    libc.freeifaddrs.argtypes = [ctypes.POINTER(IfAddrs)]
    libc.freeifaddrs.restype = None

    ptr = ctypes.POINTER(IfAddrs)()
    if libc.getifaddrs(ctypes.byref(ptr)) != 0:
        return []
    result = []
    try:
        cur = ptr
        while cur:
            entry = cur.contents
            if entry.ifa_addr:
                sa = ctypes.cast(entry.ifa_addr, ctypes.POINTER(SockAddrIn)).contents
                if sa.sin_family == socket.AF_INET:
                    addr = socket.inet_ntoa(bytes(sa.sin_addr))
                    ip_obj = ipaddress.IPv4Address(addr)
                    if not ip_obj.is_loopback:
                        broadcast = None
                        if entry.ifa_netmask:
                            nm = ctypes.cast(entry.ifa_netmask, ctypes.POINTER(SockAddrIn)).contents
                            if nm.sin_family == socket.AF_INET:
                                netmask = socket.inet_ntoa(bytes(nm.sin_addr))
                                broadcast = str(ipaddress.IPv4Interface(f"{addr}/{netmask}").network.broadcast_address)
                        name = entry.ifa_name.decode("utf-8", errors="replace") if entry.ifa_name else ""
                        result.append({"name": name, "address": addr, "broadcast": broadcast or "255.255.255.255"})
            cur = entry.ifa_next
    finally:
        libc.freeifaddrs(ptr)
    return result


def local_interfaces() -> list[dict]:
    """Read local interface addresses; this does not contact network devices."""
    if sys.platform == "darwin":
        return _interfaces_from_ifconfig()
    return _interfaces_from_ip() or _interfaces_from_ifconfig() or _interfaces_from_getifaddrs()


def discovery_packet(address: str, port: int, *, magic=False, reversed_address=True) -> bytes:
    packet = bytearray(0x30)
    if magic:
        packet[:8] = bytes.fromhex("5aa5aa555aa5aa55")
    packet[0x08:0x14] = Datetime.pack(Datetime.now())
    # Broadlink's official Python library specifies little-endian address bytes.
    address_bytes = socket.inet_aton(address)
    packet[0x18:0x1C] = address_bytes[::-1] if reversed_address else address_bytes
    packet[0x1C:0x1E] = port.to_bytes(2, "little")
    packet[0x26] = 6
    packet[0x20:0x22] = (sum(packet, 0xBEAF) & 0xFFFF).to_bytes(2, "little")
    return bytes(packet)


def parse_discovery_response(packet: bytes, host: tuple[str, int]) -> DeviceIdentity | None:
    # Device identity ends at byte 64. Legacy AUX responses are only 72 bytes;
    # Broadlink 0.19's scanner unconditionally reads byte 127 and misses them.
    if len(packet) < 64 or packet[0x26] != 7:
        return None
    devtype = int.from_bytes(packet[0x34:0x36], "little")
    if devtype != SUPPORTED_TYPE:
        return None
    mac = packet[0x3A:0x40][::-1]
    if mac in (bytes(6), bytes([255]) * 6):
        return None
    raw_name = packet[0x40:min(len(packet), 0x7F)].split(b"\0", 1)[0]
    name = raw_name.decode("utf-8", errors="replace").strip()
    name = "".join(c for c in name if ord(c) >= 32)
    return DeviceIdentity(
        host=host[0], mac=mac.hex(":"), devtype=devtype,
        name=name or "Tornado air conditioner", locked=bool(packet[0x7F]) if len(packet) > 0x7F else False,
        port=host[1],
    )


def discover(timeout: float = 5, host: str | None = None) -> list[DeviceIdentity]:
    if not 0 < timeout <= 60:
        raise TyphoonError("Discovery timeout must be greater than zero and at most 60 seconds.")
    if host:
        try:
            host = str(ipaddress.IPv4Address(host))
        except ValueError as exc:
            raise TyphoonError("Discovery host must be an IPv4 address.") from exc
    interfaces = local_interfaces()
    if not interfaces:
        interfaces = [{"address": "0.0.0.0", "broadcast": "255.255.255.255"}]
    sockets = []
    errors = []
    devices = {}
    with selectors.DefaultSelector() as selector:
        try:
            for interface in interfaces:
                conn = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sockets.append(conn)
                try:
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    conn.bind((interface["address"], 0))
                    conn.setblocking(False)
                    packets = [discovery_packet(interface["address"], conn.getsockname()[1],
                                                magic=magic, reversed_address=reversed_address)
                               for magic in (False, True) for reversed_address in (True, False)]
                    destinations = [host] if host else list(dict.fromkeys([interface["broadcast"], "255.255.255.255"]))
                    selector.register(conn, selectors.EVENT_READ, (packets, destinations))
                except OSError as exc:
                    errors.append(str(exc))
                    conn.close()
            if not selector.get_map():
                perm_hint = "Check macOS Local Network permission. " if sys.platform == "darwin" else "Check your firewall and network interface settings. "
                raise TyphoonError("Cannot open local discovery sockets. " + perm_hint + "; ".join(errors))
            deadline = time.monotonic() + timeout
            next_send = 0
            sent = 0
            while time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_send:
                    for key in selector.get_map().values():
                        packets, destinations = key.data
                        for destination in destinations:
                            for port in DISCOVERY_PORTS:
                                for packet in packets:
                                    try:
                                        key.fileobj.sendto(packet, (destination, port))
                                        sent += 1
                                    except OSError as exc:
                                        errors.append(str(exc))
                    next_send = now + 1
                for key, _ in selector.select(max(0, min(deadline, next_send) - time.monotonic())):
                    try:
                        packet, address = key.fileobj.recvfrom(2048)
                    except (BlockingIOError, OSError):
                        continue
                    if host and address[0] != host:
                        continue
                    device = parse_discovery_response(packet, address)
                    if device:
                        devices[device.mac] = device
            if sent == 0:
                perm_hint = "Check macOS Local Network permission and the Wi-Fi connection. " if sys.platform == "darwin" else "Check your firewall and Wi-Fi connection. "
                raise TyphoonError("Discovery packets could not be sent. " + perm_hint + "; ".join(dict.fromkeys(errors)))
        finally:
            for conn in sockets:
                conn.close()
    return sorted(devices.values(), key=lambda device: (device.name, device.mac))
