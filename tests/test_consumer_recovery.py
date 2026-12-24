import json
import logging
import os
import sys
import types
import unittest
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
    from consumer.handlers import log_handler, notification_handler


class ConsumerRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.conn = MagicMock()
        self.conn.closed = 0
        self.cursor = self.conn.cursor.return_value.__enter__.return_value
        self.redis = MagicMock()
        self.pipeline = self.redis.pipeline.return_value.__enter__.return_value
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
                    notification_handler.process_notification_message(data)
                self.conn.commit.assert_called_once()
                self.assertEqual(json.loads(self.cursor.execute.call_args.args[1]["payload"]), data)
                self.redis.pipeline.assert_called_once_with(transaction=True)
                payload = json.dumps(data)
                self.pipeline.lpush.assert_called_once_with(f"notifications:{self.email}", payload)
                self.pipeline.expire.assert_called_once_with(f"notifications:{self.email}", 604800)
                self.pipeline.publish.assert_called_once_with(f"notifications_channel:{self.email}", payload)
                self.pipeline.execute.assert_called_once()
                self.assertNotIn(self.email, "\n".join(logs.output))
                self.assertNotIn(data["content"], "\n".join(logs.output))

    def test_redis_failure_does_not_undo_db_or_skip_next_recipient(self):
        second = "second@example.test"
        self.cursor.fetchall.return_value = [(self.email,), (second,)]
        self.pipeline.execute.side_effect = [redis.ConnectionError(self.email), [1, True, 1]]
        with self.assertLogs(logger, "ERROR") as logs:
            notification_handler.process_notification_message(self.data)
        self.conn.commit.assert_called_once()
        self.conn.rollback.assert_not_called()
        self.assertEqual(self.pipeline.execute.call_count, 2)
        self.pipeline.publish.assert_called_with(f"notifications_channel:{second}", json.dumps(self.data))
        self.assertNotIn(self.email, "\n".join(logs.output))
        self.assertNotIn(second, "\n".join(logs.output))

    def test_db_commit_precedes_redis_publish(self):
        def execute_pipeline():
            self.conn.commit.assert_called_once()
            return [1, True, 1]

        self.pipeline.execute.side_effect = execute_pipeline
        notification_handler.process_notification_message(self.data)
        self.pipeline.execute.assert_called_once()

    def test_commit_failure_does_not_publish(self):
        self.conn.commit.side_effect = psycopg2.OperationalError("disconnected")
        with self.assertLogs(logger, "ERROR"):
            notification_handler.process_notification_message(self.data)
        self.conn.rollback.assert_called_once()
        self.redis.pipeline.assert_not_called()

    def test_log_db_error_rolls_back_and_next_event_succeeds(self):
        self.cursor.execute.side_effect = [psycopg2.DataError("private"), None]
        with self.assertRaises(psycopg2.DataError):
            log_handler.process_log_message(self.log_data)
        self.conn.rollback.assert_called_once()
        self.conn.commit.assert_not_called()
        log_handler.process_log_message(self.log_data)
        self.conn.commit.assert_called_once()

    def test_notification_db_failure_does_not_publish(self):
        self.cursor.execute.side_effect = psycopg2.DataError(self.email)
        with self.assertLogs(logger, "ERROR") as logs:
            notification_handler.process_notification_message(self.data)
        self.conn.rollback.assert_called_once()
        self.conn.commit.assert_not_called()
        self.redis.pipeline.assert_not_called()
        self.assertNotIn(self.email, "\n".join(logs.output))

    def test_rollback_failure_closes_connection_for_next_message(self):
        self.cursor.execute.side_effect = psycopg2.OperationalError("disconnected")
        self.conn.rollback.side_effect = psycopg2.OperationalError("disconnected")

        def close():
            self.conn.closed = 1

        self.conn.close.side_effect = close
        with self.assertLogs(logger, "WARNING"), self.assertRaises(psycopg2.OperationalError):
            log_handler.process_log_message(self.log_data)
        self.conn.close.assert_called_once()
        replacement = MagicMock(closed=0)
        with patch.object(pg_client, "get_pg_connection", return_value=replacement) as connect:
            log_handler.process_log_message(self.log_data)
        connect.assert_called_once()
        replacement.commit.assert_called_once()
        self.assertIs(log_handler.pg_conn, replacement)

    def test_closed_notification_connection_is_replaced(self):
        self.conn.closed = 1
        replacement = MagicMock(closed=0)
        replacement.cursor.return_value.__enter__.return_value.fetchall.return_value = [(self.email,)]
        with patch.object(pg_client, "get_pg_connection", return_value=replacement) as connect:
            notification_handler.process_notification_message(self.data)
        connect.assert_called_once()
        replacement.commit.assert_called_once()
        self.pipeline.execute.assert_called_once()
        self.assertIs(notification_handler.pg_conn, replacement)


if __name__ == "__main__":
    unittest.main()
