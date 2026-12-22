"""Certificate tests use in-memory TLS handshakes, without network or waiting."""

from __future__ import annotations

import builtins
import concurrent.futures
import runpy
import ssl
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

from aubg.adapters import isolation_certs
from aubg.adapters.base import AdapterError
from aubg.adapters.isolation_certs import CertificateAuthority


def handshake(server_context, client_context, hostname="model.example"):
    client_in, client_out, server_in, server_out = [ssl.MemoryBIO() for _ in range(4)]
    client = client_context.wrap_bio(client_in, client_out, server_hostname=hostname)
    server = server_context.wrap_bio(server_in, server_out, server_side=True)
    done = [False, False]
    # This is a bounded exchange of buffered bytes, not a timing-based retry.
    for _ in range(12):
        for index, peer in enumerate((client, server)):
            if not done[index]:
                try:
                    peer.do_handshake()
                    done[index] = True
                except ssl.SSLWantReadError:
                    pass
        for output, incoming in ((client_out, server_in), (server_out, client_in)):
            if output.pending:
                incoming.write(output.read())
        if all(done):
            return client, server
    pytest.fail("in-memory TLS handshake did not converge")


def client_context(bundle):
    context = ssl.create_default_context(cafile=bundle)
    context.set_alpn_protocols(["h2", "http/1.1"])
    return context


def test_exact_hostname_chain_and_only_http11_negotiate(tmp_path):
    authority = CertificateAuthority(tmp_path)
    context = authority.context("model.example")
    client, server = handshake(context, client_context(authority.bundle))
    assert (
        client.selected_alpn_protocol() == server.selected_alpn_protocol() == "http/1.1"
    )
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    leaf = x509.load_der_x509_certificate(client.getpeercert(binary_form=True))
    ca = x509.load_pem_x509_certificate((authority.private / "ca.pem").read_bytes())
    assert leaf.issuer == ca.subject
    assert leaf.extensions.get_extension_for_class(
        x509.SubjectAlternativeName
    ).value == (x509.SubjectAlternativeName([x509.DNSName("model.example")]))
    assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert (
        ca.extensions.get_extension_for_class(x509.BasicConstraints).value.path_length
        == 0
    )
    assert leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value == (
        x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH])
    )
    ca.public_key().verify(
        leaf.signature,
        leaf.tbs_certificate_bytes,
        ec.ECDSA(leaf.signature_hash_algorithm),
    )


@pytest.mark.parametrize("hostname", [None, "other.example"])
def test_absent_or_mismatched_sni_is_rejected_without_callback_logging(
    tmp_path, hostname, capsys
):
    authority = CertificateAuthority(tmp_path)
    client = client_context(authority.bundle)
    client.check_hostname = False
    with pytest.raises(ssl.SSLError):
        handshake(authority.context("model.example"), client, hostname)
    assert capsys.readouterr() == ("", "")


def test_sni_comparison_is_dns_case_insensitive(tmp_path):
    authority = CertificateAuthority(tmp_path)
    handshake(
        authority.context("model.example"),
        client_context(authority.bundle),
        "MODEL.EXAMPLE",
    )


def test_public_bundle_contains_default_roots_but_no_private_key(tmp_path):
    original = set(isolation_certs._default_roots())
    authority = CertificateAuthority(tmp_path)
    public = authority.bundle.read_bytes()
    bundled = set(
        ssl.create_default_context(cafile=authority.bundle).get_ca_certs(
            binary_form=True
        )
    )
    ca = x509.load_pem_x509_certificate((authority.private / "ca.pem").read_bytes())
    assert original < bundled
    assert ca.public_bytes(serialization.Encoding.DER) in bundled
    assert b"PRIVATE KEY" not in public
    assert stat.S_IMODE(authority.bundle.stat().st_mode) == 0o444


def test_lazy_system_ca_directory_exports_its_bundle_without_a_network_request(
    tmp_path, monkeypatch
):
    game = tmp_path / "game"
    game.mkdir(mode=0o700)
    authority = CertificateAuthority(game)
    ca_pem = (authority.private / "ca.pem").read_bytes()
    capath = tmp_path / "certificates"
    capath.mkdir()
    (capath / "ca-certificates.crt").write_bytes(ca_pem)
    monkeypatch.setattr(
        ssl, "create_default_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    )
    monkeypatch.setattr(
        ssl, "get_default_verify_paths", lambda: SimpleNamespace(capath=str(capath))
    )
    assert isolation_certs._default_roots() == [
        x509.load_pem_x509_certificate(ca_pem).public_bytes(serialization.Encoding.DER)
    ]


def test_private_leaf_keys_and_cached_contexts_are_separate_from_bundle(tmp_path):
    authority = CertificateAuthority(tmp_path)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        contexts = list(pool.map(authority.context, ["model.example"] * 16))
    assert all(context is contexts[0] for context in contexts)
    assert stat.S_IMODE(authority.private.stat().st_mode) == 0o700
    keys = list(tmp_path.rglob("*.key"))
    assert len(keys) == 1
    assert keys[0].parent == authority.private
    assert stat.S_IMODE(keys[0].stat().st_mode) == 0o600
    assert authority.context("another.example") is not contexts[0]
    assert len(list(authority.private.glob("*.key"))) == 2


def test_one_games_ca_cannot_authenticate_another_game(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir(mode=0o700)
    two.mkdir(mode=0o700)
    first, second = CertificateAuthority(one), CertificateAuthority(two)
    assert (first.private / "ca.pem").read_bytes() != (
        second.private / "ca.pem"
    ).read_bytes()
    with pytest.raises(ssl.SSLCertVerificationError):
        handshake(first.context("model.example"), client_context(second.bundle))


@pytest.mark.parametrize(
    "host",
    [
        "*.example",
        "other.example/path",
        "x..example",
        "127.0.0.1",
        "x.example.",
        "MODEL.EXAMPLE",
    ],
)
def test_certificate_names_cannot_introduce_wildcards_paths_or_ip_literals(
    tmp_path, host
):
    authority = CertificateAuthority(tmp_path)
    with pytest.raises(ValueError):
        authority.context(host)
    assert not list(authority.private.glob("*.key"))


def test_existing_ca_directory_cannot_be_reused_or_followed(tmp_path):
    elsewhere = tmp_path / "outside"
    elsewhere.mkdir(mode=0o700)
    (tmp_path / "egress-ca").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(FileExistsError):
        CertificateAuthority(tmp_path)
    assert not list(elsewhere.iterdir())


def test_import_is_safe_without_optional_crypto_but_construction_fails(
    tmp_path, monkeypatch
):
    original_import = builtins.__import__

    def without_crypto(name, *args, **kwargs):
        if name == "cryptography" or name.startswith("cryptography."):
            raise ImportError("synthetic missing optional dependency")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_crypto)
    module = runpy.run_path(str(Path(isolation_certs.__file__)))
    with pytest.raises(AdapterError, match=r"requires ./run\[isolation\]"):
        module["CertificateAuthority"](tmp_path)
    assert not list(tmp_path.iterdir())
