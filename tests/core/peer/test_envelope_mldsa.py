import pytest
from multiaddr import Multiaddr

from libp2p.crypto import mldsa
from libp2p.crypto.keys import KeyType
from libp2p.peer.envelope import ENVELOPE_DOMAIN, consume_envelope, seal_record
from libp2p.peer.id import ID
from libp2p.peer.peer_record import PeerRecord

pytestmark = pytest.mark.skipif(
    not mldsa.is_available(), reason="cryptography without ML-DSA"
)


def _sealed_record() -> tuple[bytes, ID]:
    keypair = mldsa.create_new_key_pair(seed=bytes(range(32)))
    peer_id = ID.from_pubkey(keypair.public_key)
    record = PeerRecord(peer_id, [Multiaddr("/ip4/127.0.0.1/tcp/4001")], 1)
    return seal_record(record, keypair.private_key).marshal_envelope(), peer_id


def test_seal_and_consume_envelope_with_mldsa_key():
    data, peer_id = _sealed_record()

    envelope, record = consume_envelope(data, ENVELOPE_DOMAIN)

    assert envelope.public_key.get_type() == KeyType.PKIX
    assert record.peer_id == peer_id


def test_consume_envelope_rejects_tampered_mldsa_signature():
    data, _ = _sealed_record()
    tampered = bytearray(data)
    tampered[-1] ^= 0x01

    with pytest.raises(Exception):
        consume_envelope(bytes(tampered), ENVELOPE_DOMAIN)
