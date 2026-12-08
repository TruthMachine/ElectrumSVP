# Transaction input inspection

ElectrumSVP 0.3.0 uses the account's existing previous-transaction retrieval
and checks parent hashes and output indexes. This follow-up keeps retrieved
parents and their display values in the dialog, separate from the transaction's
signing and export data. Unknown amounts stay unknown until the required data
is available. The dialog requests each missing parent once per attempt and offers Retry when online.
Closing it stops queued lookups. A running lookup may finish after the dialog
closes. Nonstandard scripts use the bitcoinX 0.9+ decoder API.
