"""
Tests for the Kademlia DHT implementation.

This module tests core functionality of the Kademlia DHT including:
- Node discovery (find_node)
- Value storage and retrieval (put_value, get_value)
- Content provider advertisement and discovery (provide, find_providers)
"""

from collections.abc import Awaitable, Callable
import hashlib
import logging
import os
import random
from typing import TypeVar
from unittest.mock import patch
import uuid

import pytest
import multiaddr
from multiaddr import Multiaddr
import trio
import varint

from libp2p.crypto.rsa import create_new_key_pair
from libp2p.kad_dht.common import ALPHA, PROTOCOL_ID
from libp2p.kad_dht.kad_dht import (
    DHTMode,
    KadDHT,
)
from libp2p.kad_dht.lookup import MAX_PEER_LOOKUP_ROUNDS
from libp2p.kad_dht.pb.kademlia_pb2 import Message
from libp2p.kad_dht.provider_store import ProviderStore
from libp2p.peer.envelope import Envelope, seal_record
from libp2p.peer.id import ID
from libp2p.peer.peer_record import PeerRecord
from libp2p.peer.peerinfo import (
    PeerInfo,
)
from libp2p.peer.peerstore import create_signed_peer_record
from libp2p.records.pubkey import PublicKeyValidator
from libp2p.records.utils import InvalidRecordType
from libp2p.records.validator import NamespacedValidator, Validator
from libp2p.tools.anyio_service import (
    background_trio_service,
)
from libp2p.utils.varint import read_varint_prefixed_bytes
from tests.utils.factories import (
    host_pair_factory,
)

# Configure logger
logger = logging.getLogger("test.kad_dht")

# Constants for the tests
TEST_TIMEOUT = 5  # Timeout in seconds


T = TypeVar("T")


async def retry(coro: Awaitable[T], retries: int = 3, delay: float = 0.5) -> T:
    """
    Retry a coroutine a few times to avoid flakiness on CI.
    Useful for async race conditions where routing tables
    may not be populated fast enough.
    """
    for i in range(retries):
        try:
            return await coro
        except AssertionError:
            if i == retries - 1:
                raise
            await trio.sleep(delay)

    # This should never be reached, but satisfies type checker
    raise RuntimeError("Retry function should not reach this point")


async def wait_for_peer_record(
    dht: KadDHT, peer_id: ID, timeout: float = TEST_TIMEOUT, delay: float = 0.1
) -> Envelope:
    """
    Wait for a peer record to become available in the peerstore.

    This is useful for handling timing issues on different platforms where
    peer records may not be immediately available after DHT operations.

    Parameters
    ----------
    dht : KadDHT
        The DHT node to check for the peer record.
    peer_id : ID
        The peer ID to wait for.
    timeout : float
        Maximum time to wait in seconds.
    delay : float
        Delay between retry attempts in seconds.

    Returns
    -------
    Envelope
        The peer record envelope once it becomes available.

    Raises
    ------
    TimeoutError
        If the peer record is not available within the timeout period.

    """
    start_time = trio.current_time()
    while True:
        envelope = dht.host.get_peerstore().get_peer_record(peer_id)
        if envelope is not None:
            return envelope

        if trio.current_time() - start_time > timeout:
            raise TimeoutError(
                f"Peer record for {peer_id} not available after {timeout} seconds"
            )

        await trio.sleep(delay)

    # add unreachable raise to satisfy Pyright
    raise TimeoutError("Unreachable code path")


async def wait_until_routing_tables_linked(
    dht_a: KadDHT,
    dht_b: KadDHT,
    timeout: float = TEST_TIMEOUT,
    delay: float = 0.05,
) -> None:
    """
    Wait until both DHT routing tables contain the other peer.

    Re-attempts linkage with ``skip_server_mode_check=True`` so test setup does
    not depend on Identify finishing after KAD handler registration.
    """
    peer_a_info = PeerInfo(dht_a.host.get_id(), dht_a.host.get_addrs())
    peer_b_info = PeerInfo(dht_b.host.get_id(), dht_b.host.get_addrs())
    start_time = trio.current_time()

    while True:
        if dht_a.routing_table.peer_in_table(peer_b_info.peer_id) and (
            dht_b.routing_table.peer_in_table(peer_a_info.peer_id)
        ):
            return

        await dht_a.routing_table.add_peer(peer_b_info, skip_server_mode_check=True)
        await dht_b.routing_table.add_peer(peer_a_info, skip_server_mode_check=True)

        if trio.current_time() - start_time > timeout:
            raise TimeoutError(
                "Routing tables did not link within "
                f"{timeout} seconds. "
                f"Node A peers: {dht_a.routing_table.get_peer_ids()} "
                f"Node B peers: {dht_b.routing_table.get_peer_ids()}"
            )

        await trio.sleep(delay)

    raise TimeoutError("Unreachable code path")


async def wait_until(
    predicate: Callable[[], bool | Awaitable[bool]],
    timeout: float = TEST_TIMEOUT,
    delay: float = 0.05,
) -> None:
    """
    Poll until a predicate returns a truthy value.

    This keeps DHT tests event-driven instead of relying on propagation sleeps.
    """
    start_time = trio.current_time()
    while True:
        result = predicate()
        if isinstance(result, bool):
            if result:
                return
        elif await result:
            return
        if trio.current_time() - start_time > timeout:
            raise TimeoutError(f"Condition not met within {timeout} seconds")
        await trio.sleep(delay)

    raise TimeoutError("Unreachable code path")


class BlankValidator(Validator):
    def validate(self, key: str, value: bytes) -> None:
        return

    def select(self, key: str, values: list[bytes]) -> int:
        return 0


@pytest.fixture
async def dht_pair(security_protocol):
    """Create a pair of connected DHT nodes for testing."""
    async with host_pair_factory(security_protocol=security_protocol) as (
        host_a,
        host_b,
    ):
        # Get peer info for bootstrapping
        peer_b_info = PeerInfo(host_b.get_id(), host_b.get_addrs())
        peer_a_info = PeerInfo(host_a.get_id(), host_a.get_addrs())

        # Create a validator with 'test' namespace for testing
        # and 'pk' namespace for public key validation
        test_validator = NamespacedValidator(
            {
                "pk": PublicKeyValidator(),
                "test": BlankValidator(),
            }
        )

        # Create DHT nodes from the hosts with bootstrap peers as multiaddr strings
        dht_a: KadDHT = KadDHT(host_a, mode=DHTMode.SERVER, validator=test_validator)
        dht_b: KadDHT = KadDHT(host_b, mode=DHTMode.SERVER, validator=test_validator)
        await dht_a.peer_routing.routing_table.add_peer(peer_b_info)
        await dht_b.peer_routing.routing_table.add_peer(peer_a_info)

        # Start both DHT services
        async with background_trio_service(dht_a), background_trio_service(dht_b):
            await wait_until_routing_tables_linked(dht_a, dht_b)

            logger.debug(
                "After bootstrap: Node A peers: %s", dht_a.routing_table.get_peer_ids()
            )
            logger.debug(
                "After bootstrap: Node B peers: %s", dht_b.routing_table.get_peer_ids()
            )

            # Return the DHT pair
            yield (dht_a, dht_b)


@pytest.mark.trio
@pytest.mark.flaky(reruns=3, reruns_delay=1)
async def test_find_node(dht_pair: tuple[KadDHT, KadDHT]):
    """Test that nodes can find each other in the DHT."""
    dht_a, dht_b = dht_pair

    # An extra FIND_NODE req is sent between the 2 nodes while dht creation,
    # so both the nodes will have records of each other before the next FIND_NODE
    # req is sent. However, on some platforms (e.g., Windows), peer records may
    # not be immediately available due to timing differences. We wait for them
    # to become available, or trigger find_peer operations to exchange them if needed.
    with trio.fail_after(TEST_TIMEOUT):
        # Try to get peer records, waiting up to 1 second
        try:
            envelope_a = await wait_for_peer_record(
                dht_a, dht_b.host.get_id(), timeout=1.0
            )
            envelope_b = await wait_for_peer_record(
                dht_b, dht_a.host.get_id(), timeout=1.0
            )
        except TimeoutError:
            # If peer records aren't available yet, trigger find_peer to exchange them
            await dht_a.find_peer(dht_b.host.get_id())
            await dht_b.find_peer(dht_a.host.get_id())
            # Now wait for the records with the full timeout
            envelope_a = await wait_for_peer_record(dht_a, dht_b.host.get_id())
            envelope_b = await wait_for_peer_record(dht_b, dht_a.host.get_id())

    assert isinstance(envelope_a, Envelope)
    assert isinstance(envelope_b, Envelope)

    record_a = envelope_a.record()
    record_b = envelope_b.record()

    # Node A should be able to find Node B with retry mechanism
    with trio.fail_after(TEST_TIMEOUT):
        found_info = await retry(dht_a.find_peer(dht_b.host.get_id()))

    # Verifies if the senderRecord in the FIND_NODE request is correctly processed
    assert isinstance(
        dht_b.host.get_peerstore().get_peer_record(dht_a.host.get_id()), Envelope
    )

    # Verifies if the senderRecord in the FIND_NODE response is correctly processed
    assert isinstance(
        dht_a.host.get_peerstore().get_peer_record(dht_b.host.get_id()), Envelope
    )

    # These are the records that were sent between the peers during the FIND_NODE req
    envelope_a_find_peer = dht_a.host.get_peerstore().get_peer_record(
        dht_b.host.get_id()
    )
    envelope_b_find_peer = dht_b.host.get_peerstore().get_peer_record(
        dht_a.host.get_id()
    )

    assert isinstance(envelope_a_find_peer, Envelope)
    assert isinstance(envelope_b_find_peer, Envelope)

    record_a_find_peer = envelope_a_find_peer.record()
    record_b_find_peer = envelope_b_find_peer.record()

    # This proves that both the records are same, and a latest cached signed record
    # was passed between the peers during FIND_NODE execution, which proves the
    # signed-record transfer/re-issuing works correctly in FIND_NODE executions.
    assert record_a.seq == record_a_find_peer.seq
    assert record_b.seq == record_b_find_peer.seq

    # Verify that the found peer has the correct peer ID
    assert found_info is not None, "Failed to find the target peer"
    assert found_info.peer_id == dht_b.host.get_id(), "Found incorrect peer ID"


@pytest.mark.trio
async def test_put_and_get_value(dht_pair: tuple[KadDHT, KadDHT]):
    """Test storing and retrieving values in the DHT."""
    dht_a, dht_b = dht_pair
    # dht_a.peer_routing.routing_table.add_peer(dht_b.pe)
    peer_b_info = PeerInfo(dht_b.host.get_id(), dht_b.host.get_addrs())
    # Generate a random key and value (use namespaced key for API)
    key = "/test/random_key"
    key_bytes = key.encode("utf-8")
    value = b"test-value"

    # First add the value directly to node A's store to verify storage works
    dht_a.value_store.put(key_bytes, value)
    logger.debug("Local value store: %s", dht_a.value_store.store)
    local_value_record = dht_a.value_store.get(key_bytes)
    assert local_value_record is not None
    assert local_value_record.value == value, "Local value storage failed"
    logger.debug(
        "Number of nodes in peer store: %s",
        dht_a.host.get_peerstore().peer_ids(),
    )
    await dht_a.routing_table.add_peer(peer_b_info)
    logger.debug("Routing table of a has: %s", dht_a.routing_table.get_peer_ids())

    # An extra FIND_NODE req is sent between the 2 nodes while dht creation,
    # so both the nodes will have records of each other before PUT_VALUE req is sent
    envelope_a = dht_a.host.get_peerstore().get_peer_record(dht_b.host.get_id())
    envelope_b = dht_b.host.get_peerstore().get_peer_record(dht_a.host.get_id())

    assert isinstance(envelope_a, Envelope)
    assert isinstance(envelope_b, Envelope)

    record_a = envelope_a.record()
    record_b = envelope_b.record()

    # Store the value using the first node (this will also store locally)
    with trio.fail_after(TEST_TIMEOUT):
        await dht_a.put_value(key, value)

    # These are the records that were sent between the peers during the PUT_VALUE req
    envelope_a_put_value = dht_a.host.get_peerstore().get_peer_record(
        dht_b.host.get_id()
    )
    envelope_b_put_value = dht_b.host.get_peerstore().get_peer_record(
        dht_a.host.get_id()
    )

    assert isinstance(envelope_a_put_value, Envelope)
    assert isinstance(envelope_b_put_value, Envelope)

    record_a_put_value = envelope_a_put_value.record()
    record_b_put_value = envelope_b_put_value.record()

    # This proves that both the records are same, and a latest cached signed record
    # was passed between the peers during PUT_VALUE execution, which proves the
    # signed-record transfer/re-issuing works correctly in PUT_VALUE executions.
    assert record_a.seq == record_a_put_value.seq
    assert record_b.seq == record_b_put_value.seq

    # # Log debugging information
    logger.debug("Put value with key %s...", key[:10])
    logger.debug("Node A value store: %s", dht_a.value_store.store)

    await wait_until(lambda: dht_b.value_store.get(key_bytes) is not None)

    # # Try direct connection between nodes to ensure they're properly linked
    logger.debug("Node A peers: %s", dht_a.routing_table.get_peer_ids())
    logger.debug("Node B peers: %s", dht_b.routing_table.get_peer_ids())

    # Retrieve the value using the second node
    with trio.fail_after(TEST_TIMEOUT):
        retrieved_value = await dht_b.get_value(key)
        logger.debug("Value store size in node b: %s", dht_b.get_value_store_size())
        logger.debug("Retrieved value: %s", retrieved_value)

    # These are the records that were sent between the peers during the PUT_VALUE req
    envelope_a_get_value = dht_a.host.get_peerstore().get_peer_record(
        dht_b.host.get_id()
    )
    envelope_b_get_value = dht_b.host.get_peerstore().get_peer_record(
        dht_a.host.get_id()
    )

    assert isinstance(envelope_a_get_value, Envelope)
    assert isinstance(envelope_b_get_value, Envelope)

    record_a_get_value = envelope_a_get_value.record()
    record_b_get_value = envelope_b_get_value.record()

    # This proves that there was no record exchange between the nodes during GET_VALUE
    # execution, as dht_b already had the key/value pair stored locally after the
    # PUT_VALUE execution.
    assert record_a_get_value.seq == record_a_put_value.seq
    assert record_b_get_value.seq == record_b_put_value.seq

    # Verify that the retrieved value matches the original
    assert retrieved_value == value, "Retrieved value does not match the stored value"

    # TEST PUB-KEY VALIDATORS

    # VALID KEY PAIR
    keypair = create_new_key_pair()
    peer_id = ID.from_pubkey(keypair.public_key)
    key = f"/pk/{peer_id.to_bytes().hex()}"
    value = keypair.public_key.serialize()

    with trio.fail_after(TEST_TIMEOUT):
        await dht_a.put_value(key, value)  # Now accepts string directly

    # INVALID KEY PAIR
    key = "/pk/abcdef1234567890"  # Not a valid multihash
    value = b"not-a-real-key"

    with trio.fail_after(TEST_TIMEOUT):
        with pytest.raises(InvalidRecordType, match="valid multihash"):
            await dht_a.put_value(key, value)  # Now accepts string directly


@pytest.mark.trio
@pytest.mark.flaky(reruns=3, reruns_delay=1)
async def test_provide_and_find_providers(dht_pair: tuple[KadDHT, KadDHT]):
    """Test advertising and finding content providers."""
    dht_a, dht_b = dht_pair

    # Generate a random content ID
    content = f"test-content-{uuid.uuid4()}".encode()
    content_id = "/test/random_content"  # Namespaced key for API
    content_id_bytes = content_id.encode("utf-8")  # Bytes for internal storage

    # Store content on the first node
    dht_a.value_store.put(content_id_bytes, content)

    # An extra FIND_NODE req is sent between the 2 nodes while dht creation,
    # so both the nodes will have records of each other before PUT_VALUE req is sent
    envelope_a = dht_a.host.get_peerstore().get_peer_record(dht_b.host.get_id())
    envelope_b = dht_b.host.get_peerstore().get_peer_record(dht_a.host.get_id())

    assert isinstance(envelope_a, Envelope)
    assert isinstance(envelope_b, Envelope)

    record_a = envelope_a.record()
    record_b = envelope_b.record()

    # Generate a valid CID from the content for the provide/find_providers API
    from libp2p.bitswap.cid import compute_cid_v1_obj

    content_cid = compute_cid_v1_obj(content)
    content_cid_str = str(content_cid)

    # Advertise the first node as a provider
    with trio.fail_after(TEST_TIMEOUT):
        success = await dht_a.provide(content_cid_str)
        assert success, "Failed to advertise as provider"

    # These are the records that were sent between the peers during
    # the ADD_PROVIDER req
    envelope_a_add_prov = dht_a.host.get_peerstore().get_peer_record(
        dht_b.host.get_id()
    )
    envelope_b_add_prov = dht_b.host.get_peerstore().get_peer_record(
        dht_a.host.get_id()
    )

    assert isinstance(envelope_a_add_prov, Envelope)
    assert isinstance(envelope_b_add_prov, Envelope)

    record_a_add_prov = envelope_a_add_prov.record()
    record_b_add_prov = envelope_b_add_prov.record()

    # This proves that both the records are same, the latest cached signed record
    # was passed between the peers during ADD_PROVIDER execution, which proves the
    # signed-record transfer/re-issuing of the latest record works correctly in
    # ADD_PROVIDER executions.
    assert record_a.seq == record_a_add_prov.seq
    assert record_b.seq == record_b_add_prov.seq

    # Find providers using the second node with a bounded condition wait.
    with trio.fail_after(TEST_TIMEOUT):
        providers: list[PeerInfo] = []

        async def find_and_verify_providers() -> bool:
            nonlocal providers
            providers = await dht_b.find_providers(content_cid_str)
            return bool(providers) and any(
                p.peer_id == dht_a.local_peer_id for p in providers
            )

        await wait_until(find_and_verify_providers)
        assert providers, "No providers found"

    # These are the records in each peer after the find_provider execution
    envelope_a_find_prov = dht_a.host.get_peerstore().get_peer_record(
        dht_b.host.get_id()
    )
    envelope_b_find_prov = dht_b.host.get_peerstore().get_peer_record(
        dht_a.host.get_id()
    )

    assert isinstance(envelope_a_find_prov, Envelope)
    assert isinstance(envelope_b_find_prov, Envelope)

    record_a_find_prov = envelope_a_find_prov.record()
    record_b_find_prov = envelope_b_find_prov.record()

    # This proves that both the records are same, as the dht_b already
    # has the provider record for the content_id, after the ADD_PROVIDER
    # advertisement by dht_a
    assert record_a_find_prov.seq == record_a_add_prov.seq
    assert record_b_find_prov.seq == record_b_add_prov.seq

    # Retrieve the content using the provider information
    with trio.fail_after(TEST_TIMEOUT):
        retrieved_value = await dht_b.get_value(content_id)
        assert retrieved_value == content, (
            "Retrieved content does not match the original"
        )

    # These are the record state of each peer aftet the GET_VALUE execution
    envelope_a_get_value = dht_a.host.get_peerstore().get_peer_record(
        dht_b.host.get_id()
    )
    envelope_b_get_value = dht_b.host.get_peerstore().get_peer_record(
        dht_a.host.get_id()
    )

    assert isinstance(envelope_a_get_value, Envelope)
    assert isinstance(envelope_b_get_value, Envelope)

    record_a_get_value = envelope_a_get_value.record()
    record_b_get_value = envelope_b_get_value.record()

    # This proves that both the records are same, meaning that the latest cached
    # signed-record tranfer happened during the GET_VALUE execution by dht_b,
    # which means the signed-record transfer/re-issuing works correctly
    # in GET_VALUE executions.
    assert record_a_find_prov.seq == record_a_get_value.seq
    assert record_b_find_prov.seq == record_b_get_value.seq

    # Create a new provider record in dht_a
    provider_key_pair = create_new_key_pair()
    provider_peer_id = ID.from_pubkey(provider_key_pair.public_key)
    provider_addr = multiaddr.Multiaddr("/ip4/127.0.0.1/tcp/123")
    provider_peer_info = PeerInfo(peer_id=provider_peer_id, addrs=[provider_addr])

    # Generate a random content ID
    content_2 = f"random-content-{uuid.uuid4()}".encode()
    content_id_2 = str(hashlib.sha256(content_2).digest()).encode()

    provider_signed_envelope = create_signed_peer_record(
        provider_peer_id, [provider_addr], provider_key_pair.private_key
    )
    assert (
        dht_a.host.get_peerstore().consume_peer_record(provider_signed_envelope, 7200)
        is True
    )

    # Store this provider record in dht_a
    dht_a.provider_store.add_provider(content_id_2, provider_peer_info)

    # Fetch the provider-record via peer-discovery at dht_b's end
    peerinfo = await dht_b.provider_store.find_providers(content_id_2)

    assert len(peerinfo) == 1
    assert peerinfo[0].peer_id == provider_peer_id
    provider_envelope = dht_b.host.get_peerstore().get_peer_record(provider_peer_id)

    # This proves that the signed-envelope of provider is consumed on dht_b's end
    assert provider_envelope is not None
    assert (
        provider_signed_envelope.marshal_envelope()
        == provider_envelope.marshal_envelope()
    )


@pytest.mark.trio
async def test_reissue_when_listen_addrs_change(dht_pair: tuple[KadDHT, KadDHT]):
    dht_a, dht_b = dht_pair

    # Warm-up: A stores B's current record
    with trio.fail_after(10):
        await dht_a.find_peer(dht_b.host.get_id())

    env0 = dht_a.host.get_peerstore().get_peer_record(dht_b.host.get_id())
    assert isinstance(env0, Envelope)
    seq0 = env0.record().seq

    # Simulate B's listen addrs changing (different port)
    # Pick a port unlikely to be used, or increment existing port
    new_addr = multiaddr.Multiaddr(f"/ip4/127.0.0.1/tcp/{random.randint(20000, 40000)}")

    # Patch just for the duration we force B to respond:
    with patch.object(dht_b.host, "get_addrs", return_value=[new_addr]):
        # Force B to send a response (which should include a fresh SPR)
        with trio.fail_after(10):
            await dht_a.peer_routing._query_peer_for_closest(
                dht_b.host.get_id(), os.urandom(32)
            )

    # A should now hold B's new record with a bumped seq
    env1 = dht_a.host.get_peerstore().get_peer_record(dht_b.host.get_id())
    assert isinstance(env1, Envelope)
    seq1 = env1.record().seq

    # This proves that upon the change in listen_addrs, we issue new records
    assert seq1 > seq0, f"Expected seq to bump after addr change, got {seq0} -> {seq1}"


@pytest.mark.trio
async def test_dht_req_fail_with_invalid_record_transfer(
    dht_pair: tuple[KadDHT, KadDHT],
):
    """
    Testing showing failure of storing and retrieving values in the DHT,
    if invalid signed-records are sent.
    """
    dht_a, dht_b = dht_pair
    peer_b_info = PeerInfo(dht_b.host.get_id(), dht_b.host.get_addrs())

    # Generate a random key and value (use namespaced key)
    key = "/test/random_key"  # Namespaced key for API
    key_bytes = key.encode("utf-8")  # Bytes for internal storage
    value = b"test-value"

    # First add the value directly to node A's store to verify storage works
    dht_a.value_store.put(key_bytes, value)
    local_value = dht_a.value_store.get(key_bytes)
    assert local_value is not None
    assert local_value.value == value, "Local value storage failed"
    await dht_a.routing_table.add_peer(peer_b_info)

    # Corrupt dht_a's local peer_record
    envelope = dht_a.host.get_peerstore().get_local_record()
    if envelope is not None:
        true_record = envelope.record()
    key_pair = create_new_key_pair()

    if envelope is not None:
        envelope.public_key = key_pair.public_key
        dht_a.host.get_peerstore().set_local_record(envelope)

    await dht_a.put_value(key, value)
    retrieved_value_record = dht_b.value_store.get(key_bytes)

    # This proves that DHT_B rejected DHT_A PUT_RECORD req upon receiving
    # the corrupted invalid record
    assert retrieved_value_record is None

    # Create a corrupt envelope with correct signature but false peer_id
    false_record = PeerRecord(ID.from_pubkey(key_pair.public_key), true_record.addrs)
    false_envelope = seal_record(false_record, dht_a.host.get_private_key())

    dht_a.host.get_peerstore().set_local_record(false_envelope)

    await dht_a.put_value(key, value)
    retrieved_value_record = dht_b.value_store.get(key_bytes)

    # This proves that DHT_B rejected DHT_A PUT_RECORD req upon receving
    # the record with a different peer_id regardless of a valid signature
    assert retrieved_value_record is None


@pytest.mark.trio
async def test_register_validator(dht_pair: tuple[KadDHT, KadDHT]):
    """Test that custom validators can be registered and used."""
    dht_a, dht_b = dht_pair

    # Create a custom validator that only accepts values starting with "valid:"
    class CustomValidator(Validator):
        def validate(self, key: str, value: bytes) -> None:
            if not value.startswith(b"valid:"):
                raise ValueError("Value must start with 'valid:'")

        def select(self, key: str, values: list[bytes]) -> int:
            return 0

    # Register the custom validator for "custom" namespace
    dht_a.register_validator("custom", CustomValidator())
    dht_b.register_validator("custom", CustomValidator())

    # Test 1: Valid value should be stored successfully
    key = "/custom/my-key"
    valid_value = b"valid:test-data"

    with trio.fail_after(TEST_TIMEOUT):
        await dht_a.put_value(key, valid_value)

    # Value should be stored locally
    key_bytes = key.encode("utf-8")
    stored = dht_a.value_store.get(key_bytes)
    assert stored is not None
    assert stored.value == valid_value

    # Test 2: Invalid value should raise an error
    invalid_value = b"invalid-data"
    with pytest.raises(ValueError, match="Value must start with 'valid:'"):
        await dht_a.put_value(key, invalid_value)

    # Test 3: Key with unregistered namespace should be accepted with
    # strict_validation=False (default behavior for backward compatibility)
    unregistered_key = "/unknown/some-key"
    # With default settings (strict_validation=False), this should succeed
    await dht_a.put_value(unregistered_key, b"some-value")

    # Test 4: Enable strict_validation and verify it rejects unregistered namespaces
    if dht_a.validator is not None:
        # Toggling validator.strict_validation should be reflected by
        # dht.strict_validation.
        assert dht_a.strict_validation is False
        dht_a.validator.strict_validation = True
        assert dht_a.strict_validation is True
        with pytest.raises(InvalidRecordType, match="strict validation"):
            await dht_a.put_value(unregistered_key, b"another-value")

        # Toggling dht.strict_validation should synchronize back to validator.
        dht_a.strict_validation = False
        assert dht_a.validator.strict_validation is False

        # Reset to default
        dht_a.validator.strict_validation = False


@pytest.mark.trio
async def test_find_node_reply_includes_requester_asking_for_itself(
    dht_pair: tuple[KadDHT, KadDHT],
):
    dht_a, dht_b = dht_pair
    a_id = dht_a.host.get_id()

    req = Message()
    req.type = Message.MessageType.FIND_NODE
    req.key = a_id.to_bytes()
    raw = req.SerializeToString()

    stream = await dht_a.host.new_stream(dht_b.host.get_id(), [PROTOCOL_ID])
    await stream.write(varint.encode(len(raw)))
    await stream.write(raw)

    resp = Message()
    resp.ParseFromString(await read_varint_prefixed_bytes(stream))
    await stream.close()

    assert a_id.to_bytes() not in [p.id for p in resp.closerPeers]


@pytest.mark.trio
async def test_find_node_reply_excludes_requester_when_not_target(
    dht_pair: tuple[KadDHT, KadDHT],
):
    dht_a, dht_b = dht_pair
    a_id = dht_a.host.get_id()
    b_id = dht_b.host.get_id()

    req = Message()
    req.type = Message.MessageType.FIND_NODE
    req.key = b_id.to_bytes()
    raw = req.SerializeToString()

    stream = await dht_a.host.new_stream(dht_b.host.get_id(), [PROTOCOL_ID])
    await stream.write(varint.encode(len(raw)))
    await stream.write(raw)

    resp = Message()
    resp.ParseFromString(await read_varint_prefixed_bytes(stream))
    await stream.close()

    closer_ids = [p.id for p in resp.closerPeers]
    assert a_id.to_bytes() not in closer_ids
    assert b_id.to_bytes() in closer_ids


@pytest.mark.trio
async def test_find_node_reply_does_not_prepend_unknown_target(
    dht_pair: tuple[KadDHT, KadDHT],
):
    dht_a, dht_b = dht_pair
    unknown_key = b"content-key-not-in-peerstore-" + os.urandom(16)

    req = Message()
    req.type = Message.MessageType.FIND_NODE
    req.key = unknown_key
    raw = req.SerializeToString()

    stream = await dht_a.host.new_stream(dht_b.host.get_id(), [PROTOCOL_ID])
    await stream.write(varint.encode(len(raw)))
    await stream.write(raw)

    resp = Message()
    resp.ParseFromString(await read_varint_prefixed_bytes(stream))
    await stream.close()

    assert unknown_key not in [p.id for p in resp.closerPeers]


@pytest.mark.trio
async def test_find_peer_rechecks_peerstore_after_lookup():
    """
    Verify that find_peer re-checks the peerstore after network lookup.

    During a network lookup (find_closest_peers_network), the target peer's
    signed record may be discovered and added to the peerstore. But find_peer
    only checks closest_peers list after the lookup, not the peerstore.

    In go-libp2p, FindPeer checks the peerstore after the lookup completes.
    """
    from unittest.mock import MagicMock

    from libp2p.kad_dht.peer_routing import PeerRouting

    local_id = ID(b"\x00" * 32)
    target_id = ID(b"\xff" + b"\x00" * 31)

    host = MagicMock()
    host.get_id = MagicMock(return_value=local_id)

    # Mutable state to simulate peerstore updates during lookup
    peerstore_has_target = False

    def mock_addrs(peer_id):
        if peer_id == target_id and peerstore_has_target:
            return [Multiaddr("/ip4/127.0.0.1/tcp/9090")]
        return []

    peerstore = MagicMock()
    peerstore.addrs = MagicMock(side_effect=mock_addrs)
    peerstore.peer_ids = MagicMock(return_value=[])
    host.get_peerstore = MagicMock(return_value=peerstore)
    host.get_connected_peers = MagicMock(return_value=[])

    routing_table = MagicMock()
    routing_table.find_local_closest_peers = MagicMock(return_value=[])
    routing_table.get_peer_info = MagicMock(return_value=None)

    peer_routing = PeerRouting(host, routing_table)

    # Mock find_closest_peers_network to simulate:
    # 1. Target peer discovered during lookup (added to peerstore)
    # 2. But NOT in the top 20 closest_peers result
    async def mock_find_closest(target_key: bytes, count: int = 20) -> list[ID]:
        nonlocal peerstore_has_target
        # Simulate the target peer being discovered during the lookup
        peerstore_has_target = True
        # Return a different peer, NOT the target
        return [ID(b"\xee" + b"\x00" * 31)]

    peer_routing.find_closest_peers_network = mock_find_closest  # type: ignore[assignment]

    result = await peer_routing.find_peer(target_id)

    assert result is not None, (
        "find_peer returned None even though target peer's "
        "addresses were added to peerstore during network lookup. "
        "Should re-check peerstore after lookup."
    )
    assert result.peer_id == target_id


def _peer_id(n: int) -> ID:
    return ID(b"\x12\x20" + hashlib.sha256(n.to_bytes(8, "big")).digest())


class _EventBus:
    def emit(self, event: object) -> None:
        pass


class _PeerStore:
    def addrs(self, peer_id: ID) -> list[object]:
        return []

    def add_addrs(self, peer_id: ID, addrs: object, ttl: int = 0) -> None:
        pass


class _Host:
    def get_id(self) -> ID:
        return _peer_id(0)

    def get_peerstore(self) -> _PeerStore:
        return _PeerStore()

    def get_event_bus(self) -> _EventBus:
        return _EventBus()


class _Validator:
    def validate(self, key: str, value: bytes) -> None:
        pass

    def select(self, key: str, values: list[bytes]) -> int:
        return 0


class _Routing:
    async def find_closest_peers_network(
        self, target_key: bytes, count: int = 20
    ) -> list[ID]:
        return [_peer_id(i) for i in range(1, 11)]

    def closest_known_peers(self, target_key: bytes, count: int = 20) -> list[ID]:
        return [_peer_id(i) for i in range(1, 11)]


class _EndlessValueStore:
    """Returns no record but a batch of fresh closer peers on every query."""

    calls: int

    def __init__(self) -> None:
        self.calls = 0

    def get(self, key: bytes) -> None:
        return None

    async def _get_from_peer(self, peer_id: ID, key: bytes, **kwargs: object):
        self.calls += 1
        await trio.sleep(0)
        base = 1000 + self.calls * 20
        return None, [_peer_id(base + i) for i in range(20)]


@pytest.mark.trio
async def test_get_value_lookup_stops_at_query_cap() -> None:
    dht = KadDHT.__new__(KadDHT)
    dht.host = _Host()  # type: ignore[assignment]
    dht.local_peer_id = _peer_id(0)
    dht.validator = _Validator()  # type: ignore[assignment]
    store = _EndlessValueStore()
    dht.value_store = store  # type: ignore[assignment]
    dht.peer_routing = _Routing()  # type: ignore[assignment]

    with trio.fail_after(20.0):
        result = await dht.get_value("/test/key")

    assert result is None
    # get_value runs on the lookup engine (#1384): at most ALPHA queries in
    # each of MAX_PEER_LOOKUP_ROUNDS rounds, however many peers are named.
    assert store.calls <= MAX_PEER_LOOKUP_ROUNDS * ALPHA


@pytest.mark.trio
async def test_provider_lookup_stops_at_query_cap() -> None:
    store = ProviderStore(host=_Host())  # type: ignore[arg-type]
    store.peer_routing = _Routing()
    calls = 0

    async def endless(peer_id: ID, key: bytes):
        nonlocal calls
        calls = calls + 1
        await trio.sleep(0)
        base = 50000 + calls * 20
        return [], [_peer_id(base + i) for i in range(20)]

    store._get_providers_from_peer_with_closers = endless  # type: ignore[method-assign]

    with trio.fail_after(20.0):
        providers = await store.find_providers(b"\x12\x20" + b"k" * 32, count=20)

    assert providers == []
    assert calls <= MAX_PEER_LOOKUP_ROUNDS * ALPHA


@pytest.mark.trio
async def test_get_value_stops_at_deadline(monkeypatch) -> None:
    """The lookup also terminates on wall-clock time, not just query count."""
    import libp2p.kad_dht.lookup as lookup_module

    monkeypatch.setattr(lookup_module, "LOOKUP_DEADLINE", 0.05)

    class SlowStore(_EndlessValueStore):
        async def _get_from_peer(
            self, peer_id: ID, key: bytes, **kwargs: object
        ) -> tuple[None, list[ID]]:
            self.calls += 1
            await trio.sleep(0.01)
            return None, [_peer_id(90000 + self.calls)]

    dht = KadDHT.__new__(KadDHT)
    dht.host = _Host()  # type: ignore[assignment]
    dht.local_peer_id = _peer_id(0)
    dht.validator = _Validator()  # type: ignore[assignment]
    store = SlowStore()
    dht.value_store = store  # type: ignore[assignment]
    dht.peer_routing = _Routing()  # type: ignore[assignment]

    with trio.fail_after(5.0):
        await dht.get_value("/test/key")

    assert 0 < store.calls < 100
