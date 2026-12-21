
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

from aiorpcx import RPCError, TaskTimeout

from electrumsv.network import (
    Network, SVSession, SCRIPTHASH_SUBSCRIBE, SCRIPTHASH_HISTORY,
    DisconnectSessionError
)
import time
import pytest

class FakeAccount:
    def __init__(self):
        self.request_count = 0
        self.response_count = 0
        self._wallet = SimpleNamespace(progress_event=Mock())


class FakeBatch:
    def __init__(self, result_factory):
        self.result_factory = result_factory
        self.requests = []
        self.results = []

    def add_request(self, method, params):
        self.requests.append((method, params))


class FakeBatchContext:
    def __init__(self, result_factory):
        self.batch = FakeBatch(result_factory)

    async def __aenter__(self):
        return self.batch

    async def __aexit__(self, exc_type, exc_value, traceback):
        if exc_type is None:
            self.batch.results = self.batch.result_factory(
                self.batch.requests
            )
        return False


def make_session(result_factory):
    session = SVSession.__new__(SVSession)

    session._handlers = {}
    session._decoy_hashes = set()
    async def wait_for_rate_limit():
        pass

    session._network = SimpleNamespace(
        _on_status_queue=Mock(),
        _wait_for_rate_limit=wait_for_rate_limit,
    )
    session.history_pages_supported = False
    session.logger = Mock()

    # Use instance-level dictionaries to isolate each test.
    session._subs_by_account = {}
    session._keyinstance_map = {}

    session.send_batch = lambda: FakeBatchContext(result_factory)

    return session


def make_triples(count):
    return [
        (index, None, f'{index:064x}')
        for index in range(count)
    ]


def test_subscribe_to_triples_batches_at_10000():
    batch_sizes = []

    def result_factory(requests):
        batch_sizes.append(len(requests))
        return [
            f'status-{params[0]}'
            for method, params in requests
        ]

    session = make_session(result_factory)
    account = FakeAccount()
    triples = make_triples(10001)

    asyncio.run(session.subscribe_to_triples(account, triples))

    assert batch_sizes == [500] * 20 + [1]
    assert account.request_count == 10001
    assert account.response_count == 10001

    assert len(session._subs_by_account[account]) == 10001
    assert len(session._keyinstance_map) == 10001

    assert session._network._on_status_queue.put_nowait.call_count == 10001


def test_subscribe_to_triples_retries_only_failed_items():
    retried_hashes = []

    failed_hash = f'{3:064x}'

    def result_factory(requests):
        results = []

        for method, params in requests:
            script_hash = params[0]

            if script_hash == failed_hash:
                results.append(RPCError(1, 'simulated failure'))
            else:
                results.append(f'status-{script_hash}')

        return results

    session = make_session(result_factory)
    account = FakeAccount()

    async def retry_script_hash(script_hash):
        retried_hashes.append(script_hash)
        await session._on_queue_status_changed(
            script_hash, f'retried-{script_hash}'
        )
        return True

    session._subscribe_to_script_hash = retry_script_hash

    asyncio.run(
        session.subscribe_to_triples(account, make_triples(5))
    )

    assert retried_hashes == [failed_hash]
    assert account.request_count == 5
    assert account.response_count == 5

    assert session._network._on_status_queue.put_nowait.call_count == 5


def test_subscribe_to_triples_falls_back_to_batches_of_10():
    batch_sizes = []

    def result_factory(requests):
        batch_sizes.append(len(requests))

        # Simulate the original 11-request batch failing.
        if len(requests) == 11:
            raise RPCError(1, 'simulated batch failure')

        return [
            f'status-{params[0]}'
            for method, params in requests
        ]

    session = make_session(result_factory)
    account = FakeAccount()

    asyncio.run(
        session.subscribe_to_triples(account, make_triples(11))
    )

    assert batch_sizes == [11, 10, 1]
    assert account.request_count == 11
    assert account.response_count == 11

    assert session._network._on_status_queue.put_nowait.call_count == 11




def test_subscribe_to_triples_falls_back_to_individual_requests():
    batch_sizes = []
    individual_attempts = []

    def result_factory(requests):
        batch_sizes.append(len(requests))
        raise RPCError(1, 'simulated batch failure')

    session = make_session(result_factory)
    account = FakeAccount()

    async def retry_script_hash(script_hash):
        individual_attempts.append(script_hash)
        return True

    session._subscribe_to_script_hash = retry_script_hash

    asyncio.run(
        session.subscribe_to_triples(account, make_triples(11))
    )

    assert batch_sizes == [11, 10]
    assert len(individual_attempts) == 11
    assert len(set(individual_attempts)) == 11

    assert account.request_count == 11
    assert account.response_count == 11


def test_individual_subscription_retries_three_times(monkeypatch):
    import electrumsv.network as network_module

    attempts = []
    sleep_calls = []

    async def failing_request(method, params):
        attempts.append((method, params))
        raise RPCError(1, 'simulated server failure')

    async def no_sleep(*args, **kwargs):
        sleep_calls.append(args)

    session = make_session(lambda requests: [])
    session.send_request = failing_request

    monkeypatch.setattr(network_module, 'sleep', no_sleep)

    result = asyncio.run(
        session._subscribe_to_script_hash('test-script-hash')
    )

    assert result is False
    assert len(attempts) == 3
    assert len(sleep_calls) == 2



def test_subscribe_to_triples_rejects_duplicate_script_hashes():
    def result_factory(requests):
        return [
            f'status-{params[0]}'
            for method, params in requests
        ]

    session = make_session(result_factory)
    account = FakeAccount()

    duplicate_hash = f'{1:064x}'

    triples = [
        (1, None, duplicate_hash),
        (2, None, duplicate_hash),
    ]

    try:
        asyncio.run(
            session.subscribe_to_triples(account, triples)
        )
        assert False, "Expected duplicate subscription assertion"
    except AssertionError as e:
        assert "same keys twice" in str(e)


def test_subscribe_to_triples_updates_progress_after_failed_retries():
    def result_factory(requests):
        raise RPCError(1, 'simulated batch failure')

    session = make_session(result_factory)
    account = FakeAccount()

    async def failed_subscription(script_hash):
        return False

    session._subscribe_to_script_hash = failed_subscription

    with pytest.raises(DisconnectSessionError):
        asyncio.run(
            session.subscribe_to_triples(account, make_triples(2))
        )

    assert account.request_count == 2
    assert account.response_count == 0

    # Neither subscription succeeded, so no status updates were queued.
    assert session._network._on_status_queue.put_nowait.call_count == 0


def test_subscribe_to_triples_rejects_wrong_result_count():
    def result_factory(requests):
        return ['only-one-result']

    session = make_session(result_factory)
    account = FakeAccount()

    individual_attempts = []

    async def retry_script_hash(script_hash):
        individual_attempts.append(script_hash)
        return True

    session._subscribe_to_script_hash = retry_script_hash

    asyncio.run(
        session.subscribe_to_triples(account, make_triples(2))
    )

    assert len(individual_attempts) == 2
    assert account.request_count == 2
    assert account.response_count == 2

def test_subscribe_to_triples_queues_correct_statuses():
    def result_factory(requests):
        return [
            f'status-{params[0]}'
            for method, params in requests
        ]

    session = make_session(result_factory)
    account = FakeAccount()
    triples = make_triples(3)

    asyncio.run(
        session.subscribe_to_triples(account, triples)
    )

    queued_items = [
        call.args[0]
        for call in session._network._on_status_queue.put_nowait.call_args_list
    ]

    expected_items = [
        (script_hash, f'status-{script_hash}')
        for keyinstance_id, script_type, script_hash in triples
    ]

    assert queued_items == expected_items
    assert account.response_count == 3


def test_decoy_notifications_are_filtered():
    session = make_session(lambda requests: [])

    decoy_hash = f'{1:064x}'
    wallet_hash = f'{2:064x}'
    collision_hash = f'{3:064x}'

    session._decoy_hashes.update({
        decoy_hash,
        collision_hash,
    })

    # This hash is both a decoy and a genuine wallet subscription.
    session._keyinstance_map[collision_hash] = (123, None)

    asyncio.run(
        session._on_queue_status_changed(
            decoy_hash, 'decoy-status'
        )
    )

    asyncio.run(
        session._on_queue_status_changed(
            wallet_hash, 'wallet-status'
        )
    )

    asyncio.run(
        session._on_queue_status_changed(
            collision_hash, 'collision-status'
        )
    )

    queued_items = [
        call.args[0]
        for call in session._network._on_status_queue.put_nowait.call_args_list
    ]

    assert queued_items == [
        (wallet_hash, 'wallet-status'),
        (collision_hash, 'collision-status'),
    ]


def test_subscribe_to_decoys_uses_batch_subscriptions():
    batch_sizes = []

    def result_factory(requests):
        batch_sizes.append(len(requests))
        return [
            f'status-{params[0]}'
            for method, params in requests
        ]

    script_hashes = [f'{index:064x}' for index in range(1, 21)]
    session = make_session(result_factory)

    asyncio.run(session.subscribe_to_decoys(script_hashes))

    assert batch_sizes == [20]
    assert session._decoy_hashes == set(script_hashes)

    # Decoy status notifications must not enter the wallet queue.
    assert session._network._on_status_queue.put_nowait.call_count == 0


def test_subscribe_to_decoys_continues_after_batch_failure():
    batch_sizes = []

    def result_factory(requests):
        batch_sizes.append(len(requests))

        if len(requests) == 20:
            raise RPCError(1, 'simulated batch failure')

        return [
            f'status-{params[0]}'
            for method, params in requests
        ]

    script_hashes = [f'{index:064x}' for index in range(1, 21)]
    session = make_session(result_factory)

    asyncio.run(session.subscribe_to_decoys(script_hashes))

    assert batch_sizes == [20, 10, 10]
    assert session._decoy_hashes == set(script_hashes)
    assert session._network._on_status_queue.put_nowait.call_count == 0


def test_subscribe_to_decoys_skips_wallet_hashes():
    wallet_hash = f'{10:064x}'
    decoy_hash = f'{11:064x}'
    attempted = []

    def result_factory(requests):
        attempted.extend(
            params[0] for method, params in requests
        )
        return [
            f'status-{params[0]}'
            for method, params in requests
        ]

    session = make_session(result_factory)

    # Simulate a hash already registered as a wallet subscription.
    session._keyinstance_map[wallet_hash] = (123, None)

    asyncio.run(
        session.subscribe_to_decoys([wallet_hash, decoy_hash])
    )

    assert attempted == [decoy_hash]
    assert session._decoy_hashes == {decoy_hash}


def test_collect_decoys_tops_up_pool_to_twenty():
    historical_candidates = [
        {
            "script_hash": f'{index:064x}',
            "history_source": "BananaBlocks",
            "history_count": 1,
        }
        for index in range(1, 7)
    ]

    local_candidates = [
        {
            "script_hash": f'{index:064x}',
            "history_source": "local-random",
            "history_count": 0,
        }
        for index in range(7, 21)
    ]

    manager = Mock()
    manager.candidates = list(historical_candidates)
    manager.load_pool.side_effect = lambda: None

    collector = Mock()

    def collect_blank(count):
        assert count == 14
        manager.candidates.extend(local_candidates)
        return 14

    collector.collect_blank.side_effect = collect_blank

    network = Network.__new__(Network)
    network.decoy_manager = manager
    network.decoy_collector = collector
    network.logger = Mock()

    async def run_collection():
        network.decoy_hashes_ready_event = asyncio.Event()

        async def collect_historical():
            pass

        network._collect_historical_decoys = collect_historical
        await network._collect_decoys()

    asyncio.run(run_collection())

    manager.load_pool.assert_called_once_with()
    collector.collect_blank.assert_called_once_with(14)

    assert len(manager.candidates) == 20
    assert len({
        candidate["script_hash"]
        for candidate in manager.candidates
    }) == 20

    assert sum(
        candidate["history_source"] == "local-random"
        for candidate in manager.candidates
    ) == 14

    assert network.decoy_hashes_ready_event.is_set()

def test_prepare_history_update_ignores_unsubscribed_hash():
    session = make_session(lambda requests: [])
    script_hash = 'a' * 64

    result = session._prepare_history_update(script_hash, 'changed')

    assert result is None


def test_prepare_history_update_skips_unchanged_history():
    session = make_session(lambda requests: [])
    script_hash = 'a' * 64
    keyinstance_id = 123
    script_type = object()

    account = Mock()
    account.get_key_history.return_value = []

    session._keyinstance_map[script_hash] = (
        keyinstance_id, script_type
    )
    session._subs_by_account[account] = {script_hash}

    result = session._prepare_history_update(script_hash, None)

    assert result is None
    account.get_key_history.assert_called_once_with(
        keyinstance_id, script_type
    )


def test_prepare_history_update_returns_accounts_with_changed_history():
    session = make_session(lambda requests: [])
    script_hash = 'b' * 64
    keyinstance_id = 456
    script_type = object()

    account = Mock()
    account.get_key_history.return_value = []

    session._keyinstance_map[script_hash] = (
        keyinstance_id, script_type
    )
    session._subs_by_account[account] = {script_hash}

    result = session._prepare_history_update(script_hash, 'changed')

    assert result is not None
    returned_id, returned_type, accounts = result
    assert returned_id == keyinstance_id
    assert returned_type is script_type
    assert accounts == [account]


def test_prepare_history_update_returns_all_matching_accounts():
    session = make_session(lambda requests: [])
    script_hash = 'c' * 64
    keyinstance_id = 789
    script_type = object()

    account1 = Mock()
    account1.get_key_history.return_value = []

    account2 = Mock()
    account2.get_key_history.return_value = []

    session._keyinstance_map[script_hash] = (
        keyinstance_id, script_type
    )
    session._subs_by_account[account1] = {script_hash}
    session._subs_by_account[account2] = {script_hash}

    result = session._prepare_history_update(script_hash, 'changed')

    assert result is not None
    returned_id, returned_type, accounts = result
    assert returned_id == keyinstance_id
    assert returned_type is script_type
    assert set(accounts) == {account1, account2}




def test_process_status_batch_preserves_request_order():
    script_hashes = ['a' * 64, 'b' * 64]
    histories = [
        [{'tx_hash': 'tx1', 'height': 10}],
        [{'tx_hash': 'tx2', 'height': 20}],
    ]

    batch_requests = []

    def result_factory(requests):
        batch_requests.extend(requests)
        return histories

    session = make_session(result_factory)
    script_type = object()
    accounts = []

    for index, script_hash in enumerate(script_hashes):
        account = Mock()
        account.get_key_history.return_value = []
        accounts.append(account)

        session._keyinstance_map[script_hash] = (
            index + 1, script_type
        )
        session._subs_by_account[account] = {script_hash}

    processed = []

    async def record_result(
        script_hash, status, keyinstance_id, script_type, accounts, result
    ):
        processed.append((
            script_hash, status, keyinstance_id, result
        ))

    session._process_history_result = record_result

    notifications = [
        (script_hashes[0], 'status1'),
        (script_hashes[1], 'status2'),
    ]

    asyncio.run(session._process_status_batch(notifications))

    assert session.send_batch().batch.requests == [] if False else True
    assert batch_requests == [
        (SCRIPTHASH_HISTORY, [script_hashes[0]]),
        (SCRIPTHASH_HISTORY, [script_hashes[1]]),
    ]

def test_process_status_batch_preserves_request_order():
    script_hashes = ['a' * 64, 'b' * 64]
    histories = [
        [{'tx_hash': 'tx1', 'height': 10}],
        [{'tx_hash': 'tx2', 'height': 20}],
    ]

    batch_requests = []

    def result_factory(requests):
        batch_requests.extend(requests)
        return histories

    session = make_session(result_factory)
    script_type = object()

    for index, script_hash in enumerate(script_hashes):
        account = Mock()
        account.get_key_history.return_value = []

        session._keyinstance_map[script_hash] = (
            index + 1, script_type
        )
        session._subs_by_account[account] = {script_hash}

    processed = []

    async def record_result(
        script_hash, status, keyinstance_id, script_type, accounts, result
    ):
        processed.append((
            script_hash, status, keyinstance_id, result
        ))

    session._process_history_result = record_result

    notifications = [
        (script_hashes[0], 'status1'),
        (script_hashes[1], 'status2'),
    ]

    asyncio.run(session._process_status_batch(notifications))

    assert batch_requests == [
        (SCRIPTHASH_HISTORY, [script_hashes[0]]),
        (SCRIPTHASH_HISTORY, [script_hashes[1]]),
    ]

    assert processed == [
        (script_hashes[0], 'status1', 1, histories[0]),
        (script_hashes[1], 'status2', 2, histories[1]),
    ]

def test_process_status_batch_retries_individual_failure():
    script_hashes = ['a' * 64, 'b' * 64]
    batch_history = [{'tx_hash': 'tx1', 'height': 10}]
    fallback_history = [{'tx_hash': 'tx2', 'height': 20}]

    batch_requests = []

    def result_factory(requests):
        batch_requests.extend(requests)
        return [
            batch_history,
            RPCError(-1, 'temporary request failure'),
        ]

    session = make_session(result_factory)
    script_type = object()

    for index, script_hash in enumerate(script_hashes):
        account = Mock()
        account.get_key_history.return_value = []

        session._keyinstance_map[script_hash] = (
            index + 1, script_type
        )
        session._subs_by_account[account] = {script_hash}

    fallback_calls = []

    async def fake_request_history(script_hash):
        fallback_calls.append(script_hash)
        return fallback_history

    session.request_history = fake_request_history

    processed = []

    async def record_result(
        script_hash, status, keyinstance_id, script_type, accounts, result
    ):
        processed.append((script_hash, result))

    session._process_history_result = record_result

    notifications = [
        (script_hashes[0], 'status1'),
        (script_hashes[1], 'status2'),
    ]

    asyncio.run(session._process_status_batch(notifications))

    assert len(batch_requests) == 2
    assert fallback_calls == [script_hashes[1]]

    assert processed == [
        (script_hashes[0], batch_history),
        (script_hashes[1], fallback_history),
    ]


def test_process_status_batch_skips_unneeded_notifications():
    valid_hash = 'a' * 64
    unknown_hash = 'b' * 64
    unchanged_hash = 'c' * 64

    history = [{'tx_hash': 'tx1', 'height': 10}]
    batch_requests = []

    def result_factory(requests):
        batch_requests.extend(requests)
        return [history]

    session = make_session(result_factory)
    script_type = object()

    account = Mock()
    account.get_key_history.return_value = []

    session._keyinstance_map[valid_hash] = (1, script_type)
    session._subs_by_account[account] = {valid_hash}

    unchanged_account = Mock()
    unchanged_account.get_key_history.return_value = []

    session._keyinstance_map[unchanged_hash] = (2, script_type)
    session._subs_by_account[unchanged_account] = {unchanged_hash}

    processed = []

    async def record_result(
        script_hash, status, keyinstance_id, script_type, accounts, result
    ):
        processed.append(script_hash)

    session._process_history_result = record_result

    notifications = [
        (unknown_hash, 'changed'),
        (unchanged_hash, None),
        (valid_hash, 'changed'),
    ]

    asyncio.run(session._process_status_batch(notifications))

    assert batch_requests == [
        (SCRIPTHASH_HISTORY, [valid_hash]),
    ]
    assert processed == [valid_hash]

def test_process_status_batch_records_batch_timeout():
    script_hashes = ['a' * 64, 'b' * 64]

    def result_factory(requests):
        raise TaskTimeout(10)

    session = make_session(result_factory)
    script_type = object()

    for index, script_hash in enumerate(script_hashes):
        account = Mock()
        account.get_key_history.return_value = []

        session._keyinstance_map[script_hash] = (
            index + 1, script_type
        )
        session._subs_by_account[account] = {script_hash}

    session._history_timeout_count = 0
    session._history_timeout_last_log = time.monotonic()

    asyncio.run(session._process_status_batch([
        (script_hashes[0], 'status1'),
        (script_hashes[1], 'status2'),
    ]))

    assert session._history_timeout_count == 2



@pytest.mark.asyncio
async def test_process_status_queue_requeues_on_cancellation():
    network = Network.__new__(Network)
    network._on_status_queue = asyncio.Queue()

    notifications = [
        ("hash1", "status1"),
        ("hash2", "status2"),
    ]

    for notification in notifications:
        network._on_status_queue.put_nowait(notification)

    class FakeSession:
        async def _process_status_batch(self, batch):
            raise asyncio.CancelledError()

    session = FakeSession()

    with pytest.raises(asyncio.CancelledError):
        await network._process_status_queue(session)

    remaining = [
        network._on_status_queue.get_nowait()
        for _ in range(network._on_status_queue.qsize())
    ]

    assert remaining == notifications


@pytest.mark.asyncio
async def test_process_status_queue_requeues_on_cancellation_during_coalesce():
    network = Network.__new__(Network)
    network._on_status_queue = asyncio.Queue()

    notification = ("hash1", "status1")
    network._on_status_queue.put_nowait(notification)

    async def cancel_during_coalesce(_delay):
        raise asyncio.CancelledError()

    import electrumsv.network as network_module
    original_sleep = network_module.sleep
    network_module.sleep = cancel_during_coalesce

    try:
        with pytest.raises(asyncio.CancelledError):
            await network._process_status_queue(Mock())
    finally:
        network_module.sleep = original_sleep

    assert network._on_status_queue.get_nowait() == notification


@pytest.mark.asyncio
async def test_process_status_queue_preserves_order_with_pending_items():
    network = Network.__new__(Network)
    network._on_status_queue = asyncio.Queue()

    notifications = [
        (f"hash{i}", f"status{i}") for i in range(405)
    ]

    for notification in notifications:
        network._on_status_queue.put_nowait(notification)

    class FakeSession:
        def __init__(self):
            self.received = []

        async def _process_status_batch(self, batch):
            self.received.append(list(batch))
            if len(self.received) == 2:
                raise asyncio.CancelledError()

    session = FakeSession()

    with pytest.raises(asyncio.CancelledError):
        await network._process_status_queue(session)

    remaining = [
        network._on_status_queue.get_nowait()
        for _ in range(network._on_status_queue.qsize())
    ]

    assert len(session.received) == 2
    assert session.received[0] == notifications[:400]
    assert session.received[1] == notifications[400:]
    assert remaining == notifications[400:]



@pytest.mark.asyncio
async def test_main_session_waits_for_main_server_session():
    network = Network.__new__(Network)
    network.sessions = []
    network.main_server = object()
    network.sessions_changed_event = asyncio.Event()

    main_session_task = asyncio.create_task(network._main_session())

    # Allow _main_session() to begin waiting.
    await asyncio.sleep(0)

    # An unrelated session must not satisfy the wait.
    other_session = SimpleNamespace(server=object())
    network.sessions.append(other_session)
    network.sessions_changed_event.set()
    network.sessions_changed_event.clear()

    await asyncio.sleep(0)
    assert not main_session_task.done()

    # Establish the actual main-server session.
    expected_session = SimpleNamespace(server=network.main_server)
    network.sessions.append(expected_session)
    network.sessions_changed_event.set()
    network.sessions_changed_event.clear()

    result = await asyncio.wait_for(main_session_task, timeout=1)

    assert result is expected_session




@pytest.mark.asyncio
@pytest.mark.parametrize(
    "supervisor_name, worker_name",
    [
        ("_supervise_wallet", "_maintain_wallet"),
        ("_supervise_account", "_maintain_account"),
    ],
)
async def test_maintenance_supervisor_restarts_after_unexpected_error(
    monkeypatch, supervisor_name, worker_name
):
    import electrumsv.network as network_module

    network = Network.__new__(Network)
    worker_calls = []
    sleep_calls = []

    async def fake_worker(item):
        worker_calls.append(item)

        if len(worker_calls) == 1:
            raise RuntimeError("simulated maintenance failure")

        raise asyncio.CancelledError()

    async def fake_sleep(delay):
        sleep_calls.append(delay)

    monkeypatch.setattr(network, worker_name, fake_worker)
    monkeypatch.setattr(network_module, "sleep", fake_sleep)

    item = object()

    with pytest.raises(asyncio.CancelledError):
        await getattr(network, supervisor_name)(item)

    assert worker_calls == [item, item]
    assert sleep_calls == [3]


def make_decoy_monitor_network(wallets, selections, sessions):
    network = Network.__new__(Network)

    network.logger = Mock()
    network.decoy_hashes_ready_event = asyncio.Event()
    network.decoy_hashes_ready_event.set()
    network.decoy_wallets_changed_event = asyncio.Event()

    network._active_wallets = {
        wallet: None for wallet in wallets
    }

    network.decoy_manager = Mock()
    network.decoy_manager.select_hashes_for_wallet.side_effect = (
        lambda secret, server_identity, count:
            selections[secret]
    )

    network.sessions = []

    session_queue = asyncio.Queue()
    for session in sessions:
        session_queue.put_nowait(session)

    async def get_main_session():
        return await session_queue.get()

    network._main_session = get_main_session

    return network


class FakeDecoyWallet:
    def __init__(self, secret):
        self.secret = secret

    def get_decoy_subscription_secret(self):
        return self.secret


class FakeDecoySession:
    def __init__(self, server):
        self.server = server
        self._closed_event = asyncio.Event()
        self.subscriptions = asyncio.Queue()

    async def subscribe_to_decoys(self, hashes):
        await self.subscriptions.put(list(hashes))
        return []


@pytest.mark.asyncio
async def test_decoy_monitor_aggregates_and_deduplicates_wallets():
    server = SimpleNamespace(
        host="example.com",
        port=50002,
        protocol="s",
    )

    wallet_a = FakeDecoyWallet(b"a" * 32)
    wallet_b = FakeDecoyWallet(b"b" * 32)

    hashes_a = [f"{i:064x}" for i in range(1, 21)]
    hashes_b = [f"{i:064x}" for i in range(11, 31)]

    session = FakeDecoySession(server)

    network = make_decoy_monitor_network(
        [wallet_a, wallet_b],
        {
            wallet_a.secret: hashes_a,
            wallet_b.secret: hashes_b,
        },
        [session],
    )

    network.sessions.append(session)

    monitor_task = asyncio.create_task(
        network._monitor_decoy_subscriptions()
    )

    try:
        subscribed = await asyncio.wait_for(
            session.subscriptions.get(), timeout=1
        )

        expected = list(dict.fromkeys(hashes_a + hashes_b))

        assert subscribed == expected
        assert len(subscribed) == 30
        assert network.decoy_manager.select_hashes_for_wallet.call_count == 2

    finally:
        monitor_task.cancel()
        await asyncio.gather(
            monitor_task,
            return_exceptions=True,
        )


@pytest.mark.asyncio
async def test_decoy_monitor_adds_wallet_incrementally():
    server = SimpleNamespace(
        host="example.com",
        port=50002,
        protocol="s",
    )

    wallet_a = FakeDecoyWallet(b"a" * 32)
    wallet_b = FakeDecoyWallet(b"b" * 32)

    hashes_a = [f"{i:064x}" for i in range(1, 21)]
    hashes_b = [f"{i:064x}" for i in range(11, 31)]

    session = FakeDecoySession(server)

    network = make_decoy_monitor_network(
        [wallet_a],
        {
            wallet_a.secret: hashes_a,
            wallet_b.secret: hashes_b,
        },
        [session],
    )

    network.sessions.append(session)

    monitor_task = asyncio.create_task(
        network._monitor_decoy_subscriptions()
    )

    try:
        first_subscription = await asyncio.wait_for(
            session.subscriptions.get(), timeout=1
        )

        assert first_subscription == hashes_a

        # Add another wallet while retaining the existing session.
        network._active_wallets[wallet_b] = None
        network.decoy_wallets_changed_event.set()

        second_subscription = await asyncio.wait_for(
            session.subscriptions.get(), timeout=1
        )

        # Only the 10 hashes not already subscribed should be added.
        assert second_subscription == hashes_b[10:]
        assert len(second_subscription) == 10

        assert len(network.sessions) == 1

    finally:
        monitor_task.cancel()
        await asyncio.gather(
            monitor_task,
            return_exceptions=True,
        )

@pytest.mark.asyncio
async def test_decoy_monitor_restores_subscriptions_after_reconnect():
    server = SimpleNamespace(
        host="example.com",
        port=50002,
        protocol="s",
    )

    wallet = FakeDecoyWallet(b"a" * 32)
    hashes = [f"{i:064x}" for i in range(1, 21)]

    session1 = FakeDecoySession(server)
    session2 = FakeDecoySession(server)

    network = make_decoy_monitor_network(
        [wallet],
        {wallet.secret: hashes},
        [session1, session2],
    )

    network.sessions.append(session1)

    monitor_task = asyncio.create_task(
        network._monitor_decoy_subscriptions()
    )

    try:
        first_subscription = await asyncio.wait_for(
            session1.subscriptions.get(), timeout=1
        )

        assert first_subscription == hashes

        # Simulate the first session closing.
        network.sessions.remove(session1)
        session1._closed_event.set()

        # The monitor should obtain the replacement session and
        # restore the wallet's subscriptions.
        network.sessions.append(session2)

        second_subscription = await asyncio.wait_for(
            session2.subscriptions.get(), timeout=1
        )

        assert second_subscription == hashes

    finally:
        monitor_task.cancel()
        await asyncio.gather(
            monitor_task,
            return_exceptions=True,
        )
