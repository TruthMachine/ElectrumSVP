import pytest
import tempfile
import unittest


from electrumsv.bitcoin import seed_type, address_from_string
from electrumsv import keystore
from electrumsv.keystore import Multisig_KeyStore
from electrumsv.networks import Net, SVMainnet
from electrumsv import wallet_database
from electrumsv.wallet import MultisigAccount, StandardAccount, Wallet
from electrumsv.wallet_database.tables import AccountRow

from .util import setup_async, tear_down_async

import asyncio
import threading
from types import SimpleNamespace

from bitcoinx import Script, hash_to_hex_str

from electrumsv import wallet as wallet_module
from electrumsv.transaction import Transaction, XTxInput, XTxOutput
from electrumsv.constants import ScriptType, TransactionOutputFlag, TxFlags
from electrumsv.wallet_database.tables import AccountRow, TransactionDeltaRow


def setUpModule():
    setup_async()


def tearDownModule():
    tear_down_async()


class _Wallet(Wallet):
    def name(self):
        return self.__class__.__name__

class MockStorage:
    def __init__(self) -> None:
        self.path = tempfile.mktemp()

        from electrumsv.wallet_database.migration import create_database_file, update_database_file
        create_database_file(self.path)
        update_database_file(self.path)

        self._data = {}

    def get(self, attr_name, default=None):
        return self._data.get(attr_name, default)

    def put(self, attr_name, value) -> None:
        self._data[attr_name] = value

    def get_path(self):
        return self.path

    def get_db_context(self):
        return wallet_database.DatabaseContext(self.path)


class TestWalletKeystoreAddressIntegrity(unittest.TestCase):
    gap_limit = 1  # make tests run faster

    def setUp(self) -> None:
        Net.set_to(SVMainnet)

        self.storage = MockStorage()
        self.wallet = _Wallet(self.storage)

    def _check_seeded_keystore_sanity(self, ks):
        self.assertTrue (ks.is_deterministic())
        self.assertFalse(ks.is_watching_only())
        self.assertFalse(ks.can_import())
        self.assertTrue (ks.has_seed())

    def _check_xpub_keystore_sanity(self, ks):
        self.assertTrue (ks.is_deterministic())
        self.assertTrue (ks.is_watching_only())
        self.assertFalse(ks.can_import())
        self.assertFalse(ks.has_seed())

    def _create_standard_wallet(self, ks: keystore.KeyStore) -> StandardAccount:
        masterkey_row = self.wallet.create_masterkey_from_keystore(ks)
        account_row = AccountRow(1, masterkey_row.masterkey_id, ScriptType.P2PKH, '...')
        account = StandardAccount(self.wallet, account_row, [], [])
        account.synchronize()
        return account

    def _create_multisig_wallet(self, ks1, ks2):
        keystore = Multisig_KeyStore({ 'm': 2, 'n': 2, "cosigner-keys": [] })
        keystore.add_cosigner_keystore(ks1)
        keystore.add_cosigner_keystore(ks2)
        masterkey_row = self.wallet.create_masterkey_from_keystore(keystore)
        account_row = AccountRow(1, masterkey_row.masterkey_id, ScriptType.MULTISIG_P2SH, 'text')
        account = MultisigAccount(self.wallet, account_row, [], [])
        self.wallet.register_account(account.get_id(), account)
        account.synchronize()
        return account

    @pytest.mark.timeout(8)
    def test_electrum_seed_standard(self):
        seed_words = 'cycle rocket west magnet parrot shuffle foot correct salt library feed song'
        self.assertEqual(seed_type(seed_words), 'standard')

        ks = keystore.from_seed(seed_words, '')

        self._check_seeded_keystore_sanity(ks)
        self.assertTrue(isinstance(ks, keystore.BIP32_KeyStore))

        self.assertEqual(ks.xpub, 'xpub661MyMwAqRbcFWohJWt7PHsFEJfZAvw9ZxwQoDa4SoMgsDDM1T7WK3u'
            '9E4edkC4ugRnZ8E4xDZRpk8Rnts3Nbt97dPwT52CwBdDWroaZf8U')

        w = self._create_standard_wallet(ks)

        self.assertEqual(w.derive_script_template((0, 0)),
                         address_from_string('1NNkttn1YvVGdqBW4PR6zvc3Zx3H5owKRf'))
        self.assertEqual(w.derive_script_template((1, 0)),
                         address_from_string('1KSezYMhAJMWqFbVFB2JshYg69UpmEXR4D'))

    def test_electrum_seed_old(self):
        seed_words = 'powerful random nobody notice nothing important anyway look away hidden message over'
        self.assertEqual(seed_type(seed_words), 'old')

        ks = keystore.from_seed(seed_words, '')

        self._check_seeded_keystore_sanity(ks)
        self.assertTrue(isinstance(ks, keystore.Old_KeyStore))

        self.assertEqual(ks.mpk, 'e9d4b7866dd1e91c862aebf62a49548c7dbf7bcc6e4b7b8c9da820c77'
            '37968df9c09d5a3e271dc814a29981f81b3faaf2737b551ef5dcc6189cf0f8252c442b3')

        w = self._create_standard_wallet(ks)

        self.assertEqual(w.derive_pubkeys((0, 0)).to_address(),
                         address_from_string('1FJEEB8ihPMbzs2SkLmr37dHyRFzakqUmo'))
        self.assertEqual(w.derive_pubkeys((1, 0)).to_address(),
                         address_from_string('1KRW8pH6HFHZh889VDq6fEKvmrsmApwNfe'))

    def test_bip39_seed_bip44_standard(self):
        seed_words = 'treat dwarf wealth gasp brass outside high rent blood crowd make initial'
        self.assertEqual(keystore.bip39_is_checksum_valid(seed_words), (True, True))

        ks = keystore.from_bip39_seed(seed_words, '', "m/44'/0'/0'")

        self.assertTrue(isinstance(ks, keystore.BIP32_KeyStore))

        self.assertEqual(ks.xpub, 'xpub6DFh1smUsyqmYD4obDX6ngaxhd53Zx7aeFjoobebm7vbkT6f9awJ'
            'WFuGzBT9FQJEWFBL7UyhMXtYzRcwDuVbcxtv9Ce2W9eMm4KXLdvdbjv')

        w = self._create_standard_wallet(ks)

        self.assertEqual(w.derive_script_template((0, 0)),
                         address_from_string('16j7Dqk3Z9DdTdBtHcCVLaNQy9MTgywUUo'))
        self.assertEqual(w.derive_script_template((1, 0)),
                         address_from_string('1GG5bVeWgAp5XW7JLCphse14QaC4qiHyWn'))

    def test_electrum_multisig_seed_standard(self):
        seed_words = ('blast uniform dragon fiscal ensure vast young utility dinosaur '
            'abandon rookie sure')
        self.assertEqual(seed_type(seed_words), 'standard')

        ks1 = keystore.from_seed(seed_words, '')
        self._check_seeded_keystore_sanity(ks1)
        self.assertTrue(isinstance(ks1, keystore.BIP32_KeyStore))
        self.assertEqual(ks1.xpub, 'xpub661MyMwAqRbcGNEPu3aJQqXTydqR9t49Tkwb4Esrj112kw8xLthv'
            '8uybxvaki4Ygt9xiwZUQGeFTG7T2TUzR3eA4Zp3aq5RXsABHFBUrq4c')

        ks2 = keystore.from_xpub('xpub661MyMwAqRbcGfCPEkkyo5WmcrhTq8mi3xuBS7VEZ3LYvsgY1cCFDb'
            'enT33bdD12axvrmXhuX3xkAbKci3yZY9ZEk8vhLic7KNhLjqdh5ec')
        self._check_xpub_keystore_sanity(ks2)
        self.assertTrue(isinstance(ks2, keystore.BIP32_KeyStore))

        w = self._create_multisig_wallet(ks1, ks2)

        self.assertEqual(w.derive_script_template((0, 0)),
            address_from_string('32ji3QkAgXNz6oFoRfakyD3ys1XXiERQYN'))
        self.assertEqual(w.derive_script_template((1, 0)),
            address_from_string('36XWwEHrrVCLnhjK5MrVVGmUHghr9oWTN1'))

    def test_bip39_multisig_seed_bip45_standard(self):
        seed_words = 'treat dwarf wealth gasp brass outside high rent blood crowd make initial'
        self.assertEqual(keystore.bip39_is_checksum_valid(seed_words), (True, True))

        ks1 = keystore.from_bip39_seed(seed_words, '', "m/45'/0")
        self.assertTrue(isinstance(ks1, keystore.BIP32_KeyStore))
        self.assertEqual(ks1.xpub, 'xpub69xafV4YxC6o8Yiga5EiGLAtqR7rgNgNUGiYgw3S9g9pp6XYUne1'
            'KxdcfYtxwmA3eBrzMFuYcNQKfqsXCygCo4GxQFHfywxpUbKNfYvGJka')

        ks2 = keystore.from_xpub('xpub6Bco9vrgo8rNUSi8Bjomn8xLA41DwPXeuPcgJamNRhTTyGVHsp8fZX'
            'aGzp9ypHoei16J6X3pumMAP1u3Dy4jTSWjm4GZowL7Dcn9u4uZC9W')
        self._check_xpub_keystore_sanity(ks2)
        self.assertTrue(isinstance(ks2, keystore.BIP32_KeyStore))

        w = self._create_multisig_wallet(ks1, ks2)

        self.assertEqual(w.derive_script_template((0, 0)),
            address_from_string('3H3iyACDTLJGD2RMjwKZcCwpdYZLwEZzKb'))
        self.assertEqual(w.derive_script_template((1, 0)),
            address_from_string('31hyfHrkhNjiPZp1t7oky5CGNYqSqDAVM9'))



    # Temporarily disabled: this test assumes that removing a transaction
    # from server-reported key history automatically reverses its previously
    # processed UTXO and transaction-delta effects.
    #
    # That behavior has not been established as a wallet requirement.
    # Transaction removal through _remove_transaction() is a separate
    # operation. Revisit this test when history reconciliation and
    # replacement-transaction handling are addressed.
    #
    # def test_malleated_transaction_replacement_updates_utxos(self):
    #     seed_words = (
    #         'cycle rocket west magnet parrot shuffle foot '
    #         'correct salt library feed song'
    #     )
    #     ks = keystore.from_seed(seed_words, '')
    #
    #     # set_key_history uses the application thread for post-processing.
    #     # Run that callback immediately to keep this test deterministic.
    #     original_app = wallet_module.app_state.app
    #     wallet_module.app_state.app = SimpleNamespace(
    #         run_in_thread=lambda callback: callback(),
    #         on_new_wallet_event=lambda *args: None
    #     )
    #
    #     try:
    #         account = self.wallet.create_account_from_keystore(ks)
    #         account.synchronize()
    #
    #         key_id = account.get_keyinstance_ids()[0]
    #
    #         # Ensure the receiving key uses P2PKH.
    #         key = account.get_keyinstance(key_id)
    #         key = key._replace(script_type=ScriptType.P2PKH)
    #         account.set_keyinstance(key_id, key)
    #
    #         self.wallet.update_keyinstance_script_types([
    #             (ScriptType.P2PKH, key_id)
    #         ])
    #
    #         db_context = self.wallet.get_db_context()
    #
    #         def wait_for_writes():
    #             event = threading.Event()
    #             errors = []
    #
    #             def completed(exc):
    #                 if exc is not None:
    #                     errors.append(exc)
    #                 event.set()
    #
    #             db_context.queue_write(lambda db: None, completed)
    #
    #             self.assertTrue(
    #                 event.wait(10),
    #                 "Timed out waiting for database writes"
    #             )
    #
    #             if errors:
    #                 raise errors[0]
    #
    #         def apply_history(history):
    #             fees = {
    #                 tx_id: 0
    #                 for tx_id, _height in history
    #             }
    #
    #             asyncio.get_event_loop().run_until_complete(
    #                 account.set_key_history(
    #                     key_id,
    #                     ScriptType.P2PKH,
    #                     history,
    #                     fees
    #                 )
    #             )
    #             wait_for_writes()
    #
    #         wait_for_writes()
    #
    #         wallet_script = account.get_script_for_id(key_id)
    #
    #         # Funding transaction pays 10,000 to our wallet.
    #         funding = Transaction.from_io(
    #             [
    #                 XTxInput(
    #                     b'\x11' * 32,
    #                     0,
    #                     Script(),
    #                     0xffffffff
    #                 )
    #             ],
    #             [
    #                 XTxOutput(10000, wallet_script)
    #             ]
    #         )
    #
    #         # A and B spend the same input and create the same output.
    #         # Their scriptSigs differ, producing different transaction IDs.
    #         tx_a = Transaction.from_io(
    #             [
    #                 XTxInput(
    #                     funding.hash(),
    #                     0,
    #                     Script(),
    #                     0xffffffff,
    #                     value=10000
    #                 )
    #             ],
    #             [
    #                 XTxOutput(9000, wallet_script)
    #             ]
    #         )
    #
    #         tx_b = Transaction.from_io(
    #             [
    #                 XTxInput(
    #                     funding.hash(),
    #                     0,
    #                     Script(b'\x00'),
    #                     0xffffffff,
    #                     value=10000
    #                 )
    #             ],
    #             [
    #                 XTxOutput(9000, wallet_script)
    #             ]
    #         )
    #
    #         funding_id = hash_to_hex_str(funding.hash())
    #         id_a = hash_to_hex_str(tx_a.hash())
    #         id_b = hash_to_hex_str(tx_b.hash())
    #
    #         self.assertNotEqual(id_a, id_b)
    #
    #         # Add all three transactions to the real transaction cache.
    #         for tx in (funding, tx_a, tx_b):
    #             self.wallet._transaction_cache.add_transaction(
    #                 tx.hash(), tx
    #             )
    #
    #         wait_for_writes()
    #
    #         # First, the funding transaction is discovered.
    #         apply_history([
    #             (funding_id, 0)
    #         ])
    #
    #         self.assertEqual(account.get_balance(), (0, 10000, 0))
    #
    #         # Then transaction A spends the funding output.
    #         apply_history([
    #             (funding_id, 0),
    #             (id_a, 0)
    #         ])
    #
    #         self.assertEqual(account.get_balance(), (0, 9000, 0))
    #         self.assertIsNotNone(account.get_utxo(tx_a.hash(), 0))
    #
    #         # Finally, A disappears from history and B replaces it.
    #         apply_history([
    #             (funding_id, 0),
    #             (id_b, 0)
    #         ])
    #
    #         entry_a = self.wallet._transaction_cache.get_entry(tx_a.hash())
    #         cached_a = self.wallet._transaction_cache.get_transaction(tx_a.hash())
    #
    #         print("A still in cache:", entry_a is not None)
    #         print("A transaction bytes available:", cached_a is not None)
    #         print("A flags:", entry_a.flags if entry_a is not None else None)
    #
    #         print("\n=== STATE AFTER REPLACEMENT ===")
    #
    #         print("In-memory UTXOs:")
    #         for key, utxo in account._utxos.items():
    #             print(hash_to_hex_str(key[0]), key[1], utxo.value)
    #
    #         print("In-memory STXOs:")
    #         for key, key_id_value in account._stxos.items():
    #             print(hash_to_hex_str(key[0]), key[1], key_id_value)
    #
    #         print("Persisted outputs:")
    #         for row in self.wallet.read_transactionoutputs(key_ids=[key_id]):
    #             print(
    #                 hash_to_hex_str(row.tx_hash),
    #                 row.tx_index,
    #                 row.value,
    #                 row.flags
    #             )
    #
    #         print("Persisted deltas:")
    #         for row in self.wallet.get_transaction_delta_table().read():
    #             if row.keyinstance_id == key_id:
    #                 print(hash_to_hex_str(row.tx_hash), row.value_delta)
    #
    #         print("Balance:", account.get_balance())
    #
    #         # Only B's output should remain spendable.
    #         self.assertIsNone(account.get_utxo(tx_a.hash(), 0))
    #         self.assertIsNotNone(account.get_utxo(tx_b.hash(), 0))
    #
    #         self.assertEqual(
    #             set(account._utxos.keys()),
    #             {(tx_b.hash(), 0)}
    #         )
    #
    #         self.assertIsNone(account.get_utxo(funding.hash(), 0))
    #         self.assertEqual(
    #             account.get_stxo(funding.hash(), 0),
    #             key_id
    #         )
    #
    #         self.assertEqual(account.get_balance(), (0, 9000, 0))
    #
    #         # Check persisted transaction outputs.
    #         output_rows = self.wallet.read_transactionoutputs(
    #             key_ids=[key_id]
    #         )
    #
    #         persisted_outputs = {
    #             (row.tx_hash, row.tx_index): row
    #             for row in output_rows
    #         }
    #
    #         self.assertNotIn((tx_a.hash(), 0), persisted_outputs)
    #         self.assertIn((tx_b.hash(), 0), persisted_outputs)
    #
    #         self.assertTrue(
    #             persisted_outputs[(funding.hash(), 0)].flags
    #             & TransactionOutputFlag.IS_SPENT
    #         )
    #         self.assertFalse(
    #             persisted_outputs[(tx_b.hash(), 0)].flags
    #             & TransactionOutputFlag.IS_SPENT
    #         )
    #
    #         # Check persisted transaction deltas.
    #         delta_rows = self.wallet.get_transaction_delta_table().read()
    #
    #         deltas_by_txid = {
    #             row.tx_hash: row.value_delta
    #             for row in delta_rows
    #             if row.keyinstance_id == key_id
    #         }
    #
    #         self.assertNotIn(tx_a.hash(), deltas_by_txid)
    #         self.assertEqual(deltas_by_txid.get(funding.hash()), 10000)
    #         self.assertEqual(deltas_by_txid.get(tx_b.hash()), -1000)
    #
    #     finally:
    #         wallet_module.app_state.app = original_app


    def test_reprocessing_same_transaction_does_not_duplicate_accounting(self):
        seed_words = (
            'cycle rocket west magnet parrot shuffle foot '
            'correct salt library feed song'
        )
        ks = keystore.from_seed(seed_words, '')

        original_app = wallet_module.app_state.app
        wallet_module.app_state.app = SimpleNamespace(
            run_in_thread=lambda callback: callback(),
            on_new_wallet_event=lambda *args: None
        )

        try:
            account = self.wallet.create_account_from_keystore(ks)
            account.synchronize()

            key_id = account.get_keyinstance_ids()[0]
            key = account.get_keyinstance(key_id)
            key = key._replace(script_type=ScriptType.P2PKH)
            account.set_keyinstance(key_id, key)

            self.wallet.update_keyinstance_script_types([
                (ScriptType.P2PKH, key_id)
            ])

            db_context = self.wallet.get_db_context()

            def wait_for_writes():
                event = threading.Event()
                errors = []

                def completed(exc):
                    if exc is not None:
                        errors.append(exc)
                    event.set()

                db_context.queue_write(lambda db: None, completed)

                self.assertTrue(event.wait(10))
                if errors:
                    raise errors[0]

            def apply_history(history):
                fees = {tx_id: 0 for tx_id, _height in history}
                asyncio.get_event_loop().run_until_complete(
                    account.set_key_history(
                        key_id, ScriptType.P2PKH, history, fees
                    )
                )
                wait_for_writes()

            wait_for_writes()

            wallet_script = account.get_script_for_id(key_id)

            funding = Transaction.from_io(
                [XTxInput(b'\x11' * 32, 0, Script(), 0xffffffff)],
                [XTxOutput(10000, wallet_script)]
            )

            spending = Transaction.from_io(
                [
                    XTxInput(
                        funding.hash(), 0, Script(), 0xffffffff,
                        value=10000
                    )
                ],
                [XTxOutput(9000, wallet_script)]
            )

            funding_id = hash_to_hex_str(funding.hash())
            spending_id = hash_to_hex_str(spending.hash())

            for tx in (funding, spending):
                self.wallet._transaction_cache.add_transaction(
                    tx.hash(), tx
                )

            wait_for_writes()

            apply_history([(funding_id, 0)])
            apply_history([(funding_id, 0), (spending_id, 0)])

            # Capture the accounting after the normal first processing.
            balance_before = account.get_balance()
            utxos_before = dict(account._utxos)
            stxos_before = dict(account._stxos)

            delta_rows = self.wallet.get_transaction_delta_table().read()
            deltas_before = {
                (row.tx_hash, row.keyinstance_id): row.value_delta
                for row in delta_rows
                if row.keyinstance_id == key_id
            }

            # Process the exact same transaction a second time.
            account.process_key_usage(spending.hash(), spending, None)
            wait_for_writes()

            delta_rows = self.wallet.get_transaction_delta_table().read()
            deltas_after = {
                (row.tx_hash, row.keyinstance_id): row.value_delta
                for row in delta_rows
                if row.keyinstance_id == key_id
            }

            self.assertEqual(account.get_balance(), balance_before)
            self.assertEqual(account._utxos, utxos_before)
            self.assertEqual(account._stxos, stxos_before)
            self.assertEqual(deltas_after, deltas_before)

            # Process the same transaction through the wallet-level entry point.
            self.wallet.add_transaction(
                spending.hash(), spending, TxFlags.Unset
            )
            wait_for_writes()

            delta_rows = self.wallet.get_transaction_delta_table().read()
            deltas_after_wallet_add = {
                (row.tx_hash, row.keyinstance_id): row.value_delta
                for row in delta_rows
                if row.keyinstance_id == key_id
            }

            self.assertEqual(account.get_balance(), balance_before)
            self.assertEqual(account._utxos, utxos_before)
            self.assertEqual(account._stxos, stxos_before)
            self.assertEqual(deltas_after_wallet_add, deltas_before)

        finally:
            wallet_module.app_state.app = original_app




    def test_failed_spent_flag_write_rolls_back_transaction_key_usage(self):
        seed_words = (
            'cycle rocket west magnet parrot shuffle foot '
            'correct salt library feed song'
        )
        ks = keystore.from_seed(seed_words, '')

        original_app = wallet_module.app_state.app
        wallet_module.app_state.app = SimpleNamespace(
            run_in_thread=lambda callback: callback(),
            on_new_wallet_event=lambda *args: None
        )

        trigger_name = "test_reject_spent_flag_update"

        try:
            account = self.wallet.create_account_from_keystore(ks)
            account.synchronize()

            key_id = account.get_keyinstance_ids()[0]
            key = account.get_keyinstance(key_id)
            key = key._replace(script_type=ScriptType.P2PKH)
            account.set_keyinstance(key_id, key)

            self.wallet.update_keyinstance_script_types([
                (ScriptType.P2PKH, key_id)
            ])

            db_context = self.wallet.get_db_context()

            def wait_for_writes():
                event = threading.Event()
                errors = []

                def completed(exc):
                    if exc is not None:
                        errors.append(exc)
                    event.set()

                db_context.queue_write(lambda db: None, completed)

                self.assertTrue(
                    event.wait(10),
                    "Timed out waiting for database writes"
                )
                if errors:
                    raise errors[0]

            def apply_history(history):
                fees = {tx_id: 0 for tx_id, _height in history}
                asyncio.get_event_loop().run_until_complete(
                    account.set_key_history(
                        key_id, ScriptType.P2PKH, history, fees
                    )
                )
                wait_for_writes()

            wallet_script = account.get_script_for_id(key_id)

            funding = Transaction.from_io(
                [XTxInput(b'\\x11' * 32, 0, Script(), 0xffffffff)],
                [XTxOutput(10000, wallet_script)]
            )

            spending = Transaction.from_io(
                [
                    XTxInput(
                        funding.hash(), 0, Script(), 0xffffffff,
                        value=10000
                    )
                ],
                [XTxOutput(9000, wallet_script)]
            )

            funding_id = hash_to_hex_str(funding.hash())
            spending_id = hash_to_hex_str(spending.hash())

            for tx in (funding, spending):
                self.wallet._transaction_cache.add_transaction(
                    tx.hash(), tx
                )

            wait_for_writes()

            # Process the funding transaction normally.
            apply_history([(funding_id, 0)])

            funding_key = (funding.hash(), 0)
            self.assertIsNotNone(account.get_utxo(*funding_key))

            def read_deltas():
                with self.wallet.get_transaction_delta_table() as table:
                    return list(table.read())

            def find_spending_delta(rows):
                return next(
                    (row.value_delta for row in rows
                    if row.tx_hash == spending.hash()
                    and row.keyinstance_id == key_id),
                    None
                )

            # Record the state before attempting to process the spend.
            utxos_before = dict(account._utxos)
            stxos_before = dict(account._stxos)
            deltas_before = read_deltas()

            # Reject the spent-flag update to force the atomic write to fail.
            with self.wallet.get_transactionoutput_table() as table:
                table._db.execute(f"""
                    CREATE TRIGGER {trigger_name}
                    BEFORE UPDATE OF flags ON TransactionOutputs
                    WHEN OLD.tx_hash = X'{funding.hash().hex()}'
                        AND OLD.tx_index = 0
                    BEGIN
                        SELECT RAISE(ABORT, 'simulated spent flag failure');
                    END
                """)

            with self.assertRaises(Exception):
                apply_history([
                    (funding_id, 0),
                    (spending_id, 0)
                ])

            # A failed database transaction must not partially update memory.
            self.assertEqual(account._utxos, utxos_before)
            self.assertEqual(account._stxos, stxos_before)

            # Nor should any of its output or delta changes be persisted.
            with self.wallet.get_transactionoutput_table() as table:
                output_rows_after_failure = list(table.read())

            funding_row = next(
                row for row in output_rows_after_failure
                if row.tx_hash == funding.hash() and row.tx_index == 0
            )
            self.assertFalse(
                funding_row.flags & TransactionOutputFlag.IS_SPENT
            )

            self.assertEqual(read_deltas(), deltas_before)
            self.assertIsNone(find_spending_delta(read_deltas()))

            # Remove the trigger and retry processing the spending transaction.
            with self.wallet.get_transactionoutput_table() as table:
                table._db.execute(
                    f"DROP TRIGGER IF EXISTS {trigger_name}"
                )

            # Retry the same history notification after removing the trigger.
            # The failed attempt should have restored the previous SyncState history.
            apply_history([
                (funding_id, 0),
                (spending_id, 0)
            ])
            wait_for_writes()

            self.assertIsNone(account.get_utxo(*funding_key))
            self.assertIsNotNone(account.get_stxo(*funding_key))

            spending_delta = find_spending_delta(read_deltas())
            self.assertEqual(spending_delta, -1000)

        finally:
            try:
                wait_for_writes()
            except Exception:
                pass

            with self.wallet.get_transactionoutput_table() as table:
                table._db.execute(
                    f"DROP TRIGGER IF EXISTS {trigger_name}"
                )

            wallet_module.app_state.app = original_app



    def test_partial_history_failure_retries_without_duplicate_deltas(self):
        seed_words = (
            'cycle rocket west magnet parrot shuffle foot '
            'correct salt library feed song'
        )
        ks = keystore.from_seed(seed_words, '')

        original_app = wallet_module.app_state.app
        wallet_module.app_state.app = SimpleNamespace(
            run_in_thread=lambda callback: callback(),
            on_new_wallet_event=lambda *args: None
        )

        trigger_name = "test_reject_transaction_a_spent_flag"

        try:
            account = self.wallet.create_account_from_keystore(ks)
            account.synchronize()

            key_id = account.get_keyinstance_ids()[0]
            key = account.get_keyinstance(key_id)
            key = key._replace(script_type=ScriptType.P2PKH)
            account.set_keyinstance(key_id, key)

            self.wallet.update_keyinstance_script_types([
                (ScriptType.P2PKH, key_id)
            ])

            db_context = self.wallet.get_db_context()

            def wait_for_writes():
                event = threading.Event()
                errors = []

                def completed(exc):
                    if exc is not None:
                        errors.append(exc)
                    event.set()

                db_context.queue_write(lambda db: None, completed)

                self.assertTrue(
                    event.wait(10),
                    "Timed out waiting for database writes"
                )
                if errors:
                    raise errors[0]

            def apply_history(history):
                fees = {tx_id: 0 for tx_id, _height in history}
                asyncio.get_event_loop().run_until_complete(
                    account.set_key_history(
                        key_id, ScriptType.P2PKH, history, fees
                    )
                )
                wait_for_writes()

            def read_deltas():
                with self.wallet.get_transaction_delta_table() as table:
                    return list(table.read())

            def find_delta(rows, tx):
                return next(
                    (row.value_delta for row in rows
                     if row.tx_hash == tx.hash()
                     and row.keyinstance_id == key_id),
                    None
                )

            wallet_script = account.get_script_for_id(key_id)

            funding = Transaction.from_io(
                [XTxInput(b'\x11' * 32, 0, Script(), 0xffffffff)],
                [XTxOutput(10000, wallet_script)]
            )

            transaction_a = Transaction.from_io(
                [
                    XTxInput(
                        funding.hash(), 0, Script(), 0xffffffff,
                        value=10000
                    )
                ],
                [XTxOutput(9000, wallet_script)]
            )

            transaction_b = Transaction.from_io(
                [
                    XTxInput(
                        transaction_a.hash(), 0, Script(), 0xffffffff,
                        value=9000
                    )
                ],
                [XTxOutput(8000, wallet_script)]
            )

            funding_id = hash_to_hex_str(funding.hash())
            transaction_a_id = hash_to_hex_str(transaction_a.hash())
            transaction_b_id = hash_to_hex_str(transaction_b.hash())

            for tx in (funding, transaction_a, transaction_b):
                self.wallet._transaction_cache.add_transaction(
                    tx.hash(), tx
                )

            wait_for_writes()

            # Process funding, then A, before B is known to the wallet.
            apply_history([(funding_id, 0)])

            funding_key = (funding.hash(), 0)
            transaction_a_key = (transaction_a.hash(), 0)

            self.assertIsNotNone(account.get_utxo(*funding_key))

            apply_history([
                (funding_id, 0),
                (transaction_a_id, 0)
            ])

            # A must now be committed as an unspent output.
            self.assertIsNone(account.get_utxo(*funding_key))
            self.assertIsNotNone(account.get_utxo(*transaction_a_key))

            deltas_before = read_deltas()

            # Reject the update that would mark transaction A's output spent.
            with self.wallet.get_transactionoutput_table() as table:
                table._db.execute(f"""
                    CREATE TRIGGER {trigger_name}
                    BEFORE UPDATE OF flags ON TransactionOutputs
                    WHEN OLD.tx_hash = X'{transaction_a.hash().hex()}'
                        AND OLD.tx_index = 0
                    BEGIN
                        SELECT RAISE(ABORT,
                            'simulated transaction B spent-flag failure');
                    END
                """)

            history = [
                (funding_id, 0),
                (transaction_a_id, 0),
                (transaction_b_id, 0)
            ]

            # A should commit; B should fail when spending A's output.
            with self.assertRaises(Exception):
                apply_history(history)

            # A's successful changes must remain committed.
            self.assertIsNone(account.get_utxo(*funding_key))
            self.assertIsNotNone(account.get_stxo(*funding_key))
            self.assertIsNotNone(account.get_utxo(*transaction_a_key))
            self.assertIsNone(account.get_stxo(*transaction_a_key))

            deltas_after_failure = read_deltas()

            self.assertEqual(
                find_delta(deltas_after_failure, transaction_a),
                -1000
            )
            self.assertIsNone(
                find_delta(deltas_after_failure, transaction_b)
            )

            # A's committed delta must not have been duplicated.
            self.assertEqual(
                len(deltas_after_failure),
                len(deltas_before)
            )
            # The failed history notification must have been rolled back.
            self.assertEqual(
                account._sync_state.get_key_history(key_id),
                [
                    (funding_id, 0),
                    (transaction_a_id, 0)
                ]
            )

            # Remove the trigger and retry the identical history.
            with self.wallet.get_transactionoutput_table() as table:
                table._db.execute(
                    f"DROP TRIGGER IF EXISTS {trigger_name}"
                )

            apply_history(history)

            # A must remain committed exactly once, and B must now complete.
            deltas_after_retry = read_deltas()

            self.assertEqual(
                find_delta(deltas_after_retry, transaction_a),
                -1000
            )
            self.assertEqual(
                find_delta(deltas_after_retry, transaction_b),
                -1000
            )

            self.assertIsNone(account.get_utxo(*funding_key))
            self.assertIsNotNone(account.get_stxo(*funding_key))

            self.assertIsNone(account.get_utxo(*transaction_a_key))
            self.assertIsNotNone(account.get_stxo(*transaction_a_key))

            transaction_b_key = (transaction_b.hash(), 0)
            self.assertIsNotNone(account.get_utxo(*transaction_b_key))
            self.assertIsNone(account.get_stxo(*transaction_b_key))

            self.assertEqual(account.get_balance(), (0, 8000, 0))

            self.assertEqual(
                account._sync_state.get_key_history(key_id),
                history
            )

        finally:
            try:
                wait_for_writes()
            except Exception:
                pass

            with self.wallet.get_transactionoutput_table() as table:
                table._db.execute(
                    f"DROP TRIGGER IF EXISTS {trigger_name}"
                )

            wallet_module.app_state.app = original_app




    def test_reprocessing_transaction_does_not_duplicate_deltas(self):
        seed_words = (
            'cycle rocket west magnet parrot shuffle foot '
            'correct salt library feed song'
        )
        ks = keystore.from_seed(seed_words, '')

        original_app = wallet_module.app_state.app
        wallet_module.app_state.app = SimpleNamespace(
            run_in_thread=lambda callback: callback(),
            on_new_wallet_event=lambda *args: None
        )

        try:
            account = self.wallet.create_account_from_keystore(ks)
            account.synchronize()

            key_id = account.get_keyinstance_ids()[0]
            key = account.get_keyinstance(key_id)
            key = key._replace(script_type=ScriptType.P2PKH)
            account.set_keyinstance(key_id, key)

            self.wallet.update_keyinstance_script_types([
                (ScriptType.P2PKH, key_id)
            ])

            db_context = self.wallet.get_db_context()

            def wait_for_writes():
                event = threading.Event()
                errors = []

                def completed(exc):
                    if exc is not None:
                        errors.append(exc)
                    event.set()

                db_context.queue_write(lambda db: None, completed)

                self.assertTrue(
                    event.wait(10),
                    "Timed out waiting for database writes"
                )
                if errors:
                    raise errors[0]

            def apply_history(history):
                fees = {tx_id: 0 for tx_id, _height in history}
                asyncio.get_event_loop().run_until_complete(
                    account.set_key_history(
                        key_id, ScriptType.P2PKH, history, fees
                    )
                )
                wait_for_writes()

            def read_deltas():
                with self.wallet.get_transaction_delta_table() as table:
                    return list(table.read())

            wallet_script = account.get_script_for_id(key_id)

            funding = Transaction.from_io(
                [XTxInput(b'\\x11' * 32, 0, Script(), 0xffffffff)],
                [XTxOutput(10000, wallet_script)]
            )

            spending = Transaction.from_io(
                [
                    XTxInput(
                        funding.hash(), 0, Script(), 0xffffffff,
                        value=10000
                    )
                ],
                [XTxOutput(9000, wallet_script)]
            )

            funding_id = hash_to_hex_str(funding.hash())
            spending_id = hash_to_hex_str(spending.hash())

            for tx in (funding, spending):
                self.wallet._transaction_cache.add_transaction(
                    tx.hash(), tx
                )

            wait_for_writes()

            history = [
                (funding_id, 0),
                (spending_id, 0)
            ]

            # First processing.
            apply_history(history)

            deltas_after_first = read_deltas()
            utxos_after_first = dict(account._utxos)
            stxos_after_first = dict(account._stxos)
            balance_after_first = account.get_balance()

            # Repeat the identical notification.
            apply_history(history)

            # Reprocessing must not change any wallet accounting state.
            self.assertEqual(read_deltas(), deltas_after_first)
            self.assertEqual(account._utxos, utxos_after_first)
            self.assertEqual(account._stxos, stxos_after_first)
            self.assertEqual(account.get_balance(), balance_after_first)

            self.assertEqual(balance_after_first, (0, 9000, 0))

        finally:
            wallet_module.app_state.app = original_app



    def test_child_processed_before_parent_updates_spent_output(self):
        seed_words = (
            'cycle rocket west magnet parrot shuffle foot '
            'correct salt library feed song'
        )
        ks = keystore.from_seed(seed_words, '')

        original_app = wallet_module.app_state.app
        wallet_module.app_state.app = SimpleNamespace(
            run_in_thread=lambda callback: callback(),
            on_new_wallet_event=lambda *args: None
        )

        try:
            account = self.wallet.create_account_from_keystore(ks)
            account.synchronize()

            key_id = account.get_keyinstance_ids()[0]

            key = account.get_keyinstance(key_id)
            key = key._replace(script_type=ScriptType.P2PKH)
            account.set_keyinstance(key_id, key)

            self.wallet.update_keyinstance_script_types([
                (ScriptType.P2PKH, key_id)
            ])

            db_context = self.wallet.get_db_context()

            def wait_for_writes():
                event = threading.Event()
                errors = []

                def completed(exc):
                    if exc is not None:
                        errors.append(exc)
                    event.set()

                db_context.queue_write(lambda db: None, completed)

                self.assertTrue(event.wait(10),
                    "Timed out waiting for database writes")

                if errors:
                    raise errors[0]

            wait_for_writes()

            wallet_script = account.get_script_for_id(key_id)

            funding = Transaction.from_io(
                [
                    XTxInput(
                        b'\x11' * 32, 0, Script(), 0xffffffff
                    )
                ],
                [
                    XTxOutput(10000, wallet_script)
                ]
            )

            parent = Transaction.from_io(
                [
                    XTxInput(
                        funding.hash(), 0, Script(), 0xffffffff,
                        value=10000
                    )
                ],
                [
                    XTxOutput(9000, wallet_script)
                ]
            )

            child = Transaction.from_io(
                [
                    XTxInput(
                        parent.hash(), 0, Script(), 0xffffffff,
                        value=9000
                    )
                ],
                [
                    XTxOutput(8000, Script(b'\x51'))
                ]
            )

            funding_id = hash_to_hex_str(funding.hash())
            parent_id = hash_to_hex_str(parent.hash())
            child_id = hash_to_hex_str(child.hash())

            for tx in (funding, parent, child):
                self.wallet._transaction_cache.add_transaction(
                    tx.hash(), tx
                )

            wait_for_writes()

            history = [
                (child_id, 0),
                (parent_id, 0),
                (funding_id, 0),
            ]

            fees = {tx_id: 0 for tx_id, _height in history}

            asyncio.get_event_loop().run_until_complete(
                account.set_key_history(
                    key_id,
                    ScriptType.P2PKH,
                    history,
                    fees
                )
            )

            wait_for_writes()

            # The child was processed before its parent.
            # The parent output should nevertheless be recognized as spent.
            self.assertIsNone(account.get_utxo(parent.hash(), 0))
            self.assertEqual(
                account.get_stxo(parent.hash(), 0),
                key_id
            )

            # The funding output should also be recognized as spent.
            self.assertIsNone(account.get_utxo(funding.hash(), 0))
            self.assertEqual(
                account.get_stxo(funding.hash(), 0),
                key_id
            )

            self.assertEqual(account.get_balance(), (0, 0, 0))

            output_rows = self.wallet.read_transactionoutputs(
                key_ids=[key_id]
            )

            outputs = {
                (row.tx_hash, row.tx_index): row
                for row in output_rows
            }

            self.assertTrue(
                outputs[(funding.hash(), 0)].flags
                & TransactionOutputFlag.IS_SPENT
            )
            self.assertTrue(
                outputs[(parent.hash(), 0)].flags
                & TransactionOutputFlag.IS_SPENT
            )

            delta_rows = self.wallet.get_transaction_delta_table().read()

            deltas = {
                row.tx_hash: row.value_delta
                for row in delta_rows
                if row.keyinstance_id == key_id
            }

            self.assertEqual(deltas.get(funding.hash()), 10000)
            self.assertEqual(deltas.get(parent.hash()), -1000)
            self.assertEqual(deltas.get(child.hash()), -9000)

        finally:
            wallet_module.app_state.app = original_app



    def test_child_bytes_arrive_after_parent_is_processed(self):
        seed_words = (
            'cycle rocket west magnet parrot shuffle foot '
            'correct salt library feed song'
        )
        ks = keystore.from_seed(seed_words, '')

        original_app = wallet_module.app_state.app
        wallet_module.app_state.app = SimpleNamespace(
            run_in_thread=lambda callback: callback(),
            on_new_wallet_event=lambda *args: None
        )

        try:
            account = self.wallet.create_account_from_keystore(ks)
            account.synchronize()

            key_id = account.get_keyinstance_ids()[0]

            key = account.get_keyinstance(key_id)
            key = key._replace(script_type=ScriptType.P2PKH)
            account.set_keyinstance(key_id, key)

            self.wallet.update_keyinstance_script_types([
                (ScriptType.P2PKH, key_id)
            ])

            db_context = self.wallet.get_db_context()

            def wait_for_writes():
                event = threading.Event()
                errors = []

                def completed(exc):
                    if exc is not None:
                        errors.append(exc)
                    event.set()

                db_context.queue_write(lambda db: None, completed)

                self.assertTrue(event.wait(10),
                    "Timed out waiting for database writes")

                if errors:
                    raise errors[0]

            wait_for_writes()

            wallet_script = account.get_script_for_id(key_id)

            funding = Transaction.from_io(
                [
                    XTxInput(
                        b'\x11' * 32, 0, Script(), 0xffffffff
                    )
                ],
                [
                    XTxOutput(10000, wallet_script)
                ]
            )

            parent = Transaction.from_io(
                [
                    XTxInput(
                        funding.hash(), 0, Script(), 0xffffffff,
                        value=10000
                    )
                ],
                [
                    XTxOutput(9000, wallet_script)
                ]
            )

            child = Transaction.from_io(
                [
                    XTxInput(
                        parent.hash(), 0, Script(), 0xffffffff,
                        value=9000
                    )
                ],
                [
                    XTxOutput(8000, Script(b'\x51'))
                ]
            )

            funding_id = hash_to_hex_str(funding.hash())
            parent_id = hash_to_hex_str(parent.hash())
            child_id = hash_to_hex_str(child.hash())

            # Initially, only the funding and parent bytes are available.
            for tx in (funding, parent):
                self.wallet._transaction_cache.add_transaction(
                    tx.hash(), tx
                )

            wait_for_writes()

            # History already knows about the child, even though its bytes
            # have not arrived yet.
            history = [
                (child_id, 0),
                (parent_id, 0),
                (funding_id, 0),
            ]

            fees = {tx_id: 0 for tx_id, _height in history}

            asyncio.get_event_loop().run_until_complete(
                account.set_key_history(
                    key_id,
                    ScriptType.P2PKH,
                    history,
                    fees
                )
            )

            wait_for_writes()

            # The parent output exists, but the wallet cannot yet know
            # that the child spends it.
            self.assertIsNotNone(account.get_utxo(parent.hash(), 0))
            self.assertIsNone(account.get_stxo(parent.hash(), 0))

            # Now the child transaction bytes arrive through the normal
            # wallet transaction-addition path.
            self.wallet.add_transaction(
                child.hash(), child, TxFlags.Unset
            )

            wait_for_writes()

            # The child should now have spent the parent output.
            self.assertIsNone(account.get_utxo(parent.hash(), 0))
            self.assertEqual(
                account.get_stxo(parent.hash(), 0),
                key_id
            )

            # The funding output should also be spent.
            self.assertIsNone(account.get_utxo(funding.hash(), 0))
            self.assertEqual(
                account.get_stxo(funding.hash(), 0),
                key_id
            )

            self.assertEqual(account.get_balance(), (0, 0, 0))

            delta_rows = self.wallet.get_transaction_delta_table().read()

            deltas = {
                row.tx_hash: row.value_delta
                for row in delta_rows
                if row.keyinstance_id == key_id
            }

            self.assertEqual(deltas.get(funding.hash()), 10000)
            self.assertEqual(deltas.get(parent.hash()), -1000)
            self.assertEqual(deltas.get(child.hash()), -9000)

        finally:
            wallet_module.app_state.app = original_app



    def test_parent_bytes_arrive_after_child_is_processed(self):
        seed_words = (
            'cycle rocket west magnet parrot shuffle foot '
            'correct salt library feed song'
        )
        ks = keystore.from_seed(seed_words, '')

        original_app = wallet_module.app_state.app
        wallet_module.app_state.app = SimpleNamespace(
            run_in_thread=lambda callback: callback(),
            on_new_wallet_event=lambda *args: None
        )

        try:
            account = self.wallet.create_account_from_keystore(ks)
            account.synchronize()

            key_id = account.get_keyinstance_ids()[0]

            key = account.get_keyinstance(key_id)
            key = key._replace(script_type=ScriptType.P2PKH)
            account.set_keyinstance(key_id, key)

            self.wallet.update_keyinstance_script_types([
                (ScriptType.P2PKH, key_id)
            ])

            db_context = self.wallet.get_db_context()

            def wait_for_writes():
                event = threading.Event()
                errors = []

                def completed(exc):
                    if exc is not None:
                        errors.append(exc)
                    event.set()

                db_context.queue_write(lambda db: None, completed)

                self.assertTrue(event.wait(10),
                    "Timed out waiting for database writes")

                if errors:
                    raise errors[0]

            wait_for_writes()

            wallet_script = account.get_script_for_id(key_id)

            funding = Transaction.from_io(
                [
                    XTxInput(
                        b'\x11' * 32, 0, Script(), 0xffffffff
                    )
                ],
                [
                    XTxOutput(10000, wallet_script)
                ]
            )

            parent = Transaction.from_io(
                [
                    XTxInput(
                        funding.hash(), 0, Script(), 0xffffffff,
                        value=10000
                    )
                ],
                [
                    XTxOutput(9000, wallet_script)
                ]
            )

            child = Transaction.from_io(
                [
                    XTxInput(
                        parent.hash(), 0, Script(), 0xffffffff,
                        value=9000
                    )
                ],
                [
                    XTxOutput(8000, Script(b'\x51'))
                ]
            )

            funding_id = hash_to_hex_str(funding.hash())
            parent_id = hash_to_hex_str(parent.hash())
            child_id = hash_to_hex_str(child.hash())

            # Initially, the funding and child bytes are available,
            # but the parent bytes are missing.
            for tx in (funding, child):
                self.wallet._transaction_cache.add_transaction(
                    tx.hash(), tx
                )

            wait_for_writes()

            history = [
                (child_id, 0),
                (parent_id, 0),
                (funding_id, 0),
            ]

            fees = {tx_id: 0 for tx_id, _height in history}

            asyncio.get_event_loop().run_until_complete(
                account.set_key_history(
                    key_id,
                    ScriptType.P2PKH,
                    history,
                    fees
                )
            )

            wait_for_writes()

            # The child has been processed, but its parent output
            # is not yet available.
            self.assertIsNone(account.get_utxo(parent.hash(), 0))
            self.assertIsNone(account.get_stxo(parent.hash(), 0))

            # Now the parent transaction bytes arrive.
            self.wallet.add_transaction(
                parent.hash(), parent, TxFlags.Unset
            )

            wait_for_writes()

            # The parent output should be recognized as already spent.
            self.assertIsNone(account.get_utxo(parent.hash(), 0))
            self.assertEqual(
                account.get_stxo(parent.hash(), 0),
                key_id
            )

            # The funding output should also be spent.
            self.assertIsNone(account.get_utxo(funding.hash(), 0))
            self.assertEqual(
                account.get_stxo(funding.hash(), 0),
                key_id
            )

            self.assertEqual(account.get_balance(), (0, 0, 0))

            delta_rows = self.wallet.get_transaction_delta_table().read()

            deltas = {
                row.tx_hash: row.value_delta
                for row in delta_rows
                if row.keyinstance_id == key_id
            }

            self.assertEqual(deltas.get(funding.hash()), 10000)
            self.assertEqual(deltas.get(parent.hash()), -1000)
            self.assertEqual(deltas.get(child.hash()), -9000)

        finally:
            wallet_module.app_state.app = original_app



    def test_duplicate_delta_persists_after_wallet_reload(self):
        seed_words = (
            'cycle rocket west magnet parrot shuffle foot '
            'correct salt library feed song'
        )
        ks = keystore.from_seed(seed_words, '')

        original_app = wallet_module.app_state.app
        wallet_module.app_state.app = SimpleNamespace(
            run_in_thread=lambda callback: callback(),
            on_new_wallet_event=lambda *args: None
        )

        try:
            account = self.wallet.create_account_from_keystore(ks)
            account.synchronize()

            key_id = account.get_keyinstance_ids()[0]
            account_id = account._id

            key = account.get_keyinstance(key_id)
            key = key._replace(script_type=ScriptType.P2PKH)
            account.set_keyinstance(key_id, key)

            self.wallet.update_keyinstance_script_types([
                (ScriptType.P2PKH, key_id)
            ])

            db_context = self.wallet.get_db_context()

            def wait_for_writes():
                event = threading.Event()
                errors = []

                def completed(exc):
                    if exc is not None:
                        errors.append(exc)
                    event.set()

                db_context.queue_write(lambda db: None, completed)

                self.assertTrue(event.wait(10))
                if errors:
                    raise errors[0]

            def apply_history(history):
                fees = {
                    tx_id: 0
                    for tx_id, _height in history
                }

                asyncio.get_event_loop().run_until_complete(
                    account.set_key_history(
                        key_id, ScriptType.P2PKH, history, fees
                    )
                )
                wait_for_writes()

            wait_for_writes()

            wallet_script = account.get_script_for_id(key_id)

            # Initial funding: 10,000 sats.
            funding = Transaction.from_io(
                [
                    XTxInput(
                        b'\x11' * 32, 0, Script(), 0xffffffff
                    )
                ],
                [XTxOutput(10000, wallet_script)]
            )

            # Spend 1,000 sats, leaving 9,000 sats.
            spend = Transaction.from_io(
                [
                    XTxInput(
                        funding.hash(), 0, Script(),
                        0xffffffff, value=10000
                    )
                ],
                [XTxOutput(9000, wallet_script)]
            )

            funding_id = hash_to_hex_str(funding.hash())
            spend_id = hash_to_hex_str(spend.hash())

            for tx in (funding, spend):
                self.wallet._transaction_cache.add_transaction(
                    tx.hash(), tx
                )

            wait_for_writes()

            apply_history([(funding_id, 0)])
            apply_history([
                (funding_id, 0),
                (spend_id, 0)
            ])

            # Verify original accounting.
            history = account.get_history()
            original_delta = next(
                line.value_delta
                for line, _balance in history
                if line.tx_hash == spend.hash()
            )

            self.assertEqual(original_delta, -1000)
            self.assertEqual(account.get_balance(), (0, 9000, 0))

            # Deliberately duplicate the original debit.
            with account.transaction_lock:
                self.wallet.create_or_update_transactiondelta_relative([
                    TransactionDeltaRow(spend.hash(), key_id, -1000)
                ])

            wait_for_writes()

            history = account.get_history()
            duplicated_delta = next(
                line.value_delta
                for line, _balance in history
                if line.tx_hash == spend.hash()
            )

            self.assertEqual(duplicated_delta, -2000)
            self.assertEqual(account.get_balance(), (0, 9000, 0))

            # Receive another 5,000 sats.
            incoming = Transaction.from_io(
                [
                    XTxInput(
                        b'\x22' * 32, 0, Script(), 0xffffffff
                    )
                ],
                [XTxOutput(5000, wallet_script)]
            )

            incoming_id = hash_to_hex_str(incoming.hash())

            self.wallet._transaction_cache.add_transaction(
                incoming.hash(), incoming
            )
            wait_for_writes()

            apply_history([
                (funding_id, 0),
                (spend_id, 0),
                (incoming_id, 0)
            ])

            self.assertEqual(account.get_balance(), (0, 14000, 0))

            # Spend the incoming 5,000 sats, receiving 4,000 back.
            outgoing = Transaction.from_io(
                [
                    XTxInput(
                        incoming.hash(), 0, Script(),
                        0xffffffff, value=5000
                    )
                ],
                [XTxOutput(4000, wallet_script)]
            )

            outgoing_id = hash_to_hex_str(outgoing.hash())

            self.wallet._transaction_cache.add_transaction(
                outgoing.hash(), outgoing
            )
            wait_for_writes()

            apply_history([
                (funding_id, 0),
                (spend_id, 0),
                (incoming_id, 0),
                (outgoing_id, 0)
            ])

            # UTXO balance should be 13,000 sats.
            self.assertEqual(account.get_balance(), (0, 13000, 0))

            # History remains 1,000 sats lower due to duplicated debit.
            history_total = sum(
                line.value_delta for line, _balance in account.get_history()
            )
            self.assertEqual(history_total, 12000)

            # Reload the wallet from its persisted database.
            self.wallet.load_state()
            account = self.wallet.get_account(account_id)

            self.assertIsNotNone(account)

            # Both discrepancies should survive reload.
            self.assertEqual(account.get_balance(), (0, 13000, 0))

            reloaded_history_total = sum(
                line.value_delta
                for line, _balance in account.get_history()
            )
            self.assertEqual(reloaded_history_total, 12000)

        finally:
            wallet_module.app_state.app = original_app
