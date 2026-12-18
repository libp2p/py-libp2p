"""
Regression tests for ``get_remote_public_key()`` on Noise XX connections.

On a completed Noise XX handshake, ``ISecureConn.get_remote_public_key()``
returns the remote peer's authenticated Noise static public key (raw 32-byte
X25519), not the remote libp2p identity key. Applications can bind
credentials to this key, so these tests guard against an accidental change.
See https://github.com/libp2p/py-libp2p/issues/1558.
"""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import pytest
import trio

from libp2p.abc import ISecureConn
from libp2p.crypto.ed25519 import create_new_key_pair as create_ed25519_key_pair
from libp2p.crypto.keys import KeyPair, KeyType
from libp2p.crypto.secp256k1 import create_new_key_pair as create_secp256k1_key_pair
from libp2p.crypto.x25519 import X25519PrivateKey, X25519PublicKey
from libp2p.peer.id import ID
from libp2p.security.noise.transport import Transport as NoiseTransport
from tests.utils.factories import raw_conn_factory


@dataclass
class _Side:
    identity: KeyPair
    noise_static: X25519PrivateKey
    transport: NoiseTransport


def _make_side(create_identity: Callable[[], KeyPair]) -> _Side:
    identity = create_identity()
    noise_static = X25519PrivateKey.new()
    transport = NoiseTransport(
        libp2p_keypair=identity,
        noise_privkey=noise_static,
    )
    return _Side(identity, noise_static, transport)


@asynccontextmanager
async def _noise_xx_connection(
    nursery: trio.Nursery,
    initiator: _Side,
    responder: _Side,
) -> AsyncIterator[tuple[ISecureConn, ISecureConn]]:
    """Run a Noise XX handshake and yield (initiator_conn, responder_conn)."""
    initiator_conn: ISecureConn | None = None
    responder_conn: ISecureConn | None = None

    async with raw_conn_factory(nursery) as (dial_side, accept_side):

        async def secure_outbound() -> None:
            nonlocal initiator_conn
            initiator_conn = await initiator.transport.secure_outbound(
                dial_side, responder.transport.local_peer
            )

        async def secure_inbound() -> None:
            nonlocal responder_conn
            responder_conn = await responder.transport.secure_inbound(accept_side)

        async with trio.open_nursery() as handshake_nursery:
            handshake_nursery.start_soon(secure_outbound)
            handshake_nursery.start_soon(secure_inbound)

        assert initiator_conn is not None
        assert responder_conn is not None
        yield initiator_conn, responder_conn


IDENTITY_KEY_FACTORIES = pytest.mark.parametrize(
    "create_identity",
    [create_ed25519_key_pair, create_secp256k1_key_pair],
    ids=["ed25519-identity", "secp256k1-identity"],
)


@IDENTITY_KEY_FACTORIES
@pytest.mark.trio
async def test_remote_public_key_is_remote_noise_static_key(
    nursery: trio.Nursery, create_identity: Callable[[], KeyPair]
) -> None:
    initiator = _make_side(create_identity)
    responder = _make_side(create_identity)

    async with _noise_xx_connection(nursery, initiator, responder) as (
        initiator_conn,
        responder_conn,
    ):
        cases = [
            # (connection, the peer on the other end of it)
            (initiator_conn, responder),
            (responder_conn, initiator),
        ]
        for conn, remote in cases:
            remote_key = conn.get_remote_public_key()
            expected = remote.noise_static.get_public_key().to_bytes()

            assert isinstance(remote_key, X25519PublicKey)
            assert remote_key.get_type() == KeyType.X25519
            assert len(remote_key.to_bytes()) == 32
            assert remote_key.to_bytes() == expected


@IDENTITY_KEY_FACTORIES
@pytest.mark.trio
async def test_remote_public_key_is_not_the_identity_key(
    nursery: trio.Nursery, create_identity: Callable[[], KeyPair]
) -> None:
    """The remote identity is exposed through get_remote_peer() instead."""
    initiator = _make_side(create_identity)
    responder = _make_side(create_identity)

    async with _noise_xx_connection(nursery, initiator, responder) as (
        initiator_conn,
        responder_conn,
    ):
        for conn, remote in [(initiator_conn, responder), (responder_conn, initiator)]:
            assert conn.get_remote_peer() == ID.from_pubkey(remote.identity.public_key)
            assert (
                conn.get_remote_public_key().to_bytes()
                != remote.identity.public_key.to_bytes()
            )
