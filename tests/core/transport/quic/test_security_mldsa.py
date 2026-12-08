import pytest

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from libp2p.crypto import mldsa  # noqa: E402
from libp2p.peer.id import ID  # noqa: E402
from libp2p.transport.quic.exceptions import (  # noqa: E402
    QUICPeerVerificationError,
)
from libp2p.transport.quic.security import (  # noqa: E402
    CertificateGenerator,
    LibP2PExtensionHandler,
    PeerAuthenticator,
)


def test_quic_certificate_of_an_mldsa_identity_verifies() -> None:
    key_pair = mldsa.create_new_key_pair()
    peer_id = ID.from_pubkey(key_pair.public_key)
    config = CertificateGenerator().generate_certificate(key_pair.private_key, peer_id)

    verified = PeerAuthenticator().verify_peer_certificate(config.certificate, peer_id)

    assert verified == peer_id


def test_quic_certificate_is_rejected_when_another_peer_was_expected() -> None:
    key_pair = mldsa.create_new_key_pair()
    other = ID.from_pubkey(mldsa.create_new_key_pair().public_key)
    config = CertificateGenerator().generate_certificate(
        key_pair.private_key, ID.from_pubkey(key_pair.public_key)
    )

    with pytest.raises(QUICPeerVerificationError):
        PeerAuthenticator().verify_peer_certificate(config.certificate, other)


@pytest.mark.parametrize("first_bytes", [b"\x30\x10", b"\x30\x82", b"\x00\x00"])
def test_mldsa_signature_is_never_treated_as_der(first_bytes: bytes) -> None:
    # An ML-DSA signature is raw bytes. About one in 256 starts with 0x30,
    # the DER SEQUENCE tag, and must not be cut to a DER length.
    public_key = mldsa.create_new_key_pair().public_key
    signature = first_bytes + bytes(3307)

    extracted = LibP2PExtensionHandler._extract_signature_by_key_type(
        public_key, signature
    )

    assert extracted == signature
