import psycopg2
from consumer.checkpoint import claim_message
from consumer.config import PG_CONFIG
from consumer.logger import logger


def get_pg_connection():
    return psycopg2.connect(**PG_CONFIG, connect_timeout=5)


def ensure_pg_connection(conn):
    if conn.closed:
        conn = get_pg_connection()
        logger.info("PostgreSQL 연결 복구 완료")
    return conn


def rollback_pg_connection(conn):
    if conn.closed:
        return
    try:
        conn.rollback()
    except psycopg2.Error:
        conn.close()
        logger.warning("PostgreSQL rollback 실패, 다음 메시지에서 재연결")


def save_log_to_postgresql(conn, data, position):
    with conn.cursor() as cur:
        claimed, _ = claim_message(cur, position)
        if claimed:
            cur.execute(
                """
                INSERT INTO user_footprint (request_type, url, request_time)
                VALUES (%s, %s, %s)
                """,
                (data["method"], data["link"], data["footprint_time"]),
            )
    conn.commit()
    logger.debug("데이터 PostgreSQL 저장 완료")
