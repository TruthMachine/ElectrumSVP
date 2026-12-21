import hashlib
import json
import logging
import os
import random
import sqlite3
import hmac

logger = logging.getLogger(__name__)


class DecoyManager:
    """Loads, validates and persistently stores independently collected decoys."""

    POOL_FILENAMES = (
        "low_history.json",
        "medium_history.json",
        "blank_history.json",
    )

    def __init__(self, database_path=None, pool_dir="decoy_pool"):
        # An explicit database path is supplied by Network.
        # The in-memory fallback keeps standalone use and tests isolated.
        self.database_path = database_path or ":memory:"
        self.pool_dir = pool_dir
        self.candidates = []
        self._schema_ready = False
        self._memory_connection = (
            sqlite3.connect(":memory:")
            if self.database_path == ":memory:"
            else None
        )

    @staticmethod
    def _validate_script(candidate):
        try:
            script = bytes.fromhex(candidate["script"])
            script_hash = candidate["script_hash"]

            if not isinstance(script_hash, str):
                return False
            if len(script_hash) != 64:
                return False
            if len(script) != 25:
                return False
            if not script.startswith(bytes.fromhex("76a914")):
                return False
            if not script.endswith(bytes.fromhex("88ac")):
                return False

            calculated_hash = hashlib.sha256(script).digest()[::-1].hex()
            return calculated_hash == script_hash

        except (KeyError, TypeError, ValueError):
            return False

    @staticmethod
    def _validate_metadata(candidate, filename=None):
        history_count = candidate.get("history_count")

        if isinstance(history_count, bool) or not isinstance(history_count, int):
            return False
        if not 0 <= history_count <= 10:
            return False

        history_source = candidate.get("history_source")

        if history_source == "local-random":
            if history_count != 0:
                return False

        elif history_source == "BananaBlocks":
            if not 1 <= history_count <= 10:
                return False

            if candidate.get("history_state") != "ready":
                return False

            block_height = candidate.get("block_height")
            indexed_height = candidate.get("history_indexed_height")
            committed_height = candidate.get("history_committed_height")

            heights = (
                block_height,
                indexed_height,
                committed_height,
            )

            if any(
                isinstance(height, bool) or not isinstance(height, int)
                or height < 0
                for height in heights
            ):
                return False

            if (
                indexed_height < block_height
                or committed_height < block_height
            ):
                return False

        else:
            return False

        if filename == "blank_history.json":
            if history_count != 0:
                return False
        elif filename == "low_history.json":
            if not 1 <= history_count <= 2:
                return False
        elif filename == "medium_history.json":
            if not 3 <= history_count <= 10:
                return False

        return True

    @staticmethod
    def _category_for(history_count):
        if history_count == 0:
            return "blank"
        if history_count <= 2:
            return "low"
        return "medium"

    def add_candidate(self, candidate):
        """Validate and persist one independently collected decoy candidate."""
        if not isinstance(candidate, dict):
            return False

        if not self._validate_script(candidate):
            logger.warning("Rejecting decoy candidate with invalid script")
            return False

        if not self._validate_metadata(candidate):
            logger.warning("Rejecting decoy candidate with invalid metadata")
            return False

        history_count = candidate["history_count"]
        category = self._category_for(history_count)

        connection = self._connect()

        try:
            self._ensure_schema(connection)

            cursor = connection.execute("""
                INSERT INTO decoy_scripts (
                    script_hash, candidate_json, history_count, category
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(script_hash) DO NOTHING
            """, (
                candidate["script_hash"],
                json.dumps(candidate, separators=(",", ":")),
                history_count,
                category,
            ))

            connection.commit()

            if cursor.rowcount:
                self.candidates = [
                    item for item in self.candidates
                    if item["script_hash"] != candidate["script_hash"]
                ]
                self.candidates.append(candidate)
                logger.info(
                    "Stored new %s decoy candidate",
                    category,
                )
                return True

            return False

        except sqlite3.Error:
            logger.exception("Could not store decoy candidate")
            raise

        finally:
            if self.database_path != ":memory:":
                connection.close()

    def _connect(self):
        if self.database_path == ":memory:":
            return self._memory_connection

        directory = os.path.dirname(os.path.abspath(self.database_path))
        os.makedirs(directory, exist_ok=True)

        return sqlite3.connect(self.database_path)

    def _ensure_schema(self, connection):
        if self._schema_ready:
            return

        connection.execute("""
            CREATE TABLE IF NOT EXISTS decoy_scripts (
                script_hash TEXT PRIMARY KEY,
                candidate_json TEXT NOT NULL,
                history_count INTEGER NOT NULL,
                category TEXT NOT NULL,
                imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_decoy_history_count
            ON decoy_scripts(history_count)
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS decoy_collection_state (
                collector TEXT PRIMARY KEY,
                start_height INTEGER NOT NULL,
                end_height INTEGER NOT NULL,
                next_height INTEGER NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS decoy_pending_blocks (
                block_height INTEGER PRIMARY KEY,
                block_size INTEGER NOT NULL,
                tx_count INTEGER NOT NULL,
                selected_indexes TEXT NOT NULL,
                next_index INTEGER NOT NULL DEFAULT 0
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS decoy_block_metadata (
                block_height INTEGER PRIMARY KEY,
                block_size INTEGER NOT NULL,
                tx_count INTEGER NOT NULL
            )
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS decoy_selection_state (
                collector TEXT PRIMARY KEY,
                completed INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        connection.commit()
        self._schema_ready = True

    def get_collection_state(self, collector="BananaBlocks"):
        """Return the saved collection checkpoint, if one exists."""
        connection = self._connect()

        try:
            self._ensure_schema(connection)

            row = connection.execute("""
                SELECT start_height, end_height, next_height, completed
                FROM decoy_collection_state
                WHERE collector = ?
            """, (collector,)).fetchone()

            if row is None:
                return None

            return {
                "start_height": row[0],
                "end_height": row[1],
                "next_height": row[2],
                "completed": bool(row[3]),
            }

        finally:
            if self.database_path != ":memory:":
                connection.close()

    def save_collection_state(
        self,
        start_height,
        end_height,
        next_height,
        completed=False,
        collector="BananaBlocks",
    ):
        """Persist collection progress."""
        heights = (start_height, end_height, next_height)

        if any(
            isinstance(height, bool) or not isinstance(height, int)
            for height in heights
        ):
            raise ValueError("Collection heights must be integers")

        if start_height < 0 or end_height < start_height:
            raise ValueError("Invalid collection height range")

        if not start_height - 1 <= next_height <= end_height:
            raise ValueError("Next height is outside the collection range")

        if not isinstance(completed, bool):
            raise ValueError("Completed must be a boolean")

        connection = self._connect()

        try:
            self._ensure_schema(connection)

            connection.execute("""
                INSERT INTO decoy_collection_state (
                    collector,
                    start_height,
                    end_height,
                    next_height,
                    completed,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(collector) DO UPDATE SET
                    start_height = excluded.start_height,
                    end_height = excluded.end_height,
                    next_height = excluded.next_height,
                    completed = excluded.completed,
                    updated_at = CURRENT_TIMESTAMP
            """, (
                collector,
                start_height,
                end_height,
                next_height,
                int(completed),
            ))

            connection.commit()

        finally:
            if self.database_path != ":memory:":
                connection.close()

    def add_block_metadata_batch(self, blocks):
        """Persist a batch of eligible block metadata."""
        if not isinstance(blocks, list):
            raise ValueError("Block metadata must be supplied as a list")

        rows = []

        for block in blocks:
            if not isinstance(block, dict):
                raise ValueError("Each block metadata record must be a dictionary")

            height = block.get("height")
            block_size = block.get("size")
            tx_count = block.get("tx_count")

            values = (height, block_size, tx_count)

            if any(
                isinstance(value, bool) or not isinstance(value, int)
                for value in values
            ):
                raise ValueError("Block metadata fields must be integers")

            if height < 0 or block_size < 1 or tx_count < 1:
                raise ValueError("Invalid block metadata values")

            rows.append((height, block_size, tx_count))

        if not rows:
            return 0

        connection = self._connect()

        try:
            self._ensure_schema(connection)

            cursor = connection.executemany("""
                INSERT INTO decoy_block_metadata (
                    block_height,
                    block_size,
                    tx_count
                )
                VALUES (?, ?, ?)
                ON CONFLICT(block_height) DO NOTHING
            """, rows)

            connection.commit()
            return cursor.rowcount

        finally:
            if self.database_path != ":memory:":
                connection.close()

    def get_block_metadata(self):
        """Return all staged block metadata in height order."""
        connection = self._connect()

        try:
            self._ensure_schema(connection)

            rows = connection.execute("""
                SELECT block_height, block_size, tx_count
                FROM decoy_block_metadata
                ORDER BY block_height
            """).fetchall()

            return [
                {
                    "height": row[0],
                    "size": row[1],
                    "tx_count": row[2],
                }
                for row in rows
            ]

        finally:
            if self.database_path != ":memory:":
                connection.close()


    def select_pending_blocks(
        self,
        max_blocks=100,
        transactions_per_block=20,
        collector="BananaBlocks",
        rng=None,
    ):
        """Select pending blocks from all staged metadata exactly once."""
        if (
            isinstance(max_blocks, bool)
            or not isinstance(max_blocks, int)
            or max_blocks <= 0
        ):
            raise ValueError("Maximum block count must be a positive integer")

        if (
            isinstance(transactions_per_block, bool)
            or not isinstance(transactions_per_block, int)
            or transactions_per_block <= 0
        ):
            raise ValueError(
                "Transactions per block must be a positive integer"
            )

        if rng is None:
            rng = random.SystemRandom()

        connection = self._connect()

        try:
            self._ensure_schema(connection)
            connection.execute("BEGIN IMMEDIATE")

            state = connection.execute("""
                SELECT completed
                FROM decoy_selection_state
                WHERE collector = ?
            """, (collector,)).fetchone()

            if state is not None and state[0]:
                connection.commit()
                return 0

            rows = connection.execute("""
                SELECT block_height, block_size, tx_count
                FROM decoy_block_metadata
            """).fetchall()

            eligible = []

            for height, block_size, tx_count in rows:
                if (
                    isinstance(height, bool)
                    or not isinstance(height, int)
                    or isinstance(block_size, bool)
                    or not isinstance(block_size, int)
                    or isinstance(tx_count, bool)
                    or not isinstance(tx_count, int)
                ):
                    continue

                if height < 0 or block_size <= 0 or tx_count <= 0:
                    continue

                if block_size > 10_000_000:
                    continue

                if tx_count > 10_000:
                    continue

                eligible.append({
                    "height": height,
                    "size": block_size,
                    "tx_count": tx_count,
                })

            eligible.sort(
                key=lambda block: (
                    block["tx_count"],
                    block["size"],
                    block["height"],
                )
            )

            midpoint = (len(eligible) + 1) // 2
            smaller_pool = eligible[:midpoint]
            larger_pool = eligible[midpoint:]

            selected_blocks = []

            selection_count = min(max_blocks, len(eligible))

            for _ in range(selection_count):
                prefer_smaller = rng.random() < 0.70

                preferred_pool = (
                    smaller_pool if prefer_smaller else larger_pool
                )
                fallback_pool = (
                    larger_pool if prefer_smaller else smaller_pool
                )

                if preferred_pool:
                    block = preferred_pool.pop(
                        rng.randrange(len(preferred_pool))
                    )
                elif fallback_pool:
                    block = fallback_pool.pop(
                        rng.randrange(len(fallback_pool))
                    )
                else:
                    break

                selected_blocks.append(block)

            inserted_count = 0

            for block in selected_blocks:
                tx_count = block["tx_count"]

                # Transaction index zero is the coinbase transaction.
                available_indexes = range(1, tx_count)

                if not available_indexes:
                    continue

                sample_count = min(
                    transactions_per_block,
                    tx_count - 1,
                )

                selected_indexes = rng.sample(
                    available_indexes,
                    sample_count,
                )

                cursor = connection.execute("""
                    INSERT INTO decoy_pending_blocks (
                        block_height,
                        block_size,
                        tx_count,
                        selected_indexes,
                        next_index
                    )
                    VALUES (?, ?, ?, ?, 0)
                    ON CONFLICT(block_height) DO NOTHING
                """, (
                    block["height"],
                    block["size"],
                    tx_count,
                    json.dumps(selected_indexes),
                ))

                inserted_count += cursor.rowcount

            connection.execute("""
                INSERT INTO decoy_selection_state (
                    collector,
                    completed,
                    updated_at
                )
                VALUES (?, 1, CURRENT_TIMESTAMP)
                ON CONFLICT(collector) DO UPDATE SET
                    completed = 1,
                    updated_at = CURRENT_TIMESTAMP
            """, (collector,))

            connection.commit()
            return inserted_count

        except Exception:
            connection.rollback()
            raise

        finally:
            if self.database_path != ":memory:":
                connection.close()


    def add_pending_block(
        self,
        block_height,
        block_size,
        tx_count,
        selected_indexes,
    ):
        """Persist a block and its selected transaction indexes."""
        values = (block_height, block_size, tx_count)

        if any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in values
        ):
            raise ValueError("Block metadata must contain integers")

        if block_height < 0 or block_size < 0 or tx_count < 1:
            raise ValueError("Invalid pending block metadata")

        if not isinstance(selected_indexes, list) or not selected_indexes:
            raise ValueError("Selected transaction indexes must be a non-empty list")

        if any(
            isinstance(index, bool) or not isinstance(index, int)
            or index < 0 or index >= tx_count
            for index in selected_indexes
        ):
            raise ValueError("Invalid selected transaction index")

        if len(set(selected_indexes)) != len(selected_indexes):
            raise ValueError("Selected transaction indexes must be unique")

        connection = self._connect()

        try:
            self._ensure_schema(connection)

            cursor = connection.execute("""
                INSERT INTO decoy_pending_blocks (
                    block_height,
                    block_size,
                    tx_count,
                    selected_indexes,
                    next_index
                )
                VALUES (?, ?, ?, ?, 0)
                ON CONFLICT(block_height) DO NOTHING
            """, (
                block_height,
                block_size,
                tx_count,
                json.dumps(selected_indexes),
            ))

            connection.commit()
            return cursor.rowcount > 0

        finally:
            if self.database_path != ":memory:":
                connection.close()

    def get_pending_blocks(self, limit=10):
        """Return unfinished blocks in height order."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit <= 0
        ):
            raise ValueError("Pending block limit must be a positive integer")

        connection = self._connect()

        try:
            self._ensure_schema(connection)

            rows = connection.execute("""
                SELECT
                    block_height,
                    block_size,
                    tx_count,
                    selected_indexes,
                    next_index
                FROM decoy_pending_blocks
                ORDER BY block_height
                LIMIT ?
            """, (limit,)).fetchall()

            pending_blocks = []

            for row in rows:
                try:
                    selected_indexes = json.loads(row[3])
                except (TypeError, json.JSONDecodeError):
                    logger.warning(
                        "Ignoring pending block with invalid transaction indexes"
                    )
                    continue

                if not isinstance(selected_indexes, list):
                    continue

                pending_blocks.append({
                    "block_height": row[0],
                    "block_size": row[1],
                    "tx_count": row[2],
                    "selected_indexes": selected_indexes,
                    "next_index": row[4],
                })

            return pending_blocks

        finally:
            if self.database_path != ":memory:":
                connection.close()

    def update_pending_block(
        self,
        block_height,
        next_index,
        completed=False,
    ):
        """Advance a pending block or delete it when processing is finished."""
        if (
            isinstance(block_height, bool)
            or not isinstance(block_height, int)
            or block_height < 0
        ):
            raise ValueError("Block height must be a non-negative integer")

        if (
            isinstance(next_index, bool)
            or not isinstance(next_index, int)
            or next_index < 0
        ):
            raise ValueError("Next index must be a non-negative integer")

        if not isinstance(completed, bool):
            raise ValueError("Completed must be a boolean")

        connection = self._connect()

        try:
            self._ensure_schema(connection)

            row = connection.execute("""
                SELECT selected_indexes, next_index
                FROM decoy_pending_blocks
                WHERE block_height = ?
            """, (block_height,)).fetchone()

            if row is None:
                return False

            try:
                selected_indexes = json.loads(row[0])
            except (TypeError, json.JSONDecodeError):
                raise ValueError("Stored transaction indexes are invalid")

            if not isinstance(selected_indexes, list):
                raise ValueError("Stored transaction indexes are invalid")

            stored_next_index = row[1]

            if (
                isinstance(stored_next_index, bool)
                or not isinstance(stored_next_index, int)
                or stored_next_index < 0
                or stored_next_index > len(selected_indexes)
            ):
                raise ValueError("Stored transaction progress is invalid")

            if next_index > len(selected_indexes):
                raise ValueError(
                    "Next index exceeds selected transaction count"
                )

            if completed:
                if next_index != len(selected_indexes):
                    raise ValueError(
                        "Cannot complete block before all indexes are processed"
                    )

                if stored_next_index != len(selected_indexes):
                    raise ValueError(
                        "Cannot delete block before stored progress is complete"
                    )

                cursor = connection.execute("""
                    DELETE FROM decoy_pending_blocks
                    WHERE block_height = ?
                """, (block_height,))

            else:
                cursor = connection.execute("""
                    UPDATE decoy_pending_blocks
                    SET next_index = ?
                    WHERE block_height = ?
                """, (next_index, block_height))

            connection.commit()
            return cursor.rowcount > 0

        finally:
            if self.database_path != ":memory:":
                connection.close()

    def _import_json_pool(self, connection):
        imported_count = 0

        for filename in self.POOL_FILENAMES:
            path = os.path.join(self.pool_dir, filename)

            if not os.path.isfile(path):
                logger.warning("Decoy pool file missing: %s", path)
                continue

            try:
                with open(path, "r", encoding="utf-8") as pool_file:
                    entries = json.load(pool_file)
            except (OSError, json.JSONDecodeError) as error:
                logger.warning("Could not load %s: %s", path, error)
                continue

            if not isinstance(entries, list):
                logger.warning("Invalid decoy pool format: %s", path)
                continue

            for candidate in entries:
                if not isinstance(candidate, dict):
                    continue
                if not self._validate_script(candidate):
                    logger.warning(
                        "Rejecting invalid decoy candidate in %s", filename
                    )
                    continue
                if not self._validate_metadata(candidate, filename):
                    logger.warning(
                        "Rejecting candidate with invalid history metadata in %s",
                        filename,
                    )
                    continue

                history_count = candidate["history_count"]
                category = self._category_for(history_count)

                try:
                    cursor = connection.execute("""
                        INSERT INTO decoy_scripts (
                            script_hash, candidate_json, history_count, category
                        )
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(script_hash) DO NOTHING
                    """, (
                        candidate["script_hash"],
                        json.dumps(candidate, separators=(",", ":")),
                        history_count,
                        category,
                    ))

                    imported_count += cursor.rowcount

                except sqlite3.Error:
                    logger.exception("Could not store decoy candidate")

        connection.commit()

        if imported_count:
            logger.info(
                "Imported %d new decoy candidates from JSON",
                imported_count,
            )

    def load_pool(self, import_json=False):
        """Load validated candidates from SQLite.

        JSON research pools are imported only when explicitly requested.
        """
        connection = self._connect()

        try:
            self._ensure_schema(connection)

            if import_json:
                self._import_json_pool(connection)

            rows = connection.execute("""
                SELECT candidate_json
                FROM decoy_scripts
                ORDER BY imported_at, script_hash
            """).fetchall()

            candidates = []
            seen = set()

            for (candidate_json,) in rows:
                try:
                    candidate = json.loads(candidate_json)
                except (TypeError, json.JSONDecodeError):
                    continue

                if not isinstance(candidate, dict):
                    continue
                if not self._validate_script(candidate):
                    continue
                if not self._validate_metadata(candidate):
                    continue

                script_hash = candidate["script_hash"]
                if script_hash in seen:
                    continue

                seen.add(script_hash)
                candidates.append(candidate)

            self.candidates = candidates

        finally:
            if self.database_path != ":memory:":
                connection.close()

        logger.info("Loaded %d validated decoy scripts", len(self.candidates))

        return len(self.candidates)


    def count_historical_candidates(self, block_height=None):
        """Count stored historical candidates, optionally for one block."""
        connection = self._connect()

        try:
            self._ensure_schema(connection)

            if block_height is None:
                row = connection.execute("""
                    SELECT COUNT(*)
                    FROM decoy_scripts
                    WHERE history_count BETWEEN 1 AND 10
                """).fetchone()
            else:
                if (
                    isinstance(block_height, bool)
                    or not isinstance(block_height, int)
                    or block_height < 0
                ):
                    raise ValueError(
                        "Block height must be a non-negative integer"
                    )

                row = connection.execute("""
                    SELECT COUNT(*)
                    FROM decoy_scripts
                    WHERE history_count BETWEEN 1 AND 10
                    AND json_extract(
                        candidate_json, '$.block_height'
                    ) = ?
                """, (block_height,)).fetchone()

            return row[0]

        finally:
            if self.database_path != ":memory:":
                connection.close()


    def select(self, count=10):
        if count <= 0:
            return []

        if not self.candidates:
            self.load_pool()

        if not self.candidates:
            return []

        selected = []
        selected_hashes = set()

        groups = (
            ([item for item in self.candidates
              if 1 <= item["history_count"] <= 2], 2),
            ([item for item in self.candidates
              if 3 <= item["history_count"] <= 10], 1),
            ([item for item in self.candidates
              if item["history_source"] == "local-random"], 1),
        )

        for candidates, desired in groups:
            remaining_slots = count - len(selected)
            if remaining_slots <= 0:
                break

            available = [
                item for item in candidates
                if item["script_hash"] not in selected_hashes
            ]
            amount = min(desired, remaining_slots, len(available))

            if amount:
                chosen = random.sample(available, amount)
                selected.extend(chosen)
                selected_hashes.update(
                    item["script_hash"] for item in chosen
                )

        # Prefer additional historical candidates over additional blanks.
        remaining_historical = [
            item for item in self.candidates
            if item["history_source"] == "BananaBlocks"
            and item["script_hash"] not in selected_hashes
        ]

        remaining_slots = count - len(selected)
        amount = min(remaining_slots, len(remaining_historical))

        if amount:
            chosen = random.sample(remaining_historical, amount)
            selected.extend(chosen)
            selected_hashes.update(
                item["script_hash"] for item in chosen
            )

        # Use additional local blanks only when historical candidates run out.
        remaining_blanks = [
            item for item in self.candidates
            if item["history_source"] == "local-random"
            and item["script_hash"] not in selected_hashes
        ]

        remaining_slots = count - len(selected)
        amount = min(remaining_slots, len(remaining_blanks))

        if amount:
            selected.extend(random.sample(remaining_blanks, amount))

        return selected

    def select_hashes(self, count=10):
        return [
            candidate["script_hash"]
            for candidate in self.select(count)
        ]

    def select_hashes_for_wallet(self, secret, server_identity, count=10):
        """Select deterministic decoys for one wallet and server."""
        if not isinstance(secret, bytes) or len(secret) != 32:
            raise ValueError("Decoy subscription secret must be 32 bytes")

        if count <= 0:
            return []

        if not self.candidates:
            self.load_pool()

        if not self.candidates:
            return []

        # Encode the server identity unambiguously and consistently.
        identity_bytes = json.dumps(
            server_identity,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("ascii")

        domain = b"ElectrumSVP decoy subscriptions v1\0"
        prefix = (
            domain
            + len(identity_bytes).to_bytes(4, "big")
            + identity_bytes
        )

        def rank(candidate):
            script_hash = bytes.fromhex(candidate["script_hash"])
            return hmac.new(
                secret,
                prefix + script_hash,
                hashlib.sha256,
            ).digest()

        selected = []
        selected_hashes = set()

        groups = (
            ([item for item in self.candidates
              if 1 <= item["history_count"] <= 2], 2),
            ([item for item in self.candidates
              if 3 <= item["history_count"] <= 10], 1),
            ([item for item in self.candidates
              if item["history_source"] == "local-random"], 1),
        )

        for candidates, desired in groups:
            remaining_slots = count - len(selected)
            if remaining_slots <= 0:
                break

            available = [
                item for item in candidates
                if item["script_hash"] not in selected_hashes
            ]
            chosen = sorted(available, key=rank)[:min(
                desired, remaining_slots, len(available)
            )]

            selected.extend(chosen)
            selected_hashes.update(
                item["script_hash"] for item in chosen
            )

        # Prefer additional historical candidates over additional blanks.
        remaining_historical = [
            item for item in self.candidates
            if item["history_source"] == "BananaBlocks"
            and item["script_hash"] not in selected_hashes
        ]

        remaining_slots = count - len(selected)
        chosen = sorted(remaining_historical, key=rank)[:remaining_slots]

        selected.extend(chosen)
        selected_hashes.update(
            item["script_hash"] for item in chosen
        )

        # Use additional local blanks only when historical candidates run out.
        remaining_blanks = [
            item for item in self.candidates
            if item["history_source"] == "local-random"
            and item["script_hash"] not in selected_hashes
        ]

        remaining_slots = count - len(selected)
        chosen = sorted(remaining_blanks, key=rank)[:remaining_slots]
        selected.extend(chosen)

        return [
            candidate["script_hash"]
            for candidate in selected
        ]
