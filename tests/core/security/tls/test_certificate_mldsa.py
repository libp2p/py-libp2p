import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from libp2p.crypto import ed25519, mldsa  # noqa: E402
from libp2p.crypto.keys import KeyPair  # noqa: E402
from libp2p.peer.id import ID  # noqa: E402
from libp2p.security.tls.certificate import (  # noqa: E402
    create_cert_template,
    generate_certificate,
    verify_certificate_chain,
)


def certificate_for(key_pair: KeyPair) -> x509.Certificate:
    cert_pem, _ = generate_certificate(key_pair.private_key, create_cert_template())
    return x509.load_pem_x509_certificate(cert_pem.encode())


def test_tls_certificate_of_an_mldsa_identity_verifies() -> None:
    key_pair = mldsa.create_new_key_pair()

    host_key = verify_certificate_chain([certificate_for(key_pair)])

    assert ID.from_pubkey(host_key) == ID.from_pubkey(key_pair.public_key)


def test_tls_certificate_grows_by_about_5_2_kb() -> None:
    def der_len(key_pair: KeyPair) -> int:
        return len(certificate_for(key_pair).public_bytes(serialization.Encoding.DER))

    growth = der_len(mldsa.create_new_key_pair()) - der_len(
        ed25519.create_new_key_pair()
    )

    # 1,979 - 36 bytes of key, 3,309 - 64 bytes of signature, plus DER lengths.
    # The ECDSA signature on each certificate varies by a few bytes.
    assert 5190 <= growth <= 5215
