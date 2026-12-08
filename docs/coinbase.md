# Coinbase eligibility on the selected chain

ElectrumSVP 0.3.0 already uses next-block maturity and checks branch membership
when receiving proofs. A stored settled flag can still survive a chain switch
until wallet reconciliation runs. Balance, coin selection and CPFP now check
the stored reward's proof against the currently selected chain. Transaction
construction and signing also recheck known direct coinbase inputs.

Offline, eligibility requires the stored wallet tip to resolve by hash in the
local headers. Both encodings used by prior releases are accepted and new
wallet shutdowns write the display-order hash. A reward remains ineligible
while its proof or the corresponding headers are unavailable. The release's
existing reorg and recovery jobs still own all database and network changes.
