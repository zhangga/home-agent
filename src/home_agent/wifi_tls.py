"""Find the Mac's Wi-Fi IPv4 subnet and maintain its local HTTPS identity."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

_HOME_RANGES = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


@dataclass(frozen=True)
class WifiNetwork:
    interface: str
    address: str
    subnet: IPv4Network

    def allows(self, peer: str) -> bool:
        try:
            ip = IPv4Address(peer)
        except ValueError:
            return False
        return ip in self.subnet and ip not in (self.subnet.network_address, self.subnet.broadcast_address)


def _output(*args: str) -> str:
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise RuntimeError("无法读取 Mac 的 Wi-Fi 状态，请检查网络连接。") from exc


def discover_wifi() -> WifiNetwork:
    """Use only Wi-Fi hardware ports, even when a VPN owns the default route."""
    ports = _output("/usr/sbin/networksetup", "-listallhardwareports")
    for interface in re.findall(r"^Hardware Port: (?:Wi-Fi|AirPort)\s*\nDevice: (en\d+)\s*$", ports, re.M):
        info = _output("/sbin/ifconfig", interface)
        if not re.search(r"^\s*status: active\s*$", info, re.M):
            continue
        for address, mask in re.findall(r"^\s*inet (\S+) netmask (\S+)", info, re.M):
            try:
                netmask = IPv4Address(int(mask, 16) if mask.startswith("0x") else mask)
                subnet = IPv4Network((address, str(netmask)), strict=False)
            except ValueError:
                continue
            wifi = WifiNetwork(interface, address, subnet)
            if (netmask == subnet.netmask and wifi.allows(address)
                    and any(subnet.subnet_of(block) for block in _HOME_RANGES)):
                return wifi
    raise RuntimeError("未找到可用的 Wi-Fi 内网地址，请让 Mac 连接家庭 Wi-Fi。")


@dataclass(frozen=True)
class LocalCertificate:
    certfile: Path
    keyfile: Path
    fingerprint: str


def _cached(certfile: Path, keyfile: Path, ip: IPv4Address, now: datetime) -> x509.Certificate | None:
    try:
        for path in (certfile, keyfile):
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return None
        cert = x509.load_pem_x509_certificate(certfile.read_bytes())
        if not cert.not_valid_before_utc <= now < cert.not_valid_after_utc - timedelta(days=7):
            return None
        extension = cert.extensions.get_extension_for_class
        if (list(extension(x509.SubjectAlternativeName).value) != [x509.IPAddress(ip)]
                or extension(x509.BasicConstraints).value.ca
                or list(extension(x509.ExtendedKeyUsage).value) != [ExtendedKeyUsageOID.SERVER_AUTH]):
            return None
        key = serialization.load_pem_private_key(keyfile.read_bytes(), password=None)
        cert.verify_directly_issued_by(cert)
        if isinstance(key, ec.EllipticCurvePrivateKey) and key.public_key() == cert.public_key():
            return cert
    except (FileNotFoundError, ValueError, TypeError, InvalidSignature, UnsupportedAlgorithm, x509.ExtensionNotFound):
        pass
    return None


def _write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def ensure_certificate(address: str, directory: Path = Path(".local/admin-tls")) -> LocalCertificate:
    """Reuse a single self-signed leaf for this IP. Never change the system trust store."""
    ip = IPv4Address(address)
    now = datetime.now(timezone.utc)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise RuntimeError("手机访问证书目录权限异常，请检查本机配置。")
    certfile, keyfile = directory / "cert.pem", directory / "key.pem"
    cert = _cached(certfile, keyfile, ip, now)
    if cert is None:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Home Agent")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=10))
            .not_valid_after(now + timedelta(days=90))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256())
        )
        _write(keyfile, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
        _write(certfile, cert.public_bytes(serialization.Encoding.PEM))
    return LocalCertificate(certfile, keyfile, cert.fingerprint(hashes.SHA256()).hex(":").upper())
