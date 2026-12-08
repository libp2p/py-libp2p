from datetime import datetime, timedelta, timezone

import pytest
import cbor2

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from libp2p.crypto import mldsa  # noqa: E402
from libp2p.crypto.keys import KeyPair  # noqa: E402
from libp2p.peer.id import ID  # noqa: E402
from libp2p.records.ipns import (  # noqa: E402
    MAX_RECORD_SIZE,
    SIGNATURE_PREFIX,
    IPNSValidator,
    ValidityType,
)
from libp2p.records.pb.ipns_pb2 import IpnsEntry  # noqa: E402
from libp2p.records.pubkey import PublicKeyValidator  # noqa: E402
from libp2p.records.utils import (  # noqa: E402
    InvalidRecordType,
    sign_record,
    verify_record,
)


def pk_record_key(key_pair: KeyPair) -> str:
    return "/pk/" + ID.from_pubkey(key_pair.public_key).to_bytes().hex()


def test_public_key_record_of_an_mldsa_peer_is_valid() -> None:
    key_pair = mldsa.create_new_key_pair()

    PublicKeyValidator().validate(
        pk_record_key(key_pair), key_pair.public_key.serialize()
    )


def test_public_key_record_under_another_peers_key_is_rejected() -> None:
    key_pair = mldsa.create_new_key_pair()
    other = mldsa.create_new_key_pair()

    with pytest.raises(InvalidRecordType, match="does not match"):
        PublicKeyValidator().validate(
            pk_record_key(other), key_pair.public_key.serialize()
        )


def test_dht_record_signed_with_mldsa_verifies() -> None:
    key_pair = mldsa.create_new_key_pair()

    signature, author = sign_record(key_pair.private_key, b"/myapp/k", b"value")

    assert verify_record(signature, author, b"/myapp/k", b"value") is True
    assert len(signature) == 3309
    assert len(author) == 1979


def test_dht_record_with_changed_value_is_rejected() -> None:
    key_pair = mldsa.create_new_key_pair()

    signature, author = sign_record(key_pair.private_key, b"/myapp/k", b"value")

    assert verify_record(signature, author, b"/myapp/k", b"valuf") is False


def ipns_record(key_pair: KeyPair, value: bytes = b"/ipfs/QmTest123") -> bytes:
    """An IPNS record signed by key_pair, with the public key in pubKey."""
    expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    validity = (expiry.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z").encode("ascii")
    data = cbor2.dumps(
        {
            "Sequence": 1,
            "TTL": 300_000_000_000,
            "Validity": validity,
            "ValidityType": ValidityType.EOL,
            "Value": value,
        },
        canonical=True,
    )
    entry = IpnsEntry()
    entry.value = value
    entry.validityType = IpnsEntry.ValidityType.EOL
    entry.validity = validity
    entry.sequence = 1
    entry.ttl = 300_000_000_000
    entry.signatureV2 = key_pair.private_key.sign(SIGNATURE_PREFIX + data)
    entry.data = data
    # the name is a hash of the key, so the key has to travel in the record
    entry.pubKey = key_pair.public_key.serialize()
    return entry.SerializeToString()


def ipns_key(key_pair: KeyPair) -> str:
    return "/ipns/" + ID.from_pubkey(key_pair.public_key).to_bytes().hex()


def test_ipns_record_signed_with_mldsa_is_valid_and_under_the_size_limit() -> None:
    key_pair = mldsa.create_new_key_pair()
    record = ipns_record(key_pair)

    IPNSValidator().validate(ipns_key(key_pair), record)

    assert 5288 < len(record) < MAX_RECORD_SIZE


def test_ipns_record_under_another_peers_name_is_rejected() -> None:
    key_pair = mldsa.create_new_key_pair()
    other = mldsa.create_new_key_pair()

    with pytest.raises(InvalidRecordType, match="does not match IPNS name"):
        IPNSValidator().validate(ipns_key(other), ipns_record(key_pair))
