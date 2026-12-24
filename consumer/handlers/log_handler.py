from consumer.pg_client import (
    ensure_pg_connection,
    get_pg_connection,
    rollback_pg_connection,
    save_log_to_postgresql,
)
from consumer.logger import logger
from consumer.checkpoint import InvalidMessage

pg_conn = get_pg_connection()
logger.info("로그 DB 연결 성공")


def process_log_message(data, position):
    global pg_conn
    if any(not isinstance(data.get(field), str) for field in ("method", "link", "footprint_time")):
        raise InvalidMessage("Missing or invalid access log fields")
    pg_conn = ensure_pg_connection(pg_conn)
    try:
        save_log_to_postgresql(pg_conn, data, position)
    except Exception:
        rollback_pg_connection(pg_conn)
        raise
