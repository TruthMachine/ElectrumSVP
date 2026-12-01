import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from bitcoinx import Bitcoin, double_sha256, hash_to_hex_str
import pytest

from electrumsv import network
from electrumsv.network import DisconnectSessionError, Network, SVSession


@pytest.fixture
def session(monkeypatch):
    # Use fixed mainnet headers and BitcoinX's actual proof-of-work checks.
    with Path(network.PRELOADED_HEADERS).open('rb') as reader:
        raw = [reader.read(80) for _ in range(5)]
    headers = network.PersistentHeaders(Bitcoin)
    chain = headers.longest_chain()
    monkeypatch.setattr(network, 'app_state', SimpleNamespace(headers=headers,
        async_=SimpleNamespace(event=asyncio.Event)))
    monkeypatch.setattr(network, 'Net', SimpleNamespace(
        CHECKPOINT={'height': 0, 'raw_header': raw[0]}))
    peer = object.__new__(SVSession)
    peer.logger = Mock()
    peer._header_backfill_lock = asyncio.Lock()
    peer.chain = chain
    peer.tip = chain.tip()
    peer.advertised_tip = network.deserialized_header(raw[4], 4)
    peer._handlers = {}
    peer._network = Mock()
    peer._network.main_session.return_value = peer

    async def reply(method, args):
        start, count, _ = args
        assert method == 'blockchain.block.headers'
        blocks = raw[start:start + count]
        return {'count': len(blocks), 'hex': b''.join(blocks).hex()}

    peer.send_request = AsyncMock(side_effect=reply)
    return peer, raw


def test_backfill_connects_missing_ancestors_once(session):
    peer, raw = session

    async def read():
        # Both callers see connected data. Duplicate requests do not duplicate downloads.
        return await asyncio.gather(peer.headers_at_heights([3, 1, 3]),
            peer.headers_at_heights([0, 2]))

    first, second = asyncio.run(read())
    assert {h: x.raw for h, x in first.items()} == {1: raw[1], 3: raw[3]}
    assert {h: x.raw for h, x in second.items()} == {0: raw[0], 2: raw[2]}
    peer.send_request.assert_awaited_once_with('blockchain.block.headers', (1, 3, 0))
    peer._network.trigger_callback.assert_called_once_with('updated')


def test_large_gap_returns_only_connected_headers(session):
    peer, raw = session
    peer.advertised_tip = network.deserialized_header(raw[4], 10000)
    result = asyncio.run(peer.headers_at_heights([2, 2_000_000]))
    peer.send_request.assert_awaited_once_with('blockchain.block.headers', (1, 2016, 0))
    assert {h: x.raw for h, x in result.items()} == {2: raw[2]}
    assert peer.chain.height == 4


@pytest.mark.parametrize('bad_reply', ['disconnected', 'pow', 'count', 'size', 'checkpoint', 'tip'])
def test_unusable_headers_are_not_admitted(session, monkeypatch, bad_reply):
    peer, raw = session
    data = {'count': 2, 'hex': (raw[1] + raw[2]).hex()}
    if bad_reply == 'disconnected':
        data['hex'] = (raw[1] + raw[3]).hex()
    elif bad_reply == 'pow':
        data['count'] = 1
        data['hex'] = (raw[1][:-4] + bytes(4)).hex()
    elif bad_reply == 'count':
        data['count'] = 3
    elif bad_reply == 'size':
        data['hex'] += '00'
    elif bad_reply == 'checkpoint':
        monkeypatch.setattr(network.Net, 'CHECKPOINT', {'height': 1, 'raw_header': raw[2]})
    else:
        peer.advertised_tip = network.deserialized_header(raw[3], 2)
    peer.send_request = AsyncMock(return_value=data)
    with pytest.raises(DisconnectSessionError):
        asyncio.run(peer.headers_at_heights([2]))
    assert peer.chain.height == 0
    peer._network.trigger_callback.assert_not_called()


def test_precheckpoint_backfill_verifies_tail_proof(session, monkeypatch):
    peer, raw = session
    # Height 1's leaf is the right child under its sibling hash at height 0.
    left, right = double_sha256(raw[0]), double_sha256(raw[1])
    root = hash_to_hex_str(double_sha256(left + right))
    monkeypatch.setattr(network, 'Net', SimpleNamespace(
        CHECKPOINT={'height': 2, 'raw_header': raw[2]}, VERIFICATION_BLOCK_MERKLE_ROOT=root))
    response = {'count': 1, 'hex': raw[1].hex(), 'root': root, 'branch': ['00' * 32]}
    peer.send_request = AsyncMock(return_value=response)
    with pytest.raises(DisconnectSessionError):
        asyncio.run(peer.headers_at_heights([2]))
    assert peer.chain.height == 0
    response['branch'] = [hash_to_hex_str(left)]
    result = asyncio.run(peer.headers_at_heights([1]))
    peer.send_request.assert_awaited_with('blockchain.block.headers', (1, 1, 2))
    assert result[1].raw == raw[1]


@pytest.mark.parametrize('change', ['session', 'chain', 'tip', 'announcement'])
def test_header_reply_after_selection_change_is_discarded(session, change):
    peer, raw = session
    original_chain = peer.chain

    async def reply(method, args):
        if change == 'session':
            peer._network.main_session.return_value = object()
        elif change == 'chain':
            peer.chain = None
        elif change == 'tip':
            peer.tip = network.deserialized_header(raw[1], 1)
        else:
            peer.advertised_tip = network.deserialized_header(raw[3], 3)
        return {'count': 1, 'hex': raw[1].hex()}

    peer.send_request = reply
    assert not asyncio.run(peer.headers_at_heights([1]))
    assert original_chain.height == 0


def test_missing_headers_do_not_discard_other_transaction_proofs(session, monkeypatch):
    peer, raw = session
    peer.chain = network.app_state.headers.connect(raw[1])
    peer.send_request = AsyncMock(return_value={'count': 0})
    peer.request_proof = AsyncMock(return_value={'pos': 0, 'merkle': []})
    selected_header = peer.chain.header_at_height(1)
    tx_hash = selected_header.merkle_root
    wallet = Mock()
    monitor = SimpleNamespace(_main_session=AsyncMock(return_value=peer), chain=lambda: peer.chain)
    backoff = AsyncMock()
    monkeypatch.setattr(network, 'sleep', backoff)
    asyncio.run(Network._request_proofs(monitor, wallet, {tx_hash: 1, bytes(32): 2}))
    peer.request_proof.assert_awaited_once_with(hash_to_hex_str(tx_hash), 1)
    wallet.add_transaction_proof.assert_called_once_with(tx_hash, 1, selected_header.timestamp,
        0, 0, [])
    backoff.assert_awaited_once()


@pytest.mark.parametrize('available', [True, False])
def test_proof_batch_retries_without_spinning(session, monkeypatch, available):
    peer, raw = session
    peer.chain = network.app_state.headers.connect(raw[1])
    tx_hash = peer.chain.header_at_height(1).merkle_root
    if available:
        peer.request_proof = AsyncMock(return_value={'pos': 0, 'merkle': []})
    else:
        peer.request_proof = AsyncMock(side_effect=network.RPCError(1, 'proof unavailable'))
    wallet = Mock()
    monitor = SimpleNamespace(_main_session=AsyncMock(return_value=peer), chain=lambda: peer.chain)
    backoff = AsyncMock()
    monkeypatch.setattr(network, 'sleep', backoff)
    asyncio.run(Network._request_proofs(monitor, wallet, {tx_hash: 1}))
    assert wallet.add_transaction_proof.called == available
    assert backoff.await_count == (0 if available else 1)


def test_advertised_tip_drives_history_backfill_after_incomplete_sync(session):
    peer, raw = session
    peer.advertised_tip = None
    served = [{'height': 3, 'hex': raw[3].hex()}, {'count': 0},
        {'count': 3, 'hex': b''.join(raw[1:4]).hex()}]
    peer.send_request = AsyncMock(side_effect=served)
    monitor = SimpleNamespace(main_session=lambda: peer, trigger_callback=Mock())

    async def recover():
        await peer._subscribe_headers()
        assert peer.tip.height == peer.chain.height == 0
        reported = Network.get_server_height(monitor)
        assert reported == 3
        # HistoryList requests backfill for heights missing locally up to the server height.
        await Network._backfill_headers_at_heights(monitor, [reported])
        assert peer.chain.header_at_height(reported).raw == peer.tip.raw == raw[3]
        peer.send_request.side_effect = None
        # Subsequent notifications must update the same server-reported height.
        notify = peer._handlers[network.HEADERS_SUBSCRIBE]
        await notify({'height': 4, 'hex': raw[4].hex()})
        assert Network.get_server_height(monitor) == peer.tip.height == peer.chain.height == 4

    asyncio.run(recover())
    monitor.trigger_callback.assert_called_once_with('on_header_backfill')


@pytest.mark.parametrize('notice', ['occupied', 'wrong_height'])
def test_subscription_does_not_persist_unrelated_header(session, notice):
    peer, raw = session
    chain = network.app_state.headers.connect(raw[1])
    if notice == 'occupied':
        # Mainnet block 2 is valid, but the peer claims it occupies block 1's height.
        announcement = {'height': 1, 'hex': raw[2].hex()}
    else:
        announcement = {'height': 4, 'hex': raw[1].hex()}
    peer.send_request = AsyncMock(return_value=announcement)
    with pytest.raises(DisconnectSessionError):
        asyncio.run(peer._subscribe_headers())
    peer.send_request.assert_awaited_once_with(network.HEADERS_SUBSCRIBE)
    assert chain.height == 1 and chain.tip().raw == raw[1]
    assert len(network.app_state.headers.headers) == 2
