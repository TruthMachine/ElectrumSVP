
import hashlib
import json
import os
import sqlite3
import random


from electrumsv.decoy_manager import DecoyManager


def make_candidate(history_count, seed):
    """Create a valid P2PKH decoy candidate for testing."""
    public_key_hash = bytes([seed]) * 20
    script = bytes.fromhex("76a914") + public_key_hash + bytes.fromhex("88ac")

    candidate = {
        "script": script.hex(),
        "script_hash": hashlib.sha256(script).digest()[::-1].hex(),
        "history_count": history_count,
    }

    if history_count == 0:
        candidate["history_source"] = "local-random"
    else:
        candidate.update({
            "history_source": "BananaBlocks",
            "history_state": "ready",
            "block_height": 100,
            "history_indexed_height": 100,
            "history_committed_height": 100,
        })

    return candidate


def write_pool(pool_dir, low=None, medium=None, blank=None):
    os.makedirs(pool_dir, exist_ok=True)

    pools = {
        "low_history.json": low or [],
        "medium_history.json": medium or [],
        "blank_history.json": blank or [],
    }

    for filename, candidates in pools.items():
        path = os.path.join(pool_dir, filename)
        with open(path, "w", encoding="utf-8") as pool_file:
            json.dump(candidates, pool_file)


def test_validate_script():
    candidate = make_candidate(2, 1)

    assert DecoyManager._validate_script(candidate)

    candidate["script_hash"] = "0" * 64

    assert not DecoyManager._validate_script(candidate)


def test_validate_metadata():
    assert DecoyManager._validate_metadata(
        make_candidate(0, 1), "blank_history.json"
    )
    assert DecoyManager._validate_metadata(
        make_candidate(2, 2), "low_history.json"
    )
    assert DecoyManager._validate_metadata(
        make_candidate(5, 3), "medium_history.json"
    )

    assert not DecoyManager._validate_metadata(
        make_candidate(1, 4), "blank_history.json"
    )
    assert not DecoyManager._validate_metadata(
        make_candidate(2, 5), "blank_history.json"
    )

    invalid_count = make_candidate(2, 6)
    invalid_count["history_count"] = True

    assert not DecoyManager._validate_metadata(invalid_count)


def test_load_pool_imports_valid_candidates(tmp_path):
    pool_dir = tmp_path / "pool"
    database_path = tmp_path / "decoys.sqlite3"

    valid_low = make_candidate(2, 1)
    valid_medium = make_candidate(5, 2)
    valid_blank = make_candidate(0, 3)

    invalid = make_candidate(2, 4)
    invalid["script_hash"] = "0" * 64

    write_pool(
        str(pool_dir),
        low=[valid_low, invalid],
        medium=[valid_medium],
        blank=[valid_blank],
    )

    manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(pool_dir),
    )

    assert manager.load_pool(import_json=True) == 3

    loaded_hashes = {item["script_hash"] for item in manager.candidates}

    assert loaded_hashes == {
        valid_low["script_hash"],
        valid_medium["script_hash"],
        valid_blank["script_hash"],
    }


def test_pool_persists_between_manager_instances(tmp_path):
    pool_dir = tmp_path / "pool"
    database_path = tmp_path / "decoys.sqlite3"

    candidates = [
        make_candidate(1, 1),
        make_candidate(4, 2),
        make_candidate(0, 3),
    ]

    write_pool(
        str(pool_dir),
        low=[candidates[0]],
        medium=[candidates[1]],
        blank=[candidates[2]],
    )

    first_manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(pool_dir),
    )

    assert first_manager.load_pool(import_json=True) == 3

    second_manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(pool_dir),
    )

    assert second_manager.load_pool() == 3

    loaded_hashes = {item["script_hash"] for item in second_manager.candidates}

    assert loaded_hashes == {
        candidate["script_hash"] for candidate in candidates
    }


def test_existing_database_records_are_not_overwritten(tmp_path):
    pool_dir = tmp_path / "pool"
    database_path = tmp_path / "decoys.sqlite3"

    candidate = make_candidate(2, 1)
    write_pool(str(pool_dir), low=[candidate])

    first_manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(pool_dir),
    )

    assert first_manager.load_pool(import_json=True) == 1

    with sqlite3.connect(str(database_path)) as connection:
        row = connection.execute(
            "SELECT candidate_json FROM decoy_scripts WHERE script_hash = ?",
            (candidate["script_hash"],),
        ).fetchone()

        stored_candidate = json.loads(row[0])
        stored_candidate["test_marker"] = "database-record-preserved"

        connection.execute(
            """
            UPDATE decoy_scripts
            SET candidate_json = ?
            WHERE script_hash = ?
            """,
            (json.dumps(stored_candidate), candidate["script_hash"]),
        )

    second_manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(pool_dir),
    )

    assert second_manager.load_pool() == 1
    assert second_manager.candidates[0]["test_marker"] == (
        "database-record-preserved"
    )


def test_selection_returns_requested_number_of_unique_hashes(tmp_path):
    pool_dir = tmp_path / "pool"
    database_path = tmp_path / "decoys.sqlite3"

    low = [make_candidate(1, seed) for seed in range(1, 7)]
    medium = [make_candidate(5, seed) for seed in range(7, 10)]
    blank = [make_candidate(0, 10)]

    write_pool(
        str(pool_dir),
        low=low,
        medium=medium,
        blank=blank,
    )

    manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(pool_dir),
    )

    assert manager.load_pool(import_json=True) == 10

    selected = manager.select_hashes()

    assert len(selected) == 10
    assert len(set(selected)) == 10
    assert len(manager.select()) == 10
    assert manager.select(0) == []
    assert manager.select(-1) == []


def test_load_pool_rejects_corrupted_database_metadata(tmp_path):
    pool_dir = tmp_path / "pool"
    database_path = tmp_path / "decoys.sqlite3"

    candidate = make_candidate(2, 1)
    write_pool(str(pool_dir), low=[candidate])

    manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(pool_dir),
    )

    assert manager.load_pool(import_json=True) == 1

    corrupted = dict(candidate)
    corrupted["history_count"] = 500

    with sqlite3.connect(str(database_path)) as connection:
        connection.execute(
            """
            UPDATE decoy_scripts
            SET candidate_json = ?, history_count = ?
            WHERE script_hash = ?
            """,
            (
                json.dumps(corrupted),
                500,
                candidate["script_hash"],
            ),
        )

    reloaded_manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    assert reloaded_manager.load_pool() == 0


def test_load_pool_rejects_bananablocks_candidate_without_ready_state(tmp_path):
    pool_dir = tmp_path / "pool"
    database_path = tmp_path / "decoys.sqlite3"

    candidate = make_candidate(2, 1)
    candidate["history_state"] = "pending"

    write_pool(str(pool_dir), low=[candidate])

    manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(pool_dir),
    )

    assert manager.load_pool(import_json=True) == 0


def test_locally_generated_blank_candidate_persists(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"
    empty_pool = tmp_path / "empty_pool"

    candidate = make_candidate(0, 20)
    candidate["history_source"] = "local-random"

    first_manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(empty_pool),
    )

    assert first_manager.add_candidate(candidate)
    assert len(first_manager.candidates) == 1

    second_manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(empty_pool),
    )

    assert second_manager.load_pool() == 1
    assert second_manager.candidates[0]["script_hash"] == (
        candidate["script_hash"]
    )
    assert second_manager.candidates[0]["history_source"] == "local-random"
    assert "history_state" not in second_manager.candidates[0]




def test_count_historical_candidates_excludes_local_blanks(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"

    manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    historical_one = make_candidate(2, 30)
    historical_two = make_candidate(5, 31)
    blank_one = make_candidate(0, 32)
    blank_two = make_candidate(0, 33)

    assert manager.add_candidate(historical_one)
    assert manager.add_candidate(historical_two)
    assert manager.add_candidate(blank_one)
    assert manager.add_candidate(blank_two)

    assert manager.count_historical_candidates() == 2


def test_select_prefers_historical_candidates_over_extra_blanks(tmp_path):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    for seed in range(50, 53):
        assert manager.add_candidate(make_candidate(1, seed))

    for seed in range(53, 56):
        assert manager.add_candidate(make_candidate(5, seed))

    for seed in range(56, 61):
        assert manager.add_candidate(make_candidate(0, seed))

    selected = manager.select(5)

    assert len(selected) == 5
    assert len({
        item["script_hash"] for item in selected
    }) == 5

    assert sum(
        item["history_source"] == "local-random"
        for item in selected
    ) == 1

def test_count_historical_candidates_by_block_height(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"

    manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    block_100_one = make_candidate(2, 40)
    block_100_two = make_candidate(3, 41)
    block_101 = make_candidate(5, 42)
    blank = make_candidate(0, 43)

    block_101["block_height"] = 101
    block_101["history_indexed_height"] = 101
    block_101["history_committed_height"] = 101

    assert manager.add_candidate(block_100_one)
    assert manager.add_candidate(block_100_two)
    assert manager.add_candidate(block_101)
    assert manager.add_candidate(blank)

    assert manager.count_historical_candidates() == 3
    assert manager.count_historical_candidates(100) == 2
    assert manager.count_historical_candidates(101) == 1
    assert manager.count_historical_candidates(102) == 0




def test_collection_state_persists_and_resumes(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"

    manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    assert manager.get_collection_state() is None

    manager.save_collection_state(
        start_height=100,
        end_height=10100,
        next_height=10050,
    )

    state = manager.get_collection_state()

    assert state == {
        "start_height": 100,
        "end_height": 10100,
        "next_height": 10050,
        "completed": False,
    }

    # Simulate restarting the wallet by creating another manager.
    restarted_manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    assert restarted_manager.get_collection_state() == state

    # Simulate finishing the scan.
    restarted_manager.save_collection_state(
        start_height=100,
        end_height=10100,
        next_height=99,
        completed=True,
    )

    completed_state = restarted_manager.get_collection_state()

    assert completed_state["next_height"] == 99
    assert completed_state["completed"] is True


def test_pending_block_persists_and_resumes(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"

    manager = DecoyManager(database_path=str(database_path))

    assert manager.add_pending_block(
        block_height=900,
        block_size=500000,
        tx_count=100,
        selected_indexes=[3, 15, 42],
    )

    pending = manager.get_pending_blocks()

    assert len(pending) == 1
    assert pending[0] == {
        "block_height": 900,
        "block_size": 500000,
        "tx_count": 100,
        "selected_indexes": [3, 15, 42],
        "next_index": 0,
    }

    restarted_manager = DecoyManager(database_path=str(database_path))

    assert restarted_manager.get_pending_blocks() == pending


def test_pending_block_progress_persists(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"

    manager = DecoyManager(database_path=str(database_path))

    assert manager.add_pending_block(
        block_height=901,
        block_size=600000,
        tx_count=200,
        selected_indexes=[5, 20, 80],
    )

    assert manager.update_pending_block(
        block_height=901,
        next_index=2,
    )

    restarted_manager = DecoyManager(database_path=str(database_path))
    pending = restarted_manager.get_pending_blocks()

    assert len(pending) == 1
    assert pending[0]["next_index"] == 2
    assert pending[0]["selected_indexes"] == [5, 20, 80]


def test_completed_pending_block_is_deleted(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"

    manager = DecoyManager(database_path=str(database_path))

    assert manager.add_pending_block(
        block_height=902,
        block_size=700000,
        tx_count=300,
        selected_indexes=[10, 30],
    )

    # First persist that both selected indexes have been processed.
    assert manager.update_pending_block(
        block_height=902,
        next_index=2,
    )

    # Then mark the block complete and delete its record.
    assert manager.update_pending_block(
        block_height=902,
        next_index=2,
        completed=True,
    )

    assert manager.get_pending_blocks() == []


def test_pending_block_rejects_invalid_transaction_indexes(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"

    manager = DecoyManager(database_path=str(database_path))

    invalid_indexes = (
        [1, 1],
        [-1, 2],
        [1, 100],
        [True, 2],
        [],
    )

    for indexes in invalid_indexes:
        try:
            manager.add_pending_block(
                block_height=903,
                block_size=500000,
                tx_count=100,
                selected_indexes=indexes,
            )
        except ValueError:
            pass
        else:
            raise AssertionError(
                "Invalid transaction indexes were accepted: %r" % indexes
            )


def test_block_metadata_batch_persists(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"
    manager = DecoyManager(database_path=str(database_path))

    blocks = [
        {"height": 100, "size": 500000, "tx_count": 100},
        {"height": 101, "size": 600000, "tx_count": 200},
        {"height": 102, "size": 700000, "tx_count": 300},
    ]

    assert manager.add_block_metadata_batch(blocks) == 3

    assert manager.get_block_metadata() == blocks


def test_block_metadata_batch_ignores_duplicates(tmp_path):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3")
    )

    block = {"height": 200, "size": 500000, "tx_count": 100}

    assert manager.add_block_metadata_batch([block]) == 1
    assert manager.add_block_metadata_batch([block]) == 0

    assert manager.get_block_metadata() == [block]


def test_block_metadata_rejects_invalid_values(tmp_path):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3")
    )

    invalid_blocks = [
        {"height": True, "size": 500000, "tx_count": 100},
        {"height": 100, "size": False, "tx_count": 100},
        {"height": 100, "size": 500000, "tx_count": True},
        {"height": -1, "size": 500000, "tx_count": 100},
        {"height": 100, "size": 0, "tx_count": 100},
        {"height": 100, "size": 500000, "tx_count": 0},
    ]

    for block in invalid_blocks:
        try:
            manager.add_block_metadata_batch([block])
        except ValueError:
            pass
        else:
            raise AssertionError(
                "Invalid block metadata was accepted: %r" % block
            )

    assert manager.get_block_metadata() == []


def test_block_metadata_survives_database_restart(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"

    manager = DecoyManager(database_path=str(database_path))

    blocks = [
        {"height": 300, "size": 400000, "tx_count": 80},
        {"height": 301, "size": 450000, "tx_count": 90},
    ]

    assert manager.add_block_metadata_batch(blocks) == 2

    restarted_manager = DecoyManager(database_path=str(database_path))

    assert restarted_manager.get_block_metadata() == blocks


def test_select_pending_blocks_creates_valid_transaction_indexes(tmp_path):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3")
    )

    blocks = [
        {"height": height, "size": 500000, "tx_count": 100}
        for height in range(100, 120)
    ]

    assert manager.add_block_metadata_batch(blocks) == 20

    selected_count = manager.select_pending_blocks(
        max_blocks=10,
        transactions_per_block=20,
        rng=random.Random(123),
    )

    assert selected_count == 10

    pending = manager.get_pending_blocks(limit=20)

    assert len(pending) == 10

    for block in pending:
        indexes = block["selected_indexes"]

        assert len(indexes) == 20
        assert len(set(indexes)) == 20
        assert all(1 <= index < block["tx_count"] for index in indexes)


def test_select_pending_blocks_rejects_ineligible_metadata(tmp_path):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3")
    )

    blocks = [
        {"height": 100, "size": 500000, "tx_count": 100},
        {"height": 101, "size": 10_000_001, "tx_count": 100},
        {"height": 102, "size": 500000, "tx_count": 10_001},
        {"height": 103, "size": 500000, "tx_count": 1},
    ]

    assert manager.add_block_metadata_batch(blocks) == 4

    selected_count = manager.select_pending_blocks(
        max_blocks=100,
        rng=random.Random(123),
    )

    # Only height 100 can produce a pending transaction-index record.
    assert selected_count == 1

    pending = manager.get_pending_blocks()

    assert len(pending) == 1
    assert pending[0]["block_height"] == 100


def test_selection_completion_survives_pending_queue_emptying(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"

    manager = DecoyManager(database_path=str(database_path))

    assert manager.add_block_metadata_batch([
        {"height": 200, "size": 500000, "tx_count": 100},
    ]) == 1

    assert manager.select_pending_blocks(
        rng=random.Random(123),
    ) == 1

    pending = manager.get_pending_blocks()
    assert len(pending) == 1

    block_height = pending[0]["block_height"]
    index_count = len(pending[0]["selected_indexes"])

    assert manager.update_pending_block(
        block_height=block_height,
        next_index=index_count,
    )

    assert manager.update_pending_block(
        block_height=block_height,
        next_index=index_count,
        completed=True,
    )

    assert manager.get_pending_blocks() == []

    # Restart the manager and add more metadata. Selection must not run again.
    restarted_manager = DecoyManager(database_path=str(database_path))

    assert restarted_manager.add_block_metadata_batch([
        {"height": 201, "size": 500000, "tx_count": 100},
    ]) == 1

    assert restarted_manager.select_pending_blocks(
        rng=random.Random(456),
    ) == 0

    assert restarted_manager.get_pending_blocks() == []


def test_select_pending_blocks_rejects_invalid_limits(tmp_path):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3")
    )

    for max_blocks, transactions_per_block in (
        (0, 20),
        (-1, 20),
        (True, 20),
        (100, 0),
        (100, -1),
        (100, False),
    ):
        try:
            manager.select_pending_blocks(
                max_blocks=max_blocks,
                transactions_per_block=transactions_per_block,
            )
        except ValueError:
            pass
        else:
            raise AssertionError(
                "Invalid selection limits were accepted"
            )

def test_deterministic_selection_is_repeatable(tmp_path):
    pool_dir = tmp_path / "pool"

    low = [make_candidate(1, seed) for seed in range(1, 7)]
    medium = [make_candidate(5, seed) for seed in range(7, 10)]
    blank = [make_candidate(0, seed) for seed in range(10, 13)]

    write_pool(str(pool_dir), low=low, medium=medium, blank=blank)

    manager = DecoyManager(pool_dir=str(pool_dir))
    manager.load_pool(import_json=True)

    secret = bytes(range(32))
    server = ("sv.electrumr.sv", 50002, "SSL")

    first = manager.select_hashes_for_wallet(secret, server, 8)
    second = manager.select_hashes_for_wallet(secret, server, 8)

    assert first == second
    assert len(first) == 8
    assert len(set(first)) == 8


def test_deterministic_selection_varies_by_wallet_and_server(tmp_path):
    pool_dir = tmp_path / "pool"

    candidates = [
        make_candidate(1, seed) for seed in range(1, 31)
    ]
    write_pool(str(pool_dir), low=candidates)

    manager = DecoyManager(pool_dir=str(pool_dir))
    manager.load_pool(import_json=True)

    secret_a = bytes(range(32))
    secret_b = bytes(range(1, 33))
    server_a = ("sv.electrumr.sv", 50002, "SSL")
    server_b = ("other.example", 50002, "SSL")

    selection_a = manager.select_hashes_for_wallet(
        secret_a, server_a, 10
    )
    selection_b = manager.select_hashes_for_wallet(
        secret_b, server_a, 10
    )
    selection_c = manager.select_hashes_for_wallet(
        secret_a, server_b, 10
    )

    assert selection_a != selection_b
    assert selection_a != selection_c


def test_deterministic_selection_preserves_category_preferences(tmp_path):
    pool_dir = tmp_path / "pool"

    low = [make_candidate(1, seed) for seed in range(1, 5)]
    medium = [make_candidate(5, seed) for seed in range(5, 8)]
    blank = [make_candidate(0, seed) for seed in range(8, 11)]

    write_pool(str(pool_dir), low=low, medium=medium, blank=blank)

    manager = DecoyManager(pool_dir=str(pool_dir))
    manager.load_pool(import_json=True)

    selected = manager.select_hashes_for_wallet(
        bytes(range(32)),
        ("sv.electrumr.sv", 50002, "SSL"),
        4,
    )

    selected_candidates = {
        candidate["script_hash"]: candidate
        for candidate in manager.candidates
    }

    assert sum(
        1 <= selected_candidates[h]["history_count"] <= 2
        for h in selected
    ) == 2
    assert sum(
        3 <= selected_candidates[h]["history_count"] <= 10
        for h in selected
    ) == 1
    assert sum(
        selected_candidates[h]["history_source"] == "local-random"
        for h in selected
    ) == 1
