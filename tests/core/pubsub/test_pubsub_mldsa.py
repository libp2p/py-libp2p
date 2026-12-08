import pytest
import multiaddr
import trio

pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

from libp2p import new_host  # noqa: E402
from libp2p.abc import IHost  # noqa: E402
from libp2p.crypto import ed25519, mldsa  # noqa: E402
from libp2p.crypto.keys import KeyPair  # noqa: E402
from libp2p.crypto.x25519 import create_new_key_pair as new_x25519  # noqa: E402
from libp2p.custom_types import TProtocol  # noqa: E402
from libp2p.peer.id import ID  # noqa: E402
from libp2p.peer.peerinfo import info_from_p2p_addr  # noqa: E402
from libp2p.pubsub.gossipsub import GossipSub  # noqa: E402
from libp2p.pubsub.pb import rpc_pb2  # noqa: E402
from libp2p.pubsub.pubsub import PUBSUB_SIGNING_PREFIX, Pubsub  # noqa: E402
from libp2p.pubsub.validators import signature_validator  # noqa: E402
from libp2p.security.noise.transport import (  # noqa: E402
    PROTOCOL_ID as NOISE_ID,
    Transport as Noise,
)
from libp2p.tools.anyio_service import background_trio_service  # noqa: E402

GOSSIPSUB_ID = TProtocol("/meshsub/1.0.0")
TOPIC = "mldsa-topic"


def signed_message(key_pair: KeyPair, data: bytes) -> rpc_pb2.Message:
    msg = rpc_pb2.Message(
        data=data,
        topicIDs=[TOPIC],
        from_id=ID.from_pubkey(key_pair.public_key).to_bytes(),
        seqno=b"\x00" * 8,
    )
    payload = PUBSUB_SIGNING_PREFIX.encode() + msg.SerializeToString()
    msg.signature = key_pair.private_key.sign(payload)
    msg.key = key_pair.public_key.serialize()
    return msg


def test_validator_accepts_message_signed_with_mldsa() -> None:
    msg = signed_message(mldsa.create_new_key_pair(), b"hello")

    assert signature_validator(msg) is True
    # the peer ID is a hash, so the key has to travel with the message
    assert len(msg.key) == 1979
    assert len(msg.signature) == 3309


def test_validator_rejects_changed_data() -> None:
    msg = signed_message(mldsa.create_new_key_pair(), b"hello")
    msg.data = b"hellp"

    assert signature_validator(msg) is False


def test_validator_rejects_key_of_another_peer() -> None:
    msg = signed_message(mldsa.create_new_key_pair(), b"hello")
    msg.key = mldsa.create_new_key_pair().public_key.serialize()

    assert signature_validator(msg) is False


def test_validator_rejects_message_without_key() -> None:
    msg = signed_message(mldsa.create_new_key_pair(), b"hello")
    msg.ClearField("key")

    assert signature_validator(msg) is False


def make_host(key_pair: KeyPair) -> IHost:
    sec_opt = {
        TProtocol(NOISE_ID): Noise(key_pair, noise_privkey=new_x25519().private_key)
    }
    return new_host(key_pair=key_pair, sec_opt=sec_opt, muxer_preference="YAMUX")


async def publish_between(
    publisher_keys: KeyPair, subscriber_keys: KeyPair
) -> rpc_pb2.Message:
    addrs = [multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/0")]
    host_a, host_b = make_host(publisher_keys), make_host(subscriber_keys)
    gsub_a, gsub_b = (
        GossipSub(
            protocols=[GOSSIPSUB_ID],
            degree=1,
            degree_low=1,
            degree_high=2,
            heartbeat_initial_delay=0.1,
            heartbeat_interval=1,
        )
        for _ in range(2)
    )
    pubsub_a, pubsub_b = Pubsub(host_a, gsub_a), Pubsub(host_b, gsub_b)
    async with host_a.run(listen_addrs=addrs), host_b.run(listen_addrs=addrs):
        async with (
            background_trio_service(pubsub_a),
            background_trio_service(gsub_a),
            background_trio_service(pubsub_b),
            background_trio_service(gsub_b),
        ):
            await pubsub_a.wait_until_ready()
            await pubsub_b.wait_until_ready()
            subscription = await pubsub_b.subscribe(TOPIC)
            await pubsub_a.subscribe(TOPIC)
            port = host_b.get_transport_addrs()[0].value_for_protocol("tcp")
            target = f"/ip4/127.0.0.1/tcp/{port}/p2p/{host_b.get_id().to_string()}"
            await host_a.connect(info_from_p2p_addr(multiaddr.Multiaddr(target)))
            with trio.fail_after(20):
                while True:
                    await pubsub_a.publish(TOPIC, b"signed with ML-DSA")
                    with trio.move_on_after(1):
                        return await subscription.get()
    raise AssertionError("unreachable")


@pytest.mark.trio
async def test_gossipsub_delivers_message_signed_with_mldsa() -> None:
    publisher = mldsa.create_new_key_pair()

    msg = await publish_between(publisher, mldsa.create_new_key_pair())

    assert msg.data == b"signed with ML-DSA"
    assert msg.from_id == ID.from_pubkey(publisher.public_key).to_bytes()
    assert len(msg.signature) == 3309
    assert signature_validator(msg) is True


@pytest.mark.trio
async def test_gossipsub_mldsa_publisher_to_ed25519_subscriber() -> None:
    msg = await publish_between(
        mldsa.create_new_key_pair(), ed25519.create_new_key_pair()
    )

    assert msg.data == b"signed with ML-DSA"
    assert len(msg.signature) == 3309
