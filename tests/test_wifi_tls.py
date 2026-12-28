"""Mock Mac hardware output and keep all test credentials in temporary directories."""

import ssl
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Network
from pathlib import Path
from unittest.mock import call, patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.x509.oid import ExtendedKeyUsageOID

from home_agent import wifi_tls

PORTS = """Hardware Port: Ethernet
Device: en0

Hardware Port: Wi-Fi
Device: en3
Ethernet Address: hidden

Hardware Port: VPN
Device: utun0
"""


class WifiNetworkTests(unittest.TestCase):
    def find(self, address="192.168.30.22", mask="0xffffff80", status="active"):
        info = f"en3: flags=8863\n\tinet {address} netmask {mask} broadcast 192.168.30.127\n\tstatus: {status}\n"
        with patch.object(wifi_tls, "_output", side_effect=[PORTS, info]) as output:
            wifi = wifi_tls.discover_wifi()
            self.assertEqual(output.call_args_list, [
                call("/usr/sbin/networksetup", "-listallhardwareports"), call("/sbin/ifconfig", "en3"),
            ])
            return wifi

    def test_only_wifi_interface_and_usable_peers_in_exact_subnet(self):
        wifi = self.find()
        self.assertEqual(wifi, wifi_tls.WifiNetwork("en3", "192.168.30.22", IPv4Network("192.168.30.0/25")))
        for peer in (wifi.address, "192.168.30.1", "192.168.30.126"):
            self.assertTrue(wifi.allows(peer))
        for peer in ("192.168.30.0", "192.168.30.127", "192.168.30.130", "127.0.0.1", "::1",
                     "::ffff:192.168.30.22", "hostname", "192.168.30.27:65432"):
            self.assertFalse(wifi.allows(peer))
        self.assertEqual(self.find("172.16.0.1", "255.255.255.0").subnet.prefixlen, 24)
        self.assertTrue(self.find("10.0.0.11").allows("10.0.0.12"))

    def test_rejects_disconnected_and_non_private_or_malformed_networks(self):
        with self.assertRaisesRegex(RuntimeError, "Wi-Fi"):
            self.find(status="inactive")
        for address, mask in (("169.254.0.10", "0xffff0000"), ("10.0.0.5", "0xfe000000"),
                              ("192.168.30.10", "0xff00ff00"), ("192.168.30.10", "invalid"),
                              ("127.0.0.1", "0xff000000"), ("203.0.113.99", "0xffffff00"),
                              ("100.64.1.1", "0xffffff00"), ("192.168.30.10", "0xffffffff")):
            with self.subTest(address=address, mask=mask), self.assertRaisesRegex(RuntimeError, "Wi-Fi"):
                self.find(address, mask)

    def test_no_fallback_to_another_interface(self):
        with patch.object(wifi_tls, "_output", return_value="Hardware Port: Wi-Fi\nDevice: utun3\n") as output:
            with self.assertRaises(RuntimeError):
                wifi_tls.discover_wifi()
            self.assertEqual(output.call_count, 1)
        with patch("subprocess.check_output", side_effect=subprocess.TimeoutExpired("test", 3)):
            with self.assertRaisesRegex(RuntimeError, "Wi-Fi"):
                wifi_tls.discover_wifi()


class LocalCertificateTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "tls"
        self.address = "192.168.30.22"
        self.first = wifi_tls.ensure_certificate(self.address, self.folder)

    def test_reusable_leaf_and_private_key(self):
        self.assertEqual(wifi_tls.ensure_certificate(self.address, self.folder), self.first)
        self.assertEqual(self.first.keyfile.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(self.first.certfile, self.first.keyfile)
        cert = x509.load_pem_x509_certificate(self.first.certfile.read_bytes())
        self.assertEqual(self.first.fingerprint, cert.fingerprint(hashes.SHA256()).hex(":").upper())
        ext = cert.extensions.get_extension_for_class
        self.assertFalse(ext(x509.BasicConstraints).value.ca)
        self.assertEqual(list(ext(x509.ExtendedKeyUsage).value), [ExtendedKeyUsageOID.SERVER_AUTH])
        self.assertEqual([str(ip) for ip in ext(x509.SubjectAlternativeName).value.get_values_for_type(x509.IPAddress)],
                         [self.address])

    def test_rotates_for_changed_address_and_upcoming_expiration(self):
        next_ip = "192.168.30.50"
        changed = wifi_tls.ensure_certificate(next_ip, self.folder)
        self.assertNotEqual(self.first.fingerprint, changed.fingerprint)
        with patch.object(wifi_tls, "datetime") as clock:
            clock.now.return_value = datetime.now(timezone.utc) + timedelta(days=85)
            fresh = wifi_tls.ensure_certificate(next_ip, self.folder)
            self.assertNotEqual(changed.fingerprint, fresh.fingerprint)
            self.assertEqual(fresh, wifi_tls.ensure_certificate(next_ip, self.folder))

    def test_rotates_unprotected_or_invalid_key(self):
        self.first.keyfile.chmod(0o644)
        second = wifi_tls.ensure_certificate(self.address, self.folder)
        self.assertNotEqual(self.first.fingerprint, second.fingerprint)
        self.assertEqual(second.keyfile.stat().st_mode & 0o777, 0o600)
        second.keyfile.write_bytes(b"broken")
        third = wifi_tls.ensure_certificate(self.address, self.folder)
        self.assertNotEqual(second.fingerprint, third.fingerprint)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(third.certfile, third.keyfile)

    def test_refuses_linked_directory(self):
        link = self.folder.parent / "alias"
        link.symlink_to(self.folder)
        with self.assertRaises(RuntimeError):
            wifi_tls.ensure_certificate(self.address, link)
