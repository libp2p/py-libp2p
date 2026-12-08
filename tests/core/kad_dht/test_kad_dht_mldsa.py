import pytest
import multiaddr
import trio

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from libp2p import new_host  # noqa: E402
from libp2p.abc import IHost  # noqa: E402
from libp2p.crypto import mldsa  # noqa: E402
from libp2p.crypto.x25519 import create_new_key_pair as new_x25519  # noqa: E402
from libp2p.custom_types import TProtocol  # noqa: E402
from libp2p.kad_dht.kad_dht import DHTMode, KadDHT  # noqa: E402
from libp2p.peer.peerinfo import PeerInfo  # noqa: E402
from libp2p.records.pubkey import PublicKeyValidator  # noqa: E402
from libp2p.records.validator import NamespacedValidator, Validator  # noqa: E402
from libp2p.security.noise.transport import (  # noqa: E402
    PROTOCOL_ID as NOISE_ID,
    Transport as Noise,
)
from libp2p.tools.anyio_service import background_trio_service  # noqa: E402

LISTEN = [multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")]


class AcceptAll(Validator):
    def validate(self, key: str, value: bytes) -> None:
        return None

    def select(self, key: str, values: list[bytes]) -> int:
        return 0


def mldsa_host() -> IHost:
    key_pair = mldsa.create_new_key_pair()
    sec_opt = {
        TProtocol(NOISE_ID): Noise(key_pair, noise_privkey=new_x25519().private_key)
    }
    return new_host(key_pair=key_pair, sec_opt=sec_opt, muxer_preference="YAMUX")


async def link(dht_a: KadDHT, dht_b: KadDHT) -> None:
    info_a = PeerInfo(dht_a.host.get_id(), dht_a.host.get_addrs())
    info_b = PeerInfo(dht_b.host.get_id(), dht_b.host.get_addrs())
    while not (
        dht_a.routing_table.peer_in_table(info_b.peer_id)
        and dht_b.routing_table.peer_in_table(info_a.peer_id)
    ):
        await dht_a.routing_table.add_peer(info_b, skip_server_mode_check=True)
        await dht_b.routing_table.add_peer(info_a, skip_server_mode_check=True)
        await trio.sleep(0.05)


@pytest.mark.trio
async def test_two_mldsa_hosts_store_and_fetch_a_value() -> None:
    host_a, host_b = mldsa_host(), mldsa_host()
    async with host_a.run(listen_addrs=LISTEN), host_b.run(listen_addrs=LISTEN):
        await host_a.connect(PeerInfo(host_b.get_id(), host_b.get_addrs()))
        dht_a, dht_b = (
            KadDHT(
                host,
                mode=DHTMode.SERVER,
                validator=NamespacedValidator(
                    {"pk": PublicKeyValidator(), "test": AcceptAll()}
                ),
            )
            for host in (host_a, host_b)
        )
        async with background_trio_service(dht_a), background_trio_service(dht_b):
            with trio.fail_after(20):
                await link(dht_a, dht_b)
                await dht_a.put_value("/test/key", b"stored by an ML-DSA peer")
                while dht_b.value_store.get(b"/test/key") is None:
                    await trio.sleep(0.05)

                found = await dht_b.find_peer(host_a.get_id())
                value = await dht_b.get_value("/test/key")

    assert value == b"stored by an ML-DSA peer"
    assert found is not None and found.peer_id == host_a.get_id()
