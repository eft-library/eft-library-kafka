import json
import hashlib
from collections import Counter
import redis
from consumer.checkpoint import InvalidMessage, claim_message, set_pending_recipients
from consumer.pg_client import (
    ensure_pg_connection,
    get_pg_connection,
    rollback_pg_connection,
)
from consumer.logger import logger
import os
from dotenv import load_dotenv

load_dotenv()
pg_conn = get_pg_connection()
logger.info("알림 DB 연결 성공")

# Redis 연결
redis_client = redis.StrictRedis(
    host=os.getenv("REDIS_HOST"),
    port=int(os.getenv("REDIS_PORT")),
    db=int(os.getenv("REDIS_DB")),
    decode_responses=True,
    socket_connect_timeout=5,
    socket_timeout=5,
)
logger.info("Redis 클라이언트 초기화 완료")

NOTIFICATION_HANDLERS = {
    "create_post": {
        "query": """
            INSERT INTO user_notifications (email, noti_type, payload)
            SELECT uf.following_email, %(noti_type)s, %(payload)s
            FROM user_follows uf
            WHERE uf.follower_email = %(author_email)s
            RETURNING email
        """,
        "param_builder": lambda data: {
            "noti_type": data["noti_type"],
            "payload": json.dumps(data),
            "author_email": data["author_email"],
        },
    },
    "create_parent_comment": {
        "query": """
            INSERT INTO user_notifications (email, noti_type, payload)
            SELECT cp.user_email, %(noti_type)s, %(payload)s
            FROM community_posts cp
            WHERE cp.id = %(post_id)s
            RETURNING email
        """,
        "param_builder": lambda data: {
            "noti_type": data["noti_type"],
            "payload": json.dumps(data),
            "post_id": data["post_id"],
        },
    },
    "create_child_comment": {
        "query": """
            INSERT INTO user_notifications (email, noti_type, payload)
            SELECT cc.user_email, %(noti_type)s, %(payload)s
            FROM community_comments cc
            WHERE cc.id = %(parent_comment_id)s
            RETURNING email
        """,
        "param_builder": lambda data: {
            "noti_type": data["noti_type"],
            "payload": json.dumps(data),
            "parent_comment_id": data["parent_comment_id"],
        },
    },
    "follow_user": {
        "query": """
            INSERT INTO user_notifications (email, noti_type, payload)
            SELECT ui.email, %(noti_type)s, %(payload)s
            FROM user_info ui
            WHERE ui.email = %(follower_email)s
            RETURNING email
        """,
        "param_builder": lambda data: {
            "noti_type": data["noti_type"],
            "payload": json.dumps(data),
            "follower_email": data["follower_email"],
        },
    },
    "penalty_user": {
        "query": """
            INSERT INTO user_notifications (email, noti_type, payload)
            VALUES (%(user_email)s, %(noti_type)s, %(payload)s)
            RETURNING email
        """,
        "param_builder": lambda data: {
            "user_email": data["user_email"],
            "noti_type": data["noti_type"],
            "payload": json.dumps(data),
        },
    },
}


NOTIFICATION_TTL = 60 * 60 * 24 * 7
PUSH_NOTIFICATION = """
if redis.call('EXISTS', KEYS[2]) == 1 then
    return 0
end
redis.call('LPUSH', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
redis.call('PUBLISH', ARGV[3], ARGV[1])
redis.call('SET', KEYS[2], '1', 'EX', ARGV[2])
return 1
"""


def push_notifications_to_redis(notified_users, payload, notification_type, position):
    failures = Counter()
    for user_email in notified_users:
        delivery_id = hashlib.sha256(json.dumps([*position, user_email]).encode()).hexdigest()
        try:
            redis_client.eval(
                PUSH_NOTIFICATION,
                2,
                f"notifications:{user_email}",
                f"kafka:notification:delivered:{delivery_id}",
                payload,
                NOTIFICATION_TTL,
                f"notifications_channel:{user_email}",
            )
        except redis.RedisError as e:
            failures[type(e).__name__] += 1
    if failures:
        logger.error(
            "알림 Redis 발행 실패: %s (%d/%d) %s",
            notification_type, sum(failures.values()), len(notified_users), dict(failures),
        )
        raise RuntimeError("Notification delivery incomplete")
    else:
        logger.debug("알림 처리 완료: %s (Redis Save)", notification_type)


def process_notification_message(data, position):
    """
    알림 처리하기
    """
    global pg_conn
    notification_type = data.get("noti_type")
    if not isinstance(notification_type, str):
        raise InvalidMessage("Invalid notification type")
    handler = NOTIFICATION_HANDLERS.get(notification_type)
    if not handler:
        logger.warning("지원하지 않는 알림 타입")
        return

    try:
        params = handler["param_builder"](data)
    except KeyError:
        raise InvalidMessage("Missing notification field") from None

    pg_conn = ensure_pg_connection(pg_conn)
    try:
        with pg_conn.cursor() as cur:
            claimed, notified_users = claim_message(cur, position)
            if claimed:
                cur.execute(handler["query"], params)
                notified_users = [row[0] for row in cur.fetchall()]
                if notified_users:
                    set_pending_recipients(cur, position, notified_users)
        pg_conn.commit()
    except Exception:
        rollback_pg_connection(pg_conn)
        raise

    if not notified_users:
        return

    push_notifications_to_redis(notified_users, params["payload"], notification_type, position)

    pg_conn = ensure_pg_connection(pg_conn)
    try:
        with pg_conn.cursor() as cur:
            set_pending_recipients(cur, position, None)
        pg_conn.commit()
    except Exception:
        rollback_pg_connection(pg_conn)
        raise
