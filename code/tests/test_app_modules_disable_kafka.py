"""E03 (Q2): analytics, QbD and the chatbot honour DISABLE_KAFKA like consumeWorkflows does.

With DISABLE_KAFKA=1 (set by conftest before any import) these modules must build no Kafka
consumer and start no consumer thread at import. Their consumers move into the core with
their apps in E06/E07; this only stops the noise in tests and offline runs.
"""
import threading

import pytest

import demo_consumer
import process_qbd_analysis
import product_analytics_app

CASES = [
    (product_analytics_app, ('orders_consumer', 'temp_consumer'), ('consume_orders', 'consume_temp')),
    (process_qbd_analysis, ('Process_orders_consumer', 'Process_temp_consumer'),
     ('orders_consumers_qbd', 'Temp_consume_and_process')),
    (demo_consumer, ('tempConsumer', 'temp_man_order_consumer'),
     ('consume_temp_data_chatbot', 'consume_man_orders')),
]
IDS = [module.__name__ for module, _, _ in CASES]


@pytest.mark.parametrize('module, consumers, targets', CASES, ids=IDS)
def test_no_consumer_is_built(module, consumers, targets):
    for name in consumers:
        assert getattr(module, name) is None, f'{module.__name__}.{name}'


@pytest.mark.parametrize('module, consumers, targets', CASES, ids=IDS)
def test_no_consumer_thread_runs(module, consumers, targets):
    functions = {getattr(module, name) for name in targets}
    running = [t for t in threading.enumerate() if getattr(t, '_target', None) in functions]
    assert running == []


@pytest.mark.parametrize('module, consumers, targets', CASES, ids=IDS)
def test_module_knows_kafka_is_disabled(module, consumers, targets):
    assert module._kafka_disabled is True
