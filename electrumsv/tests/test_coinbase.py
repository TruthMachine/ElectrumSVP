"""Mining rewards: output indices, maturity and previous-transaction encoding."""
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock

from bitcoinx import PrivateKey, Script
import pytest

from electrumsv.chain_support import ChainTip, CoinbaseStatus
from electrumsv.constants import ScriptType, TransactionOutputFlag, TxFlags
from electrumsv.transaction import Transaction, XTxInput, XTxOutput
from electrumsv.wallet import AbstractAccount, Wallet
from electrumsv.wallet_database import (DataPackingError, DatabaseContext, SynchronousWriter,
    TransactionCache,
    TransactionTable, TxData, TxProof)
from electrumsv.wallet_database.migration import create_database, update_database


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
    return wallet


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
    utxo = SimpleNamespace(tx_hash=tx_hash, value=900, is_coinbase=True)
    account = SimpleNamespace(_utxos_lock=RLock(), _utxos={0: utxo}, _wallet=fork,
        get_transaction_metadata=cache.get_metadata)
    assert AbstractAccount.get_utxos(account, mature=True) == []
    assert AbstractAccount.get_balance(account) == (0, 0, 0)
    # Switching back to the proven branch restores eligibility without editing the record.
    assert original.get_coinbase_status(tx_hash) == CoinbaseStatus.MATURE


def test_shorter_selected_tip_makes_reward_immature_again(reward_cache):
    cache, store, reward = reward_cache
    assert wallet_on_chain(cache, 599).get_coinbase_status(reward.hash()) == CoinbaseStatus.MATURE
    assert wallet_on_chain(cache, 598).get_coinbase_status(reward.hash()) == CoinbaseStatus.IMMATURE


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
    network.chain.return_value = SimpleNamespace(height=599, header_at_height=lambda h: header)
    wallet = SimpleNamespace(_stopped=False, _network=network, _storage=Mock(),
        _last_load_height=0, _last_load_hash=None, get_accounts=lambda: [], _transaction_table=None)
    wallet.get_chain_tip = lambda: Wallet.get_chain_tip(wallet)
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


def test_signing_checks_known_coinbase_inputs_on_the_current_chain(reward_cache):
    cache, _, reward = reward_cache
    spend = Transaction(2, [XTxInput(reward.hash(), 2, Script(), 0xffffffff)], [], 0)
    selected = wallet_on_chain(cache, 599)
    Wallet.check_coinbase_inputs(selected, spend)
    fork = wallet_on_chain(cache, 599, roots={})
    with pytest.raises(ValueError, match="mining reward"):
        Wallet.check_coinbase_inputs(fork, spend)

    ordinary_input = XTxInput(b'o' * 32, 0, Script(), 0xffffffff)
    Wallet.check_coinbase_inputs(fork, Transaction(2, [ordinary_input], [], 0))

def test_malformed_persisted_proof_leaves_reward_unverified(reward_cache, monkeypatch):
    cache, _, reward = reward_cache
    selected = wallet_on_chain(cache)
    monkeypatch.setattr(cache, "get_proof", Mock(side_effect=DataPackingError("format")))
    assert selected.get_coinbase_status(reward.hash()) is CoinbaseStatus.UNVERIFIED
