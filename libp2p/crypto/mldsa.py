"""
ML-DSA (FIPS 204) identity keys.

Public keys are carried as a DER SubjectPublicKeyInfo under the ``PKIX`` key
type and private keys as a DER OneAsymmetricKey under ``PKCS8``, both as
RFC 9881 defines them for ML-DSA. No other algorithm is accepted in those
containers.

A peer ID is the hash of the encoded public key, so one key must have exactly
one encoding. Decoding therefore re-encodes what it parsed and rejects the
input unless the bytes are identical.

Experimental: the libp2p specification for these key types is not final.
"""

from typing import Any

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

from libp2p.crypto.exceptions import CryptographyError
from libp2p.crypto.keys import (
    KeyPair,
    KeyType,
    PrivateKey,
    PublicKey,
)

try:
    from cryptography.hazmat.primitives.asymmetric import mldsa as _mldsa
except ImportError:  # cryptography built without ML-DSA
    _mldsa = None  # type: ignore[assignment]

DEFAULT_VARIANT = "ML-DSA-65"
SEED_LENGTH = 32

# variant -> (class name suffix in cryptography, signature length in bytes)
_VARIANTS: dict[str, tuple[str, int]] = {
    "ML-DSA-44": ("MLDSA44", 2420),
    "ML-DSA-65": ("MLDSA65", 3309),
    "ML-DSA-87": ("MLDSA87", 4627),
}


def is_available() -> bool:
    """Return True if the installed ``cryptography`` provides ML-DSA."""
    return _mldsa is not None


def _backend() -> Any:
    if _mldsa is None:
        raise CryptographyError(
            "ML-DSA keys need a build of the 'cryptography' package that "
            "includes ML-DSA support"
        )
    return _mldsa


def _check_variant(variant: str) -> str:
    if variant not in _VARIANTS:
        raise ValueError(
            f"Unsupported ML-DSA variant {variant!r}, "
            f"expected one of {sorted(_VARIANTS)}"
        )
    return variant


def _private_class(variant: str) -> Any:
    return getattr(_backend(), f"{_VARIANTS[variant][0]}PrivateKey")


def _variant_of(impl: object, kind: str) -> str | None:
    backend = _backend()
    for variant, (prefix, _) in _VARIANTS.items():
        if isinstance(impl, getattr(backend, f"{prefix}{kind}Key")):
            return variant
    return None


class MLDSAPublicKey(PublicKey):
    """An ML-DSA public key, serialized as a ``PKIX`` key."""

    def __init__(self, impl: Any, variant: str) -> None:
        self.impl = impl
        self.variant = _check_variant(variant)

    def to_bytes(self) -> bytes:
        """Return the DER SubjectPublicKeyInfo."""
        return self.impl.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )

    @classmethod
    def from_bytes(cls, key_bytes: bytes) -> "MLDSAPublicKey":
        """
        Parse a DER SubjectPublicKeyInfo holding an ML-DSA public key.

        :raises ValueError: if the bytes are not the canonical encoding of an
            ML-DSA public key.
        """
        _backend()
        try:
            impl = serialization.load_der_public_key(key_bytes)
        except (ValueError, TypeError, UnsupportedAlgorithm) as error:
            raise ValueError("Not a DER SubjectPublicKeyInfo") from error

        variant = _variant_of(impl, "Public")
        if variant is None:
            raise ValueError("The PKIX key type only accepts ML-DSA public keys")

        key = cls(impl, variant)
        if key.to_bytes() != key_bytes:
            raise ValueError("Not the canonical encoding of an ML-DSA public key")
        return key

    def get_type(self) -> KeyType:
        return KeyType.PKIX

    def verify(self, data: bytes, signature: bytes) -> bool:
        # a signature of any other length cannot be valid
        if len(signature) != _VARIANTS[self.variant][1]:
            return False
        try:
            self.impl.verify(signature, data)
        except InvalidSignature:
            return False
        return True


class MLDSAPrivateKey(PrivateKey):
    """An ML-DSA private key, serialized as a ``PKCS8`` key."""

    def __init__(self, impl: Any, variant: str) -> None:
        self.impl = impl
        self.variant = _check_variant(variant)

    @classmethod
    def new(
        cls, seed: bytes | None = None, variant: str = DEFAULT_VARIANT
    ) -> "MLDSAPrivateKey":
        """
        Create a private key, from a 32 byte seed if one is given.

        :raises ValueError: if the variant is unknown or the seed is not 32
            bytes long.
        """
        private_class = _private_class(_check_variant(variant))
        if seed is None:
            return cls(private_class.generate(), variant)
        if len(seed) != SEED_LENGTH:
            raise ValueError(f"An ML-DSA seed is {SEED_LENGTH} bytes, got {len(seed)}")
        return cls(private_class.from_seed_bytes(seed), variant)

    def to_bytes(self) -> bytes:
        """Return the DER OneAsymmetricKey."""
        return self.impl.private_bytes(
            serialization.Encoding.DER,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> "MLDSAPrivateKey":
        """
        Parse a DER OneAsymmetricKey holding an ML-DSA private key.

        Only the encoding this class writes is accepted.

        :raises ValueError: if the bytes are not that encoding.
        """
        _backend()
        try:
            impl = serialization.load_der_private_key(data, password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm) as error:
            raise ValueError("Not a DER OneAsymmetricKey") from error

        variant = _variant_of(impl, "Private")
        if variant is None:
            raise ValueError("The PKCS8 key type only accepts ML-DSA private keys")

        key = cls(impl, variant)
        if key.to_bytes() != data:
            raise ValueError("Not the canonical encoding of an ML-DSA private key")
        return key

    def get_type(self) -> KeyType:
        return KeyType.PKCS8

    def sign(self, data: bytes) -> bytes:
        """Sign ``data`` itself (pure ML-DSA) with an empty context string."""
        return self.impl.sign(data)

    def get_public_key(self) -> PublicKey:
        return MLDSAPublicKey(self.impl.public_key(), self.variant)


def create_new_key_pair(
    seed: bytes | None = None, variant: str = DEFAULT_VARIANT
) -> KeyPair:
    """
    Create an ML-DSA key pair.

    :param seed: an optional 32 byte seed to derive the key pair from.
    :param variant: ``ML-DSA-44``, ``ML-DSA-65`` (the default) or ``ML-DSA-87``.
    """
    private_key = MLDSAPrivateKey.new(seed, variant)
    return KeyPair(private_key, private_key.get_public_key())
