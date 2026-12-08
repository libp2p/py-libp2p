import pytest

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from libp2p.crypto.keys import KeyType  # noqa: E402
from libp2p.crypto.mldsa import (  # noqa: E402
    MLDSAPrivateKey,
    MLDSAPublicKey,
    create_new_key_pair,
)
from libp2p.crypto.pb import crypto_pb2  # noqa: E402
from libp2p.crypto.serialization import (  # noqa: E402
    deserialize_private_key,
    deserialize_public_key,
)
from libp2p.peer.id import ID  # noqa: E402
from tests.utils.mldsa_vectors import (  # noqa: E402
    GO_SIGNATURE_MLDSA65,
    MESSAGE,
    PKCS8_MLDSA65,
    SEED,
    VARIANTS,
)

ED25519_SPKI = bytes.fromhex("302a300506032b6570032100" + "00" * 32)


@pytest.fixture(params=sorted(VARIANTS))
def variant(request):
    return request.param


def test_default_variant_is_mldsa65():
    key_pair = create_new_key_pair()

    assert isinstance(key_pair.private_key, MLDSAPrivateKey)
    assert isinstance(key_pair.public_key, MLDSAPublicKey)
    assert key_pair.private_key.variant == "ML-DSA-65"
    assert key_pair.public_key.variant == "ML-DSA-65"


def test_key_types_are_pkix_and_pkcs8(variant):
    key_pair = create_new_key_pair(variant=variant)

    assert key_pair.public_key.get_type() == KeyType.PKIX
    assert key_pair.private_key.get_type() == KeyType.PKCS8
    assert KeyType.PKIX.value == 0x40
    assert KeyType.PKCS8.value == 0x41


def test_unknown_variant_is_rejected():
    with pytest.raises(ValueError):
        create_new_key_pair(variant="ML-DSA-99")


def test_seed_of_wrong_length_is_rejected():
    with pytest.raises(ValueError):
        create_new_key_pair(seed=bytes(31))


def test_same_seed_gives_same_key(variant):
    a = create_new_key_pair(seed=SEED, variant=variant)
    b = create_new_key_pair(seed=SEED, variant=variant)

    assert a.public_key == b.public_key
    assert a.private_key == b.private_key


def test_encoding_sizes(variant):
    spki_length, signature_length, _ = VARIANTS[variant]
    key_pair = create_new_key_pair(variant=variant)

    assert len(key_pair.public_key.to_bytes()) == spki_length
    assert len(key_pair.public_key.serialize()) == spki_length + 5
    assert key_pair.public_key.serialize()[:3] == b"\x08\x40\x12"
    assert len(key_pair.private_key.to_bytes()) == 54
    assert len(key_pair.private_key.sign(b"data")) == signature_length


def test_peer_id_matches_go(variant):
    _, _, multihash = VARIANTS[variant]
    key_pair = create_new_key_pair(seed=SEED, variant=variant)

    assert ID.from_pubkey(key_pair.public_key).to_bytes().hex() == multihash


def test_private_key_encoding_matches_go():
    key_pair = create_new_key_pair(seed=SEED)

    assert key_pair.private_key.to_bytes() == PKCS8_MLDSA65


def test_verifies_go_signature():
    key_pair = create_new_key_pair(seed=SEED)

    assert key_pair.public_key.verify(MESSAGE, GO_SIGNATURE_MLDSA65)


def test_sign_and_verify(variant):
    key_pair = create_new_key_pair(variant=variant)
    signature = key_pair.private_key.sign(b"hello world")

    assert key_pair.public_key.verify(b"hello world", signature)
    assert not key_pair.public_key.verify(b"hello mars", signature)


def test_tampered_signature_fails(variant):
    key_pair = create_new_key_pair(variant=variant)
    signature = bytearray(key_pair.private_key.sign(b"hello world"))
    signature[10] ^= 1

    assert not key_pair.public_key.verify(b"hello world", bytes(signature))


def test_signature_of_wrong_length_fails(variant):
    key_pair = create_new_key_pair(variant=variant)
    signature = key_pair.private_key.sign(b"hello world")

    assert not key_pair.public_key.verify(b"hello world", signature[1:])
    assert not key_pair.public_key.verify(b"hello world", bytes(64))
    assert not key_pair.public_key.verify(b"hello world", b"")


def test_signature_from_another_key_fails(variant):
    key_pair = create_new_key_pair(variant=variant)
    other = create_new_key_pair(variant=variant)
    signature = other.private_key.sign(b"hello world")

    assert not key_pair.public_key.verify(b"hello world", signature)


def test_public_key_round_trip(variant):
    public_key = create_new_key_pair(variant=variant).public_key
    decoded = deserialize_public_key(public_key.serialize())

    assert isinstance(decoded, MLDSAPublicKey)
    assert decoded.variant == variant
    assert decoded == public_key


def test_private_key_round_trip(variant):
    private_key = create_new_key_pair(variant=variant).private_key
    decoded = deserialize_private_key(private_key.serialize())

    assert isinstance(decoded, MLDSAPrivateKey)
    assert decoded.variant == variant
    assert decoded == private_key
    assert decoded.get_public_key() == private_key.get_public_key()


def test_trailing_bytes_are_rejected(variant):
    spki = create_new_key_pair(variant=variant).public_key.to_bytes()

    with pytest.raises(ValueError):
        MLDSAPublicKey.from_bytes(spki + b"\x00")


def test_truncated_key_is_rejected(variant):
    spki = create_new_key_pair(variant=variant).public_key.to_bytes()

    with pytest.raises(ValueError):
        MLDSAPublicKey.from_bytes(spki[:-1])


def test_null_parameters_are_rejected(variant):
    spki = create_new_key_pair(variant=variant).public_key.to_bytes()
    # 30 0d 06 09 <oid> 05 00 in place of 30 0b 06 09 <oid>, with the outer
    # length raised by two so the structure stays well formed
    outer = len(spki) - 4 + 2
    with_null = (
        bytes([0x30, 0x82, outer >> 8, outer & 0xFF, 0x30, 0x0D])
        + spki[6:17]
        + b"\x05\x00"
        + spki[17:]
    )

    with pytest.raises(ValueError):
        MLDSAPublicKey.from_bytes(with_null)


def test_other_algorithms_in_pkix_are_rejected():
    with pytest.raises(ValueError):
        MLDSAPublicKey.from_bytes(ED25519_SPKI)

    serialized = crypto_pb2.PublicKey(
        key_type=crypto_pb2.KeyType.PKIX, data=ED25519_SPKI
    ).SerializeToString()
    with pytest.raises(ValueError):
        deserialize_public_key(serialized)


def test_garbage_is_rejected():
    for garbage in (b"", b"\x00", b"not a key", bytes(1974)):
        with pytest.raises(ValueError):
            MLDSAPublicKey.from_bytes(garbage)
        with pytest.raises(ValueError):
            MLDSAPrivateKey.from_bytes(garbage)


def test_private_key_container_holding_a_public_key_is_rejected():
    public_key = create_new_key_pair().public_key

    with pytest.raises(ValueError):
        MLDSAPrivateKey.from_bytes(public_key.to_bytes())
