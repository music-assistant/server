"""Tests for SSL certificates and keys pasted into the webserver settings."""

import datetime

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from music_assistant.controllers.webserver.helpers.ssl import (
    create_server_ssl_context,
    get_ssl_content,
    verify_ssl_certificate,
)


@pytest.fixture(scope="module")
def pem_pair() -> tuple[str, str]:
    """Return a self-signed certificate and its private key as PEM content."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "music-assistant.local")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=365))
        .sign(key, hashes.SHA256())
    )
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM).decode()
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return cert_pem, key_pem


@pytest.mark.parametrize("line_break", ["", " "], ids=["removed", "replaced_by_space"])
async def test_pasted_pem_without_line_breaks_verifies(
    pem_pair: tuple[str, str], line_break: str
) -> None:
    """A certificate and key pasted into a single-line field verify and load."""
    cert_pem, key_pem = pem_pair
    certificate = cert_pem.replace("\n", line_break)
    private_key = key_pem.replace("\n", line_break)

    info = await verify_ssl_certificate(certificate, private_key)

    assert info.is_valid, info.error_message
    assert await create_server_ssl_context(certificate, private_key) is not None


async def test_pem_with_line_breaks_is_unchanged(pem_pair: tuple[str, str]) -> None:
    """PEM content that kept its line breaks is used as given."""
    cert_pem, _ = pem_pair

    assert await get_ssl_content(cert_pem) == cert_pem.strip()
