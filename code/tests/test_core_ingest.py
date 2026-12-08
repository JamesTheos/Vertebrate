"""E03-S3: the core ingest is started by create_app(), once, and feeds core.events.

run.py no longer starts a consumer thread itself. data_hub.record_event / snapshot / latest
and app.data_store keep working by delegating to the core event store, so readers are
untouched (S4 switches them). The S1 characterization tests must still pass unchanged.
"""
import os
import threading

import pytest

import app as app_module
import data_hub
from core import events as core_events
from tests._auth import login_as
from tests.fake_kafka import FakeConsumer, StopIngest, msg

CODE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def clean_store(monkeypatch):
    monkeypatch.setattr(core_events, '_store', core_events.InMemoryEventStore(topics=data_hub.TOPICS))


@pytest.fixture()
def fresh_ingest(monkeypatch):
    """Forget any ingest started earlier in this process, and swallow the fake's stop signal."""
    monkeypatch.setattr(core_events, '_ingest_thread', None)
    original_hook = threading.excepthook

    def hook(args):
        if not issubclass(args.exc_type, StopIngest):
            original_hook(args)
    monkeypatch.setattr(threading, 'excepthook', hook)
    # topic creation talks to a real broker; the fake has nothing to create
    monkeypatch.setattr(app_module, 'create_topics_if_not_exist', lambda *a, **k: None)


def _ingest_threads():
    return [t for t in threading.enumerate() if t.name == core_events.INGEST_THREAD_NAME]


class TestDelegation:
    def test_record_event_lands_in_the_core_store(self, clean_store):
        data_hub.record_event('ISPEMTemp', 'FromPLC', 1, {'value': 3})
        assert core_events.get_store().latest('ISPEMTemp')['value'] == 3

    def test_data_hub_keeps_no_events_of_its_own(self):
        # E03-S4: readers use core.events; the transitional data_hub API is gone
        for name in ('events', 'snapshot', 'latest', '_store'):
            assert not hasattr(data_hub, name), name
        assert not hasattr(core_events.InMemoryEventStore, 'legacy_buffers')


class TestStartIngest:
    def test_disable_kafka_starts_no_thread(self, fresh_ingest, monkeypatch):
        monkeypatch.setenv('DISABLE_KAFKA', '1')
        monkeypatch.setattr(app_module, 'consumer', FakeConsumer([]))
        before = len(_ingest_threads())
        app_module.create_app()
        assert core_events._ingest_thread is None
        assert len(_ingest_threads()) == before

    def test_no_consumer_starts_no_thread(self, fresh_ingest, monkeypatch):
        monkeypatch.delenv('DISABLE_KAFKA', raising=False)
        monkeypatch.setattr(app_module, 'consumer', None)
        app_module.create_app()
        assert core_events._ingest_thread is None

    def test_create_app_twice_starts_one_ingest(self, fresh_ingest, clean_store, monkeypatch, app, client):
        monkeypatch.delenv('DISABLE_KAFKA', raising=False)
        fake = FakeConsumer([msg('ISPEMTemp', {'value': 22.5}, key='FromPLC', timestamp=1234)])
        monkeypatch.setattr(app_module, 'consumer', fake)

        first = app_module.create_app()
        second = app_module.create_app()
        thread = core_events._ingest_thread
        assert thread is not None
        assert thread.name == core_events.INGEST_THREAD_NAME
        assert thread.daemon
        assert first.extensions['core_ingest'] is thread
        assert second.extensions['core_ingest'] is thread
        thread.join(timeout=10)
        assert not thread.is_alive()

        assert fake.list_topics_calls == 1   # consume_messages ran exactly once
        assert core_events.get_store().latest('ISPEMTemp')['value'] == 22.5
        login_as(app, client, ['data-tree'])
        assert client.get('/data/ISPEMTemp').get_json() == [{'timestamp': 1234, 'value': 22.5}]

    def test_start_ingest_guard(self, fresh_ingest, monkeypatch):
        monkeypatch.delenv('DISABLE_KAFKA', raising=False)
        calls = []
        done = threading.Event()

        def run():
            calls.append(1)
            done.wait(5)

        class App:
            extensions = {}

        try:
            t1 = core_events.start_ingest(App(), run)
            t2 = core_events.start_ingest(App(), run)
            assert t1 is t2
        finally:
            done.set()
            t1.join(5)
        assert calls == [1]

    def test_ingest_creates_topics_before_consuming(self, fresh_ingest, monkeypatch):
        order = []
        monkeypatch.setattr(app_module, 'create_topics_if_not_exist',
                            lambda servers, topics: order.append(('create', sorted(topics))))
        monkeypatch.setattr(app_module, 'consume_messages', lambda: order.append(('consume',)))
        app_module.run_core_ingest()
        assert order == [('create', sorted(app_module.KAFKA_TOPICS)), ('consume',)]

    def test_topic_list_is_unchanged_by_s4(self):
        # same topics run.py and the ingest created before S4 (old data_store keys)
        assert sorted(app_module.KAFKA_TOPICS) == sorted(list(data_hub.TOPICS) + ['ISPESelectPhase1', 'order-management', 'workflows'])

    def test_topic_creation_failure_does_not_stop_ingest(self, fresh_ingest, monkeypatch):
        def boom(*a):
            raise RuntimeError('no broker')
        consumed = []
        monkeypatch.setattr(app_module, 'create_topics_if_not_exist', boom)
        monkeypatch.setattr(app_module, 'consume_messages', lambda: consumed.append(1))
        app_module.run_core_ingest()
        assert consumed == [1]


def test_run_py_no_longer_starts_a_consumer_thread():
    with open(os.path.join(CODE_DIR, 'run.py'), encoding='utf-8') as f:
        source = f.read()
    assert 'consume_messages' not in source
    assert 'threading.Thread' not in source
