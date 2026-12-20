import os
from types import SimpleNamespace
from typing import Optional
import unittest

from electrumsv.i18n import _
from electrumsv.bitcoin import COINBASE_MATURITY
from electrumsv.constants import TxFlags
from electrumsv.util import format_time
from electrumsv.wallet import UTXO
from electrumsv.wallet_database.tables import TxData

from electrumsv.gui.qt.transaction_dialog import (
    get_incomplete_transaction_value_delta, get_wallet_output_account
)


class MockWhatever:
    pass


def get_confs_from_height(local_height: int, height: int) -> int:
    return max(local_height - height + 1, 0)


class HistoryListTests(unittest.TestCase):
    def _make_account(self, position: int, flags: TxFlags):
        account = MockWhatever()

        def _get_utxo(tx_hash: bytes, output_index: int) -> Optional[UTXO]:
            return None

        def _have_transaction_data(tx_hash: bytes) -> bool:
            return True

        def _get_transaction_metadata(tx_hash: bytes):
            return TxData(position=position)

        account.get_transaction_metadata = _get_transaction_metadata
        account.have_transaction_data = _have_transaction_data
        account.get_utxo = _get_utxo

        account._wallet = MockWhatever()
        account._wallet.get_local_height = lambda: 1000

        cache = MockWhatever()
        cache.get_flags = lambda tx_hash: flags
        account._wallet.get_transaction_cache = lambda: cache

        return account

    def test_get_tx_status(self) -> None:
        from electrumsv.gui.qt.history_list import TxStatus, get_tx_status

        account = self._make_account(position=1, flags=TxFlags.Unset)
        local_height = 1000
        timestamp = 1
        tx_hash = os.urandom(32)

        # Legacy unconfirmed parent.
        height = -1
        confs = 0
        status = get_tx_status(account, tx_hash, height, confs, timestamp)
        self.assertEqual(TxStatus.UNCONFIRMED, status)

        # Ordinary unconfirmed transaction.
        height = 0
        confs = 0
        status = get_tx_status(account, tx_hash, height, confs, timestamp)
        self.assertEqual(TxStatus.UNCONFIRMED, status)

        # Positive height without a verified proof must remain unverified.
        height = local_height + 1
        confs = get_confs_from_height(local_height, height)
        status = get_tx_status(account, tx_hash, height, confs, timestamp)
        self.assertEqual(TxStatus.UNVERIFIED, status)

        # A verified transaction can be final.
        account = self._make_account(position=1, flags=TxFlags.StateSettled)

        height = local_height
        confs = get_confs_from_height(local_height, height)
        status = get_tx_status(account, tx_hash, height, confs, timestamp)
        self.assertEqual(TxStatus.FINAL, status)

        height = local_height - 1
        confs = get_confs_from_height(local_height, height)
        status = get_tx_status(account, tx_hash, height, confs, timestamp)
        self.assertEqual(TxStatus.FINAL, status)

    def test_get_tx_status_maturity(self) -> None:
        from electrumsv.gui.qt.history_list import TxStatus, get_tx_status

        account = self._make_account(position=0, flags=TxFlags.StateSettled)
        local_height = 1000
        timestamp = confs = 1
        tx_hash = os.urandom(32)

        height = (local_height - COINBASE_MATURITY) + 1
        status = get_tx_status(account, tx_hash, height, confs, timestamp)
        self.assertEqual(TxStatus.UNMATURED, status)

        height = local_height - COINBASE_MATURITY
        status = get_tx_status(account, tx_hash, height, confs, timestamp)
        self.assertEqual(TxStatus.FINAL, status)

    def test_get_tx_status_unverified_coinbase(self) -> None:
        from electrumsv.gui.qt.history_list import TxStatus, get_tx_status

        account = self._make_account(position=0, flags=TxFlags.Unset)
        tx_hash = os.urandom(32)

        # Even a mature-looking coinbase must not be final without a proof.
        height = 1
        confs = 1000
        status = get_tx_status(account, tx_hash, height, confs, 1)
        self.assertEqual(TxStatus.UNVERIFIED, status)

    def test_get_tx_icon_mapping(self) -> None:
        from electrumsv.gui.qt.history_list import TxStatus, TX_ICONS

        expected_icons = {
            TxStatus.MISSING: "icons8-question-mark-96.png",
            TxStatus.UNCONFIRMED: "icons8-checkmark-grey-52.png",
            TxStatus.UNVERIFIED: "icons8-checkmark-grey-52.png",
            TxStatus.UNMATURED: "icons8-lock-96.png",
            TxStatus.FINAL: "icons8-checkmark-green-52.png",
        }

        for status, expected_icon in expected_icons.items():
            with self.subTest(status=status):
                self.assertEqual(expected_icon, TX_ICONS[status])

    def test_get_tx_desc(self) -> None:
        from electrumsv.gui.qt.history_list import TxStatus, TX_STATUS, get_tx_desc

        for status_kind in [TxStatus.UNCONFIRMED, TxStatus.MISSING]:
            self.assertEqual(TX_STATUS[status_kind], get_tx_desc(status_kind, 1))

        time_string = format_time(1, "...")
        self.assertNotEqual("...", time_string)
        self.assertEqual(time_string, get_tx_desc(TxStatus.FINAL, 1))
        self.assertEqual(_("unknown"), get_tx_desc(TxStatus.FINAL, False))


class WalletOutputAccountTests(unittest.TestCase):
    def _make_account(self, script):
        account = MockWhatever()
        account.get_script_for_id = lambda keyinstance_id: script
        return account

    def _make_wallet(self, resolutions):
        wallet = MockWhatever()
        wallet.resolve_xpubkey = lambda x_pubkey: resolutions.get(x_pubkey)
        return wallet

    def _make_output(self, x_pubkeys, script_pubkey, value=7000):
        return SimpleNamespace(
            x_pubkeys=x_pubkeys,
            script_pubkey=script_pubkey,
            script_type=object(),
            value=value,
        )

    def test_valid_wallet_output(self):
        x_pubkey = "valid-key"
        script = b"wallet-script"
        account = self._make_account(script)
        wallet = self._make_wallet({
            x_pubkey: (account, 42),
        })
        output = self._make_output([x_pubkey], script)

        result = get_wallet_output_account(wallet, output)

        self.assertEqual((account, 42), result)

    def test_mismatched_script_is_rejected(self):
        x_pubkey = "mismatched-key"
        account = self._make_account(b"different-wallet-script")
        wallet = self._make_wallet({
            x_pubkey: (account, 42),
        })
        output = self._make_output([x_pubkey], b"external-script")

        result = get_wallet_output_account(wallet, output)

        self.assertEqual((None, -1), result)

    def test_missing_keyinstance_id_is_skipped(self):
        missing_id_key = "missing-id-key"
        valid_key = "valid-key"
        script = b"wallet-script"
        account = self._make_account(script)
        wallet = self._make_wallet({
            missing_id_key: (account, None),
            valid_key: (account, 42),
        })
        output = self._make_output(
            [missing_id_key, valid_key], script)

        result = get_wallet_output_account(wallet, output)

        self.assertEqual((account, 42), result)

    def test_unresolved_candidate_is_skipped(self):
        unresolved_key = "unresolved-key"
        valid_key = "valid-key"
        script = b"wallet-script"
        account = self._make_account(script)
        wallet = self._make_wallet({
            valid_key: (account, 42),
        })
        output = self._make_output(
            [unresolved_key, valid_key], script)

        result = get_wallet_output_account(wallet, output)

        self.assertEqual((account, 42), result)

    def test_mismatched_candidate_stops_later_candidates(self):
        first_key = "first-key"
        second_key = "second-key"
        script = b"wallet-script"
        first_account = self._make_account(b"different-script")
        second_account = self._make_account(script)
        wallet = self._make_wallet({
            first_key: (first_account, 10),
            second_key: (second_account, 42),
        })
        output = self._make_output(
            [first_key, second_key], script)

        result = get_wallet_output_account(wallet, output)

        self.assertEqual((None, -1), result)

    def test_script_type_metadata_alone_does_not_establish_ownership(self):
        output = self._make_output([], b"external-script")
        wallet = self._make_wallet({})

        result = get_wallet_output_account(wallet, output)

        self.assertEqual((None, -1), result)

    def test_incomplete_transaction_subtracts_all_inputs(self):
        wallet = self._make_wallet({})
        tx = SimpleNamespace(
            inputs=[
                SimpleNamespace(value=1000),
                SimpleNamespace(value=2000),
            ],
            outputs=[],
        )

        result = get_incomplete_transaction_value_delta(wallet, tx)

        self.assertEqual(-3000, result)

    def test_incomplete_transaction_adds_only_wallet_outputs(self):
        script = b"wallet-script"
        account = self._make_account(script)
        wallet = self._make_wallet({
            "wallet-key": (account, 42),
        })
        tx = SimpleNamespace(
            inputs=[SimpleNamespace(value=5000)],
            outputs=[
                self._make_output(["wallet-key"], script),
                self._make_output(["external-key"], b"external-script"),
            ],
        )

        result = get_incomplete_transaction_value_delta(wallet, tx)

        self.assertEqual(2000, result)

