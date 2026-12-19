import asyncio
from types import SimpleNamespace

import aiohttp

from electrumsv.decoy_collector import (
    DecoyCollector,
    BANANABLOCKS_MAX_PENDING_BLOCKS,
    BANANABLOCKS_TRANSACTIONS_PER_BLOCK,
    RequestBudget,
    RequestBudgetExceeded,
)
from electrumsv.decoy_manager import DecoyManager

from bitcoinx import Bitcoin, P2PKH_Address
from python_socks import ProxyType


def p2pkh_address_for_script(script):
    return P2PKH_Address(script[3:23], Bitcoin).to_string()



def test_generate_blank_candidate():
    candidate = DecoyCollector.generate_blank_candidate()

    assert DecoyManager._validate_script(candidate)
    assert DecoyManager._validate_metadata(candidate)
    assert candidate["history_count"] == 0
    assert candidate["history_source"] == "local-random"
    assert "history_state" not in candidate


def test_generate_blank_candidates_are_unique():
    candidates = [
        DecoyCollector.generate_blank_candidate()
        for _ in range(100)
    ]

    hashes = {candidate["script_hash"] for candidate in candidates}

    assert len(hashes) == 100


def test_collect_blank_persists_candidates(tmp_path):
    database_path = tmp_path / "decoys.sqlite3"
    empty_pool = tmp_path / "empty_pool"

    manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(empty_pool),
    )

    collector = DecoyCollector(manager)

    assert collector.collect_blank(5) == 5
    assert len(manager.candidates) == 5

    reloaded_manager = DecoyManager(
        database_path=str(database_path),
        pool_dir=str(empty_pool),
    )

    assert reloaded_manager.load_pool() == 5

    for candidate in reloaded_manager.candidates:
        assert candidate["history_count"] == 0
        assert candidate["history_source"] == "local-random"


def test_collect_blank_rejects_invalid_count():
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    assert collector.collect_blank(0) == 0
    assert collector.collect_blank(-1) == 0
    assert collector.collect_blank(True) == 0
    assert collector.collect_blank("5") == 0


class FakeResponse:
    def __init__(self, data=None, error=None):
        self.data = data
        self.error = error

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    def raise_for_status(self):
        if self.error is not None:
            raise self.error

    async def json(self):
        return self.data


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.request_url = None
        self.request_headers = None
        self.request_ssl = None

    def get(self, url, headers=None, ssl=None):
        self.request_url = url
        self.request_headers = headers
        self.request_ssl = ssl
        return self.response


def test_fetch_json_returns_response_data():
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    expected_data = {
        "history_count": 3,
        "history_state": "ready",
    }

    session = FakeSession(FakeResponse(data=expected_data))

    result = asyncio.run(
        collector.fetch_json(
            session,
            "https://bananablocks.com/api/v1/test",
        )
    )

    assert result == expected_data
    assert session.request_url == "https://bananablocks.com/api/v1/test"
    assert session.request_headers["User-Agent"]
    assert session.request_ssl is True


def test_fetch_json_propagates_http_errors():
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    error = aiohttp.ClientResponseError(
        request_info=None,
        history=(),
        status=429,
        message="Too Many Requests",
    )

    session = FakeSession(FakeResponse(error=error))

    try:
        asyncio.run(
            collector.fetch_json(
                session,
                "https://bananablocks.com/api/v1/test",
            )
        )
    except aiohttp.ClientResponseError as exc:
        assert exc.status == 429
    else:
        assert False, "Expected HTTP error to be propagated"





def test_failed_http_request_consumes_budget(monkeypatch):
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    error = aiohttp.ClientResponseError(
        request_info=None,
        history=(),
        status=429,
        message="Too Many Requests",
    )

    session = FakeSession(FakeResponse(error=error))
    collector._request_budget = RequestBudget(1, 1.0)

    async def fake_sleep(delay):
        pass

    monkeypatch.setattr(
        "electrumsv.decoy_collector.asyncio.sleep",
        fake_sleep,
    )

    try:
        asyncio.run(
            collector.fetch_json(
                session,
                "https://bananablocks.com/api/v1/test",
            )
        )
    except aiohttp.ClientResponseError as exc:
        assert exc.status == 429
    else:
        assert False, "Expected HTTP error to be propagated"

    assert collector._request_budget.requests_made == 1


def test_request_budget_blocks_attempt_after_limit(monkeypatch):
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    session = FakeSession(FakeResponse(data={"ok": True}))
    collector._request_budget = RequestBudget(1, 1.0)

    async def fake_sleep(delay):
        pass

    monkeypatch.setattr(
        "electrumsv.decoy_collector.asyncio.sleep",
        fake_sleep,
    )

    result = asyncio.run(
        collector.fetch_json(
            session,
            "https://bananablocks.com/api/v1/first",
        )
    )

    assert result == {"ok": True}
    assert session.request_url.endswith("/first")

    try:
        asyncio.run(
            collector.fetch_json(
                session,
                "https://bananablocks.com/api/v1/second",
            )
        )
    except RequestBudgetExceeded:
        pass
    else:
        assert False, "Expected exhausted request budget to block request"

    # The second URL must never reach the HTTP session.
    assert session.request_url.endswith("/first")
    assert collector._request_budget.requests_made == 1


def test_discover_block_batch_validates_heights():
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    session = FakeSession(FakeResponse(data=[
        {"height": 100, "size": 1000, "tx_count": 10},
        {"height": 99, "size": 2000, "tx_count": 20},
        {"height": 98, "size": 3000, "tx_count": 30},
        {"height": 101, "size": 4000, "tx_count": 40},
        {"height": True},
        {"height": "97"},
        None,
    ]))

    result = asyncio.run(
        collector.discover_block_batch(
            session,
            cursor=100,
            start_height=98,
            request_count=0,
        )
    )

    assert list(sorted(result.keys(), reverse=True)) == [
        100, 99, 98,
    ]
    assert result[100]["tx_count"] == 10
    assert "from=100&limit=3" in session.request_url


def test_discover_block_batch_rejects_missing_height():
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    session = FakeSession(FakeResponse(data=[
        {"height": 100, "size": 1000, "tx_count": 10},
        {"height": 98, "size": 3000, "tx_count": 30},
    ]))

    try:
        asyncio.run(
            collector.discover_block_batch(
                session,
                cursor=100,
                start_height=98,
                request_count=0,
            )
        )
    except ValueError as exc:
        assert "Incomplete BananaBlocks" in str(exc)
    else:
        assert False, "Expected incomplete block response to be rejected"


def test_discover_block_batch_rejects_empty_valid_results():
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    session = FakeSession(FakeResponse(data=[
        {"height": True},
        {"height": "100"},
        {"height": 20},
    ]))

    try:
        asyncio.run(
            collector.discover_block_batch(
                session,
                cursor=100,
                start_height=50,
                request_count=0,
            )
        )
    except ValueError as exc:
        assert "No valid block heights" in str(exc)
    else:
        assert False, "Expected invalid block metadata to be rejected"


def test_collect_block_metadata_respects_request_limit(tmp_path, monkeypatch):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )
    collector = DecoyCollector(manager)

    requested_cursors = []

    async def fake_discover(session, cursor, start_height, request_count):
        requested_cursors.append(cursor)
        return {cursor: {"height": cursor}}

    async def fake_sleep(delay):
        assert delay == 1.0

    monkeypatch.setattr(
        collector,
        "discover_block_batch",
        fake_discover,
    )
    monkeypatch.setattr(
        "electrumsv.decoy_collector.asyncio.sleep",
        fake_sleep,
    )

    requests_made = asyncio.run(
        collector.collect_block_metadata(
            FakeSession(FakeResponse()),
            local_height=10000,
        )
    )

    assert requests_made == 5
    assert requested_cursors == [
        10000, 9999, 9998, 9997, 9996,
    ]

    state = manager.get_collection_state()

    assert state["start_height"] == 1
    assert state["end_height"] == 10000
    assert state["next_height"] == 9995
    assert state["completed"] is False


def test_collect_block_metadata_resumes_checkpoint(tmp_path, monkeypatch):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    manager.save_collection_state(
        start_height=90,
        end_height=100,
        next_height=98,
    )

    collector = DecoyCollector(manager)
    requested_cursors = []

    async def fake_discover(session, cursor, start_height, request_count):
        requested_cursors.append(cursor)
        return {cursor: {"height": cursor}}

    async def fake_sleep(delay):
        pass

    monkeypatch.setattr(
        collector,
        "discover_block_batch",
        fake_discover,
    )
    monkeypatch.setattr(
        "electrumsv.decoy_collector.asyncio.sleep",
        fake_sleep,
    )

    requests_made = asyncio.run(
        collector.collect_block_metadata(
            FakeSession(FakeResponse()),
            local_height=200,
        )
    )

    assert requests_made == 5
    assert requested_cursors[0] == 98
    assert requested_cursors == [98, 97, 96, 95, 94]

    state = manager.get_collection_state()

    assert state["start_height"] == 90
    assert state["end_height"] == 100
    assert state["next_height"] == 93
    assert state["completed"] is False


def test_collect_block_metadata_does_not_restart_completed_scan(
    tmp_path, monkeypatch
):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    manager.save_collection_state(
        start_height=90,
        end_height=100,
        next_height=89,
        completed=True,
    )

    collector = DecoyCollector(manager)

    async def unexpected_discovery(*args, **kwargs):
        raise AssertionError("Completed scan should not make requests")

    monkeypatch.setattr(
        collector,
        "discover_block_batch",
        unexpected_discovery,
    )

    requests_made = asyncio.run(
        collector.collect_block_metadata(
            FakeSession(FakeResponse()),
            local_height=200,
        )
    )

    assert requests_made == 0
    assert manager.get_collection_state()["completed"] is True


def test_collect_block_metadata_preserves_checkpoint_on_failure(
    tmp_path, monkeypatch
):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    manager.save_collection_state(
        start_height=90,
        end_height=100,
        next_height=98,
    )

    collector = DecoyCollector(manager)

    async def failed_discovery(*args, **kwargs):
        raise aiohttp.ClientError("Simulated connection failure")

    monkeypatch.setattr(
        collector,
        "discover_block_batch",
        failed_discovery,
    )

    requests_made = asyncio.run(
        collector.collect_block_metadata(
            FakeSession(FakeResponse()),
            local_height=200,
        )
    )

    assert requests_made == 0

    state = manager.get_collection_state()
    assert state["next_height"] == 98
    assert state["completed"] is False


def test_collect_historical_manages_http_session(monkeypatch):
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    captured = {}
    session_closed = []

    class FakeManagedSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            session_closed.append(True)

    def fake_client_session(timeout, connector=None):
        captured["timeout"] = timeout
        captured["connector"] = connector
        return FakeManagedSession()

    async def fake_collect_block_metadata(session, local_height):
        captured["session"] = session
        captured["height"] = local_height
        return 3

    async def fake_process_pending_blocks(session):
        captured["process_session"] = session
        captured["request_budget"] = collector._request_budget
        return 0

    monkeypatch.setattr(
        "electrumsv.decoy_collector.aiohttp.ClientSession",
        fake_client_session,
    )
    monkeypatch.setattr(
        collector,
        "collect_block_metadata",
        fake_collect_block_metadata,
    )
    monkeypatch.setattr(
        collector,
        "process_pending_blocks",
        fake_process_pending_blocks,
    )

    result = asyncio.run(collector.collect_historical(10000))

    assert result == 3
    assert captured["height"] == 10000
    assert captured["timeout"].total == 20
    assert captured["process_session"] is captured["session"]
    assert captured["request_budget"].max_requests == 50
    assert session_closed == [True]
    assert captured["connector"] is None


def test_collect_historical_uses_configured_proxy(monkeypatch):
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    for kind, expected_type in (
        ("SOCKS4", "SOCKS4"),
        ("SOCKS5", "SOCKS5"),
    ):
        captured = {}

        proxy = SimpleNamespace(
            kind=lambda: kind,
            host=lambda: "127.0.0.1",
            port=lambda: 9050,
            username=lambda: "proxy-user",
            password=lambda: "proxy-password",
        )

        def fake_proxy_connector(**kwargs):
            captured.update(kwargs)
            return "proxy-connector"

        class FakeManagedSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_value, traceback):
                pass

        def fake_client_session(timeout, connector=None):
            captured["session_connector"] = connector
            return FakeManagedSession()

        async def fake_collect_block_metadata(session, local_height):
            return 0

        async def fake_process_pending_blocks(session):
            pass

        monkeypatch.setattr(
            "electrumsv.decoy_collector.ProxyConnector",
            fake_proxy_connector,
        )
        monkeypatch.setattr(
            "electrumsv.decoy_collector.aiohttp.ClientSession",
            fake_client_session,
        )
        monkeypatch.setattr(
            collector,
            "collect_block_metadata",
            fake_collect_block_metadata,
        )
        monkeypatch.setattr(
            collector,
            "process_pending_blocks",
            fake_process_pending_blocks,
        )

        asyncio.run(collector.collect_historical(10000, proxy))

        assert captured["proxy_type"] == getattr(ProxyType, expected_type)
        assert captured["host"] == "127.0.0.1"
        assert captured["port"] == 9050
        assert captured["username"] == "proxy-user"
        assert captured["password"] == "proxy-password"
        assert captured["rdns"] is True
        assert captured["session_connector"] == "proxy-connector"



def test_collect_historical_skips_unavailable_height(monkeypatch):
    manager = DecoyManager()
    collector = DecoyCollector(manager)

    def unexpected_session(**kwargs):
        raise AssertionError("HTTP session should not be created")

    monkeypatch.setattr(
        "electrumsv.decoy_collector.aiohttp.ClientSession",
        unexpected_session,
    )

    assert asyncio.run(collector.collect_historical(0)) == 0
    assert asyncio.run(collector.collect_historical(None)) == 0



def test_selection_waits_until_metadata_scan_completes(
    tmp_path, monkeypatch
):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    manager.save_collection_state(
        start_height=90,
        end_height=100,
        next_height=98,
    )

    collector = DecoyCollector(manager)
    selection_calls = []

    async def fake_discover(session, cursor, start_height, request_count):
        return {
            cursor: {
                "height": cursor,
                "size": 500000,
                "tx_count": 100,
            }
        }

    def unexpected_selection(**kwargs):
        selection_calls.append(kwargs)
        raise AssertionError("Selection ran before discovery completed")

    async def fake_sleep(delay):
        pass

    monkeypatch.setattr(
        collector, "discover_block_batch", fake_discover
    )
    monkeypatch.setattr(
        manager, "select_pending_blocks", unexpected_selection
    )
    monkeypatch.setattr(
        "electrumsv.decoy_collector.asyncio.sleep", fake_sleep
    )

    requests_made = asyncio.run(
        collector.collect_block_metadata(
            FakeSession(FakeResponse()),
            local_height=100,
        )
    )

    assert requests_made == 5
    assert selection_calls == []
    assert manager.get_collection_state()["completed"] is False


def test_selection_runs_after_final_metadata_batch(
    tmp_path, monkeypatch
):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    manager.save_collection_state(
        start_height=90,
        end_height=91,
        next_height=91,
    )

    collector = DecoyCollector(manager)
    selection_calls = []

    async def fake_discover(session, cursor, start_height, request_count):
        return {
            90: {
                "height": 90,
                "size": 500000,
                "tx_count": 100,
            },
            91: {
                "height": 91,
                "size": 600000,
                "tx_count": 120,
            },
        }

    def fake_selection(**kwargs):
        selection_calls.append(kwargs)
        return 2

    monkeypatch.setattr(
        collector, "discover_block_batch", fake_discover
    )
    monkeypatch.setattr(
        manager, "select_pending_blocks", fake_selection
    )

    requests_made = asyncio.run(
        collector.collect_block_metadata(
            FakeSession(FakeResponse()),
            local_height=100,
        )
    )

    assert requests_made == 1
    assert manager.get_collection_state()["completed"] is True
    assert manager.get_block_metadata() == [
        {"height": 90, "size": 500000, "tx_count": 100},
        {"height": 91, "size": 600000, "tx_count": 120},
    ]

    assert selection_calls == [{
        "max_blocks": BANANABLOCKS_MAX_PENDING_BLOCKS,
        "transactions_per_block": BANANABLOCKS_TRANSACTIONS_PER_BLOCK,
    }]


def test_selection_is_retried_after_failure_on_completed_scan(
    tmp_path, monkeypatch
):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )

    manager.save_collection_state(
        start_height=90,
        end_height=91,
        next_height=91,
    )

    collector = DecoyCollector(manager)
    discovery_calls = []
    selection_calls = []

    async def fake_discover(session, cursor, start_height, request_count):
        discovery_calls.append(cursor)
        return {
            90: {
                "height": 90,
                "size": 500000,
                "tx_count": 100,
            },
            91: {
                "height": 91,
                "size": 600000,
                "tx_count": 120,
            },
        }

    def failed_selection(**kwargs):
        selection_calls.append("failed")
        raise RuntimeError("Simulated selection failure")

    def successful_selection(**kwargs):
        selection_calls.append("retried")
        return 2

    monkeypatch.setattr(
        collector, "discover_block_batch", fake_discover
    )
    monkeypatch.setattr(
        manager, "select_pending_blocks", failed_selection
    )

    # The final metadata batch is saved and the scan is marked complete,
    # even though selection fails.
    requests_made = asyncio.run(
        collector.collect_block_metadata(
            FakeSession(FakeResponse()),
            local_height=100,
        )
    )

    assert requests_made == 1
    assert manager.get_collection_state()["completed"] is True
    assert selection_calls == ["failed"]

    # The next run must retry selection without rediscovering metadata.
    monkeypatch.setattr(
        manager, "select_pending_blocks", successful_selection
    )

    requests_made = asyncio.run(
        collector.collect_block_metadata(
            FakeSession(FakeResponse()),
            local_height=100,
        )
    )

    assert requests_made == 0
    assert selection_calls == ["failed", "retried"]
    assert len(discovery_calls) == 1





def test_extract_p2pkh_outputs():
    import hashlib

    script = (
        bytes.fromhex("76a914")
        + bytes(range(20))
        + bytes.fromhex("88ac")
    )
    script_hex = script.hex()

    transaction = {
        "vout": [
            {
                "n": 0,
                "value": 12345,
                "scriptPubKey": {
                    "type": "pubkeyhash",
                    "hex": script_hex,
                    "addresses": [p2pkh_address_for_script(script)],
                },
            },
            {
                "n": 1,
                "value": 5000,
                "scriptPubKey": {
                    "type": "scripthash",
                    "hex": script_hex,
                    "addresses": ["3ExampleAddress"],
                },
            },
        ],
    }

    candidates = DecoyCollector._extract_p2pkh_outputs(transaction)

    assert len(candidates) == 1
    assert candidates[0]["script"] == script_hex
    assert candidates[0]["script_hash"] == (
        hashlib.sha256(script).digest()[::-1].hex()
    )
    assert candidates[0]["address"] == p2pkh_address_for_script(script)
    assert candidates[0]["output_index"] == 0
    assert candidates[0]["value"] == 12345

    # Use the transaction API's output number, not the vout list position.
    transaction["vout"][0]["n"] = 7
    candidates = DecoyCollector._extract_p2pkh_outputs(transaction)
    assert candidates[0]["output_index"] == 7

    # Reject missing, negative, boolean, and non-integer output numbers.
    for invalid_index in (None, -1, True, "0"):
        transaction["vout"][0]["n"] = invalid_index
        assert DecoyCollector._extract_p2pkh_outputs(transaction) == []


def test_extract_p2pkh_outputs_rejects_mismatched_address():
    script = (
        bytes.fromhex("76a914")
        + bytes(range(20))
        + bytes.fromhex("88ac")
    )
    different_script = (
        bytes.fromhex("76a914")
        + bytes(range(1, 21))
        + bytes.fromhex("88ac")
    )

    transaction = {
        "vout": [{
            "n": 0,
            "value": 10000,
            "scriptPubKey": {
                "type": "pubkeyhash",
                "hex": script.hex(),
                "addresses": [
                    p2pkh_address_for_script(different_script)
                ],
            },
        }],
    }

    assert DecoyCollector._extract_p2pkh_outputs(transaction) == []


def test_extract_p2pkh_outputs_rejects_malformed_outputs():
    valid_script = (
        bytes.fromhex("76a914")
        + bytes(range(20))
        + bytes.fromhex("88ac")
    ).hex()

    transaction = {
        "vout": [
            None,
            {},
            {
                "scriptPubKey": {
                    "type": "pubkeyhash",
                    "hex": "not-hex",
                    "addresses": ["1ExampleAddress"],
                },
            },
            {
                "scriptPubKey": {
                    "type": "pubkeyhash",
                    "hex": valid_script,
                    "addresses": [],
                },
            },
            {
                "scriptPubKey": {
                    "type": "pubkeyhash",
                    "hex": valid_script,
                    "addresses": [None],
                },
            },
        ],
    }

    assert DecoyCollector._extract_p2pkh_outputs(transaction) == []
    assert DecoyCollector._extract_p2pkh_outputs(None) == []
    assert DecoyCollector._extract_p2pkh_outputs({"vout": None}) == []


def test_validate_address_history_accepts_ready_history():
    history = {
        "tx_count": 4,
        "freshness": {
            "indexing": {
                "history_state": "ready",
                "indexed_height": 974540,
                "committed_height": 974540,
            },
        },
    }

    result = DecoyCollector._validate_address_history(history, 974500)

    assert result == {
        "history_count": 4,
        "history_state": "ready",
        "history_indexed_height": 974540,
        "history_committed_height": 974540,
    }


def test_validate_address_history_rejects_unsuitable_history():
    valid_history = {
        "tx_count": 4,
        "freshness": {
            "indexing": {
                "history_state": "ready",
                "indexed_height": 974540,
                "committed_height": 974540,
            },
        },
    }

    assert DecoyCollector._validate_address_history(None, 974500) is None

    not_ready = {
        **valid_history,
        "freshness": {
            "indexing": {
                **valid_history["freshness"]["indexing"],
                "history_state": "indexing",
            },
        },
    }
    assert DecoyCollector._validate_address_history(not_ready, 974500) is None

    for tx_count in (0, 11, True, "4"):
        invalid = {**valid_history, "tx_count": tx_count}
        assert DecoyCollector._validate_address_history(
            invalid, 974500
        ) is None

    for field in ("indexed_height", "committed_height"):
        indexing = dict(valid_history["freshness"]["indexing"])
        indexing[field] = 974499
        invalid = {
            **valid_history,
            "freshness": {"indexing": indexing},
        }
        assert DecoyCollector._validate_address_history(
            invalid, 974500
        ) is None


def test_process_pending_blocks_saves_candidate_and_completes_block(tmp_path):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )
    collector = DecoyCollector(manager)

    assert manager.add_pending_block(
        block_height=974500,
        block_size=500000,
        tx_count=10,
        selected_indexes=[4],
    )

    script = (
        bytes.fromhex("76a914")
        + bytes(range(20))
        + bytes.fromhex("88ac")
    )

    transaction = {
        "txid": "a" * 64,
        "vout": [{
            "n": 2,
            "value": 12345,
            "scriptPubKey": {
                "type": "pubkeyhash",
                "hex": script.hex(),
                "addresses": [p2pkh_address_for_script(script)],
            },
        }],
    }

    history = {
        "tx_count": 4,
        "freshness": {
            "indexing": {
                "history_state": "ready",
                "indexed_height": 974540,
                "committed_height": 974540,
            },
        },
    }

    class QueueSession:
        def __init__(self, responses):
            self.responses = list(responses)
            self.urls = []

        def get(self, url, headers=None, ssl=None):
            self.urls.append(url)
            if not self.responses:
                raise AssertionError("Unexpected HTTP request")
            return FakeResponse(data=self.responses.pop(0))

    session = QueueSession([transaction, history])

    processed = asyncio.run(collector.process_pending_blocks(session))

    assert processed == 1
    assert len(session.responses) == 0
    assert len(session.urls) == 2
    assert session.urls[0].endswith(
        "/bsv/main/block/height/974500/txindex/4"
    )
    assert session.urls[1].endswith(
        f"/address/{p2pkh_address_for_script(script)}"
    )

    assert manager.get_pending_blocks() == []
    assert manager.count_historical_candidates(974500) == 1

    candidate = manager.candidates[0]
    assert candidate["txid"] == "a" * 64
    assert candidate["block_height"] == 974500
    assert candidate["output_index"] == 2
    assert candidate["history_count"] == 4
    assert candidate["history_source"] == "BananaBlocks"


def test_process_pending_blocks_preserves_checkpoint_after_address_failure(
    tmp_path,
):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )
    collector = DecoyCollector(manager)

    manager.add_pending_block(
        block_height=974500,
        block_size=500000,
        tx_count=10,
        selected_indexes=[4],
    )

    script_one = (
        bytes.fromhex("76a914")
        + bytes(range(20))
        + bytes.fromhex("88ac")
    )
    script_two = (
        bytes.fromhex("76a914")
        + bytes(range(1, 21))
        + bytes.fromhex("88ac")
    )

    transaction = {
        "txid": "b" * 64,
        "vout": [
            {
                "n": 0,
                "value": 10000,
                "scriptPubKey": {
                    "type": "pubkeyhash",
                    "hex": script_one.hex(),
                    "addresses": [p2pkh_address_for_script(script_one)],
                },
            },
            {
                "n": 1,
                "value": 20000,
                "scriptPubKey": {
                    "type": "pubkeyhash",
                    "hex": script_two.hex(),
                    "addresses": [p2pkh_address_for_script(script_two)],
                },
            },
        ],
    }

    history = {
        "tx_count": 4,
        "freshness": {
            "indexing": {
                "history_state": "ready",
                "indexed_height": 974540,
                "committed_height": 974540,
            },
        },
    }

    error = aiohttp.ClientResponseError(
        request_info=None,
        history=(),
        status=503,
        message="Service Unavailable",
    )

    # The second address request fails after the first candidate is saved.
    class FailureSession:
        def __init__(self):
            self.responses = [
                FakeResponse(data=transaction),
                FakeResponse(data=history),
                FakeResponse(error=error),
            ]

        def get(self, url, headers=None, ssl=None):
            if not self.responses:
                raise AssertionError("Unexpected HTTP request")
            return self.responses.pop(0)

    session = FailureSession()

    processed = asyncio.run(collector.process_pending_blocks(session))

    assert processed == 0
    assert manager.count_historical_candidates(974500) == 1

    pending = manager.get_pending_blocks()
    assert len(pending) == 1
    assert pending[0]["next_index"] == 0
    assert pending[0]["selected_indexes"] == [4]


def test_process_pending_blocks_preserves_checkpoint_when_history_not_ready(
    tmp_path,
):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )
    collector = DecoyCollector(manager)

    manager.add_pending_block(
        block_height=974500,
        block_size=500000,
        tx_count=10,
        selected_indexes=[4],
    )

    script = (
        bytes.fromhex("76a914")
        + bytes(range(20))
        + bytes.fromhex("88ac")
    )
    transaction = {
        "txid": "c" * 64,
        "vout": [{
            "n": 0,
            "value": 10000,
            "scriptPubKey": {
                "type": "pubkeyhash",
                "hex": script.hex(),
                "addresses": [p2pkh_address_for_script(script)],
            },
        }],
    }
    indexing_history = {
        "tx_count": 4,
        "freshness": {
            "indexing": {
                "history_state": "indexing",
                "indexed_height": 974540,
                "committed_height": 974540,
            },
        },
    }

    class FailureSession:
        def __init__(self):
            self.responses = [
                FakeResponse(data=transaction),
                FakeResponse(data=indexing_history),
            ]

        def get(self, url, headers=None, ssl=None):
            if not self.responses:
                raise AssertionError("Unexpected HTTP request")
            return self.responses.pop(0)

    processed = asyncio.run(
        collector.process_pending_blocks(FailureSession())
    )

    assert processed == 0
    assert manager.count_historical_candidates(974500) == 0

    pending = manager.get_pending_blocks()
    assert len(pending) == 1
    assert pending[0]["next_index"] == 0


def test_process_pending_blocks_preserves_checkpoint_when_request_budget_exhausted(
    tmp_path,
):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )
    collector = DecoyCollector(manager)
    collector._request_budget = RequestBudget(max_requests=1, delay=0)

    manager.add_pending_block(
        block_height=974500,
        block_size=500000,
        tx_count=10,
        selected_indexes=[4],
    )

    script = (
        bytes.fromhex("76a914")
        + bytes(range(20))
        + bytes.fromhex("88ac")
    )
    transaction = {
        "txid": "d" * 64,
        "vout": [{
            "n": 0,
            "value": 10000,
            "scriptPubKey": {
                "type": "pubkeyhash",
                "hex": script.hex(),
                "addresses": [p2pkh_address_for_script(script)],
            },
        }],
    }

    class BudgetSession:
        def __init__(self):
            self.responses = [FakeResponse(data=transaction)]
            self.urls = []

        def get(self, url, headers=None, ssl=None):
            self.urls.append(url)
            if not self.responses:
                raise AssertionError("Unexpected HTTP request")
            return self.responses.pop(0)

    session = BudgetSession()
    processed = asyncio.run(collector.process_pending_blocks(session))

    assert processed == 0
    assert len(session.urls) == 1
    assert collector._request_budget.requests_made == 1
    assert manager.count_historical_candidates(974500) == 0

    pending = manager.get_pending_blocks()
    assert len(pending) == 1
    assert pending[0]["next_index"] == 0


def test_process_pending_blocks_retry_does_not_duplicate_saved_candidates(
    tmp_path,
):
    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )
    collector = DecoyCollector(manager)

    manager.add_pending_block(
        block_height=974500,
        block_size=500000,
        tx_count=10,
        selected_indexes=[4],
    )

    def make_output(seed, output_index):
        script = (
            bytes.fromhex("76a914")
            + bytes([seed]) * 20
            + bytes.fromhex("88ac")
        )
        return {
            "n": output_index,
            "value": 10000,
            "scriptPubKey": {
                "type": "pubkeyhash",
                "hex": script.hex(),
                "addresses": [p2pkh_address_for_script(script)],
            },
        }

    transaction = {
        "txid": "e" * 64,
        "vout": [
            make_output(1, 0),
            make_output(2, 1),
        ],
    }

    ready_history = {
        "tx_count": 4,
        "freshness": {
            "indexing": {
                "history_state": "ready",
                "indexed_height": 974540,
                "committed_height": 974540,
            },
        },
    }

    class QueueSession:
        def __init__(self, responses):
            self.responses = list(responses)

        def get(self, url, headers=None, ssl=None):
            if not self.responses:
                raise AssertionError("Unexpected HTTP request")
            return self.responses.pop(0)

    # First run: save the first candidate, then fail on the second address.
    first_session = QueueSession([
        FakeResponse(data=transaction),
        FakeResponse(data=ready_history),
        FakeResponse(error=RuntimeError("Simulated address lookup failure")),
    ])

    first_processed = asyncio.run(
        collector.process_pending_blocks(first_session)
    )

    assert first_processed == 0
    assert manager.count_historical_candidates(974500) == 1

    pending = manager.get_pending_blocks()
    assert len(pending) == 1
    assert pending[0]["next_index"] == 0

    # Second run: retry the transaction and successfully check both addresses.
    second_session = QueueSession([
        FakeResponse(data=transaction),
        FakeResponse(data=ready_history),
        FakeResponse(data=ready_history),
    ])

    second_processed = asyncio.run(
        collector.process_pending_blocks(second_session)
    )

    assert second_processed == 1
    assert manager.count_historical_candidates(974500) == 2
    assert manager.get_pending_blocks() == []




def test_process_pending_blocks_preserves_checkpoint_after_database_failure(
    tmp_path,
    monkeypatch,
):
    import sqlite3

    manager = DecoyManager(
        database_path=str(tmp_path / "decoys.sqlite3"),
        pool_dir=str(tmp_path / "empty_pool"),
    )
    collector = DecoyCollector(manager)

    manager.add_pending_block(
        block_height=974500,
        block_size=500000,
        tx_count=10,
        selected_indexes=[4],
    )

    script = (
        bytes.fromhex("76a914")
        + bytes(range(20))
        + bytes.fromhex("88ac")
    )

    transaction = {
        "txid": "f" * 64,
        "vout": [{
            "n": 0,
            "value": 10000,
            "scriptPubKey": {
                "type": "pubkeyhash",
                "hex": script.hex(),
                "addresses": [p2pkh_address_for_script(script)],
            },
        }],
    }

    history = {
        "tx_count": 4,
        "freshness": {
            "indexing": {
                "history_state": "ready",
                "indexed_height": 974540,
                "committed_height": 974540,
            },
        },
    }

    class QueueSession:
        def __init__(self):
            self.responses = [
                FakeResponse(data=transaction),
                FakeResponse(data=history),
            ]

        def get(self, url, headers=None, ssl=None):
            if not self.responses:
                raise AssertionError("Unexpected HTTP request")
            return self.responses.pop(0)

    def fail_to_save(candidate):
        raise sqlite3.OperationalError("Simulated database write failure")

    monkeypatch.setattr(manager, "add_candidate", fail_to_save)

    processed = asyncio.run(
        collector.process_pending_blocks(QueueSession())
    )

    assert processed == 0
    assert manager.count_historical_candidates(974500) == 0

    pending = manager.get_pending_blocks()
    assert len(pending) == 1
    assert pending[0]["next_index"] == 0
    assert pending[0]["selected_indexes"] == [4]
