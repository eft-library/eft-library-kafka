import json
import time
from confluent_kafka import Consumer, KafkaError
from consumer.checkpoint import InvalidMessage, MessagePosition
from consumer.logger import logger


MAX_ATTEMPTS = 3


def process_and_commit(consumer, msg, position, process_message_callback):
    try:
        value = msg.value()
        data = json.loads(value.decode("utf-8")) if value is not None else None
        if not isinstance(data, dict):
            raise InvalidMessage("Expected a JSON object")
    except (UnicodeDecodeError, json.JSONDecodeError, InvalidMessage) as e:
        logger.warning("잘못된 메시지 건너뜀: %s %s", position, type(e).__name__)
        data = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            if data is not None:
                try:
                    process_message_callback(data, position)
                except InvalidMessage:
                    logger.warning("필수 필드가 잘못된 메시지 건너뜀: %s", position)
                data = None

            committed = consumer.commit(message=msg, asynchronous=False)
            if not committed or any(partition.error for partition in committed):
                raise RuntimeError("Kafka offset commit failed")
            return
        except Exception as e:
            logger.error(
                "메시지 처리 실패: %s (%d/%d) %s",
                position, attempt, MAX_ATTEMPTS, type(e).__name__,
            )
            if attempt == MAX_ATTEMPTS:
                logger.error("재시도 한도 도달, consumer 종료: %s", position)
                raise SystemExit(1) from None
            time.sleep(2 ** (attempt - 1))


def run_consumer(kafka_config, process_message_callback):
    consumer = Consumer(
        {
            "bootstrap.servers": kafka_config["bootstrap.servers"],
            "group.id": kafka_config["group.id"],
            "auto.offset.reset": kafka_config["auto.offset.reset"],
            "enable.auto.commit": False,
            "enable.auto.offset.store": False,
        }
    )
    topic = kafka_config["topic"]
    consumer.subscribe([topic])
    logger.info(f"Subscribed to topic: {topic}")

    try:
        while True:
            msg = consumer.poll(1.0)
            if msg is None:
                continue
            if msg.error():
                if msg.error().code() == KafkaError._PARTITION_EOF:
                    logger.warning(
                        f"End of partition: {msg.topic()} [{msg.partition()}]"
                    )
                else:
                    logger.error(f"Kafka error: {msg.error().str()}")
                continue

            position = MessagePosition(kafka_config["group.id"], msg.topic(), msg.partition(), msg.offset())
            process_and_commit(consumer, msg, position, process_message_callback)

    except KeyboardInterrupt:
        logger.info("Consumer 종료됨")
    finally:
        consumer.close()
        logger.info("Consumer 연결 종료")
