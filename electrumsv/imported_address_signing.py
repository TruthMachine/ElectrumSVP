
"""Offline signing for imported-address P2PKH transaction inputs."""

import hashlib
from typing import NamedTuple, Sequence, Union

from bitcoinx import Ops, PrivateKey, Script, SigHash, pack_byte, push_item

from .constants import ScriptType
from .transaction import NO_SIGNATURE


class ImportedAddressSigningResult(NamedTuple):
    signed: int
    already_signed: int
    unmatched: int
    unsupported: int
    complete: bool


def _p2pkh_script(pubkey_bytes: bytes) -> bytes:
    """Build the standard P2PKH locking script for a public key."""
    pubkey_hash = hashlib.new(
        'ripemd160',
        hashlib.sha256(pubkey_bytes).digest()
    ).digest()

    return bytes(Script(
        pack_byte(Ops.OP_DUP) +
        pack_byte(Ops.OP_HASH160) +
        push_item(pubkey_hash) +
        pack_byte(Ops.OP_EQUALVERIFY) +
        pack_byte(Ops.OP_CHECKSIG)
    ))


def sign_imported_address_inputs(
        tx, wif: Union[str, Sequence[str]]) -> ImportedAddressSigningResult:
    """
    Sign matching imported-address P2PKH inputs using one or more WIF keys.

    Previous transactions must already be present in tx.context.prev_txs.
    No network access is performed.

    Missing or invalid previous transactions cause the operation to fail
    before any inputs are modified.
    """
    if isinstance(wif, str):
        wifs = [wif]
    else:
        wifs = list(wif)

    if not wifs:
        raise ValueError("No private keys were provided")

    # Map each P2PKH locking script to its corresponding signing key.
    # This also avoids processing duplicate keys.
    signing_keys = {}

    for wif_text in wifs:
        privkey = PrivateKey.from_WIF(wif_text)

        # Respect the compression flag encoded in the WIF.
        pubkey_bytes = privkey.public_key.to_bytes(
            compressed=privkey.is_compressed()
        )
        our_script = _p2pkh_script(pubkey_bytes)

        signing_keys.setdefault(
            our_script, (privkey, pubkey_bytes)
        )

    # Preflight every input before modifying the transaction.
    # We need each previous output to determine whether a key matches.
    previous_outputs = []

    for input_index, txin in enumerate(tx.inputs):
        prev_tx = tx.context.prev_txs.get(txin.prev_hash)

        if prev_tx is None:
            raise ValueError(
                f"Previous transaction is missing for input {input_index}"
            )

        if prev_tx.hash() != txin.prev_hash:
            raise ValueError(
                f"Previous transaction hash mismatch for input {input_index}"
            )

        if txin.prev_idx < 0 or txin.prev_idx >= len(prev_tx.outputs):
            raise ValueError(
                f"Previous output index is invalid for input {input_index}"
            )

        previous_outputs.append(prev_tx.outputs[txin.prev_idx])

    signed = 0
    already_signed = 0
    unmatched = 0
    unsupported = 0

    sighash_type = SigHash(SigHash.ALL | SigHash.FORKID)
    sighash_byte = pack_byte(int(sighash_type))

    for input_index, (txin, prev_output) in enumerate(
        zip(tx.inputs, previous_outputs)
    ):
        # This helper is specifically for imported-address P2PKH inputs.
        if (
            txin.script_type != ScriptType.P2PKH or
            txin.threshold != 1 or
            txin.x_pubkeys
        ):
            unsupported += 1
            continue

        if len(txin.signatures) != 1:
            unsupported += 1
            continue

        if txin.signatures[0] != NO_SIGNATURE:
            already_signed += 1
            continue

        # Match the actual previous output locking script against our keys.
        prev_script = bytes(prev_output.script_pubkey)
        signing_key = signing_keys.get(prev_script)

        if signing_key is None:
            unmatched += 1
            continue

        privkey, pubkey_bytes = signing_key

        # Use the value and locking script from the verified previous output.
        sighash = tx.signature_hash(
            input_index,
            prev_output.value,
            prev_script,
            sighash=sighash_type,
        )

        der_signature = privkey.sign(sighash, hasher=None)
        signature = der_signature + sighash_byte

        # Record the signature for transaction completeness tracking.
        txin.signatures[0] = signature

        # Imported-address inputs have no x_pubkeys, so XTxInput.to_bytes()
        # will preserve this manually constructed scriptSig.
        txin.script_sig = Script(
            push_item(signature) + push_item(pubkey_bytes)
        )

        # Keep the input's signing metadata consistent with the prevout.
        txin.value = prev_output.value

        signed += 1

    return ImportedAddressSigningResult(
        signed=signed,
        already_signed=already_signed,
        unmatched=unmatched,
        unsupported=unsupported,
        complete=tx.is_complete(),
    )
