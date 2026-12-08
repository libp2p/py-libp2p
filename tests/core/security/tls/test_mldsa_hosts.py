import pytest
from multiaddr import Multiaddr
import trio

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from libp2p import new_host  # noqa: E402
from libp2p.abc import IHost, INetStream  # noqa: E402
from libp2p.crypto import mldsa  # noqa: E402
from libp2p.custom_types import TProtocol  # noqa: E402
from libp2p.host.ping import (  # noqa: E402
    ID as PING_ID,
    PING_LENGTH,
)
from libp2p.peer.peerinfo import info_from_p2p_addr  # noqa: E402
from libp2p.security.tls.transport import (  # noqa: E402
    PROTOCOL_ID as TLS_ID,
    TLSTransport,
)
from libp2p.transport.quic.utils import create_quic_multiaddr  # noqa: E402

PAYLOAD = b"\x07" * PING_LENGTH


async def ping(dialer: IHost, listener: IHost, addrs: list[Multiaddr]) -> bytes:
    """The dialer connects, opens a ping stream and returns the echoed bytes."""

    async def echo(stream: INetStream) -> None:
        await stream.write(await stream.read(PING_LENGTH))

    listener.set_stream_handler(PING_ID, echo)
    async with listener.run(listen_addrs=addrs), dialer.run(listen_addrs=addrs):
        while not listener.get_addrs():
            await trio.sleep(0.01)
        info = info_from_p2p_addr(listener.get_addrs()[0])
        with trio.fail_after(20):
            await dialer.connect(info)
            stream = await dialer.new_stream(info.peer_id, (PING_ID,))
            await stream.write(PAYLOAD)
            echoed = await stream.read(PING_LENGTH)
            await stream.close()
    return echoed


def tls_host() -> IHost:
    key_pair = mldsa.create_new_key_pair()
    return new_host(
        key_pair=key_pair,
        sec_opt={TProtocol(TLS_ID): TLSTransport(key_pair)},
        muxer_preference="YAMUX",
    )


@pytest.mark.trio
async def test_two_mldsa_hosts_connect_over_tls() -> None:
    addrs = [Multiaddr("/ip4/127.0.0.1/tcp/0")]

    echoed = await ping(tls_host(), tls_host(), addrs)

    assert echoed == PAYLOAD


@pytest.mark.trio
async def test_two_mldsa_hosts_connect_over_quic() -> None:
    addrs = [create_quic_multiaddr("127.0.0.1", 0, "/quic")]
    dialer, listener = (
        new_host(key_pair=mldsa.create_new_key_pair(), listen_addrs=addrs)
        for _ in range(2)
    )

    echoed = await ping(dialer, listener, addrs)

    assert echoed == PAYLOAD
