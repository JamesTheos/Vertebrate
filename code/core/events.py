"""Core events (E03): the one place that owns live values, history and the live feed.

``EventStore`` is the interface every reader and the core ingest use. ``InMemoryEventStore``
keeps the same per-topic capped history as ``data_hub.record_event`` and gives the same
entries. The interface does not assume memory (PRD OQ-4, persistent store, is open), so no
method hands out an internal container: readers get lists and treat entries as read-only.

Entry shape (pinned in tests/test_ingest_characterization.py):
    {'timestamp': ms, 'value': .., 'kafka_key': str|None, 'kafka_timestamp': ms, 'message': dict}
'value' is the message's 'status' for the orders topic and its 'value' otherwise.
"""
import copy
import os
import threading
from collections import deque
from typing import Optional, Protocol, runtime_checkable

MAX_EVENTS_PER_TOPIC = 5000
ORDERS_TOPIC = 'manufacturing_orders'


def _default_topics():
    import data_hub   # topic list of the ISA-95 unit; imported late so core has no import-time app deps
    return list(data_hub.TOPICS)


@runtime_checkable
class EventStore(Protocol):
    def record(self, topic: str, key: Optional[str], timestamp_ms: int, message: dict) -> Optional[dict]:
        """Store one consumed message. Returns the entry, or None if the topic or message is ignored."""

    def latest(self, topic: str) -> Optional[dict]:
        """Newest entry of ``topic``, or None."""

    def history(self, topic: str, limit: Optional[int] = None) -> list:
        """Entries of ``topic``, oldest first; with ``limit`` only the newest ``limit``."""

    def recent(self, since_ms: Optional[int] = None) -> list:
        """Entries of all topics (each with a 'topic' key), newest first, timestamp >= since_ms."""

    def topics(self) -> list:
        """Known topics, in display order."""


class InMemoryEventStore:
    def __init__(self, topics=None, max_per_topic=MAX_EVENTS_PER_TOPIC):
        self._topics = list(topics) if topics is not None else _default_topics()
        self._lock = threading.Lock()
        self._events = {t: deque(maxlen=max_per_topic) for t in self._topics}

    def topics(self):
        return list(self._topics)

    def record(self, topic, key, timestamp_ms, message):
        if topic not in self._events or not isinstance(message, dict):
            return None
        entry = {
            'timestamp': timestamp_ms,
            'value': message.get('status') if topic == ORDERS_TOPIC else message.get('value'),
            'kafka_key': key,
            'kafka_timestamp': timestamp_ms,
            # callers (app.consume_messages) keep and mutate the same dict as live order state
            'message': copy.deepcopy(message),
        }
        with self._lock:
            self._events[topic].append(entry)
        return entry

    def latest(self, topic):
        with self._lock:
            d = self._events.get(topic)
            return d[-1] if d else None

    def history(self, topic, limit=None):
        with self._lock:
            items = list(self._events.get(topic, ()))
        if limit is not None:
            items = items[-limit:] if limit > 0 else []
        return items

    def recent(self, since_ms=None):
        with self._lock:
            rows = [{'topic': t, **e} for t, d in self._events.items() for e in d
                    if since_ms is None or e['timestamp'] >= since_ms]
        rows.sort(key=lambda r: r['timestamp'], reverse=True)
        return rows

    def legacy_buffers(self):
        """The internal per-topic deques, ONLY for app.data_store / data_hub.events.

        Transitional: those two module globals still hand the live deques to old readers.
        E03-S4 switches the readers to latest()/history() and removes this method.
        """
        return self._events


_store = None
_store_lock = threading.Lock()


def get_store() -> EventStore:
    """The app's event store. data_hub registers it at import (E03-S3); else a new in-memory one."""
    global _store
    with _store_lock:
        if _store is None:
            _store = InMemoryEventStore()
        return _store


def set_store(store: EventStore):
    global _store
    with _store_lock:
        _store = store


# ── Core ingest (E03-S3) ─────────────────────────────────────────────────────

INGEST_THREAD_NAME = 'core-ingest'
_ingest_thread = None
_ingest_lock = threading.Lock()


def kafka_disabled():
    return os.environ.get('DISABLE_KAFKA', '0') == '1'


def start_ingest(app, run):
    """Start the core ingest ``run`` in one daemon thread per process; later calls reuse it.

    create_app() calls this. Tests build many apps, so the guard is per process, not per app.
    Returns the thread, or None when Kafka is disabled (DISABLE_KAFKA=1).
    """
    global _ingest_thread
    if kafka_disabled():
        return None
    with _ingest_lock:
        if _ingest_thread is None:
            _ingest_thread = threading.Thread(target=run, name=INGEST_THREAD_NAME, daemon=True)
            _ingest_thread.start()
        app.extensions['core_ingest'] = _ingest_thread
        return _ingest_thread
