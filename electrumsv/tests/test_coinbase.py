"""Mining rewards: output indices, maturity and previous-transaction encoding."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from bitcoinx import PrivateKey, Script
import pytest

from electrumsv.bitcoin import is_coinbase_mature
from electrumsv.chain_support import ChainTip, CoinbaseStatus
from electrumsv.constants import ScriptType, TransactionOutputFlag, TxFlags
from electrumsv.transaction import Transaction, XTxInput, XTxOutput
from electrumsv.wallet import AbstractAccount, Wallet
from electrumsv.wallet_database import (DatabaseContext, SynchronousWriter, TransactionCache,
    TransactionTable, TxData, TxProof)
from electrumsv.wallet_database.migration import create_database, update_database


@pytest.mark.parametrize('height,tip,mature', [
    (500, 598, False), (500, 599, True), (500, 600, True),
    (0, 1000, False), (-1, 1000, False), (None, 1000, False), (1001, 1000, False)])
def test_reward_balance_and_coin_selection_agree(height, tip, mature):
    reward = SimpleNamespace(tx_hash=b'c' * 32, value=1000, is_coinbase=True)
    status = CoinbaseStatus.MATURE if mature else CoinbaseStatus.IMMATURE
    if height is None or not 0 < height <= tip:
        status = CoinbaseStatus.UNVERIFIED
    account = SimpleNamespace(_utxos_lock=threading.RLock(), _utxos={0: reward},
        _wallet=SimpleNamespace(get_local_height=lambda: tip, get_coinbase_status=lambda _: status),
        get_transaction_metadata=lambda _: TxData(height=height))
    assert is_coinbase_mature(height, tip) == mature
    assert bool(AbstractAccount.get_utxos(account, mature=True)) == mature
    expected = (1000, 0, 0) if mature else (0, 0, 1000)
    if status == CoinbaseStatus.UNVERIFIED:
        expected = (0, 0, 0)
    assert AbstractAccount.get_balance(account) == expected


def coinbase_transaction():
    key = PrivateKey.from_int(1).public_key
    # Output 0 is data; the wallet's reward is output 2, not the block position (0).
    return Transaction(2, [XTxInput(bytes(32), 0xffffffff,
        Script(bytes.fromhex('0350c300')), 0xffffffff)], [
        XTxOutput(0, Script(bytes.fromhex('6a'))),
        XTxOutput(100, PrivateKey.from_int(2).public_key.P2PKH_script()),
        XTxOutput(900, key.P2PKH_script())], 0)


def test_coinbase_reward_index_and_flag_survive_wallet_indexing():
    tx = coinbase_transaction()
    assert tx.is_coinbase()
    account = Mock()
    account._sync_state.get_transaction_key_ids.return_value = [7]
    account._sync_state.get_key_history.return_value = []
    account.get_keyinstance.return_value = SimpleNamespace(keyinstance_id=7)
    account._get_cached_script.return_value = (tx.outputs[2].script_pubkey,
        bytes(tx.outputs[2].script_pubkey), None)
    account.get_utxo.return_value = None
    account.get_stxo.return_value = None
    account._keyinstances = {7: account.get_keyinstance.return_value}
    assert AbstractAccount._process_key_usage(account, tx.hash(), tx, [(2, tx.outputs[2])])
    args = account.create_transaction_output.call_args.args
    assert args[1] == 2
    assert args[2] == 900
    assert args[3] & TransactionOutputFlag.IS_COINBASE


@pytest.fixture
def reward_cache(tmp_path):
    context = DatabaseContext(str(tmp_path / 'rewards.sqlite'))
    connection = context.acquire_connection()
    create_database(connection)
    update_database(connection)
    store = TransactionTable(context)
    cache = TransactionCache(store)
    tx = coinbase_transaction()
    with SynchronousWriter() as writer:
        cache.add([(tx.hash(), TxData(height=500, position=0), tx,
            TxFlags.StateSettled, None)], completion_callback=writer.get_callback())
        assert writer.succeeded()
    with SynchronousWriter() as writer:
        cache.update_proof(tx.hash(), TxProof(0, [b'p' * 32]), writer.get_callback())
        assert writer.succeeded()
    yield cache, store, tx
    store.close()
    context.release_connection(connection)
    context.close()


def wallet_on_chain(cache, tip=599, *, roots=None, tip_hash=b't' * 32):
    from electrumsv.network import _root_from_proof
    if roots is None:
        roots = {}
        for tx_hash, metadata in cache.get_metadatas():
            proof = cache.get_proof(tx_hash)
            if proof is not None:
                roots[metadata.height] = _root_from_proof(tx_hash, proof.branch, proof.position)
    chain = SimpleNamespace(height=tip, header_at_height=lambda height: SimpleNamespace(
        height=height, hash=tip_hash if height == tip else bytes([height % 256]) * 32,
        timestamp=123, merkle_root=roots.get(height, bytes(32))))
    view = ChainTip(chain, tip, tip_hash)
    wallet = SimpleNamespace(_transaction_cache=cache, get_local_height=lambda: tip,
        get_chain_tip=lambda: view)
    wallet.get_coinbase_status = lambda tx_hash, tip=None: Wallet.get_coinbase_status(wallet, tx_hash, tip)
    wallet.is_transaction_chain_valid = lambda tx_hash, **kw: Wallet.is_transaction_chain_valid(
        wallet, tx_hash, **kw)
    return wallet


def eligible(cache, tx_hash, tip=599, **kwargs):
    return wallet_on_chain(cache, tip).is_transaction_chain_valid(tx_hash, **kwargs)


def flush(store):
    with SynchronousWriter() as writer:
        store._db_context.queue_write(lambda db: None, writer.get_callback())
        assert writer.succeeded()


@pytest.mark.parametrize('cause', ['reorg', 'history_removed', 'height_changed'])
def test_reward_proof_revoked_persistently_and_reconfirmation_needs_new_proof(reward_cache, cause):
    cache, store, tx = reward_cache
    tx_hash = tx.hash()
    assert eligible(cache, tx_hash)
    assert not eligible(cache, tx_hash, tip=598)
    assert cache.get_proof(tx_hash) is not None
    with SynchronousWriter() as writer:
        callback = writer.get_callback()
        if cause == 'reorg':
            count, hashes = cache.apply_reorg(499, callback)
            assert (count, hashes) == (1, [tx_hash])
        elif cause == 'history_removed':
            assert cache.invalidate_coinbase(tx_hash, callback)
        else:
            cache.update([(tx_hash, TxData(height=501), None, TxFlags.HasHeight)], callback)
        assert writer.succeeded()
    assert not eligible(cache, tx_hash, tip=1000)
    assert cache.get_proof(tx_hash) is None
    reloaded = TransactionCache(store)
    assert reloaded.get_proof(tx_hash) is None
    assert reloaded.get_transaction(tx_hash).is_coinbase()
    assert not reloaded.settle_verified(tx_hash, 500, 0, TxProof(0, []))
    # A new reported height alone must not restore the old verified state.
    with SynchronousWriter() as writer:
        reloaded.update([(tx_hash, TxData(height=501), None, TxFlags.HasHeight)],
            writer.get_callback())
        # A no-op update has no writer callback.
        if cause != 'height_changed':
            assert writer.succeeded()
    assert not eligible(reloaded, tx_hash, tip=1000)
    assert reloaded.settle_verified(tx_hash, 501, 0, TxProof(0, [b'n' * 32]))
    flush(store)
    final = TransactionCache(store)
    assert eligible(final, tx_hash, tip=600)
    assert not eligible(final, tx_hash, tip=599)
    assert final.get_proof(tx_hash).branch == [b'n' * 32]


def test_orphan_descendant_outputs_are_not_spendable(reward_cache):
    cache, store, reward = reward_cache
    child = Transaction(2, [XTxInput(reward.hash(), 2, Script(), 0xffffffff)],
        [XTxOutput(800, reward.outputs[2].script_pubkey)], 0)
    with SynchronousWriter() as writer:
        cache.add([(child.hash(), TxData(height=0), child, TxFlags.StateCleared, None)],
            writer.get_callback())
        assert writer.succeeded()
    assert eligible(cache, child.hash())
    with SynchronousWriter() as writer:
        assert cache.invalidate_coinbase(reward.hash(), writer.get_callback())
        assert writer.succeeded()
    assert not eligible(cache, child.hash())
    assert not eligible(cache, child.hash(), for_spending=False)
    assert cache.get_transaction(child.hash()) is not None
    assert not cache.invalidate_coinbase(child.hash())


def test_invalid_coin_selection_is_rejected_before_fee_estimation():
    account = SimpleNamespace(_wallet=SimpleNamespace(is_transaction_chain_valid=lambda _: False))
    with pytest.raises(ValueError, match='mining reward'):
        AbstractAccount.make_unsigned_transaction(account, [SimpleNamespace(tx_hash=b'x' * 32)],
            [], Mock())


@pytest.mark.parametrize('same_block', [False, True])
def test_merkle_reply_from_superseded_block_is_not_admitted(same_block):
    import asyncio
    from electrumsv.network import Network
    tx_hash = b't' * 32
    old_header = SimpleNamespace(merkle_root=tx_hash, hash=b'o' * 32, timestamp=1)
    current_header = old_header if same_block else SimpleNamespace(hash=b'n' * 32)
    async def request_proof(tx_id, height):
        return {'merkle': [], 'pos': 0}
    async def headers_at_heights(heights):
        return {500: old_header}
    session = SimpleNamespace(logger=Mock(), request_proof=request_proof,
        headers_at_heights=headers_at_heights)
    async def main_session():
        return session
    network = SimpleNamespace(_main_session=main_session,
        chain=lambda: SimpleNamespace(header_at_height=lambda height: current_header))
    wallet = Mock()
    assert not asyncio.run(Network._request_proofs(network, wallet, {tx_hash: 500}))
    assert wallet.add_transaction_proof.called == same_block


def test_history_shows_invalidated_reward_as_unverified_not_normal_mempool(reward_cache):
    from electrumsv.gui.qt.history_list import get_tx_status, TxStatus
    cache, store, reward = reward_cache
    with SynchronousWriter() as writer:
        cache.invalidate_coinbase(reward.hash(), writer.get_callback())
        assert writer.succeeded()
    account = SimpleNamespace(have_transaction_data=lambda tx_hash: True,
        get_transaction_metadata=cache.get_metadata, get_transaction=cache.get_transaction)
    assert get_tx_status(account, reward.hash(), 0, 0, False) == TxStatus.REWARD_UNVERIFIED


@pytest.mark.parametrize('another_key_reports_reward', [False, True])
def test_reward_removed_from_all_subscriptions_is_invalidated(reward_cache, monkeypatch,
        another_key_reports_reward):
    import asyncio
    from bitcoinx import hash_to_hex_str
    from electrumsv.wallet import SyncState
    from electrumsv.app_state import app_state
    cache, store, reward = reward_cache
    sync = SyncState()
    tx_id = hash_to_hex_str(reward.hash())
    sync.set_key_history(7, [(tx_id, 500)])
    if another_key_reports_reward:
        sync.set_key_history(8, [(tx_id, 500)])
    account = SimpleNamespace(_stopped=False, lock=threading.RLock(), _logger=Mock(),
        _sync_state=sync, _keyinstances={7: SimpleNamespace(script_type=ScriptType.P2PKH)},
        synchronize=Mock())
    account._wallet = SimpleNamespace(_transaction_cache=cache, get_accounts=lambda: [account],
        txs_changed_event=Mock(), trigger_callback=Mock())
    # Completion is deliberately deferred; this test only exercises history admission/invalidation.
    monkeypatch.setattr('electrumsv.wallet.app_state', SimpleNamespace(
        app=SimpleNamespace(run_in_thread=lambda function: None)))
    asyncio.run(AbstractAccount.set_key_history(account, 7, ScriptType.P2PKH, [], {}))
    flush(store)
    assert bool(cache.get_flags(reward.hash()) & TxFlags.StateSettled) == another_key_reports_reward


@pytest.mark.parametrize('reward_parent,tip,selectable', [
    (False, 598, True), (True, 599, True), (True, 598, False)])
def test_zero_confirmation_selection_preserved_except_invalid_reward_ancestry(
        reward_cache, reward_parent, tip, selectable):
    cache, store, reward = reward_cache
    parent_hash = reward.hash() if reward_parent else b'e' * 32
    tx = Transaction(2, [XTxInput(parent_hash, 2, Script(), 0xffffffff)],
        [XTxOutput(800, reward.outputs[2].script_pubkey)], 0)
    with SynchronousWriter() as writer:
        cache.add([(tx.hash(), TxData(height=0), tx, TxFlags.StateCleared, None)],
            writer.get_callback())
        assert writer.succeeded()
    wallet = SimpleNamespace(_transaction_cache=cache, get_local_height=lambda: tip,
        is_transaction_chain_valid=lambda tx_hash: eligible(cache, tx_hash, tip))
    utxo = SimpleNamespace(tx_hash=tx.hash(), value=800, is_coinbase=False)
    account = SimpleNamespace(_utxos_lock=threading.RLock(), _utxos={0: utxo}, _wallet=wallet,
        get_transaction_metadata=cache.get_metadata)
    assert bool(AbstractAccount.get_utxos(account, mature=True)) == selectable
    assert AbstractAccount.get_utxos(account, mature=True, confirmed_only=True) == []
    assert AbstractAccount.get_balance(account) == ((0, 800, 0) if selectable else (0, 0, 0))


@pytest.mark.parametrize('fork_tip', [599, 650])
def test_selected_fork_blocks_old_reward_before_async_reorg_cleanup(reward_cache, fork_tip):
    cache, store, reward = reward_cache
    tx_hash = reward.hash()
    original = wallet_on_chain(cache, 599)
    assert original.get_coinbase_status(tx_hash) == CoinbaseStatus.MATURE
    # Same or greater height, but this branch does not contain the reward's proof.
    fork = wallet_on_chain(cache, fork_tip, roots={500: b'f' * 32}, tip_hash=b'n' * 32)
    assert cache.get_flags(tx_hash) & TxFlags.StateSettled  # Cleanup has not run yet.
    assert fork.get_coinbase_status(tx_hash) == CoinbaseStatus.UNVERIFIED
    assert not fork.is_transaction_chain_valid(tx_hash)
    utxo = SimpleNamespace(tx_hash=tx_hash, value=900, is_coinbase=True)
    account = SimpleNamespace(_utxos_lock=threading.RLock(), _utxos={0: utxo}, _wallet=fork,
        get_transaction_metadata=cache.get_metadata)
    assert AbstractAccount.get_utxos(account, mature=True) == []
    assert AbstractAccount.get_balance(account) == (0, 0, 0)
    assert Wallet.get_tx_height(fork, tx_hash) == (500, 0, False)
    # Switching back to the proven branch restores eligibility without editing the record.
    assert original.get_coinbase_status(tx_hash) == CoinbaseStatus.MATURE


def test_shorter_selected_tip_makes_reward_immature_again(reward_cache):
    cache, store, reward = reward_cache
    assert wallet_on_chain(cache, 599).get_coinbase_status(reward.hash()) == CoinbaseStatus.MATURE
    assert wallet_on_chain(cache, 598).get_coinbase_status(reward.hash()) == CoinbaseStatus.IMMATURE


def test_formerly_confirmed_descendant_cannot_bypass_fork_membership(reward_cache):
    cache, store, reward = reward_cache
    child = Transaction(2, [XTxInput(reward.hash(), 2, Script(), 0xffffffff)],
        [XTxOutput(800, reward.outputs[2].script_pubkey)], 0)
    with SynchronousWriter() as writer:
        cache.add([(child.hash(), TxData(height=600, position=1), child, TxFlags.StateSettled, None)],
            writer.get_callback())
        assert writer.succeeded()
    with SynchronousWriter() as writer:
        cache.update_proof(child.hash(), TxProof(1, [b'q' * 32]), writer.get_callback())
        assert writer.succeeded()
    assert wallet_on_chain(cache, 699).is_transaction_chain_valid(child.hash())
    fork = wallet_on_chain(cache, 699, roots={}, tip_hash=b'n' * 32)
    assert not fork.is_transaction_chain_valid(child.hash())


@pytest.mark.parametrize('legacy_byte_order', [False, True])
def test_offline_tip_resolves_by_hash_not_only_stored_height(monkeypatch, legacy_byte_order):
    block_hash = bytes(range(32))
    chain = SimpleNamespace()
    headers = Mock()
    headers.lookup.side_effect = lambda value: (chain, 599) if value == block_hash else (None, -1)
    monkeypatch.setattr('electrumsv.wallet.app_state', SimpleNamespace(headers=headers))
    wallet = SimpleNamespace(_network=None, _last_load_height=599,
        _last_load_hash=block_hash[::-1] if legacy_byte_order else block_hash)
    tip = Wallet.get_chain_tip(wallet)
    assert (tip.height, tip.block_hash) == (599, block_hash)
    wallet._last_load_height = 600
    assert Wallet.get_chain_tip(wallet) is None
    headers.longest_chain.assert_not_called()


def test_stopping_wallet_persists_actual_tip_method_and_hash_order():
    from bitcoinx import hash_to_hex_str
    header = SimpleNamespace(height=599, hash=bytes(range(32)))
    network = Mock()
    network.chain.return_value = SimpleNamespace(tip=lambda: header)
    wallet = SimpleNamespace(_stopped=False, _network=network, _storage=Mock(),
        _last_load_height=0, _last_load_hash=None, get_accounts=lambda: [], _transaction_table=None)
    Wallet.stop(wallet)
    wallet._storage.put.assert_any_call('stored_height', 599)
    wallet._storage.put.assert_any_call('last_tip_hash', hash_to_hex_str(header.hash))


def test_fork_after_reward_keeps_common_ancestor_reward_mature(reward_cache):
    from electrumsv.network import _root_from_proof
    cache, store, reward = reward_cache
    proof = cache.get_proof(reward.hash())
    root = _root_from_proof(reward.hash(), proof.branch, proof.position)
    fork = wallet_on_chain(cache, 599, roots={500: root}, tip_hash=b'n' * 32)
    assert fork.get_coinbase_status(reward.hash()) == CoinbaseStatus.MATURE


def test_online_selection_uses_network_chain_not_global_longest(monkeypatch):
    header = SimpleNamespace(height=599, hash=b's' * 32)
    selected = SimpleNamespace(height=599, header_at_height=lambda height: header)
    network = SimpleNamespace(chain=lambda: selected)
    headers = Mock()
    monkeypatch.setattr('electrumsv.wallet.app_state', SimpleNamespace(headers=headers))
    tip = Wallet.get_chain_tip(SimpleNamespace(_network=network))
    assert (tip.chain, tip.height, tip.block_hash) == (selected, 599, b's' * 32)
    headers.longest_chain.assert_not_called()


def test_reopened_wallet_requests_replacement_for_same_height_reward(reward_cache):
    import asyncio
    from unittest.mock import AsyncMock
    from electrumsv.network import Network, _root_from_proof

    _, store, reward = reward_cache
    tx_hash = reward.hash()
    new_proof = TxProof(0, [b'n' * 32])
    root = _root_from_proof(tx_hash, new_proof.branch, new_proof.position)
    cache = TransactionCache(store)
    wallet = wallet_on_chain(cache, roots={500: root})
    assert wallet.get_coinbase_status(tx_hash) == CoinbaseStatus.UNVERIFIED
    chain = wallet.get_chain_tip().chain
    session = SimpleNamespace(chain=chain, logger=Mock(),
        headers_at_heights=AsyncMock(return_value={500: chain.header_at_height(500)}),
        request_proof=AsyncMock(return_value={'pos': 0, 'merkle': [new_proof.branch[0].hex()]}))
    network = SimpleNamespace(main_session=lambda: session,
        _main_session=AsyncMock(return_value=session), chain=lambda: chain)
    network._request_proofs = lambda w, candidates: Network._request_proofs(network, w, candidates)
    wallet.get_transaction_cache = lambda: cache
    wallet.missing_transactions = lambda: []
    wallet.unverified_transactions = lambda *args: Wallet.unverified_transactions(wallet, *args)
    wallet.get_accounts = lambda: []
    wallet._logger = Mock()
    wallet._stopped = False
    wallet._accounts = {}
    wallet.get_tx_height = lambda tx_hash: Wallet.get_tx_height(wallet, tx_hash)
    wallet.trigger_callback = Mock()
    wallet.add_transaction_proof = lambda *args: Wallet.add_transaction_proof(wallet, *args)
    # Stop the real monitor once it has drained its work and is waiting for new history.
    wallet.txs_changed_event = SimpleNamespace(wait=AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Network._monitor_txs(network, wallet))
    session.request_proof.assert_awaited_once()
    assert session.request_proof.await_args.args[1] == 500
    assert wallet.get_coinbase_status(tx_hash) == CoinbaseStatus.MATURE
    assert wallet.trigger_callback.call_args.args == ('verified', tx_hash, 500, 100, 123)
    flush(store)
    reopened = TransactionCache(store)
    assert reopened.get_proof(tx_hash) == new_proof
    assert wallet_on_chain(reopened, roots={500: root}).get_coinbase_status(tx_hash) == CoinbaseStatus.MATURE


@pytest.mark.parametrize('cause', ['missing_header', 'short_tip', 'changed_tip'])
def test_reward_proof_recheck_defers_until_selected_header_available(reward_cache, cause):
    from bitcoinx import MissingHeader
    cache, store, reward = reward_cache
    tx_hash = reward.hash()
    original_proof = cache.get_proof(tx_hash)
    tip = wallet_on_chain(cache).get_chain_tip()
    original_header_at_height = tip.chain.header_at_height
    if cause == 'short_tip':
        tip = ChainTip(tip.chain, 499, original_header_at_height(499).hash)
    elif cause == 'changed_tip':
        tip = ChainTip(tip.chain, tip.height, b'z' * 32)
    else:
        def header_at_height(height):
            if height == 500:
                raise MissingHeader()
            return original_header_at_height(height)
        tip.chain.header_at_height = header_at_height
    deferred = cache.recheck_reward_proofs(cache.stored_reward_hashes(), tip)
    assert deferred == [tx_hash]
    assert cache.get_proof(tx_hash) == original_proof
    assert cache.get_unverified_entries(599) == []
    assert cache.recheck_reward_proofs(deferred, wallet_on_chain(cache).get_chain_tip()) == []
    flush(store)
    assert TransactionCache(store).get_proof(tx_hash) == original_proof


@pytest.mark.parametrize('stored_bytes', [None, b'\x01\x00\x01'])
def test_unusable_stored_reward_proof_is_repaired_persistently(reward_cache, stored_bytes):
    _, store, reward = reward_cache
    tx_hash = reward.hash()
    with SynchronousWriter() as writer:
        store._db_context.queue_write(lambda db: db.execute(
            'UPDATE Transactions SET proof_data=? WHERE tx_hash=?', (stored_bytes, tx_hash)),
            writer.get_callback())
        assert writer.succeeded()
    cache = TransactionCache(store)
    assert cache.get_flags(tx_hash) & TxFlags.HasProofData
    assert not cache.get_unverified_entries(599)
    tip = wallet_on_chain(cache).get_chain_tip()
    assert cache.recheck_reward_proofs(cache.stored_reward_hashes(), tip) == []
    flush(store)
    reloaded = TransactionCache(store)
    assert reloaded.get_metadata(tx_hash).height == 500
    assert reloaded.get_metadata(tx_hash).position is None
    assert not reloaded.get_flags(tx_hash) & (TxFlags.HasProofData | TxFlags.StateSettled)
    assert [h for h, _ in reloaded.get_unverified_entries(599)] == [tx_hash]


def test_replacement_settlement_does_not_reload_pending_metadata(reward_cache):
    _, store, reward = reward_cache
    tx_hash = reward.hash()
    cache = TransactionCache(store, txdata_cache_size=0)
    tip = wallet_on_chain(cache, roots={500: bytes(32)}).get_chain_tip()
    cache.recheck_reward_proofs(cache.stored_reward_hashes(), tip)
    flush(store)
    # Hold the disk writer behind the old (cleared) row until we inspect the new in-memory state.
    resume = threading.Event()
    store._db_context.queue_write(lambda db: resume.wait(5))
    try:
        assert cache.settle_verified(tx_hash, 500, 0, TxProof(0, []))
        assert cache.get_metadata(tx_hash).position == 0
        assert cache.get_flags(tx_hash) & TxFlags.StateSettled
        assert cache.get_proof(tx_hash) == TxProof(0, [])
    finally:
        resume.set()
    flush(store)
    reloaded = TransactionCache(store)
    assert reloaded.get_proof(tx_hash) == TxProof(0, [])


def test_proof_retries_do_not_block_later_rewards(reward_cache):
    import asyncio
    from collections import Counter
    from functools import partial
    from unittest.mock import AsyncMock
    from electrumsv.network import Network, _root_from_proof

    cache, _, template = reward_cache
    rows = []
    roots = {}
    for height in range(1, 202):
        tx = Transaction(template.version, template.inputs, template.outputs, height)
        roots[height] = tx.hash()
        rows.append((tx.hash(), TxData(height=height), tx, TxFlags.StateCleared, None))
    with SynchronousWriter() as writer:
        cache.add(rows, completion_callback=writer.get_callback())
        assert writer.succeeded()

    existing = cache.get_proof(template.hash())
    roots[500] = _root_from_proof(template.hash(), existing.branch, existing.position)
    wallet = wallet_on_chain(cache, roots=roots)
    chain = wallet.get_chain_tip().chain
    requests = Counter()
    async def request_proof(tx_id, height):
        requests[height] += 1
        if height <= 200 and requests[height] == 1:
            return None
        return {'pos': 0, 'merkle': []}

    session = SimpleNamespace(chain=chain, logger=Mock(), request_proof=request_proof,
        headers_at_heights=AsyncMock(side_effect=lambda heights:
            {h: chain.header_at_height(h) for h in heights}))
    network = SimpleNamespace(main_session=lambda: session,
        _main_session=AsyncMock(return_value=session), chain=lambda: chain)
    batches = []
    async def request_batch(w, wanted):
        batches.append(list(wanted.values()))
        return await Network._request_proofs(network, w, wanted)
    network._request_proofs = request_batch
    wallet.get_transaction_cache = lambda: cache
    wallet.missing_transactions = lambda: []
    wallet.unverified_transactions = partial(Wallet.unverified_transactions, wallet)
    wallet._logger = Mock()
    wallet.add_transaction_proof = lambda tx_hash, h, timestamp, pos, proof_pos, branch: (
        cache.settle_verified(tx_hash, h, pos, TxProof(proof_pos, branch)))
    wallet.get_accounts = lambda: []
    wallet.txs_changed_event = SimpleNamespace(wait=AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Network._monitor_txs(network, wallet))
    first = list(range(1, 201))
    assert batches == [first, [201], first]
    assert not wallet.unverified_transactions()
