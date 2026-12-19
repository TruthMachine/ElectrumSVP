import hashlib
import logging
import secrets
import aiohttp
import asyncio

from aiohttp_socks import ProxyConnector
from python_socks import ProxyType

from .bitcoin import address_from_string


logger = logging.getLogger(__name__)

BANANABLOCKS_API = "https://bananablocks.com/api/v1"
BANANABLOCKS_USER_AGENT = "ElectrumSVP-Decoy-Collector/1.0"
BANANABLOCKS_TIMEOUT = 20
BANANABLOCKS_REQUEST_DELAY = 1.0

BANANABLOCKS_LOOKBACK = 10_000
BANANABLOCKS_BATCH_SIZE = 50
BANANABLOCKS_MAX_REQUESTS_PER_RUN = 50
BANANABLOCKS_MAX_METADATA_REQUESTS_PER_RUN = 5

BANANABLOCKS_MAX_BLOCK_SIZE = 10_000_000
BANANABLOCKS_MAX_BLOCK_TRANSACTIONS = 10_000
BANANABLOCKS_TRANSACTIONS_PER_BLOCK = 20
BANANABLOCKS_MAX_CANDIDATES_PER_BLOCK = 3
BANANABLOCKS_MAX_PENDING_BLOCKS = 100


class RequestBudgetExceeded(Exception):
    """Raised when the collection run has used its HTTP request budget."""


class RequestBudget:
    """Track and pace all BananaBlocks HTTP attempts in one run."""

    def __init__(self, max_requests, delay):
        self.max_requests = max_requests
        self.delay = delay
        self.requests_made = 0

    async def acquire(self):
        if self.requests_made >= self.max_requests:
            raise RequestBudgetExceeded(
                "BananaBlocks request budget exhausted"
            )

        if self.requests_made:
            await asyncio.sleep(self.delay)

        # Count the attempt immediately before it is sent.
        self.requests_made += 1


class DecoyCollector:
    """Collect locally generated blank P2PKH decoy candidates."""

    def __init__(self, decoy_manager):
        self.decoy_manager = decoy_manager

    @staticmethod
    def generate_blank_candidate():
        """Generate a random P2PKH script with no known transaction history."""
        public_key_hash = secrets.token_bytes(20)

        script = (
            bytes.fromhex("76a914")
            + public_key_hash
            + bytes.fromhex("88ac")
        )

        return {
            "script": script.hex(),
            "script_hash": hashlib.sha256(script).digest()[::-1].hex(),
            "history_count": 0,
            "history_source": "local-random",
        }

    def collect_blank(self, count=1):
        """Generate and persist up to count new blank candidates."""
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            return 0

        added = 0

        for _ in range(count):
            candidate = self.generate_blank_candidate()

            if self.decoy_manager.add_candidate(candidate):
                added += 1

        logger.info("Collected %d new local blank decoys", added)
        return added

    async def fetch_json(self, session, url):
        """Fetch and decode a BananaBlocks JSON response."""
        budget = getattr(self, "_request_budget", None)

        if budget is not None:
            await budget.acquire()

        headers = {
            "User-Agent": BANANABLOCKS_USER_AGENT,
        }

        async with session.get(
            url,
            headers=headers,
            ssl=True,
        ) as response:
            response.raise_for_status()
            return await response.json()


    @staticmethod
    def _extract_p2pkh_outputs(transaction):
        """Extract valid P2PKH outputs from a decoded transaction."""
        if not isinstance(transaction, dict):
            return []

        outputs = transaction.get("vout")

        if not isinstance(outputs, list):
            return []

        candidates = []

        for output_index, output in enumerate(outputs):
            if not isinstance(output, dict):
                continue

            script_pubkey = output.get("scriptPubKey")

            if not isinstance(script_pubkey, dict):
                continue

            if script_pubkey.get("type") != "pubkeyhash":
                continue

            script_hex = script_pubkey.get("hex")

            if not isinstance(script_hex, str):
                continue

            try:
                script = bytes.fromhex(script_hex)
            except ValueError:
                continue

            if (
                len(script) != 25
                or not script.startswith(bytes.fromhex("76a914"))
                or not script.endswith(bytes.fromhex("88ac"))
            ):
                continue

            addresses = script_pubkey.get("addresses")

            if not isinstance(addresses, list) or not addresses:
                continue

            address = addresses[0]

            if not isinstance(address, str) or not address:
                continue

            try:
                address_script = address_from_string(address).to_script_bytes()
            except ValueError:
                continue

            if address_script != script:
                continue

            transaction_output_index = output.get("n")

            if (
                isinstance(transaction_output_index, bool)
                or not isinstance(transaction_output_index, int)
                or transaction_output_index < 0
            ):
                continue

            candidates.append({
                "script": script.hex(),
                "script_hash": (
                    hashlib.sha256(script).digest()[::-1].hex()
                ),
                "address": address,
                "output_index": transaction_output_index,
                "value": output.get("value"),
            })

        return candidates


    @staticmethod
    def _validate_address_history(history, block_height):
        """Return normalized history metadata, or None if it is unsuitable."""
        if not isinstance(history, dict):
            return None

        freshness = history.get("freshness")

        if not isinstance(freshness, dict):
            return None

        indexing = freshness.get("indexing")

        if not isinstance(indexing, dict):
            return None

        history_state = indexing.get("history_state")
        history_count = history.get("tx_count")
        indexed_height = indexing.get("indexed_height")
        committed_height = indexing.get("committed_height")

        if history_state != "ready":
            return None

        if (
            isinstance(history_count, bool)
            or not isinstance(history_count, int)
            or not 1 <= history_count <= 10
        ):
            return None

        heights = (block_height, indexed_height, committed_height)

        if any(
            isinstance(height, bool)
            or not isinstance(height, int)
            or height < 0
            for height in heights
        ):
            return None

        if (
            indexed_height < block_height
            or committed_height < block_height
        ):
            return None

        return {
            "history_count": history_count,
            "history_state": history_state,
            "history_indexed_height": indexed_height,
            "history_committed_height": committed_height,
        }


    async def process_pending_blocks(self, session):
        """Process selected transactions, preserving progress on request errors."""
        blocks = self.decoy_manager.get_pending_blocks(
            limit=BANANABLOCKS_MAX_PENDING_BLOCKS
        )

        transactions_processed = 0

        for block in blocks:
            block_height = block["block_height"]
            selected_indexes = block["selected_indexes"]
            next_index = block["next_index"]

            if (
                isinstance(next_index, bool)
                or not isinstance(next_index, int)
                or next_index < 0
                or next_index > len(selected_indexes)
            ):
                logger.warning(
                    "Invalid pending transaction progress for block %d",
                    block_height,
                )
                continue

            block_failed = False

            while next_index < len(selected_indexes):
                if (
                    self.decoy_manager.count_historical_candidates(
                        block_height
                    ) >= BANANABLOCKS_MAX_CANDIDATES_PER_BLOCK
                ):
                    next_index = len(selected_indexes)
                    self.decoy_manager.update_pending_block(
                        block_height,
                        next_index=next_index,
                    )
                    break

                transaction_index = selected_indexes[next_index]

                if (
                    isinstance(transaction_index, bool)
                    or not isinstance(transaction_index, int)
                    or transaction_index < 0
                ):
                    logger.warning(
                        "Invalid transaction index in pending block %d",
                        block_height,
                    )
                    block_failed = True
                    break

                transaction_url = (
                    f"{BANANABLOCKS_API}/bsv/main/block/height/"
                    f"{block_height}/txindex/{transaction_index}"
                )

                try:
                    transaction = await self.fetch_json(
                        session,
                        transaction_url,
                    )

                    if not isinstance(transaction, dict):
                        raise ValueError(
                            "Invalid BananaBlocks transaction response"
                        )

                    txid = transaction.get("txid")

                    if not isinstance(txid, str) or not txid:
                        raise ValueError(
                            "BananaBlocks transaction response has no txid"
                        )

                    outputs = self._extract_p2pkh_outputs(transaction)

                    for output in outputs:
                        if (
                            self.decoy_manager.count_historical_candidates(
                                block_height
                            ) >= BANANABLOCKS_MAX_CANDIDATES_PER_BLOCK
                        ):
                            break

                        address_url = (
                            f"{BANANABLOCKS_API}/address/"
                            f"{output['address']}"
                        )

                        history = await self.fetch_json(
                            session,
                            address_url,
                        )

                        history_metadata = (
                            self._validate_address_history(
                                history,
                                block_height,
                            )
                        )

                        if history_metadata is None:
                            freshness = (
                                history.get("freshness", {})
                                if isinstance(history, dict) else {}
                            )
                            indexing = (
                                freshness.get("indexing", {})
                                if isinstance(freshness, dict) else {}
                            )

                            if (
                                not isinstance(indexing, dict)
                                or indexing.get("history_state") != "ready"
                            ):
                                raise ValueError(
                                    "BananaBlocks address history is not ready"
                                )

                            # Ready history outside the eligible count range.
                            continue

                        candidate = {
                            "script_hash": output["script_hash"],
                            "script": output["script"],
                            "address": output["address"],
                            "txid": txid,
                            "block_height": block_height,
                            "output_index": output["output_index"],
                            "value": output["value"],
                            "history_source": "BananaBlocks",
                            **history_metadata,
                        }

                        self.decoy_manager.add_candidate(candidate)

                    next_index += 1
                    self.decoy_manager.update_pending_block(
                        block_height,
                        next_index=next_index,
                    )
                    transactions_processed += 1

                except asyncio.CancelledError:
                    raise

                except RequestBudgetExceeded:
                    logger.info(
                        "BananaBlocks request budget exhausted; "
                        "pending block %d retained at index %d",
                        block_height,
                        next_index,
                    )
                    block_failed = True
                    break

                except Exception:
                    logger.exception(
                        "BananaBlocks transaction processing failed "
                        "at block %d index %d; checkpoint retained",
                        block_height,
                        transaction_index,
                    )
                    block_failed = True
                    break

            if block_failed:
                # Do not attempt later blocks after a failed request.
                break

            if next_index == len(selected_indexes):
                self.decoy_manager.update_pending_block(
                    block_height,
                    next_index=next_index,
                    completed=True,
                )

        logger.info(
            "BananaBlocks processed %d selected transactions this run",
            transactions_processed,
        )

        return transactions_processed


    async def collect_historical(self, local_height, proxy=None):
        """Run historical collection using a managed, verified HTTPS session."""
        if (
            isinstance(local_height, bool)
            or not isinstance(local_height, int)
            or local_height <= 0
        ):
            logger.warning(
                "Skipping historical decoy collection: "
                "local chain height unavailable"
            )
            return 0

        timeout = aiohttp.ClientTimeout(
            total=BANANABLOCKS_TIMEOUT
        )

        self._request_budget = RequestBudget(
            BANANABLOCKS_MAX_REQUESTS_PER_RUN,
            BANANABLOCKS_REQUEST_DELAY,
        )

        try:
            connector = None

            if proxy is not None:
                proxy_types = {
                    "SOCKS4": ProxyType.SOCKS4,
                    "SOCKS5": ProxyType.SOCKS5,
                }
                proxy_type = proxy_types.get(proxy.kind())

                if proxy_type is None:
                    raise ValueError(
                        f"Unsupported decoy collector proxy type: {proxy.kind()}"
                    )

                connector = ProxyConnector(
                    host=proxy.host(),
                    port=proxy.port(),
                    proxy_type=proxy_type,
                    username=proxy.username() or None,
                    password=proxy.password() or None,
                    rdns=True,
                )

            async with aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
            ) as session:
                metadata_requests = await self.collect_block_metadata(
                    session,
                    local_height,
                )

                await self.process_pending_blocks(session)

                return metadata_requests
        finally:
            del self._request_budget


    async def discover_block_batch(
        self,
        session,
        cursor,
        start_height,
        request_count,
    ):
        """Fetch and validate one backwards block-metadata batch."""
        if request_count >= BANANABLOCKS_MAX_METADATA_REQUESTS_PER_RUN:
            return None

        limit = min(
            BANANABLOCKS_BATCH_SIZE,
            cursor - start_height + 1,
        )

        if limit <= 0:
            return None

        url = (
            f"{BANANABLOCKS_API}/blocks"
            f"?from={cursor}&limit={limit}"
        )

        records = await self.fetch_json(session, url)

        if not isinstance(records, list):
            raise ValueError("Invalid BananaBlocks block-list response")

        valid_blocks = {}

        for block in records:
            if not isinstance(block, dict):
                continue

            height = block.get("height")

            if (
                isinstance(height, bool)
                or not isinstance(height, int)
                or height < start_height
                or height > cursor
            ):
                continue

            valid_blocks[height] = block

        if not valid_blocks:
            raise ValueError("No valid block heights returned")

        expected_heights = list(
            range(cursor, max(start_height, cursor - limit + 1) - 1, -1)
        )

        returned_heights = sorted(valid_blocks.keys(), reverse=True)

        if returned_heights != expected_heights:
            raise ValueError(
                "Incomplete BananaBlocks block-list response: "
                f"expected {expected_heights[0]} through "
                f"{expected_heights[-1]}, received "
                f"{returned_heights}"
            )

        return valid_blocks


    async def collect_block_metadata(self, session, local_height):
        """Discover block metadata in bounded, resumable batches."""
        if (
            isinstance(local_height, bool)
            or not isinstance(local_height, int)
            or local_height <= 0
        ):
            logger.warning(
                "Skipping decoy collection: local chain height unavailable"
            )
            return 0

        state = self.decoy_manager.get_collection_state()

        if state is None:
            end_height = local_height
            start_height = max(
                0,
                end_height - BANANABLOCKS_LOOKBACK + 1,
            )
            cursor = end_height

            self.decoy_manager.save_collection_state(
                start_height=start_height,
                end_height=end_height,
                next_height=cursor,
            )

            logger.info(
                "Starting BananaBlocks metadata discovery: "
                "heights %d to %d",
                start_height,
                end_height,
            )

        else:
            if state["completed"]:
                logger.info(
                    "BananaBlocks metadata discovery already completed"
                )

                selected_count = (
                    self.decoy_manager.select_pending_blocks(
                        max_blocks=BANANABLOCKS_MAX_PENDING_BLOCKS,
                        transactions_per_block=(
                            BANANABLOCKS_TRANSACTIONS_PER_BLOCK
                        ),
                    )
                )

                logger.info(
                    "BananaBlocks global selection completed; "
                    "%d pending blocks added",
                    selected_count,
                )

                return 0

            start_height = state["start_height"]
            end_height = state["end_height"]
            cursor = state["next_height"]

            logger.info(
                "Resuming BananaBlocks metadata discovery at height %d",
                cursor,
            )

        requests_made = 0

        while (
            cursor >= start_height
            and requests_made < BANANABLOCKS_MAX_METADATA_REQUESTS_PER_RUN
        ):
            try:
                # Direct metadata tests have no run budget, so retain
                # their existing pacing. Production requests are paced
                # centrally by RequestBudget in fetch_json.
                if (
                    requests_made
                    and getattr(self, "_request_budget", None) is None
                ):
                    await asyncio.sleep(BANANABLOCKS_REQUEST_DELAY)

                blocks = await self.discover_block_batch(
                    session,
                    cursor,
                    start_height,
                    requests_made,
                )

                if not blocks:
                    break

                metadata_batch = []

                for block in blocks.values():
                    height = block.get("height")
                    block_size = block.get("size")
                    tx_count = block.get("tx_count")

                    values = (height, block_size, tx_count)

                    if any(
                        isinstance(value, bool)
                        or not isinstance(value, int)
                        for value in values
                    ):
                        continue

                    if height < 0 or block_size < 1 or tx_count < 1:
                        continue

                    metadata_batch.append({
                        "height": height,
                        "size": block_size,
                        "tx_count": tx_count,
                    })

                # Persist metadata before advancing the checkpoint.
                if metadata_batch:
                    self.decoy_manager.add_block_metadata_batch(
                        metadata_batch
                    )

                lowest_height = min(blocks)
                cursor = lowest_height - 1

                completed = cursor < start_height

                self.decoy_manager.save_collection_state(
                    start_height=start_height,
                    end_height=end_height,
                    next_height=cursor,
                    completed=completed,
                )

                requests_made += 1

                logger.info(
                    "Discovered %d block metadata records; "
                    "next height: %d",
                    len(blocks),
                    cursor,
                )

                if completed:
                    logger.info(
                        "BananaBlocks metadata discovery completed"
                    )

                    selected_count = (
                        self.decoy_manager.select_pending_blocks(
                            max_blocks=BANANABLOCKS_MAX_PENDING_BLOCKS,
                            transactions_per_block=(
                                BANANABLOCKS_TRANSACTIONS_PER_BLOCK
                            ),
                        )
                    )

                    logger.info(
                        "BananaBlocks global selection completed; "
                        "%d pending blocks added",
                        selected_count,
                    )

                    break

            except asyncio.CancelledError:
                raise

            except Exception:
                logger.exception(
                    "BananaBlocks metadata discovery failed at height %d; "
                    "checkpoint retained",
                    cursor,
                )
                break

        logger.info(
            "BananaBlocks metadata discovery made %d requests this run",
            requests_made,
        )

        return requests_made
