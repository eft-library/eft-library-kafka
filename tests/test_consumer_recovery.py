import json
import importlib.util
import logging
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2
import redis


logger = logging.getLogger("consumer-test")

# Import the handlers without loading local credentials or opening live connections.
with patch.dict(sys.modules, {
    "consumer.config": types.SimpleNamespace(PG_CONFIG={}),
    "consumer.logger": types.SimpleNamespace(logger=logger),
}), patch.dict(os.environ, {"REDIS_PORT": "6379", "REDIS_DB": "0"}), \
        patch("dotenv.load_dotenv"), patch("psycopg2.connect"), patch("redis.StrictRedis"):
    from consumer import pg_client
    from consumer import consumer_base
    from consumer.checkpoint import InvalidMessage, MessagePosition
    from consumer.handlers import log_handler, notification_handler


class ConsumerRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.conn = MagicMock()
        self.conn.closed = 0
        self.cursor = self.conn.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = (1,)
        self.redis = MagicMock()
        self.position = MessagePosition("test-group", "test-topic", 0, 1)
        self.email = "synthetic@example.test"
        self.data = {
            "noti_type": "penalty_user",
            "user_email": self.email,
            "author_email": self.email,
            "follower_email": self.email,
            "post_id": 1,
            "parent_comment_id": 2,
            "content": "synthetic-private-content",
        }
        self.log_data = {"method": "GET", "link": "/example", "footprint_time": "2026-12-24"}
        self.cursor.fetchall.return_value = [(self.email,)]
        for target, attribute, value in (
            (log_handler, "pg_conn", self.conn),
            (notification_handler, "pg_conn", self.conn),
            (notification_handler, "redis_client", self.redis),
        ):
            patcher = patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_all_notification_types_keep_payload_and_redis_commands(self):
        for kind in notification_handler.NOTIFICATION_HANDLERS:
            with self.subTest(kind=kind):
                self.conn.reset_mock()
                self.redis.reset_mock()
                data = {**self.data, "noti_type": kind}
                with self.assertLogs(logger, "DEBUG") as logs:
                    notification_handler.process_notification_message(data, self.position)
                self.assertEqual(self.conn.commit.call_count, 2)
                insert_call = self.cursor.execute.call_args_list[1]
                self.assertEqual(json.loads(insert_call.args[1]["payload"]), data)
                payload = json.dumps(data)
                self.redis.eval.assert_called_once()
                args = self.redis.eval.call_args.args
                self.assertEqual(args[2], f"notifications:{self.email}")
                self.assertEqual(args[4:], (payload, 604800, f"notifications_channel:{self.email}"))
                self.assertNotIn(self.email, "\n".join(logs.output))
                self.assertNotIn(data["content"], "\n".join(logs.output))

    def test_redis_failure_does_not_undo_db_or_skip_next_recipient(self):
        second = "second@example.test"
        self.cursor.fetchall.return_value = [(self.email,), (second,)]
        self.redis.eval.side_effect = [redis.ConnectionError(self.email), 1]
        with self.assertLogs(logger, "ERROR") as logs, self.assertRaises(RuntimeError):
            notification_handler.process_notification_message(self.data, self.position)
        self.conn.commit.assert_called_once()
        self.conn.rollback.assert_not_called()
        self.assertEqual(self.redis.eval.call_count, 2)
        self.assertEqual(self.redis.eval.call_args.args[-1], f"notifications_channel:{second}")
        self.assertNotIn(self.email, "\n".join(logs.output))
        self.assertNotIn(second, "\n".join(logs.output))

    def test_db_commit_precedes_redis_publish(self):
        def execute_script(*args):
            self.conn.commit.assert_called_once()
            return 1

        self.redis.eval.side_effect = execute_script
        notification_handler.process_notification_message(self.data, self.position)
        self.redis.eval.assert_called_once()

    def test_commit_failure_does_not_publish(self):
        self.conn.commit.side_effect = psycopg2.OperationalError("disconnected")
        with self.assertRaises(psycopg2.OperationalError):
            notification_handler.process_notification_message(self.data, self.position)
        self.conn.rollback.assert_called_once()
        self.redis.eval.assert_not_called()

    def test_log_db_error_rolls_back_and_next_event_succeeds(self):
        self.cursor.execute.side_effect = [None, psycopg2.DataError("private"), None, None]
        with self.assertRaises(psycopg2.DataError):
            log_handler.process_log_message(self.log_data, self.position)
        self.conn.rollback.assert_called_once()
        self.conn.commit.assert_not_called()
        log_handler.process_log_message(self.log_data, self.position)
        self.conn.commit.assert_called_once()

    def test_notification_db_failure_does_not_publish(self):
        self.cursor.execute.side_effect = psycopg2.DataError(self.email)
        with self.assertRaises(psycopg2.DataError):
            notification_handler.process_notification_message(self.data, self.position)
        self.conn.rollback.assert_called_once()
        self.conn.commit.assert_not_called()
        self.redis.eval.assert_not_called()

    def test_rollback_failure_closes_connection_for_next_message(self):
        self.cursor.execute.side_effect = psycopg2.OperationalError("disconnected")
        self.conn.rollback.side_effect = psycopg2.OperationalError("disconnected")

        def close():
            self.conn.closed = 1

        self.conn.close.side_effect = close
        with self.assertLogs(logger, "WARNING"), self.assertRaises(psycopg2.OperationalError):
            log_handler.process_log_message(self.log_data, self.position)
        self.conn.close.assert_called_once()
        replacement = MagicMock(closed=0)
        with patch.object(pg_client, "get_pg_connection", return_value=replacement) as connect:
            log_handler.process_log_message(self.log_data, self.position)
        connect.assert_called_once()
        replacement.commit.assert_called_once()
        self.assertIs(log_handler.pg_conn, replacement)

    def test_closed_notification_connection_is_replaced(self):
        self.conn.closed = 1
        replacement = MagicMock(closed=0)
        replacement.cursor.return_value.__enter__.return_value.fetchall.return_value = [(self.email,)]
        with patch.object(pg_client, "get_pg_connection", return_value=replacement) as connect:
            notification_handler.process_notification_message(self.data, self.position)
        connect.assert_called_once()
        self.assertEqual(replacement.commit.call_count, 2)
        self.redis.eval.assert_called_once()
        self.assertIs(notification_handler.pg_conn, replacement)


class KafkaCommitTest(unittest.TestCase):
    def setUp(self):
        self.consumer = MagicMock()
        self.consumer.commit.return_value = [types.SimpleNamespace(error=None)]
        self.msg = MagicMock()
        self.msg.value.return_value = b'{"example": true}'
        self.position = MessagePosition("test-group", "test-topic", 0, 1)

    def test_processing_retries_before_offset_commit(self):
        callback = MagicMock(side_effect=[RuntimeError("private"), None])
        with patch.object(consumer_base.time, "sleep"), self.assertLogs(logger, "ERROR") as logs:
            consumer_base.process_and_commit(self.consumer, self.msg, self.position, callback)
        self.assertEqual(callback.call_count, 2)
        self.consumer.commit.assert_called_once_with(message=self.msg, asynchronous=False)
        self.assertNotIn("private", "\n".join(logs.output))

    def test_exhausted_retries_never_commit(self):
        callback = MagicMock(side_effect=RuntimeError("private"))
        with patch.object(consumer_base.time, "sleep"), self.assertLogs(logger, "ERROR"), \
                self.assertRaises(SystemExit):
            consumer_base.process_and_commit(self.consumer, self.msg, self.position, callback)
        self.assertEqual(callback.call_count, consumer_base.MAX_ATTEMPTS)
        self.consumer.commit.assert_not_called()

    def test_commit_error_does_not_repeat_completed_callback(self):
        callback = MagicMock()
        self.consumer.commit.side_effect = [[types.SimpleNamespace(error="failed")], [types.SimpleNamespace(error=None)]]
        with patch.object(consumer_base.time, "sleep"), self.assertLogs(logger, "ERROR"):
            consumer_base.process_and_commit(self.consumer, self.msg, self.position, callback)
        callback.assert_called_once()
        self.assertEqual(self.consumer.commit.call_count, 2)

    def test_bad_json_is_skipped_and_committed_without_logging_payload(self):
        self.msg.value.return_value = b'private invalid json'
        callback = MagicMock()
        with self.assertLogs(logger, "WARNING") as logs:
            consumer_base.process_and_commit(self.consumer, self.msg, self.position, callback)
        callback.assert_not_called()
        self.consumer.commit.assert_called_once()
        self.assertNotIn("private", "\n".join(logs.output))

    def test_invalid_required_fields_are_skipped_without_retry(self):
        callback = MagicMock(side_effect=InvalidMessage("private"))
        with self.assertLogs(logger, "WARNING") as logs:
            consumer_base.process_and_commit(self.consumer, self.msg, self.position, callback)
        callback.assert_called_once()
        self.consumer.commit.assert_called_once()
        self.assertNotIn("private", "\n".join(logs.output))

    def test_consumer_disables_auto_commit_and_stops_after_exhaustion(self):
        self.msg.error.return_value = None
        self.msg.topic.return_value = "test-topic"
        self.msg.partition.return_value = 0
        self.msg.offset.return_value = 1
        self.consumer.poll.return_value = self.msg
        callback = MagicMock(side_effect=RuntimeError("private"))
        config = {
            "bootstrap.servers": "localhost:9092", "group.id": "test-group",
            "auto.offset.reset": "earliest", "topic": "test-topic",
        }
        with patch.object(consumer_base, "Consumer", return_value=self.consumer) as factory, \
                patch.object(consumer_base.time, "sleep"), self.assertLogs(logger, "ERROR"), \
                self.assertRaises(SystemExit):
            consumer_base.run_consumer(config, callback)
        self.assertFalse(factory.call_args.args[0]["enable.auto.commit"])
        self.assertFalse(factory.call_args.args[0]["enable.auto.offset.store"])
        self.consumer.poll.assert_called_once()
        self.consumer.commit.assert_not_called()
        self.consumer.close.assert_called_once()


@unittest.skipUnless(
    all(importlib.util.find_spec(name) for name in ("pgserver", "redislite")),
    "Install pgserver and redislite for isolated database integration tests",
)
class DeliveryIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pgserver
        import redislite

        directory = tempfile.TemporaryDirectory(prefix="kafka-delivery-test-")
        cls.addClassCleanup(directory.cleanup)
        root = Path(directory.name)
        postgres = pgserver.get_server(root / "postgres", cleanup_mode="delete")
        cls.addClassCleanup(postgres.cleanup)
        cls.conn = psycopg2.connect(postgres.get_uri())
        cls.addClassCleanup(cls.conn.close)
        cls.redis = redislite.Redis(str(root / "redis.rdb"), decode_responses=True)
        cls.addClassCleanup(cls.redis._cleanup)
        cls.addClassCleanup(cls.redis.close)
        migration = Path(__file__).resolve().parents[1] / "sql/migrations/20261224_kafka_consumer_checkpoint.sql"
        with cls.conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE user_footprint (id serial PRIMARY KEY, request_type text, url text, request_time timestamptz);
                CREATE TABLE user_notifications (id serial PRIMARY KEY, email text, noti_type text, payload jsonb);
                CREATE TABLE user_follows (follower_email text, following_email text);
            """)
            cls.conn.commit()
            cur.execute(migration.read_text())
            cur.execute(migration.read_text())

    def setUp(self):
        self.conn.rollback()
        with self.conn.cursor() as cur:
            cur.execute("TRUNCATE user_footprint, user_notifications, user_follows, kafka_consumer_checkpoint")
        self.conn.commit()
        self.redis.flushdb()
        for target, attribute, value in (
            (log_handler, "pg_conn", self.conn),
            (notification_handler, "pg_conn", self.conn),
            (notification_handler, "redis_client", self.redis),
        ):
            patcher = patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_replayed_access_record_is_saved_only_once(self):
        position = MessagePosition("group", "access", 0, 10)
        data = {"method": "GET", "link": "/test", "footprint_time": "2026-12-24"}
        log_handler.process_log_message(data, position)
        log_handler.process_log_message(data, position)
        log_handler.process_log_message(data, position._replace(offset=11))
        log_handler.process_log_message(data, position)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM user_footprint")
            self.assertEqual(cur.fetchone()[0], 2)
        self.conn.commit()

    def test_notification_retry_after_redis_response_loss(self):
        first = "first@example.test"
        second = "second@example.test"
        author = "author@example.test"
        with self.conn.cursor() as cur:
            cur.executemany("INSERT INTO user_follows VALUES (%s, %s)", [(author, first), (author, second)])
        self.conn.commit()
        position = MessagePosition("group", "notifications", 0, 10)
        data = {"noti_type": "create_post", "author_email": author, "post_id": 1}
        evaluate = self.redis.eval
        subscriber = self.redis.pubsub()
        self.addCleanup(subscriber.close)
        subscriber.subscribe(f"notifications_channel:{first}", f"notifications_channel:{second}")
        for _ in range(2):
            self.assertEqual(subscriber.get_message(timeout=1)["type"], "subscribe")

        def deliver_then_lose_response(*args):
            evaluate(*args)
            if args[2] == f"notifications:{first}":
                raise redis.ConnectionError("simulated response loss")
            return 1

        with patch.object(self.redis, "eval", side_effect=deliver_then_lose_response), \
                self.assertLogs(logger, "ERROR"), self.assertRaises(RuntimeError):
            notification_handler.process_notification_message(data, position)

        with self.conn.cursor() as cur:
            cur.execute("SELECT pending_recipients FROM kafka_consumer_checkpoint")
            self.assertCountEqual(cur.fetchone()[0], [first, second])
        self.conn.commit()

        with self.assertRaises(RuntimeError):
            notification_handler.process_notification_message(data, position._replace(offset=11))
        notification_handler.process_notification_message(data, position)
        notification_handler.process_notification_message(data, position)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM user_notifications")
            self.assertEqual(cur.fetchone()[0], 2)
            cur.execute("SELECT pending_recipients FROM kafka_consumer_checkpoint")
            self.assertIsNone(cur.fetchone()[0])
        self.conn.commit()
        for email in (first, second):
            self.assertEqual(self.redis.lrange(f"notifications:{email}", 0, -1), [json.dumps(data)])
            self.assertGreater(self.redis.ttl(f"notifications:{email}"), 0)
        messages = [subscriber.get_message(timeout=1), subscriber.get_message(timeout=1)]
        self.assertCountEqual([message["channel"] for message in messages], [
            f"notifications_channel:{first}", f"notifications_channel:{second}",
        ])
        self.assertTrue(all(json.loads(message["data"]) == data for message in messages))
        self.assertIsNone(subscriber.get_message(timeout=0.1))

    def test_failed_db_insert_rolls_back_checkpoint(self):
        position = MessagePosition("group", "access", 0, 10)
        data = {"method": "GET", "link": "/test", "footprint_time": "invalid timestamp"}
        with self.assertRaises(psycopg2.DataError):
            log_handler.process_log_message(data, position)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM kafka_consumer_checkpoint")
            self.assertEqual(cur.fetchone()[0], 0)
        self.conn.commit()
        log_handler.process_log_message({**data, "footprint_time": "2026-12-24"}, position)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM user_footprint")
            self.assertEqual(cur.fetchone()[0], 1)
        self.conn.commit()


if __name__ == "__main__":
    unittest.main()
