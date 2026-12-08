"""E03-S1: pin today's Kafka ingest behaviour before it moves into code/core.

These tests describe the code as it is, not as it should be. Where today's behaviour looks
odd, the test still pins it and a comment says so; the fix belongs to a later story.

Covered: data_hub.record_event / snapshot / latest, how app.data_store shares the data hub
deques, app.consume_messages driven by a scripted fake consumer, and the response shape of
the readers /data/<topic>, /api/tree, /api/topic/<t>/events and /api/events/recent.
"""
import pytest

import app as app_module
import data_hub
from tests._auth import login_as
from tests.fake_kafka import FakeConsumer, FakeMessage, StopIngest, eof, kafka_error, msg

LIST_TOPICS = ('ISPESelectPhase1', 'manufacturing_orders', 'order-management', 'workflows')


@pytest.fixture(autouse=True)
def clean_stores():
    """Empty the module-level stores for each test and put the old contents back afterwards."""
    saved_events = {t: list(d) for t, d in data_hub.events.items()}
    saved_lists = {t: list(app_module.data_store[t]) for t in LIST_TOPICS}
    for d in data_hub.events.values():
        d.clear()
    for t in LIST_TOPICS:
        app_module.data_store[t].clear()
    yield
    for t, items in saved_events.items():
        data_hub.events[t].clear()
        data_hub.events[t].extend(items)
    for t, items in saved_lists.items():
        app_module.data_store[t].clear()
        app_module.data_store[t].extend(items)


def run_ingest(monkeypatch, messages, topics=None):
    """Run app.consume_messages against a FakeConsumer until the script is used up."""
    fake = FakeConsumer(messages, topics=topics)
    monkeypatch.setattr(app_module, 'consumer', fake)
    try:
        app_module.consume_messages()
    except StopIngest:
        pass
    return fake


def order(number='1001', product='FluVaccine', status='Released', **extra):
    return {'orderNumber': number, 'product': product, 'status': status, 'lotNumber': 'L1', **extra}


# ── data_hub.record_event ────────────────────────────────────────────────────

class TestRecordEvent:
    def test_entry_shape_for_a_value_topic(self):
        message = {'value': 21.5, 'orderNumber': '1001'}
        data_hub.record_event('ISPEMTemp', 'FromPLC', 1000, message)
        assert list(data_hub.events['ISPEMTemp']) == [{
            'timestamp': 1000,
            'value': 21.5,
            'kafka_key': 'FromPLC',
            'kafka_timestamp': 1000,
            'message': {'value': 21.5, 'orderNumber': '1001'},
        }]

    def test_order_topic_takes_value_from_status(self):
        data_hub.record_event('manufacturing_orders', 'FromUX', 5, order(status='Started', value='ignored'))
        assert data_hub.latest('manufacturing_orders')['value'] == 'Started'

    def test_value_topic_without_value_key_records_none(self):
        data_hub.record_event('ISPESpeed', None, 5, {'status': 'x'})
        entry = data_hub.latest('ISPESpeed')
        assert entry['value'] is None
        assert entry['kafka_key'] is None

    def test_unknown_topic_is_ignored(self):
        data_hub.record_event('NotATopic', 'k', 1, {'value': 1})
        assert 'NotATopic' not in data_hub.events
        assert all(len(d) == 0 for d in data_hub.events.values())

    @pytest.mark.parametrize('message', [None, 3.2, 'text', [1, 2]])
    def test_non_dict_message_is_ignored(self, message):
        data_hub.record_event('ISPEMTemp', 'k', 1, message)
        assert len(data_hub.events['ISPEMTemp']) == 0

    def test_message_is_deep_copied(self):
        message = {'value': 1, 'nested': {'a': 1}}
        data_hub.record_event('ISPEMTemp', 'k', 1, message)
        message['value'] = 2
        message['nested']['a'] = 2
        stored = data_hub.latest('ISPEMTemp')['message']
        assert stored == {'value': 1, 'nested': {'a': 1}}
        # the top-level 'value' was read before the caller changed it
        assert data_hub.latest('ISPEMTemp')['value'] == 1

    def test_cap_is_5000_per_topic_and_drops_the_oldest(self):
        assert data_hub.MAX_EVENTS_PER_TOPIC == 5000
        for i in range(5003):
            data_hub.record_event('ISPEPressure', 'k', i, {'value': i})
        items = data_hub.snapshot('ISPEPressure')
        assert len(items) == 5000
        assert items[0]['timestamp'] == 3
        assert items[-1]['timestamp'] == 5002
        # other topics are not affected by one topic's cap
        assert len(data_hub.events['ISPEMTemp']) == 0

    def test_every_known_topic_has_a_store(self):
        assert set(data_hub.events) == set(data_hub.TOPICS)
        assert data_hub.VALUE_TOPICS == [
            'ISPEMTemp', 'ISPESpeed', 'ISPEPressure', 'ISPEAmbTemp',
            'ISPEStartPhase1', 'ISPEScene1', 'ISPEScene2']


# ── data_hub.snapshot / latest ───────────────────────────────────────────────

class TestSnapshotLatest:
    def test_empty_topic(self):
        assert data_hub.snapshot('ISPEMTemp') == []
        assert data_hub.latest('ISPEMTemp') is None

    def test_unknown_topic(self):
        assert data_hub.snapshot('NotATopic') == []
        assert data_hub.latest('NotATopic') is None

    def test_filled_topic(self):
        for i in range(3):
            data_hub.record_event('ISPEMTemp', 'k', i, {'value': i})
        assert [e['value'] for e in data_hub.snapshot('ISPEMTemp')] == [0, 1, 2]
        assert data_hub.latest('ISPEMTemp')['value'] == 2

    def test_snapshot_is_a_copy_of_the_list(self):
        data_hub.record_event('ISPEMTemp', 'k', 1, {'value': 1})
        snap = data_hub.snapshot('ISPEMTemp')
        snap.append('extra')
        assert len(data_hub.events['ISPEMTemp']) == 1

    def test_latest_returns_the_stored_entry_itself(self):
        # today a reader could mutate the stored entry through latest(); pinned, not endorsed
        data_hub.record_event('ISPEMTemp', 'k', 1, {'value': 1})
        assert data_hub.latest('ISPEMTemp') is data_hub.events['ISPEMTemp'][-1]


# ── app.data_store ───────────────────────────────────────────────────────────

class TestDataStore:
    def test_value_topics_are_the_data_hub_deques(self):
        for topic in data_hub.VALUE_TOPICS:
            assert app_module.data_store[topic] is data_hub.events[topic]

    def test_a_record_shows_in_data_store(self):
        data_hub.record_event('ISPESpeed', 'k', 7, {'value': 42})
        assert app_module.data_store['ISPESpeed'][-1]['value'] == 42

    def test_list_topics_are_plain_lists(self):
        for topic in LIST_TOPICS:
            assert type(app_module.data_store[topic]) is list

    def test_orders_are_not_shared_with_the_data_hub(self):
        assert app_module.data_store['manufacturing_orders'] is not data_hub.events['manufacturing_orders']

    def test_keys(self):
        assert set(app_module.data_store) == set(data_hub.VALUE_TOPICS) | set(LIST_TOPICS)


# ── app.consume_messages ─────────────────────────────────────────────────────

class TestConsumeMessages:
    def test_assigns_known_topics_from_the_beginning(self, monkeypatch):
        from confluent_kafka import OFFSET_BEGINNING
        fake = run_ingest(monkeypatch, [], topics={'ISPEMTemp', 'manufacturing_orders', 'workflows'})
        assigned = {(p.topic, p.partition, p.offset) for p in fake.assigned}
        # 'workflows' exists on the broker but is not in the core consumer's list
        assert assigned == {('ISPEMTemp', 0, OFFSET_BEGINNING),
                            ('manufacturing_orders', 0, OFFSET_BEGINNING)}

    def test_value_message_is_recorded(self, monkeypatch):
        run_ingest(monkeypatch, [msg('ISPEMTemp', {'value': 20.1}, key='FromPLC', timestamp=111)])
        entry = data_hub.latest('ISPEMTemp')
        assert entry['value'] == 20.1
        assert entry['kafka_key'] == 'FromPLC'
        assert entry['timestamp'] == 111
        assert app_module.data_store['ISPEMTemp'][-1] is entry

    def test_message_without_key_records_none(self, monkeypatch):
        run_ingest(monkeypatch, [FakeMessage('ISPESpeed', value={'value': 1}, key=None, timestamp=1)])
        assert data_hub.latest('ISPESpeed')['kafka_key'] is None

    def test_new_order_is_appended(self, monkeypatch):
        run_ingest(monkeypatch, [msg('manufacturing_orders', order(), key='FromUX', timestamp=10)])
        orders = app_module.data_store['manufacturing_orders']
        assert orders == [order()]
        assert data_hub.latest('manufacturing_orders')['value'] == 'Released'

    def test_same_order_and_product_updates_in_place(self, monkeypatch):
        run_ingest(monkeypatch, [
            msg('manufacturing_orders', order(status='Released'), timestamp=10),
            msg('manufacturing_orders', order(status='Started', startedAt='2026-12-08T10:00', lotNumber='L2'),
                timestamp=20),
        ])
        orders = app_module.data_store['manufacturing_orders']
        assert len(orders) == 1
        assert orders[0]['status'] == 'Started'
        assert orders[0]['timestamp'] == 20
        assert orders[0]['startedAt'] == '2026-12-08T10:00'
        # only timestamp, status and startedAt are copied over; other fields keep the first value
        assert orders[0]['lotNumber'] == 'L1'
        # the data hub keeps both events, each with its own status
        assert [e['value'] for e in data_hub.snapshot('manufacturing_orders')] == ['Released', 'Started']

    def test_update_without_started_at_keeps_the_old_one(self, monkeypatch):
        run_ingest(monkeypatch, [
            msg('manufacturing_orders', order(status='Started', startedAt='t1'), timestamp=10),
            msg('manufacturing_orders', order(status='Completed'), timestamp=20),
        ])
        assert app_module.data_store['manufacturing_orders'][0]['startedAt'] == 't1'

    def test_first_order_message_has_no_timestamp_field(self, monkeypatch):
        # the appended dict is the raw message; 'timestamp' only appears after an update
        run_ingest(monkeypatch, [msg('manufacturing_orders', order(), timestamp=10)])
        assert 'timestamp' not in app_module.data_store['manufacturing_orders'][0]

    def test_same_order_other_product_is_appended(self, monkeypatch):
        run_ingest(monkeypatch, [
            msg('manufacturing_orders', order(product='A'), timestamp=10),
            msg('manufacturing_orders', order(product='B'), timestamp=20),
        ])
        assert [o['product'] for o in app_module.data_store['manufacturing_orders']] == ['A', 'B']

    def test_order_update_does_not_change_the_recorded_event(self, monkeypatch):
        run_ingest(monkeypatch, [
            msg('manufacturing_orders', order(status='Released'), timestamp=10),
            msg('manufacturing_orders', order(status='Started'), timestamp=20),
        ])
        first = data_hub.snapshot('manufacturing_orders')[0]
        assert first['message']['status'] == 'Released'

    def test_order_without_order_number_is_recorded_but_not_listed(self, monkeypatch):
        # record_event runs first; the order lookup then fails with KeyError, which the loop
        # swallows when there is already an order to compare with
        run_ingest(monkeypatch, [
            msg('manufacturing_orders', order(), timestamp=10),
            msg('manufacturing_orders', {'product': 'X', 'status': 'Released'}, timestamp=20),
        ])
        assert len(app_module.data_store['manufacturing_orders']) == 1
        assert len(data_hub.snapshot('manufacturing_orders')) == 2

    def test_none_and_partition_eof_are_skipped(self, monkeypatch):
        fake = run_ingest(monkeypatch, [
            None, eof(), msg('ISPEMTemp', {'value': 1}, timestamp=1)])
        assert data_hub.latest('ISPEMTemp')['value'] == 1
        assert fake.polls == 4   # three scripted messages, then the stop signal

    def test_other_kafka_error_ends_the_loop(self, monkeypatch):
        fake = FakeConsumer([kafka_error(), msg('ISPEMTemp', {'value': 1}, timestamp=1)])
        monkeypatch.setattr(app_module, 'consumer', fake)
        app_module.consume_messages()   # returns on its own, no StopIngest
        assert fake.polls == 1
        assert data_hub.latest('ISPEMTemp') is None

    def test_bad_json_is_skipped(self, monkeypatch, capsys):
        run_ingest(monkeypatch, [
            FakeMessage('ISPEMTemp', raw=b'{not json', timestamp=1),
            msg('ISPEMTemp', {'value': 2}, timestamp=2),
        ])
        assert [e['value'] for e in data_hub.snapshot('ISPEMTemp')] == [2]
        assert 'Exception in APP:Consume_Messages' in capsys.readouterr().out

    def test_unknown_topic_message_is_dropped(self, monkeypatch):
        run_ingest(monkeypatch, [msg('workflows', {'value': 1}, timestamp=1)])
        assert all(len(d) == 0 for d in data_hub.events.values())
        assert app_module.data_store['workflows'] == []


# ── Readers ──────────────────────────────────────────────────────────────────

@pytest.fixture()
def reader(app, client):
    login_as(app, client, ['data-tree'])
    return client


class TestReaders:
    def test_data_value_topic_shape(self, reader):
        data_hub.record_event('ISPEMTemp', 'FromPLC', 1000, {'value': 21.5, 'orderNumber': '1'})
        resp = reader.get('/data/ISPEMTemp')
        assert resp.status_code == 200
        assert resp.get_json() == [{'timestamp': 1000, 'value': 21.5}]

    def test_data_orders_returns_the_order_list(self, reader):
        app_module.data_store['manufacturing_orders'].append(order())
        resp = reader.get('/data/manufacturing_orders')
        assert resp.get_json() == [order()]

    def test_data_unknown_topic_is_empty(self, reader):
        resp = reader.get('/data/NotATopic')
        assert resp.status_code == 200
        assert resp.get_json() == []

    def test_data_needs_login(self, client):
        client.post('/logoutUser', content_type='application/json')
        resp = client.get('/data/ISPEMTemp')
        assert resp.status_code in (302, 401)

    def test_api_tree_leaf(self, reader, monkeypatch):
        monkeypatch.setattr(data_hub, 'now_ms', lambda: 100_000)
        data_hub.record_event('ISPEMTemp', 'FromPLC', 90_000, {'value': 21.5, 'orderNumber': '7'})
        body = reader.get('/api/tree').get_json()
        assert body['server_time'] == 100_000
        assert [p['level'] for p in body['path']] == ['Enterprise', 'Site', 'Area', 'Process cell', 'Unit']
        node = body['tree']
        for _ in range(4):
            node = node['children'][0]
        assert node['level'] == 'Unit'
        leaves = {leaf['topic']: leaf for leaf in node['children']}
        assert list(leaves) == list(data_hub.TOPICS)
        assert leaves['ISPEMTemp'] == {
            'topic': 'ISPEMTemp', 'name': 'Material temperature', 'unit': '°C', 'kind': 'number',
            'value': 21.5, 'display_value': '21.50 °C', 'timestamp': 90_000,
            'orderNumber': '7', 'events_last_60s': 1,
        }
        assert leaves['ISPESpeed']['value'] is None
        assert leaves['ISPESpeed']['events_last_60s'] == 0

    def test_api_topic_events_row(self, reader):
        data_hub.record_event('ISPEStartPhase1', 'FromUX', 5, {'value': True, 'orderNumber': '7',
                                                              'product': 'P', 'lotNumber': 'L'})
        body = reader.get('/api/topic/ISPEStartPhase1/events').get_json()
        assert body['topic'] == 'ISPEStartPhase1'
        assert body['name'] == 'Start phase'
        assert body['kind'] == 'bool'
        assert body['events'] == [{
            'topic': 'ISPEStartPhase1', 'timestamp': 5, 'value': True, 'display_value': 'TRUE',
            'source': 'UX', 'orderNumber': '7', 'product': 'P', 'lotNumber': 'L',
            'health_status': None,
        }]

    def test_api_topic_events_unknown_topic(self, reader):
        assert reader.get('/api/topic/NotATopic/events').status_code == 404

    def test_api_events_recent_row(self, reader):
        data_hub.record_event('manufacturing_orders', 'FromUX', 9, order(number='42', status='Started'))
        body = reader.get('/api/events/recent').get_json()
        assert body['events'] == [{
            'topic': 'manufacturing_orders', 'timestamp': 9, 'value': 'Started',
            'display_value': 'Started', 'source': 'UX', 'orderNumber': '42',
            'product': 'FluVaccine', 'lotNumber': 'L1', 'health_status': None,
            'name': 'Orders', 'text': 'Order 42 Started',
        }]
