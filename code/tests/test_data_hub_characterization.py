"""E03-S4 safety net: pin data_hub and the dashboard readers before S4 moves them to core.events.

Two kinds of tests:
- unit tests for every data_hub helper branch (formatting, feed filtering, design space,
  quality, series, order times, out-of-spec time, health), and
- golden tests: one fixed plant scenario is recorded, and the JSON of every reader S4
  touches is compared with a file in tests/golden/. The files were written from the code
  before S4 (run with UPDATE_GOLDEN=1 to rewrite them; only do that on purpose).

Every test runs against a fresh core event store, so nothing leaks between tests.
"""
import json
import os

import pytest

import aas_api
import app as app_module
import data_hub
from core import events as core_events
from tests._auth import login_as

GOLDEN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'golden')
NOW = 1_800_000_000_000      # fixed server time (ms)
S = 1000                     # one second in ms

SQUARE = [{'ispespeed': s, 'ispetemp': t} for s, t in ((10, 2), (20, 2), (20, 8), (10, 8))]


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def fresh_store(monkeypatch):
    # Empty the app's real store, not a swapped one: before S4, app.data_store (read by the
    # AAS export) still shares the real store's deques.
    buffers = core_events.get_store().legacy_buffers()
    saved = {t: list(d) for t, d in buffers.items()}
    for d in buffers.values():
        d.clear()
    monkeypatch.setattr(data_hub, '_out_of_spec_cache', {})
    monkeypatch.setattr(data_hub, '_health_cache', {'at': 0, 'result': None})
    yield
    for t, items in saved.items():
        buffers[t].clear()
        buffers[t].extend(items)


@pytest.fixture()
def orders():
    """app.data_store['manufacturing_orders'], emptied for the test and restored afterwards."""
    live = app_module.data_store['manufacturing_orders']
    saved = list(live)
    live.clear()
    yield live
    live.clear()
    live.extend(saved)


@pytest.fixture()
def design_sets(app):
    """Replace all design space sets with the given ones for one test."""
    from models import DesignSpaceSet, db
    with app.app_context():
        saved = [(s.id, s.name, s.data) for s in DesignSpaceSet.query.all()]
        DesignSpaceSet.query.delete()
        db.session.commit()

    def put(*sets):
        with app.app_context():
            for i, (name, values) in enumerate(sets):
                db.session.add(DesignSpaceSet(id=f'pytest-ds-{i}', name=name, data={'values': values}))
            db.session.commit()

    yield put
    with app.app_context():
        DesignSpaceSet.query.delete()
        for id_, name, data in saved:
            db.session.add(DesignSpaceSet(id=id_, name=name, data=data))
        db.session.commit()


@pytest.fixture()
def ctx(app):
    with app.app_context():
        yield


def rec(topic, ts, value=None, key='FromPLC', **fields):
    message = dict(fields)
    if topic == data_hub.ORDERS_TOPIC:
        message.setdefault('status', value)
    else:
        message['value'] = value
    data_hub.record_event(topic, key, ts, message)


# ── Formatting ───────────────────────────────────────────────────────────────

class TestFormatting:
    @pytest.mark.parametrize('topic, value, expected', [
        ('ISPEMTemp', None, '–'),
        ('ISPEMTemp', 21.456, '21.46 °C'),
        ('ISPEMTemp', '7', '7.00 °C'),
        ('ISPEMTemp', 'n/a', 'n/a'),
        ('ISPEMTemp', [1], '[1]'),
        ('ISPEStartPhase1', True, 'TRUE'),
        ('ISPEStartPhase1', 'True', 'TRUE'),
        ('ISPEStartPhase1', 'false', 'FALSE'),
        ('ISPEStartPhase1', 0, 'FALSE'),
        ('manufacturing_orders', 'Started', 'Started'),
    ])
    def test_format_value(self, topic, value, expected):
        assert data_hub.format_value(topic, value) == expected

    def test_number_topic_without_unit(self, monkeypatch):
        monkeypatch.setitem(data_hub.TOPICS, 'ISPEMTemp', ('Material temperature', '', 'number'))
        assert data_hub.format_value('ISPEMTemp', 1) == '1.00'

    @pytest.mark.parametrize('key, expected', [
        ('FromPLC', 'PLC'), ('FromUX', 'UX'), ('Other', 'Other'), (None, None)])
    def test_source_of(self, key, expected):
        assert data_hub.source_of({'kafka_key': key}) == expected

    def _entry(self, topic, value, key='FromPLC', **msg):
        return {'value': value, 'kafka_key': key, 'message': msg}

    def test_sentence_order(self):
        assert data_hub.sentence('manufacturing_orders',
                                 self._entry('manufacturing_orders', 'Started', orderNumber='7')) == 'Order 7 Started'

    def test_sentence_number(self):
        assert data_hub.sentence('ISPEMTemp', self._entry('ISPEMTemp', 5)) == 'Material temperature 5.00 °C'

    def test_sentence_number_with_order(self):
        assert data_hub.sentence('ISPEMTemp', self._entry('ISPEMTemp', 5, orderNumber='7')) == \
            'Material temperature 5.00 °C · Order 7'

    def test_sentence_bool_with_source(self):
        assert data_hub.sentence('ISPEScene1', self._entry('ISPEScene1', True, key='FromUX')) == \
            'Simulation 1 → TRUE (UX)'

    def test_sentence_bool_without_source(self):
        assert data_hub.sentence('ISPEScene1', self._entry('ISPEScene1', False, key=None, orderNumber='3')) == \
            'Simulation 1 → FALSE · Order 3'


# ── Query limits ─────────────────────────────────────────────────────────────

class TestLimit:
    @pytest.mark.parametrize('query, expected', [
        ('', 50), ('?limit=5', 5), ('?limit=0', 1), ('?limit=-3', 1), ('?limit=9999', 500), ('?limit=abc', 50)])
    def test_topic_events_limit(self, app, client, query, expected):
        for i in range(600):
            rec('ISPEMTemp', i, i)
        login_as(app, client, ['data-tree'])
        rows = client.get('/api/topic/ISPEMTemp/events' + query).get_json()['events']
        assert len(rows) == expected
        assert rows[0]['timestamp'] == 599   # newest first

    def test_recent_limit_bounds(self, app, client):
        for i in range(250):
            rec('manufacturing_orders', i * S, f'S{i}', orderNumber=str(i))
        login_as(app, client, ['data-tree'])
        assert len(client.get('/api/events/recent?limit=999').get_json()['events']) == 200
        assert len(client.get('/api/events/recent?limit=x').get_json()['events']) == 30


# ── changed_events / recent_feed ─────────────────────────────────────────────

class TestFeed:
    def test_changed_events_drops_repeats(self):
        for ts, v in enumerate([False, False, True, True, False]):
            rec('ISPEScene1', ts, v)
        assert [e['value'] for e in data_hub.changed_events('ISPEScene1', 10)] == [False, True, False]

    def test_changed_events_orders_are_per_order(self):
        rec('manufacturing_orders', 1, 'Released', orderNumber='A')
        rec('manufacturing_orders', 2, 'Released', orderNumber='B')
        rec('manufacturing_orders', 3, 'Released', orderNumber='A')
        rec('manufacturing_orders', 4, 'Started', orderNumber='A')
        kept = data_hub.changed_events('manufacturing_orders', 10)
        assert [(e['message']['orderNumber'], e['value']) for e in kept] == [
            ('A', 'Released'), ('B', 'Released'), ('A', 'Started')]

    def test_changed_events_uses_older_event_only_as_reference(self):
        # limit 1 -> window of 5; the 6th-newest event only serves as the previous value
        for ts, v in enumerate([True, True, True, True, True, True, False]):
            rec('ISPEScene2', ts, v)
        kept = data_hub.changed_events('ISPEScene2', 1)
        assert [(e['timestamp'], e['value']) for e in kept] == [(6, False)]

    def test_changed_events_window_start_without_change_is_dropped(self):
        for ts in range(7):
            rec('ISPEScene2', ts, True)
        assert data_hub.changed_events('ISPEScene2', 1) == []

    def test_recent_feed_throttles_numbers_to_one_per_2s(self):
        for ts in (0, 500, 1500, 2000, 4100, 4200):
            rec('ISPEMTemp', ts, ts)
        feed = data_hub.recent_feed(10)
        assert [r['timestamp'] for r in feed] == [4200, 2000, 0]   # 2000 - 0 is not < 2000
        assert feed[0]['name'] == 'Material temperature'
        assert feed[0]['text'] == 'Material temperature 4200.00 °C'

    def test_recent_feed_merges_newest_first_and_cuts_at_limit(self):
        rec('ISPEMTemp', 10 * S, 1)
        rec('ISPEScene1', 20 * S, True, key='FromUX')
        rec('manufacturing_orders', 30 * S, 'Started', orderNumber='9')
        assert [r['topic'] for r in data_hub.recent_feed(2)] == ['manufacturing_orders', 'ISPEScene1']


# ── Design space and quality ─────────────────────────────────────────────────

class TestDesignSpace:
    def test_inside_polygon(self):
        square = [(10, 2), (20, 2), (20, 8), (10, 8)]
        assert data_hub._inside_polygon(15, 5, square)
        assert not data_hub._inside_polygon(25, 5, square)
        assert not data_hub._inside_polygon(15, 9, square)

    def test_no_sets(self, ctx, design_sets):
        assert data_hub.design_space('X') is None

    def test_product_set_and_fallback_to_first(self, ctx, design_sets):
        design_sets(('B-set', SQUARE), ('A-set', [{'ispespeed': 0, 'ispetemp': 0},
                                                  {'ispespeed': 1, 'ispetemp': 0},
                                                  {'ispespeed': 0, 'ispetemp': 1}]))
        assert data_hub.design_space('B-set')['name'] == 'B-set'
        assert data_hub.design_space('unknown')['name'] == 'A-set'   # first by name
        assert data_hub.design_space()['name'] == 'A-set'

    def test_polygon_sorted_and_band(self, ctx, design_sets):
        design_sets(('P', [SQUARE[2], SQUARE[0], SQUARE[3], SQUARE[1]]))
        ds = data_hub.design_space('P')
        assert ds['polygon'] == [(10.0, 2.0), (20.0, 2.0), (20.0, 8.0), (10.0, 8.0)]
        assert ds['band'] == {'ISPESpeed': [10.0, 20.0], 'ISPEMTemp': [2.0, 8.0]}

    @pytest.mark.parametrize('values', [
        [{'speed': 1}],
        [{'ispespeed': 'x', 'ispetemp': 1}],
        [{'ispespeed': 1, 'ispetemp': 1}, {'ispespeed': 2, 'ispetemp': 2}],
    ])
    def test_unusable_set(self, ctx, design_sets, values):
        design_sets(('P', values))
        assert data_hub.design_space('P') is None

    def test_quality_without_design_space(self, ctx, design_sets):
        rec('ISPESpeed', 1, 15)
        rec('ISPEMTemp', 1, 5)
        assert data_hub.quality('P') == {'state': 'unknown', 'set': None, 'speed': 15, 'temp': 5}

    def test_quality_without_values(self, ctx, design_sets):
        design_sets(('P', SQUARE))
        assert data_hub.quality('P') == {'state': 'unknown', 'set': 'P', 'speed': None, 'temp': None}

    def test_quality_inside_and_outside(self, ctx, design_sets):
        design_sets(('P', SQUARE))
        rec('ISPESpeed', 1, 15)
        rec('ISPEMTemp', 1, 5)
        assert data_hub.quality('P')['state'] == 'inside'
        rec('ISPEMTemp', 2, 9)
        assert data_hub.quality('P') == {'state': 'outside', 'set': 'P', 'speed': 15, 'temp': 9}

    def test_quality_waits_for_the_order(self, ctx, design_sets):
        design_sets(('P', SQUARE))
        rec('ISPESpeed', 1, 15, orderNumber='7')
        rec('ISPEMTemp', 1, 5)
        assert data_hub.quality('P', order_number='7')['state'] == 'unknown'
        rec('ISPEMTemp', 2, 5, orderNumber=7)
        assert data_hub.quality('P', order_number='7')['state'] == 'inside'   # compared as strings

    def test_quality_non_numeric(self, ctx, design_sets):
        design_sets(('P', SQUARE))
        rec('ISPESpeed', 1, 'fast')
        rec('ISPEMTemp', 1, 5)
        assert data_hub.quality('P')['state'] == 'unknown'


# ── Series, order times, out-of-spec ─────────────────────────────────────────

class TestSeries:
    def test_window_starts_with_the_held_value(self):
        rec('ISPEMTemp', 5, 1)
        rec('ISPEMTemp', 8, 2)
        rec('ISPEMTemp', 12, 3)
        rec('ISPEMTemp', 13, 'bad')
        assert data_hub.series('ISPEMTemp', 10) == [[10, 2.0], [12, 3.0]]

    def test_no_value_before_window(self):
        rec('ISPEMTemp', 12, 3)
        assert data_hub.series('ISPEMTemp', 10) == [[12, 3.0]]

    def test_thinned_to_max_points_keeping_the_last(self):
        for ts in range(100):
            rec('ISPEMTemp', ts, ts)
        points = data_hub.series('ISPEMTemp', 0, max_points=10)
        assert len(points) == 10
        assert points[0] == [0, 0.0]
        assert points[-1] == [99, 99.0]
        assert [p[0] for p in points] == [0, 10, 20, 30, 40, 50, 60, 70, 80, 99]


class TestOrderTimes:
    def test_first_timestamp_per_status(self):
        rec('manufacturing_orders', 1, 'Released', orderNumber='7')
        rec('manufacturing_orders', 2, 'Started', orderNumber=7)
        rec('manufacturing_orders', 3, 'Started', orderNumber='7')
        rec('manufacturing_orders', 4, 'Started', orderNumber='8')
        assert data_hub.order_times('7') == {'Released': 1, 'Started': 2}
        assert data_hub.order_times('none') == {}


class TestOutOfSpec:
    def test_without_design_space_or_times(self, ctx, design_sets):
        assert data_hub.out_of_spec_seconds('7', 'P', 0, 10 * S) is None
        design_sets(('P', SQUARE))
        assert data_hub.out_of_spec_seconds('7', 'P', None, 10 * S) is None
        assert data_hub.out_of_spec_seconds('7', 'P', 0, None) is None

    def test_counts_time_outside_until_the_next_event_and_the_end(self, ctx, design_sets):
        design_sets(('P', SQUARE))
        rec('ISPESpeed', 0, 15, orderNumber='7')           # only speed known: not counted
        rec('ISPEMTemp', 1 * S, 5, orderNumber='7')        # inside
        rec('ISPEMTemp', 3 * S, 9, orderNumber='7')        # outside for 4 s
        rec('ISPEMTemp', 7 * S, 'x', orderNumber='7')      # not numeric: ignored
        rec('ISPEMTemp', 7 * S, 5, orderNumber='7')        # inside for 1 s
        rec('ISPESpeed', 8 * S, 25, orderNumber='7')       # outside until the end (12 s) = 4 s
        rec('ISPEMTemp', 9 * S, 9, orderNumber='other')    # other order: ignored
        rec('ISPEMTemp', 20 * S, 9, orderNumber='7')       # after the end: ignored
        assert data_hub.out_of_spec_seconds('7', 'P', 0, 12 * S) == 8

    def test_final_result_is_cached(self, ctx, design_sets):
        design_sets(('P', SQUARE))
        rec('ISPESpeed', 0, 25, orderNumber='7')
        rec('ISPEMTemp', 0, 5, orderNumber='7')
        assert data_hub.out_of_spec_seconds('7', 'P', 0, 4 * S, final=True) == 4
        rec('ISPESpeed', 1 * S, 15, orderNumber='7')
        assert data_hub.out_of_spec_seconds('7', 'P', 0, 4 * S, final=True) == 4   # cached
        assert data_hub.out_of_spec_seconds('7', 'P', 0, 4 * S) == 1                # not cached


# ── Health ───────────────────────────────────────────────────────────────────

class TestHealth:
    def test_all_ok_then_cached(self, ctx, monkeypatch):
        calls = []
        monkeypatch.setattr(data_hub, '_check_kafka', lambda: calls.append('kafka'))
        monkeypatch.setattr(data_hub, '_check_plc', lambda: calls.append('plc'))
        monkeypatch.setattr(data_hub, 'now_ms', lambda: NOW)
        result = data_hub.health()
        assert result == {
            'kafka': {'label': 'Kafka broker', 'ok': True, 'checked_at': NOW},
            'plc': {'label': 'PLC (OPC UA)', 'ok': True, 'checked_at': NOW},
            'database': {'label': 'Database', 'ok': True, 'checked_at': NOW},
        }
        assert data_hub.health() is result
        assert calls == ['kafka', 'plc']

    def test_failures_report_the_exception_type(self, ctx, monkeypatch):
        def fail(exc):
            def check():
                raise exc
            return check
        rolled_back = []
        monkeypatch.setattr(data_hub, '_check_kafka', fail(TimeoutError()))
        monkeypatch.setattr(data_hub, '_check_plc', fail(ConnectionRefusedError()))
        monkeypatch.setattr(data_hub, '_check_database', fail(RuntimeError()))
        monkeypatch.setattr(data_hub.db.session, 'rollback', lambda: rolled_back.append(1))
        result = data_hub.health()
        assert {k: (v['ok'], v['error']) for k, v in result.items()} == {
            'kafka': (False, 'TimeoutError'), 'plc': (False, 'ConnectionRefusedError'),
            'database': (False, 'RuntimeError')}
        assert rolled_back == [1]

    def test_cache_expires_after_5s(self, ctx, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(data_hub.time, 'time', lambda: clock[0])
        monkeypatch.setattr(data_hub, '_check_kafka', lambda: None)
        monkeypatch.setattr(data_hub, '_check_plc', lambda: None)
        first = data_hub.health()
        clock[0] += 4.9
        assert data_hub.health() is first
        clock[0] += 0.2
        assert data_hub.health() is not first

    def test_real_checks_fail_fast_without_broker_or_plc(self, monkeypatch):
        monkeypatch.setenv('KAFKASERVER', '127.0.0.1:1')
        monkeypatch.setenv('OPCUA_URL', 'opc.tcp://127.0.0.1:1')
        with pytest.raises(Exception):
            data_hub._check_plc()

    def test_check_kafka_uses_the_admin_client(self, monkeypatch):
        seen = {}

        class Admin:
            def __init__(self, conf):
                seen['conf'] = conf

            def list_topics(self, timeout):
                seen['timeout'] = timeout

        monkeypatch.setattr(data_hub, 'AdminClient', Admin)
        monkeypatch.setenv('KAFKASERVER', 'broker:1')
        data_hub._check_kafka()
        assert seen == {'conf': {'bootstrap.servers': 'broker:1'}, 'timeout': 1.5}

    def test_check_plc_connects_to_opcua_host(self, monkeypatch):
        seen = {}

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def connect(address, timeout):
            seen['address'], seen['timeout'] = address, timeout
            return Conn()

        monkeypatch.setattr(data_hub.socket, 'create_connection', connect)
        monkeypatch.setenv('OPCUA_URL', 'opc.tcp://plc-host:4999')
        data_hub._check_plc()
        monkeypatch.setenv('OPCUA_URL', 'opc.tcp://plc-host')
        data_hub._check_plc()
        assert seen == {'address': ('plc-host', 4840), 'timeout': 1.0}

    def test_api_health(self, app, client, monkeypatch):
        monkeypatch.setattr(data_hub, '_check_kafka', lambda: None)
        monkeypatch.setattr(data_hub, '_check_plc', lambda: None)
        login_as(app, client, ['data-tree'])
        body = client.get('/api/health').get_json()
        assert set(body) == {'server_time', 'checks'}
        assert all(c['ok'] for c in body['checks'].values())

    def test_api_needs_a_data_permission(self, app, client):
        login_as(app, client, [])
        for url in ('/api/tree', '/api/health', '/api/events/recent', '/api/topic/ISPEMTemp/events'):
            assert client.get(url).status_code == 403, url


# ── Golden scenario: every reader S4 touches ────────────────────────────────

def plant_scenario(orders):
    """One fixed plant history: a completed order, a running one, values in and out of spec."""
    t0 = NOW - 600 * S
    rec('manufacturing_orders', t0, 'Released', key='FromUX', orderNumber='A1', product='P', lotNumber='L-A')
    rec('manufacturing_orders', t0 + 10 * S, 'Started', key='FromUX', orderNumber='A1', product='P', lotNumber='L-A')
    for i in range(30):   # A1 runs 300 s, one speed/temp pair every 10 s
        ts = t0 + (10 + i * 10) * S
        rec('ISPESpeed', ts, 15 if i % 3 else 25, orderNumber='A1')
        rec('ISPEMTemp', ts + 1, 5 + (i % 4) * 0.5, orderNumber='A1')
    rec('manufacturing_orders', t0 + 310 * S, 'Completed', key='FromUX', orderNumber='A1', product='P', lotNumber='L-A')
    rec('manufacturing_orders', NOW - 200 * S, 'Released', key='FromUX', orderNumber='B2', product='P', lotNumber='L-B')
    rec('manufacturing_orders', NOW - 120 * S, 'Started', key='FromUX', orderNumber='B2', product='P', lotNumber='L-B')
    rec('ISPEStartPhase1', NOW - 119 * S, True, key='FromUX', orderNumber='B2')
    rec('ISPEStartPhase1', NOW - 118 * S, True, key='FromUX', orderNumber='B2')
    for i in range(110):  # B2 values every second, mostly in spec
        ts = NOW - (110 - i) * S
        rec('ISPESpeed', ts, 12 + (i % 7), orderNumber='B2')
        rec('ISPEMTemp', ts + 1, 4 + (i % 9) * 0.5, orderNumber='B2')
        if i % 10 == 0:
            rec('ISPEPressure', ts, 8.5 + i / 100)
            rec('ISPEAmbTemp', ts, 21.0)
    rec('ISPEScene1', NOW - 30 * S, True, key='FromUX')
    rec('ISPEScene2', NOW - 20 * S, False, key='FromPLC')
    orders.extend([
        {'orderNumber': 'A1', 'product': 'P', 'lotNumber': 'L-A', 'workflow': 'FluVaccineISPE',
         'status': 'Completed', 'startedAt': '2027-01-15T08:00:00', 'timestamp': t0 + 310 * S},
        {'orderNumber': 'B2', 'product': 'P', 'lotNumber': 'L-B', 'workflow': 'FluVaccineISPE',
         'status': 'Started', 'startedAt': '2027-01-15T08:10:00', 'currentStep': 1,
         'stepTimes': {'1': '2027-01-15T08:10:30'}},
    ])


def check_golden(name, data):
    path = os.path.join(GOLDEN_DIR, f'{name}.json')
    text = json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + '\n'
    if os.environ.get('UPDATE_GOLDEN') == '1':
        os.makedirs(GOLDEN_DIR, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)
    with open(path, encoding='utf-8') as f:
        assert json.loads(f.read()) == json.loads(text), f'{name} changed; see tests/golden/{name}.json'


@pytest.fixture()
def scenario(app, client, orders, design_sets, monkeypatch):
    monkeypatch.setattr(data_hub, 'now_ms', lambda: NOW)
    monkeypatch.setattr(data_hub, '_check_kafka', lambda: None)
    monkeypatch.setattr(data_hub, '_check_plc', lambda: None)
    design_sets(('P', SQUARE))
    plant_scenario(orders)
    login_as(app, client, ['data-tree', 'process-instructions'])
    return client


GOLDEN_URLS = {
    'api_tree': '/api/tree',
    'api_events_recent': '/api/events/recent?limit=50',
    'api_topic_ispemtemp': '/api/topic/ISPEMTemp/events?limit=20',
    'api_topic_orders': '/api/topic/manufacturing_orders/events',
    'api_topic_startphase': '/api/topic/ISPEStartPhase1/events',
    'api_dashboard': '/api/dashboard',
    'api_running_order': '/api/running-order',
}


@pytest.mark.parametrize('name', sorted(GOLDEN_URLS))
def test_golden_reader(scenario, name):
    resp = scenario.get(GOLDEN_URLS[name])
    assert resp.status_code == 200
    check_golden(name, resp.get_json())


@pytest.mark.parametrize('topic', list(data_hub.TOPICS) + ['workflows', 'order-management'])
def test_golden_data_topic(scenario, topic):
    resp = scenario.get(f'/data/{topic}')
    assert resp.status_code == 200
    check_golden(f'data_{topic}', resp.get_json())


def test_golden_aas_operational_snapshot(scenario):
    check_golden('aas_operational_snapshot', aas_api._operational_snapshot())


def test_golden_scenario_is_meaningful(scenario):
    """Guard against a scenario that pins nothing: the dashboard sees both orders and data."""
    body = scenario.get('/api/dashboard').get_json()
    assert body['running']['orderNumber'] == 'B2'
    assert body['order_card']['orderNumber'] == 'B2'
    assert body['order_card']['out_of_spec_seconds'] > 0
    assert body['design_space'] == 'P'
    assert body['orders_by_status'] == {'Completed': 1, 'Started': 1}
    assert all(v['series'] for v in body['live_values'])
    assert body['running']['quality']['state'] in ('inside', 'outside')


def test_dashboard_card_falls_back_to_last_completed(scenario, orders):
    orders[1]['status'] = 'Completed'
    body = scenario.get('/api/dashboard').get_json()
    assert body['running'] is None
    assert body['order_card']['orderNumber'] in ('A1', 'B2')
    assert body['order_card']['status'] == 'Completed'
    check_golden('api_dashboard_no_running', body)


def test_dashboard_empty_plant(app, client, orders, design_sets, monkeypatch):
    monkeypatch.setattr(data_hub, 'now_ms', lambda: NOW)
    monkeypatch.setattr(data_hub, '_check_kafka', lambda: None)
    monkeypatch.setattr(data_hub, '_check_plc', lambda: None)
    login_as(app, client, ['data-tree'])
    check_golden('api_dashboard_empty', client.get('/api/dashboard').get_json())


def test_dashboard_completed_card_without_step_store(scenario, orders):
    """Completed order without currentStep/stepTimes: steps from start/finish; unknown workflow."""
    orders[:] = [
        {'orderNumber': 'A1', 'product': 'P', 'lotNumber': 'L-A', 'workflow': 'FluVaccineISPE',
         'status': 'Completed'},
        {'orderNumber': 'X9', 'product': 'P', 'lotNumber': 'L-X', 'workflow': 'NoSuchWorkflow',
         'status': 'Released'},
    ]
    body = scenario.get('/api/dashboard').get_json()
    card = body['order_card']
    assert card['orderNumber'] == 'A1'
    assert [s['state'] for s in card['steps']] == ['done'] * 4
    assert card['steps'][0]['done_at'] == card['started']
    assert card['steps'][-1]['done_at'] == card['finished']
    check_golden('api_dashboard_completed_no_steps', body)


class TestCreateTopics:
    class Admin:
        created = []

        def __init__(self, conf):
            pass

        def list_topics(self, timeout):
            from types import SimpleNamespace
            return SimpleNamespace(topics={'ISPEMTemp': None})

        def create_topics(self, new_topics):
            from concurrent.futures import Future
            futures = {}
            for t in new_topics:
                type(self).created.append(t.topic)
                f = Future()
                if t.topic == 'bad':
                    f.set_exception(RuntimeError('boom'))
                else:
                    f.set_result(None)
                futures[t.topic] = f
            return futures

    def test_creates_only_missing_topics(self, monkeypatch, capsys):
        self.Admin.created = []
        monkeypatch.setattr(app_module, 'AdminClient', self.Admin)
        app_module.create_topics_if_not_exist('b:1', ['ISPEMTemp', 'ISPESpeed', 'bad'])
        assert self.Admin.created == ['ISPESpeed', 'bad']
        out = capsys.readouterr().out
        assert "Topic 'ISPESpeed' created." in out
        assert "Error when creating Topic (Unexpected): 'bad'" in out

    def test_nothing_missing(self, monkeypatch, capsys):
        self.Admin.created = []
        monkeypatch.setattr(app_module, 'AdminClient', self.Admin)
        app_module.create_topics_if_not_exist('b:1', ['ISPEMTemp'])
        assert self.Admin.created == []
        assert 'All topics registered.' in capsys.readouterr().out
