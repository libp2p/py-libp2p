from typing import cast

import pytest
import trio

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from libp2p.crypto.ed25519 import (  # noqa: E402
    create_new_key_pair as create_ed25519_key_pair,
)
from libp2p.crypto.keys import KeyPair  # noqa: E402
from libp2p.crypto.mldsa import (  # noqa: E402
    create_new_key_pair as create_mldsa_key_pair,
)
from libp2p.peer.id import ID  # noqa: E402
from libp2p.security.noise.io import MAX_NOISE_MESSAGE_LEN  # noqa: E402
from libp2p.security.noise.messages import (  # noqa: E402
    NoiseHandshakePayload,
    make_handshake_payload_sig,
)
from libp2p.security.noise.transport import (  # noqa: E402
    Transport as NoiseTransport,
)
from tests.utils.factories import (  # noqa: E402
    noise_static_key_factory,
    noise_transport_factory,
    raw_conn_factory,
)

KEY_PAIR_FACTORIES = {
    "mldsa": create_mldsa_key_pair,
    "ed25519": create_ed25519_key_pair,
}


async def _handshake_and_exchange(
    nursery: trio.Nursery, local_key_pair: KeyPair, remote_key_pair: KeyPair
) -> None:
    local_transport = cast(NoiseTransport, noise_transport_factory(local_key_pair))
    remote_transport = cast(NoiseTransport, noise_transport_factory(remote_key_pair))
    secured = {}

    async with raw_conn_factory(nursery) as (local_conn, remote_conn):

        async def upgrade_local() -> None:
            secured["local"] = await local_transport.secure_outbound(
                local_conn, remote_transport.local_peer
            )

        async def upgrade_remote() -> None:
            secured["remote"] = await remote_transport.secure_inbound(remote_conn)

        async with trio.open_nursery() as upgrades:
            upgrades.start_soon(upgrade_local)
            upgrades.start_soon(upgrade_remote)

        local, remote = secured["local"], secured["remote"]

        assert local.get_remote_peer() == ID.from_pubkey(remote_key_pair.public_key)
        assert remote.get_remote_peer() == ID.from_pubkey(local_key_pair.public_key)

        await local.write(b"to the listener")
        assert await remote.read(len(b"to the listener")) == b"to the listener"
        await remote.write(b"to the dialer")
        assert await local.read(len(b"to the dialer")) == b"to the dialer"


@pytest.mark.trio
@pytest.mark.parametrize(
    "dialer,listener",
    [("mldsa", "mldsa"), ("mldsa", "ed25519"), ("ed25519", "mldsa")],
)
async def test_noise_handshake_with_mldsa_identity(nursery, dialer, listener):
    await _handshake_and_exchange(
        nursery, KEY_PAIR_FACTORIES[dialer](), KEY_PAIR_FACTORIES[listener]()
    )


def test_mldsa_identity_payload_fits_in_one_noise_message():
    key_pair = create_mldsa_key_pair()
    static_public_key = noise_static_key_factory().get_public_key()
    payload = NoiseHandshakePayload(
        key_pair.public_key,
        make_handshake_payload_sig(key_pair.private_key, static_public_key),
    ).serialize()

    # 1979 byte key protobuf + 3309 byte signature + 6 bytes of field framing
    assert len(payload) == 5294
    assert len(payload) < MAX_NOISE_MESSAGE_LEN
