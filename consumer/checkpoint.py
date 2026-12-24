from typing import NamedTuple


class MessagePosition(NamedTuple):
    group_id: str
    topic: str
    partition: int
    offset: int


class InvalidMessage(ValueError):
    """A message whose required fields cannot be processed."""


def claim_message(cur, position):
    """Claim a new offset or recover the recipients of a pending notification."""
    cur.execute(
        """
        INSERT INTO kafka_consumer_checkpoint (group_id, topic, partition_id, last_offset)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (group_id, topic, partition_id) DO UPDATE
        SET last_offset = EXCLUDED.last_offset
        WHERE kafka_consumer_checkpoint.last_offset < EXCLUDED.last_offset
          AND kafka_consumer_checkpoint.pending_recipients IS NULL
        RETURNING last_offset
        """,
        position,
    )
    if cur.fetchone() is not None:
        return True, None

    cur.execute(
        """
        SELECT last_offset, pending_recipients FROM kafka_consumer_checkpoint
        WHERE group_id = %s AND topic = %s AND partition_id = %s
        FOR UPDATE
        """,
        position[:3],
    )
    last_offset, pending = cur.fetchone()
    if last_offset < position.offset:
        raise RuntimeError("Earlier notification delivery is still pending")
    return False, pending if last_offset == position.offset else None


def set_pending_recipients(cur, position, recipients):
    cur.execute(
        """
        UPDATE kafka_consumer_checkpoint SET pending_recipients = %s
        WHERE group_id = %s AND topic = %s AND partition_id = %s AND last_offset = %s
        """,
        (recipients, *position),
    )
