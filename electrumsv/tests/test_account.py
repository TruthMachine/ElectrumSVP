from typing import List, NamedTuple, Optional, Tuple
import unittest

from bitcoinx import Script

from electrumsv.app_state import app_state
from electrumsv.bitcoin import ScriptTemplate
from electrumsv.constants import (
    DerivationType, KeyInstanceFlag, ScriptType, TransactionOutputFlag, TxFlags
)
from electrumsv.wallet import AbstractAccount
from electrumsv.wallet_database.tables import (
    AccountRow, KeyInstanceRow, TransactionOutputRow, TxData
)

from electrumsv.chain_support import CoinbaseStatus


class CustomAccount(AbstractAccount):
    def _load_sync_state(self) -> None:
        pass

    def get_script_template_for_id(self, keyinstance_id: int,
            script_type: Optional[ScriptType]=None) -> ScriptTemplate:
        return MockScriptTemplate()


class FakeTxin(NamedTuple):
    prev_hash: bytes
    prev_idx: int


class MockScriptTemplate:
    def __init__(self) -> None:
        pass

    def to_script(self) -> Script:
        return NotImplemented


class MockWallet:
    def __init__(self) -> None:
        self._transaction_cache = unittest.mock.Mock()
        self._db_context = unittest.mock.Mock()
        self._storage = unittest.mock.Mock()
        self._storage.get.return_value = []

    def name(self) -> str:
        return "MockWallet.name"


class MockAppState(object):
    async_ = None

    def __init__(self) -> None:
        app_state.set_proxy(self)


ACCOUNT_ID = 100
KEYINSTANCE_ID = 150
MASTERKEY_ID = 200
TX_HASH_1 = b'111111111'
TX_HASH_2 = b'222222222'


def test_key_archive_unarchive(mocker) -> None:
    state = MockAppState()
    mocker.patch.object(state, "async_", return_value=NotImplemented)

    mock_prt = mocker.patch("electrumsv.wallet_database.tables.PaymentRequestTable.read")
    mock_prt.return_value = []

    mock_tdt = mocker.patch(
        "electrumsv.wallet_database.tables.TransactionDeltaTable.update_used_keys")
    mock_tdt.return_value = [ KEYINSTANCE_ID+1 ]

    account_row = AccountRow(ACCOUNT_ID, MASTERKEY_ID, ScriptType.P2PKH, "ACCOUNT 1")
    keyinstance_rows = [
        KeyInstanceRow(KEYINSTANCE_ID+1, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
        KeyInstanceRow(KEYINSTANCE_ID+2, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
        KeyInstanceRow(KEYINSTANCE_ID+3, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
    ]
    transactionoutput_rows = [
        TransactionOutputRow(TX_HASH_1, 1, 100, KEYINSTANCE_ID+1, TransactionOutputFlag.IS_SPENT),
        TransactionOutputRow(TX_HASH_1, 2, 100, KEYINSTANCE_ID+2, TransactionOutputFlag.IS_SPENT),
        TransactionOutputRow(TX_HASH_1, 3, 200, KEYINSTANCE_ID+3, TransactionOutputFlag.NONE),
    ]

    wallet = MockWallet()
    account = CustomAccount(wallet, account_row, keyinstance_rows, transactionoutput_rows)

    assert (TX_HASH_1, 1) in account._stxos
    assert KEYINSTANCE_ID + 1 in account._keyinstances
    assert (TX_HASH_1, 2) in account._stxos
    assert KEYINSTANCE_ID + 2 in account._keyinstances
    assert (TX_HASH_1, 3) in account._utxos
    assert KEYINSTANCE_ID + 3 in account._keyinstances

    ## TEST ARCHIVE

    def check_update_keyinstance_flags1(entries: List[Tuple[KeyInstanceFlag, int]]) -> None:
        for entry in entries:
            assert entry[1] == KEYINSTANCE_ID + 1
            assert entry[0] & KeyInstanceFlag.IS_ACTIVE == 0

    wallet.update_keyinstance_flags = check_update_keyinstance_flags1

    result = account.archive_keys({ KEYINSTANCE_ID+1 })

    assert 1 == len(result)
    assert { KEYINSTANCE_ID + 1 } == result

    assert (TX_HASH_1, 1) not in account._stxos
    assert KEYINSTANCE_ID + 1 not in account._keyinstances

    ## TEST UNARCHIVE

    def fake_read_transactionoutputs(mask: Optional[TransactionOutputFlag]=None,
            key_ids: Optional[List[int]]=None) -> List[TransactionOutputRow]:
        return [ transactionoutput_rows[0] ]

    wallet.read_transactionoutputs = fake_read_transactionoutputs

    def fake_read_keyinstances(mask: Optional[KeyInstanceFlag]=None,
            key_ids: Optional[List[int]]=None) -> List[KeyInstanceRow]:
        return [
            KeyInstanceRow(KEYINSTANCE_ID+1, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
                b'111', ScriptType.P2PKH, KeyInstanceFlag.NONE, None)
        ]

    wallet.read_keyinstances = fake_read_keyinstances

    def check_update_keyinstance_flags2(entries: List[Tuple[KeyInstanceFlag, int]]) -> None:
        for entry in entries:
            assert entry[1] == KEYINSTANCE_ID + 1
            assert entry[0] & KeyInstanceFlag.IS_ACTIVE == KeyInstanceFlag.IS_ACTIVE

    wallet.update_keyinstance_flags = check_update_keyinstance_flags2

    account.unarchive_transaction_keys([ (TX_HASH_1, { KEYINSTANCE_ID + 1 }) ])

    assert (TX_HASH_1, 1) in account._stxos
    assert KEYINSTANCE_ID + 1 in account._keyinstances


def test_remove_transaction(mocker) -> None:
    state = MockAppState()
    mocker.patch.object(state, "async_", return_value=NotImplemented)
    mocker.patch("electrumsv.wallet_database.tables.PaymentRequestTable.read").return_value = []

    account_row = AccountRow(ACCOUNT_ID, MASTERKEY_ID, ScriptType.P2PKH, "ACCOUNT 1")
    keyinstance_rows = [
        KeyInstanceRow(KEYINSTANCE_ID+1, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
        KeyInstanceRow(KEYINSTANCE_ID+2, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
        KeyInstanceRow(KEYINSTANCE_ID+3, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
    ]
    transactionoutput_rows = [
        TransactionOutputRow(TX_HASH_1, 1, 100, KEYINSTANCE_ID+1, TransactionOutputFlag.IS_SPENT),
        TransactionOutputRow(TX_HASH_1, 2, 100, KEYINSTANCE_ID+2, TransactionOutputFlag.IS_SPENT),
        TransactionOutputRow(TX_HASH_2, 1, 200, KEYINSTANCE_ID+3, TransactionOutputFlag.NONE),
    ]

    wallet = MockWallet()
    account = CustomAccount(wallet, account_row, keyinstance_rows, transactionoutput_rows)

    def fake_get_transaction(tx_hash: bytes):
        tx = unittest.mock.Mock()
        tx.inputs = [ FakeTxin(TX_HASH_1, 1), FakeTxin(TX_HASH_1, 2) ]
        tx.outputs = [ NotImplemented ]
        return tx

    wallet._transaction_cache.get_transaction = fake_get_transaction

    def fake_update_transactionoutput_flags(rows: List[Tuple[TransactionOutputFlag, bytes, int]]):
        assert 2 == len(rows)
        assert rows[0][0] == TransactionOutputFlag.NONE
        assert rows[0][1] == transactionoutput_rows[0].tx_hash
        assert rows[0][2] == transactionoutput_rows[0].tx_index
        assert rows[1][0] == TransactionOutputFlag.NONE
        assert rows[1][1] == transactionoutput_rows[1].tx_hash
        assert rows[1][2] == transactionoutput_rows[1].tx_index

    wallet.update_transactionoutput_flags = fake_update_transactionoutput_flags

    mocker.patch("electrumsv.wallet_database.tables.TransactionOutputTable.read").return_value = [
        transactionoutput_rows[0], transactionoutput_rows[1],
    ]

    account._remove_transaction(TX_HASH_2)


def test_unverified_transaction_not_counted_as_confirmed(mocker) -> None:
    state = MockAppState()
    mocker.patch.object(state, "async_", return_value=NotImplemented)
    mocker.patch("electrumsv.wallet_database.tables.PaymentRequestTable.read").return_value = []

    account_row = AccountRow(ACCOUNT_ID, MASTERKEY_ID, ScriptType.P2PKH, "ACCOUNT 1")
    keyinstance_rows = [
        KeyInstanceRow(KEYINSTANCE_ID+1, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
    ]
    transactionoutput_rows = [
        TransactionOutputRow(TX_HASH_1, 3, 200, KEYINSTANCE_ID+1, TransactionOutputFlag.NONE),
    ]

    wallet = MockWallet()
    account = CustomAccount(wallet, account_row, keyinstance_rows, transactionoutput_rows)

    wallet._transaction_cache.get_metadata.return_value = TxData(height=100)
    wallet._transaction_cache.get_flags.return_value = TxFlags.StateCleared

    # A positive server-reported height without a valid proof is unconfirmed.
    assert account.get_balance() == (0, 200, 0)

    # Once the transaction is verified, it counts as confirmed.
    wallet._transaction_cache.get_flags.return_value = TxFlags.StateSettled
    assert account.get_balance() == (200, 0, 0)




def test_coinbase_balance_requires_verification(mocker) -> None:
    state = MockAppState()
    mocker.patch.object(state, "async_", return_value=NotImplemented)
    mocker.patch("electrumsv.wallet_database.tables.PaymentRequestTable.read").return_value = []

    account_row = AccountRow(ACCOUNT_ID, MASTERKEY_ID, ScriptType.P2PKH, "ACCOUNT 1")
    keyinstance_rows = [
        KeyInstanceRow(KEYINSTANCE_ID+1, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
    ]
    transactionoutput_rows = [
        TransactionOutputRow(
            TX_HASH_1, 3, 200, KEYINSTANCE_ID+1,
            TransactionOutputFlag.IS_COINBASE
        ),
    ]

    wallet = MockWallet()
    wallet.get_local_height = lambda: 150
    wallet.get_coinbase_status = unittest.mock.Mock(return_value=CoinbaseStatus.UNVERIFIED)

    account = CustomAccount(wallet, account_row, keyinstance_rows, transactionoutput_rows)

    wallet._transaction_cache.get_metadata.return_value = TxData(height=100)

    # A coinbase output without a valid proof is excluded from balance.
    wallet._transaction_cache.get_flags.return_value = TxFlags.StateCleared
    assert account.get_balance() == (0, 0, 0)

    # A verified coinbase output that has not matured is unmatured.
    wallet.get_coinbase_status.return_value = CoinbaseStatus.IMMATURE
    assert account.get_balance() == (0, 0, 200)

    # Once the coinbase output has matured, it becomes confirmed.
    wallet.get_coinbase_status.return_value = CoinbaseStatus.MATURE
    assert account.get_balance() == (200, 0, 0)



def test_get_utxos_requires_verified_mature_coinbase(mocker) -> None:
    state = MockAppState()
    mocker.patch.object(state, "async_", return_value=NotImplemented)
    mocker.patch("electrumsv.wallet_database.tables.PaymentRequestTable.read").return_value = []

    account_row = AccountRow(ACCOUNT_ID, MASTERKEY_ID, ScriptType.P2PKH, "ACCOUNT 1")

    keyinstance_rows = [
        KeyInstanceRow(KEYINSTANCE_ID+1, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
        KeyInstanceRow(KEYINSTANCE_ID+2, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'222', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
    ]

    transactionoutput_rows = [
        TransactionOutputRow(
            TX_HASH_1, 0, 200, KEYINSTANCE_ID+1,
            TransactionOutputFlag.IS_COINBASE
        ),
        TransactionOutputRow(
            TX_HASH_2, 0, 300, KEYINSTANCE_ID+2,
            TransactionOutputFlag.NONE
        ),
    ]

    wallet = MockWallet()
    wallet.get_local_height = lambda: 150
    wallet.get_coinbase_status = unittest.mock.Mock(return_value=CoinbaseStatus.UNVERIFIED)

    account = CustomAccount(wallet, account_row, keyinstance_rows, transactionoutput_rows)

    wallet._transaction_cache.get_metadata.return_value = TxData(height=100)

    tx_flags = {
        TX_HASH_1: TxFlags.StateCleared,
        TX_HASH_2: TxFlags.StateCleared,
    }
    wallet._transaction_cache.get_flags.side_effect = lambda tx_hash: tx_flags[tx_hash]

    # An unverified coinbase is excluded, but ordinary unconfirmed outputs remain spendable.
    utxos = account.get_utxos(mature=True)
    assert [(u.tx_hash, u.out_index) for u in utxos] == [(TX_HASH_2, 0)]

    # Verification alone does not make an immature coinbase spendable.
    tx_flags[TX_HASH_1] = TxFlags.StateSettled
    wallet.get_coinbase_status.return_value = CoinbaseStatus.IMMATURE
    utxos = account.get_utxos(mature=True)
    assert [(u.tx_hash, u.out_index) for u in utxos] == [(TX_HASH_2, 0)]

    # A mature verified coinbase output becomes spendable.
    wallet.get_local_height = lambda: 199
    wallet.get_coinbase_status.return_value = CoinbaseStatus.MATURE
    utxos = account.get_utxos(mature=True)
    assert set((u.tx_hash, u.out_index) for u in utxos) == {
        (TX_HASH_1, 0),
        (TX_HASH_2, 0),
    }


def test_cpfp_coinbase_requires_verified_maturity_but_allows_unconfirmed(mocker) -> None:
    state = MockAppState()
    mocker.patch.object(state, "async_", return_value=NotImplemented)
    mocker.patch("electrumsv.wallet_database.tables.PaymentRequestTable.read").return_value = []

    account_row = AccountRow(ACCOUNT_ID, MASTERKEY_ID, ScriptType.P2PKH, "ACCOUNT 1")

    keyinstance_rows = [
        KeyInstanceRow(KEYINSTANCE_ID+1, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'111', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
        KeyInstanceRow(KEYINSTANCE_ID+2, ACCOUNT_ID, MASTERKEY_ID, DerivationType.BIP32,
            b'222', ScriptType.P2PKH, KeyInstanceFlag.IS_ACTIVE, None),
    ]

    transactionoutput_rows = [
        TransactionOutputRow(
            TX_HASH_1, 0, 200, KEYINSTANCE_ID+1,
            TransactionOutputFlag.IS_COINBASE
        ),
        TransactionOutputRow(
            TX_HASH_2, 0, 300, KEYINSTANCE_ID+2,
            TransactionOutputFlag.NONE
        ),
    ]

    wallet = MockWallet()
    wallet.get_local_height = lambda: 150
    wallet.get_coinbase_status = unittest.mock.Mock(return_value=CoinbaseStatus.UNVERIFIED)

    account = CustomAccount(wallet, account_row, keyinstance_rows, transactionoutput_rows)

    wallet._transaction_cache.get_metadata.return_value = TxData(height=100)

    tx_flags = {
        TX_HASH_1: TxFlags.StateCleared,
        TX_HASH_2: TxFlags.StateCleared,
    }
    wallet._transaction_cache.get_flags.side_effect = lambda tx_hash: tx_flags[tx_hash]

    # Mock only the transaction construction details.
    mocker.patch("electrumsv.wallet.UTXO.to_tx_input", return_value=object())
    mocker.patch("electrumsv.wallet.XTxOutput")
    mocker.patch.object(account, "get_xpubkeys_for_id", return_value=[])
    from_io = mocker.patch("electrumsv.wallet.Transaction.from_io", return_value="child transaction")

    coinbase_tx = unittest.mock.Mock()
    coinbase_tx.hash.return_value = TX_HASH_1
    coinbase_tx.outputs = [unittest.mock.Mock(value=200)]

    ordinary_tx = unittest.mock.Mock()
    ordinary_tx.hash.return_value = TX_HASH_2
    ordinary_tx.outputs = [unittest.mock.Mock(value=300)]

    # An unverified coinbase output must not be used for CPFP.
    assert account.cpfp(coinbase_tx, 10) is None
    from_io.assert_not_called()

    # A verified but immature coinbase output must still be rejected.
    tx_flags[TX_HASH_1] = TxFlags.StateSettled
    wallet.get_coinbase_status.return_value = CoinbaseStatus.IMMATURE
    assert account.cpfp(coinbase_tx, 10) is None
    from_io.assert_not_called()

    # Once mature, a verified coinbase output can be used for CPFP.
    wallet.get_local_height = lambda: 199
    wallet.get_coinbase_status.return_value = CoinbaseStatus.MATURE
    assert account.cpfp(coinbase_tx, 10) == "child transaction"
    from_io.assert_called_once()

    # Ordinary unconfirmed outputs must remain eligible for CPFP.
    from_io.reset_mock()
    wallet.get_local_height = lambda: 150
    assert account.cpfp(ordinary_tx, 10) == "child transaction"
    from_io.assert_called_once()
