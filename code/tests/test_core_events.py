"""E03-S2: core.events, the one place that owns live values, history and the feed.

InMemoryEventStore must give exactly the entries data_hub.record_event gives today
(pinned in test_ingest_characterization.py), and no method may hand out its internal deques.
"""
import ast
import os
import threading
from collections import deque

import pytest

import data_hub
from core import events as core_events
from core.events import EventStore, InMemoryEventStore


@pytest.fixture()
def store():
    return InMemoryEventStore()


def order(number='1001', product='FluVaccine', status='Released', **extra):
    return {'orderNumber': number, 'product': product, 'status': status, 'lotNumber': 'L1', **extra}


# Same inputs the S1 characterization tests feed to data_hub.record_event
S1_FIXTURES = [
    ('ISPEMTemp', 'FromPLC', 1000, {'value': 21.5, 'orderNumber': '1001'}),
    ('manufacturing_orders', 'FromUX', 5, order(status='Started', value='ignored')),
    ('ISPESpeed', None, 5, {'status': 'x'}),
    ('NotATopic', 'k', 1, {'value': 1}),
    ('ISPEMTemp', 'k', 1, None),
    ('ISPEMTemp', 'k', 1, 3.2),
    ('ISPEMTemp', 'k', 1, 'text'),
    ('ISPEMTemp', 'k', 1, [1, 2]),
    ('ISPEStartPhase1', 'FromUX', 5, {'value': True, 'orderNumber': '7', 'product': 'P', 'lotNumber': 'L'}),
    ('manufacturing_orders', 'FromUX', 9, order(number='42', status='Started')),
    ('ISPEMTemp', 'FromPLC', 90_000, {'value': 21.5, 'orderNumber': '7'}),
]


class TestProtocol:
    def test_in_memory_store_is_an_event_store(self, store):
        assert isinstance(store, EventStore)

    def test_topics_come_from_data_hub(self, store):
        assert store.topics() == list(data_hub.TOPICS)


class TestRecord:
    def test_entry_shape(self, store):
        entry = store.record('ISPEMTemp', 'FromPLC', 1000, {'value': 21.5})
        assert entry == {'timestamp': 1000, 'value': 21.5, 'kafka_key': 'FromPLC',
                         'kafka_timestamp': 1000, 'message': {'value': 21.5}}
        assert store.latest('ISPEMTemp') == entry

    def test_order_value_comes_from_status(self, store):
        store.record('manufacturing_orders', 'FromUX', 1, order(status='Started'))
        assert store.latest('manufacturing_orders')['value'] == 'Started'

    def test_unknown_topic_is_ignored(self, store):
        assert store.record('NotATopic', 'k', 1, {'value': 1}) is None
        assert store.history('NotATopic') == []
        assert store.recent() == []

    @pytest.mark.parametrize('message', [None, 3.2, 'text', [1, 2]])
    def test_non_dict_is_ignored(self, store, message):
        assert store.record('ISPEMTemp', 'k', 1, message) is None
        assert store.history('ISPEMTemp') == []

    def test_message_is_deep_copied(self, store):
        message = {'value': 1, 'nested': {'a': 1}}
        store.record('ISPEMTemp', 'k', 1, message)
        message['nested']['a'] = 2
        assert store.latest('ISPEMTemp')['message'] == {'value': 1, 'nested': {'a': 1}}

    def test_cap_drops_the_oldest(self, store):
        assert core_events.MAX_EVENTS_PER_TOPIC == data_hub.MAX_EVENTS_PER_TOPIC == 5000
        for i in range(5003):
            store.record('ISPEPressure', 'k', i, {'value': i})
        items = store.history('ISPEPressure')
        assert len(items) == 5000
        assert (items[0]['timestamp'], items[-1]['timestamp']) == (3, 5002)
        assert store.history('ISPEMTemp') == []

    def test_cap_can_be_set(self):
        small = InMemoryEventStore(max_per_topic=2)
        for i in range(3):
            small.record('ISPEMTemp', 'k', i, {'value': i})
        assert [e['value'] for e in small.history('ISPEMTemp')] == [1, 2]


class TestLatestHistory:
    def test_empty_and_unknown(self, store):
        assert store.latest('ISPEMTemp') is None
        assert store.latest('NotATopic') is None
        assert store.history('ISPEMTemp') == []

    def test_history_is_oldest_first(self, store):
        for i in range(5):
            store.record('ISPEMTemp', 'k', i, {'value': i})
        assert [e['value'] for e in store.history('ISPEMTemp')] == [0, 1, 2, 3, 4]
        assert store.latest('ISPEMTemp')['value'] == 4

    def test_history_limit_keeps_the_newest(self, store):
        for i in range(5):
            store.record('ISPEMTemp', 'k', i, {'value': i})
        assert [e['value'] for e in store.history('ISPEMTemp', limit=2)] == [3, 4]
        assert [e['value'] for e in store.history('ISPEMTemp', limit=10)] == [0, 1, 2, 3, 4]
        assert store.history('ISPEMTemp', limit=0) == []

    def test_history_is_a_list_not_the_internal_deque(self, store):
        store.record('ISPEMTemp', 'k', 1, {'value': 1})
        items = store.history('ISPEMTemp')
        assert type(items) is list
        items.append('extra')
        items.clear()
        assert len(store.history('ISPEMTemp')) == 1

    def test_no_method_returns_a_deque(self, store):
        store.record('ISPEMTemp', 'k', 1, {'value': 1})
        results = [store.latest('ISPEMTemp'), store.history('ISPEMTemp'), store.recent(), store.topics()]
        assert not any(isinstance(r, deque) for r in results)


class TestRecent:
    def test_merged_across_topics_newest_first(self, store):
        store.record('ISPEMTemp', 'k', 10, {'value': 1})
        store.record('ISPESpeed', 'k', 30, {'value': 2})
        store.record('manufacturing_orders', 'k', 20, order())
        rows = store.recent()
        assert [(r['topic'], r['timestamp']) for r in rows] == [
            ('ISPESpeed', 30), ('manufacturing_orders', 20), ('ISPEMTemp', 10)]
        assert rows[0]['value'] == 2
        assert rows[0]['message'] == {'value': 2}

    def test_since_is_inclusive(self, store):
        for ts in (10, 20, 30):
            store.record('ISPEMTemp', 'k', ts, {'value': ts})
        assert [r['timestamp'] for r in store.recent(since_ms=20)] == [30, 20]

    def test_recent_rows_do_not_change_the_store(self, store):
        store.record('ISPEMTemp', 'k', 10, {'value': 1})
        store.recent()[0]['value'] = 'changed'
        assert store.latest('ISPEMTemp')['value'] == 1
        assert 'topic' not in store.latest('ISPEMTemp')


class TestSameAsRecordEvent:
    def test_s1_fixtures_give_the_same_entries(self, store, monkeypatch):
        # data_hub.record_event writes to the core store; give it a fresh one to compare with
        via_record_event = InMemoryEventStore()
        monkeypatch.setattr(core_events, '_store', via_record_event)
        for topic, key, ts, message in S1_FIXTURES:
            data_hub.record_event(topic, key, ts, message)
            store.record(topic, key, ts, message)
        assert any(store.history(t) for t in data_hub.TOPICS)
        for topic in data_hub.TOPICS:
            assert store.history(topic) == via_record_event.history(topic), topic
            assert store.latest(topic) == via_record_event.latest(topic), topic


class TestThreadSafety:
    def test_two_writers_lose_no_events(self, store):
        n = 2000
        barrier = threading.Barrier(2)

        def write(topic):
            barrier.wait()
            for i in range(n):
                store.record(topic, 'k', i, {'value': i})
                store.record('ISPEMTemp', 'k', i, {'value': i})

        threads = [threading.Thread(target=write, args=(t,)) for t in ('ISPESpeed', 'ISPEPressure')]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(store.history('ISPESpeed')) == n
        assert len(store.history('ISPEPressure')) == n
        assert len(store.history('ISPEMTemp')) == 2 * n

    def test_reader_during_writes(self, store):
        stop = threading.Event()
        errors = []

        def write():
            i = 0
            while not stop.is_set():
                store.record('ISPEMTemp', 'k', i, {'value': i})
                i += 1

        writer = threading.Thread(target=write)
        writer.start()
        try:
            for _ in range(200):
                store.history('ISPEMTemp')
                store.recent()
        except RuntimeError as e:   # "deque mutated during iteration"
            errors.append(e)
        finally:
            stop.set()
            writer.join()
        assert errors == []


class TestAccessor:
    def test_get_store_gives_one_shared_in_memory_store(self, monkeypatch):
        monkeypatch.setattr(core_events, '_store', None)
        first = core_events.get_store()
        assert isinstance(first, InMemoryEventStore)
        assert core_events.get_store() is first

    def test_set_store_replaces_it(self, monkeypatch):
        monkeypatch.setattr(core_events, '_store', None)
        other = InMemoryEventStore()
        core_events.set_store(other)
        assert core_events.get_store() is other


def test_only_the_core_wiring_imports_core_events():
    """S3 wires the store in through data_hub (delegation) and app (ingest start) only."""
    code_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    importers = set()
    for root, dirs, files in os.walk(code_dir):
        dirs[:] = [d for d in dirs if d not in ('tests', '__pycache__', 'static', 'templates')]
        for name in files:
            if not name.endswith('.py'):
                continue
            path = os.path.join(root, name)
            with open(path, encoding='utf-8', errors='replace') as f:
                tree = ast.parse(f.read(), filename=path)
            for node in ast.walk(tree):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods = [node.module] + [f'{node.module}.{a.name}' for a in node.names]
                if 'core.events' in mods:
                    importers.add(os.path.relpath(path, code_dir))
    assert importers == {'app.py', 'data_hub.py', 'aas_api.py'}


def test_no_production_code_uses_the_removed_transitional_api():
    code_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    banned = ('legacy_buffers', 'data_hub.events', 'data_hub_store.events', 'data_hub.snapshot',
              'data_hub_store.snapshot', 'data_hub.latest', 'data_hub_store.latest')
    hits = []
    for root, dirs, files in os.walk(code_dir):
        dirs[:] = [d for d in dirs if d not in ('tests', '__pycache__', 'static', 'templates')]
        for name in files:
            if name.endswith('.py'):
                path = os.path.join(root, name)
                with open(path, encoding='utf-8', errors='replace') as f:
                    source = f.read()
                hits += [f'{os.path.relpath(path, code_dir)}: {b}' for b in banned if b in source]
    assert hits == []
