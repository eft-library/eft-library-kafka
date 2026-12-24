BEGIN;

CREATE TABLE IF NOT EXISTS kafka_consumer_checkpoint (
    group_id text NOT NULL,
    topic text NOT NULL,
    partition_id integer NOT NULL,
    last_offset bigint NOT NULL,
    pending_recipients text[],
    PRIMARY KEY (group_id, topic, partition_id)
);

COMMIT;
