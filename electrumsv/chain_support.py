"""A selected chain-tip snapshot and transaction membership checks, independent of networking."""
from dataclasses import dataclass
from enum import Enum

from bitcoinx import MissingHeader, double_sha256


class CoinbaseStatus(Enum):
    UNVERIFIED = 'unverified'
    IMMATURE = 'immature'
    MATURE = 'mature'


@dataclass(frozen=True)
class ChainTip:
    chain: object
    height: int
    block_hash: bytes

    def header_at_height(self, height):
        """Resolve an ancestor only if this snapshot still identifies the same tip."""
        if height is None or not 0 < height <= self.height:
            return None
        try:
            if self.chain.header_at_height(self.height).hash == self.block_hash:
                return self.chain.header_at_height(height)
        except (MissingHeader, ValueError):
            pass
        return None

    @staticmethod
    def proof_matches(tx_hash, position, proof, header):
        if proof is None or position is None or proof.position != position or position < 0:
            return False
        root, index = tx_hash, position
        for sibling in proof.branch:
            if len(sibling) != 32:
                return False
            root = double_sha256(sibling + root if index & 1 else root + sibling)
            index >>= 1
        return index == 0 and root == header.merkle_root

    def contains(self, tx_hash, metadata, proof):
        """A stored proof must belong to an ancestor of this exact tip, not merely its height."""
        header = self.header_at_height(metadata.height)
        return header is not None and self.proof_matches(tx_hash, metadata.position, proof, header)
