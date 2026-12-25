"""Per-game TLS identities for the trusted egress proxy.

The signing key stays in this process. Leaf keys remain in an unmounted private
directory; only the public trust bundle is exposed to the model process.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import ssl
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aubg.adapters.base import AdapterError

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
except ImportError:
    x509 = None

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def _write(path: Path, data: bytes, mode: int) -> None:
    """Do not follow or replace an existing file, including a symlink."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as output:
        os.fchmod(output.fileno(), mode)
        output.write(data)


def _hostname(host: str) -> None:
    if (
        not isinstance(host, str)
        or len(host) > 253
        or not all(_LABEL.fullmatch(label) for label in host.split("."))
    ):
        raise ValueError("certificate hostname must be an exact lowercase DNS name")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return
    raise ValueError("certificate hostname must not be an IP address")


def _default_roots() -> list[bytes]:
    context = ssl.create_default_context()
    roots = context.get_ca_certs(binary_form=True)
    if not roots:
        # OpenSSL's hashed CA directories load lazily during a handshake. The
        # distribution bundle makes those same roots available without a network
        # request when the interpreter's compiled default CA file is absent.
        capath = ssl.get_default_verify_paths().capath
        candidates = ([Path(capath) / "ca-certificates.crt"] if capath else []) + [
            Path("/etc/ssl/certs/ca-certificates.crt"),
            Path("/etc/pki/tls/certs/ca-bundle.crt"),
        ]
        for candidate in candidates:
            if candidate.is_file():
                context.load_verify_locations(cafile=candidate)
                roots = context.get_ca_certs(binary_form=True)
                if roots:
                    break
    if not roots:
        raise AdapterError("agent TLS isolation found no default trust roots")
    return roots


class CertificateAuthority:
    """One fresh trust root and context cache for one private game directory."""

    def __init__(self, root: Path) -> None:
        if x509 is None:
            raise AdapterError(
                "AUBG_AGENT_ISOLATION=required needs the client's `isolation` extra: "
                'install it from the client\'s folder with `pip install -e "run[isolation]"`'
            )
        # The game directory itself is created by the trusted adapter; never
        # reuse a previous game's CA directory or follow a planted symlink.
        if root.is_symlink() or not root.is_dir():
            raise AdapterError("agent TLS isolation requires a private game directory")
        if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
            raise AdapterError("agent TLS game directory must be private and owned")
        self.private = root / "egress-ca"
        self.private.mkdir(mode=0o700)
        self.bundle = root / "egress-trust.pem"
        self._lock = threading.Lock()
        self._contexts: dict[str, ssl.SSLContext] = {}
        self._key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(timezone.utc)
        self._start = now - timedelta(minutes=5)
        self._end = now + timedelta(days=1)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Agent game egress")])
        self._certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self._start)
            .not_valid_after(self._end)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(self._key.public_key()),
                critical=False,
            )
            .sign(self._key, hashes.SHA256())
        )
        ca_pem = self._certificate.public_bytes(serialization.Encoding.PEM)
        _write(self.private / "ca.pem", ca_pem, 0o600)
        roots = _default_roots()
        public_roots = "".join(
            ssl.DER_cert_to_PEM_cert(cert) for cert in roots
        ).encode()
        _write(self.bundle, public_roots + ca_pem, 0o444)

    def context(self, host: str) -> ssl.SSLContext:
        """Return a cached HTTP/1.1 server context for precisely this hostname."""
        _hostname(host)
        with self._lock:
            if host not in self._contexts:
                self._contexts[host] = self._context(host)
            return self._contexts[host]

    def _context(self, host: str) -> ssl.SSLContext:
        key = ec.generate_private_key(ec.SECP256R1())
        certificate = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name(
                    [x509.NameAttribute(NameOID.COMMON_NAME, "Agent egress endpoint")]
                )
            )
            .issuer_name(self._certificate.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(self._start)
            .not_valid_after(self._end)
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    self._key.public_key()
                ),
                critical=False,
            )
            .sign(self._key, hashes.SHA256())
        )
        stem = hashlib.sha256(host.encode("ascii")).hexdigest()
        cert_path = self.private / (stem + ".pem")
        key_path = self.private / (stem + ".key")
        _write(cert_path, certificate.public_bytes(serialization.Encoding.PEM), 0o600)
        _write(
            key_path,
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
            0o600,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.set_alpn_protocols(["http/1.1"])
        if hasattr(ssl, "OP_NO_RENEGOTIATION"):
            context.options |= ssl.OP_NO_RENEGOTIATION
        context.load_cert_chain(cert_path, key_path)

        def check_name(connection, name, initial_context):
            if name is None or name.lower() != host:
                return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
            return None

        context.set_servername_callback(check_name)
        return context
