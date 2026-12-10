"""
Method-level tests for KadDHT sliding-window scheduling and quorum early-stop.

These tests instantiate real KadDHT objects and mock the underlying
_get_from_peer / _store_at_peer calls to verify that the semaphore-based
concurrency works end-to-end through the actual put_value / get_value paths.
"""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from multiaddr import Multiaddr
import trio

from libp2p.crypto.secp256k1 import create_new_key_pair
from libp2p.kad_dht.kad_dht import DHTMode, KadDHT
from libp2p.kad_dht.pb.kademlia_pb2 import Record
from libp2p.peer.id import ID
from libp2p.records.validator import Validator


def _make_peer_id(name: str) -> ID:
    key_pair = create_new_key_pair()
    return ID.from_pubkey(key_pair.public_key)


class SimpleValidator(Validator):
    """Accepts all byte values, selects the first."""

    def validate(self, key: str, value: bytes) -> None:
        if not isinstance(value, bytes):
            raise TypeError("Value must be bytes")

    def select(self, key: str, values: list[bytes]) -> int:
        return 0


def _make_dht() -> KadDHT:
    """Build a KadDHT with a mock host and simple validator."""
    host = MagicMock()
    key_pair = create_new_key_pair()
    host.get_id.return_value = ID.from_pubkey(key_pair.public_key)
    host.get_private_key.return_value = key_pair.private_key
    host.get_addrs.return_value = [Multiaddr("/ip4/127.0.0.1/tcp/8000")]
    host.get_peerstore.return_value = MagicMock()
    host.new_stream = AsyncMock()

    from libp2p.records.validator import NamespacedValidator

    validator = NamespacedValidator(
        {"test": SimpleValidator()}, strict_validation=False
    )
    dht = KadDHT(host, DHTMode.SERVER, validator=validator)
    return dht


def _patch_peer_lookup(dht: KadDHT, peers: list[ID]):
    """
    Pin the peers that put_value and get_value start from.

    put_value resolves its targets with ``find_closest_peers_network`` (an
    iterative FIND_NODE over real streams); get_value starts its single
    GET_VALUE lookup from ``closest_known_peers`` (#1384). For method-level
    tests both return the fixed peer list.
    """
    return patch.multiple(
        dht.peer_routing,
        find_closest_peers_network=AsyncMock(return_value=peers),
        closest_known_peers=MagicMock(return_value=peers),
    )


# ---------------------------------------------------------------------------
# get_value: quorum early-stop through real method
# ---------------------------------------------------------------------------


class TestGetValueQuorumEarlyStop:
    """Call KadDHT.get_value() with mocked peers."""

    @pytest.mark.trio
    async def test_get_value_stops_after_quorum(self):
        """
        With more peers than ALPHA and quorum=2, get_value should not
        query all peers — quorum early-stop should limit queries.
        """
        from libp2p.kad_dht.common import ALPHA

        dht = _make_dht()
        # Use enough peers that ALPHA limit + quorum interact
        total_peers = ALPHA + 5
        peers = [_make_peer_id(f"peer{i}") for i in range(total_peers)]
        query_count: list[int] = [0]

        async def mock_get(
            peer, key_bytes, return_record=False, return_closer_peers=False
        ):
            query_count[0] += 1
            # Peers are drawn at random each round, so pick the fast ones by
            # call order rather than by position in the start list.
            if query_count[0] <= 2:
                # First 2 queries return quickly with valid records
                await trio.sleep(0.01)
                rec = Record()
                rec.key = key_bytes
                rec.value = b"test-value"
                rec.timeReceived = str(int(time.time()))
                return (rec, [])
            else:
                # All other peers are slow
                await trio.sleep(10.0)
                return None

        with (
            _patch_peer_lookup(dht, peers),
            patch.object(dht.value_store, "get", return_value=None),
            patch.object(dht.value_store, "_get_from_peer", side_effect=mock_get),
            patch.object(dht, "validator", SimpleValidator()),
        ):
            # The slow queries must be cancelled, not waited out.
            with trio.fail_after(2):
                result = await dht.get_value("test-key", quorum=2)

        assert result == b"test-value"
        # Quorum=2 means after ALPHA peers are dispatched and 2 return valid,
        # no more should be dispatched. Bound is ALPHA + small margin.
        assert query_count[0] <= ALPHA + 2, (
            f"Expected at most ALPHA+2 queries with quorum=2, ALPHA={ALPHA}, "
            f"but got {query_count[0]}."
        )

    @pytest.mark.trio
    async def test_get_value_no_quorum_queries_all(self):
        """With quorum=0, get_value should query all peers."""
        dht = _make_dht()
        peers = [_make_peer_id(f"peer{i}") for i in range(5)]
        query_count: list[int] = [0]

        async def mock_get(
            peer, key_bytes, return_record=False, return_closer_peers=False
        ):
            query_count[0] += 1
            await trio.sleep(0.01)
            rec = Record()
            rec.key = key_bytes
            rec.value = b"val"
            rec.timeReceived = str(int(time.time()))
            return (rec, [])

        with (
            _patch_peer_lookup(dht, peers),
            patch.object(dht.value_store, "get", return_value=None),
            patch.object(dht.value_store, "_get_from_peer", side_effect=mock_get),
            patch.object(dht, "validator", SimpleValidator()),
        ):
            result = await dht.get_value("test-key", quorum=0)

        assert result == b"val"
        assert query_count[0] == 5, (
            f"All 5 peers should be queried, got {query_count[0]}"
        )


# ---------------------------------------------------------------------------
# put_value: sliding-window scheduling through real method
# ---------------------------------------------------------------------------


class TestPutValueSlidingWindow:
    """Call KadDHT.put_value() with mocked peers."""

    @pytest.mark.trio
    async def test_put_value_sliding_window_no_idle(self):
        """
        With 5 peers and one slow peer, verify peer 3 starts before
        slow peer 2 finishes.
        """
        dht = _make_dht()
        peers = [_make_peer_id(f"peer{i}") for i in range(5)]
        started_at: dict[int, float] = {}

        async def mock_store(peer, key_bytes, value):
            idx = peers.index(peer)
            started_at[idx] = trio.current_time()
            if idx == 2:
                await trio.sleep(0.5)
            else:
                await trio.sleep(0.01)
            return True

        with (
            _patch_peer_lookup(dht, peers),
            patch.object(
                dht.value_store,
                "_store_at_peer",
                side_effect=mock_store,
            ),
            patch.object(dht, "validator", SimpleValidator()),
        ):
            await dht.put_value("test-key", b"test-value")

        assert len(started_at) == 5, (
            f"All 5 peers should be stored to, got {len(started_at)}"
        )
        assert started_at[3] < started_at[2] + 0.3, (
            f"Peer 3 started at {started_at[3]:.3f}, "
            f"peer 2 at {started_at[2]:.3f}. "
            "Sliding window not working."
        )

    @pytest.mark.trio
    async def test_put_value_counts_successes(self):
        """Verify put_value attempts all peers."""
        dht = _make_dht()
        peers = [_make_peer_id(f"peer{i}") for i in range(4)]
        call_count: list[int] = [0]

        async def mock_store(peer, key_bytes, value):
            call_count[0] += 1
            idx = peers.index(peer)
            await trio.sleep(0.01)
            return idx in (0, 2)

        with (
            _patch_peer_lookup(dht, peers),
            patch.object(
                dht.value_store,
                "_store_at_peer",
                side_effect=mock_store,
            ),
            patch.object(dht, "validator", SimpleValidator()),
        ):
            await dht.put_value("test-key", b"test-value")

        assert call_count[0] == 4, (
            f"All 4 peers should be attempted, got {call_count[0]}"
        )


# ---------------------------------------------------------------------------
# get_value: sliding-window scheduling through real method
# ---------------------------------------------------------------------------


class TestGetValueSlidingWindow:
    """Call KadDHT.get_value() with mixed-latency mocked peers."""

    @pytest.mark.trio
    async def test_get_value_queries_one_round_concurrently(self):
        """
        5 peers fit in one round (ALPHA is 10), so they are all queried at
        once: peer 3 starts before slow peer 2 finishes. get_value runs on the
        round-based lookup engine (#1384), so this is not a sliding window
        across rounds.
        """
        dht = _make_dht()
        peers = [_make_peer_id(f"peer{i}") for i in range(5)]
        started_at: dict[int, float] = {}

        async def mock_get(
            peer, key_bytes, return_record=False, return_closer_peers=False
        ):
            idx = peers.index(peer)
            started_at[idx] = trio.current_time()
            if idx == 2:
                await trio.sleep(0.5)
            else:
                await trio.sleep(0.01)
            rec = Record()
            rec.key = key_bytes
            rec.value = b"val"
            rec.timeReceived = str(int(time.time()))
            return (rec, [])

        with (
            _patch_peer_lookup(dht, peers),
            patch.object(dht.value_store, "get", return_value=None),
            patch.object(dht.value_store, "_get_from_peer", side_effect=mock_get),
            patch.object(dht, "validator", SimpleValidator()),
        ):
            result = await dht.get_value("test-key", quorum=0)

        assert result == b"val"
        assert len(started_at) == 5
        assert started_at[3] < started_at[2] + 0.3, (
            f"Peer 3 started at {started_at[3]:.3f}, "
            f"peer 2 at {started_at[2]:.3f}. "
            "Sliding window not working in get_value."
        )


# ---------------------------------------------------------------------------
# get_value: one lookup (#1384)
# ---------------------------------------------------------------------------


class TestGetValueSingleLookup:
    @pytest.mark.trio
    async def test_get_value_follows_closer_peers_without_find_node(self):
        """
        get_value runs one GET_VALUE lookup: it never runs a FIND_NODE lookup
        first, and it reaches a record held by a peer it only learns about
        from another peer's answer.
        """
        dht = _make_dht()
        start, holder = _make_peer_id("start"), _make_peer_id("holder")
        asked: list[ID] = []

        async def mock_get(
            peer, key_bytes, return_record=False, return_closer_peers=False
        ):
            asked.append(peer)
            if peer == start:
                return (None, [holder])
            rec = Record()
            rec.key = key_bytes
            rec.value = b"found"
            rec.timeReceived = str(int(time.time()))
            return (rec, [])

        find_node = AsyncMock(return_value=[start])
        with (
            patch.multiple(
                dht.peer_routing,
                find_closest_peers_network=find_node,
                closest_known_peers=MagicMock(return_value=[start]),
            ),
            patch.object(dht.value_store, "get", return_value=None),
            patch.object(dht.value_store, "_get_from_peer", side_effect=mock_get),
            patch.object(dht.value_store, "_store_at_peer", new=AsyncMock()),
            patch.object(dht, "validator", SimpleValidator()),
        ):
            result = await dht.get_value("test-key")

        assert result == b"found"
        assert asked == [start, holder]
        find_node.assert_not_awaited()
