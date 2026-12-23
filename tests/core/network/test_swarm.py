from contextlib import AsyncExitStack
from typing import cast

import pytest
from multiaddr import (
    Multiaddr,
)
import trio
from trio.testing import (
    wait_all_tasks_blocked,
)

from libp2p import (
    generate_new_ed25519_identity,
    generate_new_rsa_identity,
    new_swarm,
)
from libp2p.crypto.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from libp2p.crypto.rsa import (
    RSAPrivateKey,
    RSAPublicKey,
)
from libp2p.network.config import ConnectionConfig
from libp2p.network.exceptions import (
    SwarmException,
)
from libp2p.network.swarm import (
    Swarm,
)
from libp2p.peer.id import (
    ID,
)
from libp2p.tools.anyio_service import (
    background_trio_service,
)
from libp2p.tools.utils import (
    connect_swarm,
)
from libp2p.transport.tcp.tcp import (
    TCP,
)
from tests.utils.factories import (
    SwarmFactory,
)


class _FakeQUICTransport:
    def __init__(self, private_key, config=None, enable_autotls=False):
        self.private_key = private_key
        self.config = config
        self.enable_autotls = enable_autotls


class _FakeRelayTransport:
    def __init__(self, protocols: list[str]):
        self._protocols = protocols

    def can_dial(self, maddr):
        return "p2p-circuit" in {p.name for p in maddr.protocols()}

    def protocols(self):
        return self._protocols


def test_swarm_legacy_keyword_raises_typeerror():
    from unittest.mock import Mock

    with pytest.raises(TypeError, match="no longer accepts 'transport='"):
        Swarm(Mock(), Mock(), Mock(), transport=Mock())


def test_swarm_positional_backward_compatibility():
    from unittest.mock import Mock

    peer_id = Mock()
    peerstore = Mock()
    upgrader = Mock()

    # Passing a single transport positionally should be wrapped in a list internally
    # and added to the transport manager.
    transport = Mock()
    swarm1 = Swarm(peer_id, peerstore, upgrader, transport)
    assert len(swarm1.transport_manager.get_transports()) == 1

    # Passing a list of transports positionally
    swarm2 = Swarm(peer_id, peerstore, upgrader, [transport])
    assert len(swarm2.transport_manager.get_transports()) == 1


@pytest.mark.trio
async def test_swarm_dial_peer(security_protocol):
    async with SwarmFactory.create_batch_and_listen(
        3, security_protocol=security_protocol
    ) as swarms:
        # Test: No addr found.
        with pytest.raises(SwarmException):
            await swarms[0].dial_peer(swarms[1].get_peer_id())

        # Test: len(addr) in the peerstore is 0.
        swarms[0].peerstore.add_addrs(swarms[1].get_peer_id(), [], 10000)
        with pytest.raises(SwarmException):
            await swarms[0].dial_peer(swarms[1].get_peer_id())

        # Test: Succeed if addrs of the peer_id are present in the peerstore.
        addrs = tuple(
            addr
            for transport in swarms[1].listeners.values()
            for addr in transport.get_addrs()
        )
        swarms[0].peerstore.add_addrs(swarms[1].get_peer_id(), addrs, 10000)

        # New: dial_peer now returns list of connections
        connections = await swarms[0].dial_peer(swarms[1].get_peer_id())
        assert len(connections) > 0

        # Verify connections are established in both directions
        assert swarms[0].get_peer_id() in swarms[1].connections
        assert swarms[1].get_peer_id() in swarms[0].connections

        # Test: Reuse connections when we already have ones with a peer.
        existing_connections = swarms[0].get_connections(swarms[1].get_peer_id())
        new_connections = await swarms[0].dial_peer(swarms[1].get_peer_id())
        assert new_connections == existing_connections


@pytest.mark.trio
async def test_swarm_close_peer(security_protocol):
    async with SwarmFactory.create_batch_and_listen(
        3, security_protocol=security_protocol
    ) as swarms:
        # 0 <> 1 <> 2
        await connect_swarm(swarms[0], swarms[1])
        await connect_swarm(swarms[1], swarms[2])

        # peer 1 closes peer 0
        await swarms[1].close_peer(swarms[0].get_peer_id())
        await trio.sleep(0.01)
        await wait_all_tasks_blocked()
        # 0  1 <> 2
        assert len(swarms[0].connections) == 0
        assert (
            len(swarms[1].connections) == 1
            and swarms[2].get_peer_id() in swarms[1].connections
        )

        # peer 1 is closed by peer 2
        await swarms[2].close_peer(swarms[1].get_peer_id())
        await trio.sleep(0.01)
        # 0  1  2
        assert len(swarms[1].connections) == 0 and len(swarms[2].connections) == 0

        await connect_swarm(swarms[0], swarms[1])
        # 0 <> 1  2
        assert (
            len(swarms[0].connections) == 1
            and swarms[1].get_peer_id() in swarms[0].connections
        )
        assert (
            len(swarms[1].connections) == 1
            and swarms[0].get_peer_id() in swarms[1].connections
        )
        # peer 0 closes peer 1
        await swarms[0].close_peer(swarms[1].get_peer_id())
        await trio.sleep(0.01)
        # 0  1  2
        assert len(swarms[1].connections) == 0 and len(swarms[2].connections) == 0


@pytest.mark.trio
async def test_swarm_close_is_idempotent(security_protocol):
    async with SwarmFactory.create_and_listen(
        security_protocol=security_protocol
    ) as swarm:
        await swarm.close()
        assert swarm._closing is True
        # Second close must be a no-op (HostFactory + SwarmFactory double-close path).
        await swarm.close()
        assert swarm._closing is True


@pytest.mark.trio
async def test_swarm_remove_conn(swarm_pair):
    swarm_0, swarm_1 = swarm_pair
    # Get the first connection from the list
    conn_0 = swarm_0.connections[swarm_1.get_peer_id()][0]
    swarm_0.remove_conn(conn_0)
    assert swarm_1.get_peer_id() not in swarm_0.connections
    # Test: Remove twice. There should not be errors.
    swarm_0.remove_conn(conn_0)
    assert swarm_1.get_peer_id() not in swarm_0.connections


@pytest.mark.trio
async def test_swarm_multiple_connections(security_protocol):
    """Test multiple connections per peer functionality."""
    async with SwarmFactory.create_batch_and_listen(
        2, security_protocol=security_protocol
    ) as swarms:
        # Setup multiple addresses for peer
        addrs = tuple(
            addr
            for transport in swarms[1].listeners.values()
            for addr in transport.get_addrs()
        )
        swarms[0].peerstore.add_addrs(swarms[1].get_peer_id(), addrs, 10000)

        # Dial peer - should return list of connections
        connections = await swarms[0].dial_peer(swarms[1].get_peer_id())
        assert len(connections) > 0

        # Test get_connections method
        peer_connections = swarms[0].get_connections(swarms[1].get_peer_id())
        assert len(peer_connections) == len(connections)

        # Test get_connections_map method
        connections_map = swarms[0].get_connections_map()
        assert swarms[1].get_peer_id() in connections_map
        assert len(connections_map[swarms[1].get_peer_id()]) == len(connections)

        # Test get_connection method (backward compatibility)
        single_conn = swarms[0].get_connection(swarms[1].get_peer_id())
        assert single_conn is not None
        assert single_conn in connections


@pytest.mark.trio
async def test_swarm_load_balancing(security_protocol):
    """Test load balancing across multiple connections."""
    async with SwarmFactory.create_batch_and_listen(
        2, security_protocol=security_protocol
    ) as swarms:
        # Setup connection
        addrs = tuple(
            addr
            for transport in swarms[1].listeners.values()
            for addr in transport.get_addrs()
        )
        swarms[0].peerstore.add_addrs(swarms[1].get_peer_id(), addrs, 10000)

        # Create multiple streams - should use load balancing
        streams = []
        for _ in range(5):
            stream = await swarms[0].new_stream(swarms[1].get_peer_id())
            streams.append(stream)

        # Verify streams were created successfully
        assert len(streams) == 5

        # Clean up
        for stream in streams:
            await stream.close()


@pytest.mark.trio
async def test_swarm_multiaddr(security_protocol):
    async with SwarmFactory.create_batch_and_listen(
        3, security_protocol=security_protocol
    ) as swarms:

        def clear():
            swarms[0].peerstore.clear_addrs(swarms[1].get_peer_id())
            if hasattr(swarms[0], "_negative_peer_cache"):
                swarms[0]._negative_peer_cache.evict(str(swarms[1].get_peer_id()))

        clear()
        # No addresses
        with pytest.raises(SwarmException):
            await swarms[0].dial_peer(swarms[1].get_peer_id())

        clear()
        # Wrong addresses
        swarms[0].peerstore.add_addrs(
            swarms[1].get_peer_id(), [Multiaddr("/ip4/0.0.0.0/tcp/9999")], 10000
        )

        with pytest.raises(SwarmException):
            await swarms[0].dial_peer(swarms[1].get_peer_id())

        clear()
        # Multiple wrong addresses
        swarms[0].peerstore.add_addrs(
            swarms[1].get_peer_id(),
            [Multiaddr("/ip4/0.0.0.0/tcp/9999"), Multiaddr("/ip4/0.0.0.0/tcp/9998")],
            10000,
        )

        with pytest.raises(SwarmException):
            await swarms[0].dial_peer(swarms[1].get_peer_id())

        clear()
        # Test one address
        addrs = tuple(
            addr
            for transport in swarms[1].listeners.values()
            for addr in transport.get_addrs()
        )

        swarms[0].peerstore.add_addrs(swarms[1].get_peer_id(), addrs[:1], 10000)
        await swarms[0].dial_peer(swarms[1].get_peer_id())

        # Test multiple addresses
        addrs = tuple(
            addr
            for transport in swarms[1].listeners.values()
            for addr in transport.get_addrs()
        )

        swarms[0].peerstore.add_addrs(swarms[1].get_peer_id(), addrs + addrs, 10000)
        await swarms[0].dial_peer(swarms[1].get_peer_id())


def test_new_swarm_defaults_to_tcp():
    swarm = new_swarm()
    assert isinstance(swarm, Swarm)
    assert isinstance(swarm.transport_manager.get_transports()[0], TCP)


def test_new_swarm_tcp_multiaddr_supported():
    addr = Multiaddr("/ip4/127.0.0.1/tcp/9999")
    swarm = new_swarm(listen_addrs=[addr])
    assert isinstance(swarm, Swarm)
    assert isinstance(swarm.transport_manager.get_transports()[0], TCP)


def test_new_swarm_quic_multiaddr_supported():
    from libp2p.transport.quic.transport import QUICTransport

    addr = Multiaddr("/ip4/127.0.0.1/udp/9999/quic")
    swarm = new_swarm(listen_addrs=[addr])
    assert isinstance(swarm, Swarm)
    assert isinstance(swarm.transport_manager.get_transports()[0], QUICTransport)


def test_new_swarm_quic_paths_propagate_enable_autotls(monkeypatch):
    import libp2p as libp2p_module

    key_pair = generate_new_ed25519_identity()

    # Path 1: direct QUIC creation when listen_addrs is None and enable_quic=True.
    monkeypatch.setattr(libp2p_module, "QUICTransport", _FakeQUICTransport)
    swarm_direct = new_swarm(
        key_pair=key_pair,
        enable_quic=True,
        enable_autotls=True,
    )
    assert isinstance(swarm_direct, Swarm)
    transport1 = swarm_direct.transport_manager.get_transports()[0]
    assert isinstance(transport1, _FakeQUICTransport)
    assert transport1.enable_autotls is True

    # Path 2: list_addrs based creation should receive enable_autotls in kwargs.
    swarm_registry = new_swarm(
        key_pair=key_pair,
        listen_addrs=[Multiaddr("/ip4/127.0.0.1/udp/9999/quic")],
        enable_autotls=True,
    )
    assert isinstance(swarm_registry, Swarm)
    transport2 = swarm_registry.transport_manager.get_transports()[0]
    assert isinstance(transport2, _FakeQUICTransport)
    assert transport2.enable_autotls is True

    # Path 3: forced-QUIC fallback when enable_quic=True but no QUIC addr provided.
    swarm_forced = new_swarm(
        key_pair=key_pair,
        listen_addrs=[Multiaddr("/ip4/127.0.0.1/tcp/9999")],
        enable_quic=True,
        enable_autotls=True,
    )
    assert isinstance(swarm_forced, Swarm)
    transport3 = swarm_forced.transport_manager.get_transports()[0]
    assert isinstance(transport3, _FakeQUICTransport)
    assert transport3.enable_autotls is True


def test_new_swarm_defaults_to_ed25519():
    """Test that new_swarm() generates Ed25519 keys by default (not RSA)."""
    # Test that new_swarm() without key_pair parameter generates a valid swarm
    swarm = new_swarm()
    assert isinstance(swarm, Swarm)

    # The swarm's peer ID should be valid (indicating successful key generation)
    peer_id = swarm.get_peer_id()
    assert peer_id is not None

    # Test that explicitly providing Ed25519 keys works
    ed25519_key_pair = generate_new_ed25519_identity()
    swarm_ed25519 = new_swarm(key_pair=ed25519_key_pair)
    assert isinstance(swarm_ed25519, Swarm)
    assert swarm_ed25519.get_peer_id() is not None

    # Verify that Ed25519 keys are indeed being used by checking key type
    assert isinstance(ed25519_key_pair.private_key, Ed25519PrivateKey)
    assert isinstance(ed25519_key_pair.public_key, Ed25519PublicKey)

    # Test that RSA keys can still be explicitly provided
    rsa_key_pair = generate_new_rsa_identity()
    swarm_rsa = new_swarm(key_pair=rsa_key_pair)
    assert isinstance(swarm_rsa, Swarm)
    assert swarm_rsa.get_peer_id() is not None

    # Verify RSA keys are being used when explicitly provided
    assert isinstance(rsa_key_pair.private_key, RSAPrivateKey)
    assert isinstance(rsa_key_pair.public_key, RSAPublicKey)

    # Ensure different key types produce different peer IDs
    # (This is expected since RSA and Ed25519 generate different keys)
    assert swarm_ed25519.get_peer_id() != swarm_rsa.get_peer_id()


@pytest.mark.trio
async def test_swarm_listen_multiple_addresses(security_protocol):
    """Test that swarm can listen on multiple addresses simultaneously."""
    from libp2p.utils.address_validation import get_available_interfaces
    from libp2p.utils.multiaddr_utils import (
        extract_ip_from_multiaddr,
    )

    # Get multiple addresses to listen on
    listen_addrs = get_available_interfaces(0)  # Let OS choose ports

    # Create a swarm and listen on multiple addresses
    swarm = SwarmFactory.build(security_protocol=security_protocol)
    async with background_trio_service(swarm):
        # Listen on all addresses
        success = await swarm.listen(*listen_addrs)
        assert success, "Should successfully listen on at least one address"

        # Check that we have listeners for addresses
        actual_listeners = list(swarm.listeners.keys())
        assert len(actual_listeners) > 0, "Should have at least one listener"

        # Verify that all successful listeners are in listeners dict
        successful_count = 0
        for addr in listen_addrs:
            addr_str = str(addr)
            if addr_str in actual_listeners:
                successful_count += 1
                # This address successfully started listening
                listener = swarm.listeners[addr_str]
                listener_addrs = listener.get_addrs()
                assert len(listener_addrs) > 0, (
                    f"Listener for {addr} should have addresses"
                )

                # Check that listener address matches the expected address
                # (port might be different if we used port 0)
                expected_ip = extract_ip_from_multiaddr(addr)
                expected_protocol = addr.value_for_protocol("tcp")
                if expected_ip and expected_protocol:
                    found_matching = False
                    for listener_addr in listener_addrs:
                        listener_ip = extract_ip_from_multiaddr(listener_addr)
                        if (
                            listener_ip == expected_ip
                            and listener_addr.value_for_protocol("tcp") is not None
                        ):
                            found_matching = True
                            break
                    assert found_matching, (
                        f"Listener for {addr} should have matching IP"
                    )

        assert successful_count == len(listen_addrs), (
            f"All {len(listen_addrs)} addresses should be listening, "
            f"but only {successful_count} succeeded"
        )


@pytest.mark.trio
async def test_swarm_listen_multiple_addresses_connectivity(security_protocol):
    """Test that real libp2p connections can be established to all listening addresses."""  # noqa: E501
    from libp2p.peer.peerinfo import info_from_p2p_addr
    from libp2p.utils.address_validation import get_available_interfaces

    # Get multiple addresses to listen on
    listen_addrs = get_available_interfaces(0)  # Let OS choose ports

    # Create a swarm and listen on multiple addresses
    swarm1 = SwarmFactory.build(security_protocol=security_protocol)
    async with background_trio_service(swarm1):
        try:
            # Listen on all addresses
            success = await swarm1.listen(*listen_addrs)
            assert success, "Should successfully listen on at least one address"

            # Verify all available interfaces are listening
            assert len(swarm1.listeners) == len(listen_addrs), (
                f"All {len(listen_addrs)} interfaces should be listening, "
                f"but only {len(swarm1.listeners)} are"
            )

            # Create a second swarm to test connections
            swarm2 = SwarmFactory.build(security_protocol=security_protocol)
            async with background_trio_service(swarm2):
                try:
                    # Test connectivity to each listening address using real
                    # libp2p connections
                    for addr_str, listener in swarm1.listeners.items():
                        listener_addrs = listener.get_addrs()
                        for listener_addr in listener_addrs:
                            # Create a full multiaddr with peer ID for libp2p
                            # connection
                            peer_id = swarm1.get_peer_id()
                            full_addr = listener_addr.encapsulate(f"/p2p/{peer_id}")

                            # Test real libp2p connection
                            try:
                                peer_info = info_from_p2p_addr(full_addr)

                                # Add the peer info to swarm2's peerstore so it
                                # knows where to connect
                                swarm2.peerstore.add_addrs(
                                    peer_info.peer_id, [listener_addr], 10000
                                )

                                await swarm2.dial_peer(peer_info.peer_id)

                                # Verify connection was established
                                assert peer_info.peer_id in swarm2.connections, (
                                    f"Connection to {full_addr} should be established"
                                )
                                assert swarm2.get_peer_id() in swarm1.connections, (
                                    f"Connection from {full_addr} should be established"
                                )

                                # Clean up both sides before the next interface dial
                                # so accept/dial sockets are not left half-open (#1498).
                                local_id = swarm2.get_peer_id()
                                await swarm2.close_peer(peer_info.peer_id)
                                if local_id in swarm1.connections:
                                    await swarm1.close_peer(local_id)
                                await wait_all_tasks_blocked()
                                await trio.sleep(0.05)

                            except Exception as e:
                                pytest.fail(
                                    "Failed to establish libp2p connection to "
                                    f"{full_addr}: {e}"
                                )
                finally:
                    # Close while the service is still running (HostFactory pattern).
                    for peer_id in list(swarm2.connections):
                        await swarm2.close_peer(peer_id)
                    await wait_all_tasks_blocked()
                    await swarm2.close()
        finally:
            for peer_id in list(swarm1.connections):
                await swarm1.close_peer(peer_id)
            await wait_all_tasks_blocked()
            await swarm1.close()


@pytest.mark.trio
async def test_swarm_listener_resilience_on_upgrade_failure(security_protocol):
    """Test that the swarm listener continues to accept connections even when individual peer negotiations fail."""  # noqa: E501
    from unittest.mock import patch

    from libp2p.transport.exceptions import SecurityUpgradeFailure

    async with SwarmFactory.create_batch_and_listen(
        2, security_protocol=security_protocol
    ) as swarms:
        listener_swarm = swarms[0]
        client_swarm = swarms[1]

        # Get listener address
        listener_addr = tuple(
            addr
            for transport in listener_swarm.listeners.values()
            for addr in transport.get_addrs()
        )[0]

        # Add the listener's address to client's peerstore
        client_swarm.peerstore.add_addrs(
            listener_swarm.get_peer_id(), [listener_addr], 10000
        )

        # First, establish a successful connection to verify setup
        await client_swarm.dial_peer(listener_swarm.get_peer_id())
        assert listener_swarm.get_peer_id() in client_swarm.connections

        # Close the first connection
        await client_swarm.close_peer(listener_swarm.get_peer_id())
        await trio.sleep(0.1)

        # Now simulate a failure during upgrade by patching upgrade_security
        # We'll make one call fail, then let subsequent calls succeed
        original_upgrade_security = listener_swarm.upgrader.upgrade_security
        call_count = [0]

        async def failing_upgrade_security(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                # First call after patch fails
                raise SecurityUpgradeFailure("Simulated security upgrade failure")
            # Subsequent calls succeed
            return await original_upgrade_security(*args, **kwargs)

        with patch.object(
            listener_swarm.upgrader,
            "upgrade_security",
            side_effect=failing_upgrade_security,
        ):
            # This connection attempt should fail on the listener side
            # The client will see a connection error, but the listener should NOT crash
            try:
                await client_swarm.dial_peer(listener_swarm.get_peer_id())
            except Exception:
                # Connection failure expected - client can't complete the dial
                pass

            # Give time for any potential listener crash to occur
            await trio.sleep(0.2)

            # Verify listener is still active by checking it has listeners
            assert len(listener_swarm.listeners) > 0, (
                "Listener crashed after upgrade failure!"
            )

        # Now verify the listener can still accept new connections
        # (upgrade_security is no longer patched, so this should succeed)
        await trio.sleep(0.1)
        await client_swarm.dial_peer(listener_swarm.get_peer_id())

        # Verify connection was established successfully
        assert listener_swarm.get_peer_id() in client_swarm.connections
        assert client_swarm.get_peer_id() in listener_swarm.connections


@pytest.mark.trio
async def test_swarm_peer_id_validation(security_protocol):
    """Test that the swarm correctly validates peer IDs during connection."""
    async with SwarmFactory.create_batch_and_listen(
        2, security_protocol=security_protocol
    ) as swarms:
        # Get the correct address and peer ID of swarm[1]
        addrs = tuple(
            addr
            for transport in swarms[1].listeners.values()
            for addr in transport.get_addrs()
        )
        correct_peer_id = swarms[1].get_peer_id()

        # Create a fake peer ID (using swarm[0]'s ID which is definitely wrong)
        wrong_peer_id = swarms[0].get_peer_id()

        # Add the address with the WRONG peer ID to the peerstore
        swarms[0].peerstore.add_addrs(wrong_peer_id, addrs, 10000)

        # Attempt to dial with the wrong peer ID should fail with peer ID mismatch
        with pytest.raises(SwarmException):
            await swarms[0].dial_peer(wrong_peer_id)

        # Ensure no connection was established
        assert wrong_peer_id not in swarms[0].connections

        # Now test with the correct peer ID - this should succeed
        swarms[0].peerstore.add_addrs(correct_peer_id, addrs, 10000)
        connections = await swarms[0].dial_peer(correct_peer_id)
        assert len(connections) > 0, "Connection with correct peer ID should succeed"

        # Verify connections are established
        assert correct_peer_id in swarms[0].connections
        assert swarms[0].get_peer_id() in swarms[1].connections


@pytest.mark.trio
async def test_swarm_skips_unsupported_multiaddrs():
    """
    Unsupported UDP/QUIC and relay-only addresses must not be dialled through
    TCP. TransportManager filters them and dial_peer raises SwarmException.
    """
    swarm = new_swarm()
    peer_id = ID.from_pubkey(generate_new_ed25519_identity().public_key)
    relay_peer_id = ID.from_pubkey(generate_new_ed25519_identity().public_key)
    unsupported = [
        Multiaddr("/ip4/127.0.0.1/udp/9090"),
        Multiaddr("/ip4/127.0.0.1/udp/9090/quic"),
        Multiaddr(
            f"/dns4/relay.example/tcp/443/tls/ws/p2p/{relay_peer_id}"
            f"/p2p-circuit/webrtc/p2p/{peer_id}"
        ),
    ]
    swarm.peerstore.add_addrs(peer_id, unsupported, ttl=3600)

    with pytest.raises(SwarmException, match="No supported transport"):
        await swarm.dial_peer(peer_id)


@pytest.mark.parametrize("protocols", [["webrtc"], ["p2p-circuit"]])
@pytest.mark.trio
async def test_swarm_allows_relay_address_when_transport_is_registered(
    monkeypatch, protocols
):
    """A registered relay-capable transport makes a circuit address dialable."""
    swarm = new_swarm()
    peer_id = ID.from_pubkey(generate_new_ed25519_identity().public_key)
    relay_id = ID.from_pubkey(generate_new_ed25519_identity().public_key)
    relay_addr = Multiaddr(
        f"/dns4/relay.example/tcp/443/tls/ws/p2p/{relay_id}"
        f"/p2p-circuit/webrtc/p2p/{peer_id}"
    )
    swarm.peerstore.add_addrs(peer_id, [relay_addr], ttl=3600)

    swarm.transport_manager.add_transport(_FakeRelayTransport(protocols))
    attempted = []

    async def dial_with_retry(addr, target_peer_id, source=None):
        attempted.append(addr)
        return object()

    monkeypatch.setattr(swarm, "_dial_with_retry", dial_with_retry)

    try:
        connections = await swarm.dial_peer(peer_id)
        assert len(connections) == 1
        assert attempted == [relay_addr]
    finally:
        await swarm.close()


@pytest.mark.trio
async def test_swarm_keeps_relay_addresses_behind_direct_addresses(monkeypatch):
    """The inner WebRTC protocol must not make a relayed address look direct."""
    swarm = new_swarm()
    peer_id = ID.from_pubkey(generate_new_ed25519_identity().public_key)
    relay_id = ID.from_pubkey(generate_new_ed25519_identity().public_key)
    relay_addr = Multiaddr(
        f"/dns4/relay.example/tcp/443/tls/ws/p2p/{relay_id}"
        f"/p2p-circuit/webrtc/p2p/{peer_id}"
    )
    direct_addr = Multiaddr(f"/ip4/8.8.8.8/tcp/4001/p2p/{peer_id}")
    # Deliberately put the relay first: priority sorting must still put direct
    # addresses ahead of a circuit address whose protocols include ``webrtc``.
    swarm.peerstore.add_addrs(peer_id, [relay_addr, direct_addr], ttl=3600)

    swarm.transport_manager.add_transport(_FakeRelayTransport(["webrtc"]))
    attempted = []

    async def dial_with_retry(addr, target_peer_id, source=None):
        attempted.append(addr)
        return object()

    monkeypatch.setattr(swarm, "_dial_with_retry", dial_with_retry)

    try:
        connections = await swarm.dial_peer(peer_id)
        assert len(connections) == 1
        assert attempted == [direct_addr]
    finally:
        await swarm.close()


@pytest.mark.trio
async def test_swarm_filters_unsupported_and_dials_tcp():
    """
    Mixed peerstore: unsupported addrs are skipped; a reachable TCP addr is used.
    """
    async with SwarmFactory.create_batch_and_listen(2) as swarms:
        dialer, listener = swarms[0], swarms[1]
        peer_id = listener.get_peer_id()
        tcp_addrs = tuple(
            addr
            for transport in listener.listeners.values()
            for addr in transport.get_addrs()
        )
        assert tcp_addrs

        mixed = [
            Multiaddr("/ip4/127.0.0.1/udp/9090"),
            Multiaddr("/ip4/127.0.0.1/udp/9090/quic-v1"),
            *tcp_addrs,
        ]
        dialer.peerstore.add_addrs(peer_id, mixed, ttl=3600)

        connections = await dialer.dial_peer(peer_id)
        assert len(connections) > 0
        assert peer_id in dialer.connections


def _server_conn_config() -> ConnectionConfig:
    # Small inbound cap so the test can exhaust it quickly:
    # cap = max_connections - min_connections = 3
    return ConnectionConfig(
        max_connections=4,
        min_connections=1,
        low_watermark=1,
        high_watermark=4,
        max_connections_per_peer=8,
        auto_connect_interval=3600.0,
    )


async def _disconnect_from_server(server_swarm, client_swarm) -> None:
    """Close every connection between client and server from the client side."""
    server_peer_id = server_swarm.get_peer_id()
    conns = list(client_swarm.connections.get(server_peer_id, []))
    for conn in conns:
        await conn.close()


@pytest.mark.trio
@pytest.mark.parametrize("num_clients", [3])
async def test_inbound_slots_released_after_connection_close(num_clients):
    """Sequential connect/disconnect churn must not exhaust inbound slots."""
    server_swarm = cast(Swarm, new_swarm(connection_config=_server_conn_config()))
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(background_trio_service(server_swarm))
        await server_swarm.listen(Multiaddr("/ip4/127.0.0.1/tcp/0"))

        limiter = server_swarm._inbound_limiter
        cap = int(limiter.total_tokens)
        assert cap == 3

        clients = []
        for _ in range(num_clients):
            client = cast(Swarm, new_swarm())
            await stack.enter_async_context(background_trio_service(client))
            await client.listen(Multiaddr("/ip4/127.0.0.1/tcp/0"))
            clients.append(client)

        if True:
            for round_num in range(3):
                for client in clients:
                    await connect_swarm(client, server_swarm)

                live = len(
                    [
                        c
                        for peer_conns in server_swarm.connections.values()
                        for c in peer_conns
                    ]
                )
                assert live == num_clients

                await wait_all_tasks_blocked()

                borrowed_with_live_conns = int(limiter.borrowed_tokens)
                assert borrowed_with_live_conns == num_clients, (
                    f"round {round_num}: expected {num_clients} slots held "
                    f"for {num_clients} live connections, got "
                    f"{borrowed_with_live_conns}"
                )

                for client in clients:
                    await _disconnect_from_server(server_swarm, client)

                await wait_all_tasks_blocked()
                await trio.sleep(0.05)
                await wait_all_tasks_blocked()

                borrowed_after_close = int(limiter.borrowed_tokens)
                assert borrowed_after_close == 0, (
                    f"round {round_num}: inbound slots leaked! "
                    f"{borrowed_after_close}/{cap} slots still held after all "
                    "connections closed"
                )
                assert int(limiter.available_tokens) == cap


@pytest.mark.trio
async def test_new_inbound_accepted_after_previous_peers_disconnect():
    """
    A fresh peer must be able to connect after others churned through.

    With the leak, cumulative inbound connections (even long-since closed)
    permanently consumed slots; once ``cap`` was reached every subsequent
    inbound connection was rejected post-handshake.
    """
    server_swarm = cast(Swarm, new_swarm(connection_config=_server_conn_config()))
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(background_trio_service(server_swarm))
        await server_swarm.listen(Multiaddr("/ip4/127.0.0.1/tcp/0"))

        limiter = server_swarm._inbound_limiter

        churn_client = cast(Swarm, new_swarm())
        await stack.enter_async_context(background_trio_service(churn_client))
        await churn_client.listen(Multiaddr("/ip4/127.0.0.1/tcp/0"))

        final_client = cast(Swarm, new_swarm())
        await stack.enter_async_context(background_trio_service(final_client))
        await final_client.listen(Multiaddr("/ip4/127.0.0.1/tcp/0"))

        if True:
            # Burn through more connect/disconnect cycles than the cap (3).
            for i in range(6):
                await connect_swarm(churn_client, server_swarm)
                assert len(server_swarm.connections) > 0
                await _disconnect_from_server(server_swarm, churn_client)
                await wait_all_tasks_blocked()
                await trio.sleep(0.02)
                await wait_all_tasks_blocked()
                assert int(limiter.borrowed_tokens) == 0, (
                    f"cycle {i}: slots leaked ({limiter.borrowed_tokens} held)"
                )

            # The cap has been exceeded cumulatively (6 > 3).  A brand-new
            # peer must still be able to connect.
            await connect_swarm(final_client, server_swarm)
            assert server_swarm.get_peer_id() in final_client.connections, (
                "fresh peer rejected after prior peers churned — slots leaked"
            )
