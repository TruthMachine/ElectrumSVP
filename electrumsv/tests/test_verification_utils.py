import pytest

from electrumsv import verification_utils as vu


_transaction_hex_matches_txid = vu._transaction_hex_matches_txid


TX_HEX = (
    "0100000001"
    + "00" * 32
    + "ffffffff00ffffffff01"
    + "0000000000000000"
    + "00"
    + "00000000"
)

TXID = "2fb7d2ab4ea206f3491ae234583c124d5087b6267308288e1359a6052fc477e1"


def test_transaction_hex_matches_correct_txid():
    assert _transaction_hex_matches_txid(TXID, TX_HEX)


def test_transaction_hex_matches_uppercase_txid():
    assert _transaction_hex_matches_txid(TXID.upper(), TX_HEX)


def test_transaction_hex_rejects_wrong_txid():
    wrong_txid = "00" * 32
    assert not _transaction_hex_matches_txid(wrong_txid, TX_HEX)


@pytest.mark.parametrize("tx_hex", [
    "",
    "not hex",
    "0",
    "zz",
    None,
    123,
])
def test_transaction_hex_rejects_malformed_hex(tx_hex):
    assert not _transaction_hex_matches_txid(TXID, tx_hex)


@pytest.mark.parametrize("txid", [
    "",
    "not a txid",
    None,
    123,
])
def test_transaction_hex_rejects_malformed_txid(txid):
    assert not _transaction_hex_matches_txid(txid, TX_HEX)



BAD_TX_HEX = "00"


class FakeTransaction:
    def __init__(self, tx_hex):
        self._tx_hex = tx_hex

    def serialize(self):
        return bytes.fromhex(self._tx_hex)


class FakeAccount:
    def __init__(self, tx_hex):
        self.tx_hex = tx_hex
        self.calls = []

    def get_transaction(self, key):
        self.calls.append(key)
        if self.tx_hex is None:
            return None
        return FakeTransaction(self.tx_hex)


def test_get_transaction_hex_accepts_valid_wallet_transaction(monkeypatch):
    account = FakeAccount(TX_HEX)

    def unexpected_request(*args, **kwargs):
        pytest.fail("ElectrumX should not be queried")

    monkeypatch.setattr(vu, "CACHE", {})
    monkeypatch.setattr(vu, "electrum_request", unexpected_request)

    result = vu._get_transaction_hex_for_beef(account, TXID)

    assert result == TX_HEX
    assert account.calls


def test_get_transaction_hex_rejects_invalid_wallet_and_uses_cache(monkeypatch):
    account = FakeAccount(BAD_TX_HEX)

    monkeypatch.setattr(
        vu,
        "CACHE",
        {TXID: {"hex": TX_HEX}},
    )

    def unexpected_request(*args, **kwargs):
        pytest.fail("ElectrumX should not be queried")

    monkeypatch.setattr(vu, "electrum_request", unexpected_request)

    result = vu._get_transaction_hex_for_beef(account, TXID)

    assert result == TX_HEX
    assert account.calls


def test_get_transaction_hex_rejects_invalid_cache_and_uses_electrumx(
    monkeypatch,
):
    monkeypatch.setattr(
        vu,
        "CACHE",
        {TXID: {"hex": BAD_TX_HEX}},
    )

    calls = []

    def fake_request(method, params):
        calls.append((method, params))
        return {"result": TX_HEX}

    monkeypatch.setattr(vu, "electrum_request", fake_request)

    result = vu._get_transaction_hex_for_beef(None, TXID)

    assert result == TX_HEX
    assert calls == [
        ("blockchain.transaction.get", [TXID]),
    ]


def test_get_transaction_hex_rejects_invalid_electrumx_response(monkeypatch):
    monkeypatch.setattr(vu, "CACHE", {})

    def fake_request(method, params):
        return {"result": BAD_TX_HEX}

    monkeypatch.setattr(vu, "electrum_request", fake_request)

    result = vu._get_transaction_hex_for_beef(None, TXID)

    assert result is None


def test_get_transaction_hex_accepts_valid_electrumx_response(monkeypatch):
    monkeypatch.setattr(vu, "CACHE", {})

    def fake_request(method, params):
        return {"result": TX_HEX}

    monkeypatch.setattr(vu, "electrum_request", fake_request)

    result = vu._get_transaction_hex_for_beef(None, TXID)

    assert result == TX_HEX


def test_build_dependency_chain_rejects_mismatched_subject_hex():
    with pytest.raises(ValueError, match="TXID/HEX mismatch"):
        vu._build_dependency_chain(
            account=None,
            subject_txid=TXID,
            subject_hex=BAD_TX_HEX,
            wallet_db_path=None,
        )


def test_build_dependency_chain_skips_invalid_parent_and_keeps_valid_parent(
    monkeypatch,
):
    invalid_parent_txid = "11" * 32
    valid_parent_txid = vu._txid_from_hex(TX_HEX)

    # Build a subject transaction with two inputs:
    # one references an invalid parent, the other a valid parent.
    subject_hex = (
        "01000000"                  # Version
        "02"                        # Two inputs
        + bytes.fromhex(invalid_parent_txid)[::-1].hex()
        + "00000000"                # Previous output index
        + "00"                      # Empty scriptSig
        + "ffffffff"                # Sequence
        + bytes.fromhex(valid_parent_txid)[::-1].hex()
        + "00000000"
        + "00"
        + "ffffffff"
        + "01"                      # One output
        + "0000000000000000"        # Output value
        + "00"                      # Empty scriptPubKey
        + "00000000"                # Locktime
    )

    subject_txid = vu._txid_from_hex(subject_hex)

    def fake_get_hex(account, txid):
        if txid == invalid_parent_txid:
            # Deliberately return bytes belonging to another TXID.
            return TX_HEX
        if txid == valid_parent_txid:
            return TX_HEX
        return None

    monkeypatch.setattr(
        vu,
        "_get_transaction_hex_for_beef",
        fake_get_hex,
    )
    monkeypatch.setattr(
        vu,
        "_get_wallet_tx_metadata",
        lambda *args: None,
    )
    monkeypatch.setattr(
        vu,
        "_get_proof_for_transaction",
        lambda *args, **kwargs: (None, -1),
    )

    result = vu._build_dependency_chain(
        account=None,
        subject_txid=subject_txid,
        subject_hex=subject_hex,
        wallet_db_path=None,
    )

    result_by_txid = {
        item["txid"]: item
        for item in result
    }

    # The invalid parent must not enter the transaction list.
    assert invalid_parent_txid not in result_by_txid

    # The valid parent and subject must both remain.
    assert valid_parent_txid in result_by_txid
    assert subject_txid in result_by_txid

    # The subject's dependency edges remain recorded, even though
    # one of the referenced parent transactions was rejected.
    subject_item = result_by_txid[subject_txid]
    assert {
        dependency["txid"]
        for dependency in subject_item["depends_on"]
    } == {
        invalid_parent_txid,
        valid_parent_txid,
    }

    # Subject remains last in the returned ordering.
    assert result[-1]["txid"] == subject_txid
