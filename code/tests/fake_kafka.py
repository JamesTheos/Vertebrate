"""A scripted stand-in for confluent_kafka.Consumer, so ingest tests need no broker.

``FakeConsumer(messages)`` hands out the scripted messages one per ``poll()``. When the
script runs out it raises ``StopIngest``. That class derives from BaseException on purpose:
``app.consume_messages`` swallows every ``Exception`` and keeps looping, so only a
BaseException gets the test out of the endless loop.
"""
import json
from types import SimpleNamespace

from confluent_kafka import KafkaError


class StopIngest(BaseException):
    """Raised by FakeConsumer.poll() once the script is used up."""


class FakeError:
    def __init__(self, code):
        self._code = code

    def code(self):
        return self._code

    def __str__(self):
        return f'FakeError({self._code})'


class FakeMessage:
    def __init__(self, topic, value=None, key=None, timestamp=0, error=None, raw=None):
        self._topic = topic
        self._value = raw if raw is not None else (
            None if value is None else json.dumps(value).encode('utf-8'))
        self._key = key.encode('utf-8') if isinstance(key, str) else key
        self._timestamp = timestamp
        self._error = error

    def topic(self):
        return self._topic

    def value(self):
        return self._value

    def key(self):
        return self._key

    def timestamp(self):
        # confluent_kafka returns (timestamp type, ms); 1 = TIMESTAMP_CREATE_TIME
        return (1, self._timestamp)

    def error(self):
        return self._error


def msg(topic, value, key='FromPLC', timestamp=0):
    return FakeMessage(topic, value=value, key=key, timestamp=timestamp)


def eof():
    return FakeMessage('ISPEMTemp', error=FakeError(KafkaError._PARTITION_EOF))


def kafka_error(code=KafkaError._TRANSPORT):
    return FakeMessage('ISPEMTemp', error=FakeError(code))


class FakeConsumer:
    def __init__(self, messages, topics=None):
        self._messages = list(messages)
        self.polls = 0
        self.list_topics_calls = 0
        self.assigned = None
        known = topics if topics is not None else {m.topic() for m in self._messages if m is not None}
        self._metadata = SimpleNamespace(
            topics={t: SimpleNamespace(partitions={0: None}) for t in known})

    def list_topics(self, timeout=None):
        self.list_topics_calls += 1
        return self._metadata

    def assign(self, partitions):
        self.assigned = partitions

    def poll(self, timeout=None):
        self.polls += 1
        if not self._messages:
            raise StopIngest()
        return self._messages.pop(0)
