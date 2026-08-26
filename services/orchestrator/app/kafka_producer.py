import json
import logging
import os

from confluent_kafka import Producer

from routing import topic_for

logger = logging.getLogger(__name__)

_producer = Producer(
    {
        "bootstrap.servers": os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
        "enable.idempotence": True,
    }
)


def _on_delivery(err, msg):
    # produce() returns before the broker responds, so this is the only place a
    # publish failure ever surfaces
    if err is not None:
        logger.error("step publish failed: run_id=%s error=%s", msg.key(), err)


def publish_step(step_message: dict) -> None:
    # Routed by step type. Publishing everything to one topic meant whichever
    # worker happened to consume a message owned it, regardless of whether it
    # could run it.
    _producer.produce(
        topic=topic_for(step_message.get("step_type")),
        key=step_message["run_id"],
        value=json.dumps(step_message),
        on_delivery=_on_delivery,
    )
    _producer.poll(0)


def flush(timeout: float = 10.0) -> int:
    return _producer.flush(timeout)