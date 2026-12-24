# 타르코프 도서관 · Kafka Consumers

**갱신일: 2026.10.20**

[타르코프 도서관](https://eftlibrary.com)의 **접근 기록과 사용자 알림 이벤트를 처리하는 Python consumer 프로젝트**입니다. FastAPI가 Kafka에 보낸 메시지를 받아 PostgreSQL에 저장하고, 사용자 알림은 Redis를 통해 백엔드의 WebSocket으로 전달합니다.

접근 기록과 알림은 각각 별도 프로세스로 실행합니다. Kafka broker 자체의 구현이나 게임 데이터 수집 코드는 이 저장소에 포함되어 있지 않습니다.

## 전체 서비스에서 맡은 역할

<img width="1344" height="1178" alt="261029_detail_arch" src="https://github.com/user-attachments/assets/b995e80f-8827-49a1-9d35-13d3db581014" />

Airflow는 게임 데이터 수집·정기 갱신과 화면용 JSON 생성을, FastAPI는 API와 실시간 연결을, Next.js·React는 웹 화면을 담당합니다. 이 저장소는 백엔드에서 발생한 접근 기록과 커뮤니티 알림을 비동기로 처리합니다.

```mermaid
flowchart LR
    Front[Next.js · React] -->|HTTP 요청| API[FastAPI]
    API -->|접근 기록| LogTopic[Kafka · LOG_TOPIC]
    API -->|사용자 알림 이벤트| NotiTopic[Kafka · NOTIFICATION_TOPIC]
    LogTopic --> LogConsumer[Log Consumer]
    NotiTopic --> NotiConsumer[Notification Consumer]
    LogConsumer -->|user_footprint| DB[(PostgreSQL)]
    NotiConsumer -->|user_notifications| DB
    NotiConsumer -->|대기 목록 · Pub/Sub| Redis[(Redis)]
    Redis --> API
    API -->|WebSocket · /ws| Front
```

지도 위치·레이드 상태, 파티·채팅의 실시간 전달은 백엔드가 Redis와 직접 연동합니다. 이 저장소의 consumer가 해당 이벤트를 처리하는 구조는 아닙니다.

관련 저장소: [Frontend](https://github.com/eft-library/eft-library-front), [Airflow](https://github.com/eft-library/eft-library-airflow), [Backend](https://github.com/eft-library/eft-library-back).

## 접근 기록 처리

백엔드 미들웨어가 요청 처리 후 HTTP 방식, 요청 경로, 기록 시각을 `LOG_TOPIC`으로 전송합니다. 차단된 요청이나 백엔드에서 제외한 경로는 기록되지 않으므로 전체 요청을 빠짐없이 보관하는 감사 로그는 아닙니다.

```json
{
  "method": "GET",
  "link": "/api/item/v3",
  "footprint_time": "2026-10-20T10:00:00+09:00"
}
```

[로그 consumer](main_log_consumer.py)는 메시지를 다음과 같이 매핑하여 한 건씩 INSERT하고 커밋합니다.

| 메시지 필드      | `user_footprint` 컬럼 | 내용                                 |
| ---------------- | --------------------- | ------------------------------------ |
| `method`         | `request_type`        | HTTP 요청 방식                       |
| `link`           | `url`                 | 쿼리 문자열을 제외한 요청 경로       |
| `footprint_time` | `request_time`        | 백엔드가 생성한 Asia/Seoul 기준 시각 |

저장 쿼리는 [pg_client.py](consumer/pg_client.py)에 있습니다.

## 사용자 알림 처리

[알림 consumer](main_notification_consumer.py)는 `NOTIFICATION_TOPIC`에서 받은 JSON의 `noti_type`으로 처리 함수를 선택합니다. 메시지 전체를 `user_notifications.payload`에 저장하며, 수신자는 DB 조회로 결정합니다.

| `noti_type`             | 알림 대상                | 대상 조회에 필요한 메시지 필드 |
| ----------------------- | ------------------------ | ------------------------------ |
| `create_post`           | 작성자를 팔로우한 사용자 | `author_email`                 |
| `create_parent_comment` | 게시글 작성자            | `post_id`                      |
| `create_child_comment`  | 부모 댓글 작성자         | `parent_comment_id`            |
| `follow_user`           | 팔로우 알림 대상 사용자  | `follower_email`               |
| `penalty_user`          | 제재 대상 사용자         | `user_email`                   |

위 필드와 함께 `noti_type`이 필요합니다. 화면 표시용 제목·닉네임 등 추가 payload는 백엔드의 이벤트 생성 코드와 맞춰야 합니다. 지원하지 않는 타입은 경고 로그를 남기고 건너뜁니다.

처리 순서는 다음과 같습니다.

1. 수신자별 알림을 PostgreSQL의 `user_notifications`에 INSERT하고 커밋합니다.
2. 수신자의 `notifications:{email}` Redis 목록에 메시지를 `LPUSH`합니다.
3. 목록 키에 7일 TTL을 설정합니다. 새 알림이 들어올 때마다 키 전체의 TTL이 갱신됩니다.
4. `notifications_channel:{email}` 채널로 같은 메시지를 발행합니다.
5. 백엔드가 대기 목록이나 구독 이벤트를 읽어 인증된 사용자의 `/ws` 연결로 전달합니다.

consumer는 WebSocket 연결을 직접 관리하지 않습니다. DB 저장과 Redis 발행 구현은 [notification_handler.py](consumer/handlers/notification_handler.py)에 있습니다.

## 디렉토리 구조

```text
.
├── consumer/
│   ├── config.py                     # 환경 변수와 Kafka·PostgreSQL 설정
│   ├── consumer_base.py              # Kafka 구독, poll, JSON 해석과 오류 기록
│   ├── pg_client.py                  # PostgreSQL 연결과 접근 기록 저장
│   ├── logger.py                     # 콘솔·파일 로그
│   └── handlers/
│       ├── log_handler.py            # 접근 기록 처리
│       └── notification_handler.py   # 알림 수신자 조회, DB 저장과 Redis 발행
├── main_log_consumer.py              # 접근 기록 consumer 진입점
├── main_notification_consumer.py     # 사용자 알림 consumer 진입점
├── consumer.sh                       # 운영 consumer 시작·중지·재시작
└── kafka.sh                          # 운영 Kafka broker 제어
```

## 실행 환경과 설정

Python과 `confluent-kafka`, `psycopg2-binary`, `redis`, `python-dotenv`를 사용합니다. 현재 저장소에는 Python 버전이나 의존성을 고정한 requirements·lock 파일이 없습니다.

기존 운영 기록은 단일 서버의 standalone 구성으로 Kafka `kafka_2.13-4.1.1`, PostgreSQL `17.7`, Redis `remi-8.4`를 기재하고 있습니다. 이 중 Kafka 경로는 현재 `kafka.sh`에도 지정되어 있으며, 실제 설치 버전은 운영 서버에서 확인해야 합니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install confluent-kafka psycopg2-binary redis python-dotenv
```

프로젝트 루트의 `.env`에 다음 설정을 준비합니다. 아래 값은 로컬 개발 예시입니다.

```dotenv
DB_HOST=localhost
DB_PORT=5432
DB_NAME=platform_db
DB_USER=your-db-user
DB_PASSWORD=your-db-password

BOOTSTRAP_SERVER=localhost:9092
GROUP_ID=eft-library-consumers
OFFSET_RESET_CONFIG=earliest
LOG_TOPIC=access-log
NOTIFICATION_TOPIC=user-notification

REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_DB=0
LOG_DIR=./logs
LOG_LEVEL=INFO
```

| 설정                                                      | 용도                                                               |
| --------------------------------------------------------- | ------------------------------------------------------------------ |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | PostgreSQL 접속 정보. 두 consumer가 같은 설정 사용                 |
| `BOOTSTRAP_SERVER`                                        | Kafka broker 주소                                                  |
| `GROUP_ID`                                                | 두 consumer에서 사용하는 consumer group ID                         |
| `OFFSET_RESET_CONFIG`                                     | 유효한 커밋 오프셋이 없을 때의 시작 위치. 예: `earliest`, `latest` |
| `LOG_TOPIC`, `NOTIFICATION_TOPIC`                         | 접근 기록·알림 topic 이름. 백엔드 producer와 일치해야 함           |
| `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`                    | 알림을 전달할 Redis 접속 정보                                      |
| `LOG_DIR`                                                 | 공통 로그 디렉토리. 기본값 `./logs`                                |
| `LOG_LEVEL`                                               | 로그 수준. 기본값 `INFO`, 메시지별 성공 로그 확인 시 `DEBUG`        |

이 프로젝트는 백엔드의 `V3_DB_NAME` 대신 **`DB_NAME`**을 읽습니다. 백엔드의 현재 플랫폼 DB를 가리키도록 설정하고, Redis도 백엔드의 개인 알림 연결과 같은 서버·DB를 사용해야 합니다. 여기서 `REDIS_HOST`는 호스트만 지정하고 포트는 `REDIS_PORT`로 분리합니다. `.env`의 실제 접속 정보는 커밋하지 않습니다.

### Google 로그인 설정 (FastAPI)

Google 토큰의 발급 대상 검증은 FastAPI 백엔드의 05번 패치에서 수행합니다. Kafka consumer는 백엔드가 발행한 이벤트를 처리하므로 Kafka의 `.env`에 `GOOGLE_CLIENT_IDS`를 추가할 필요가 없습니다.

백엔드 05번 패치를 배포할 때 FastAPI의 `.env` 또는 서비스 환경에 프론트엔드 Google OAuth 클라이언트 ID(`NEXT_PUBLIC_GOOGLE_ID`, 프론트 11번 패치 이후에는 `GOOGLE_CLIENT_ID`)를 설정합니다. 허용할 클라이언트가 여러 개이면 쉼표로 구분합니다.

```dotenv
GOOGLE_CLIENT_IDS=your-web-client-id.apps.googleusercontent.com,your-dev-client-id.apps.googleusercontent.com
```

백엔드 05번 패치는 값을 비워 두면 경고를 남기고 발급 대상 검증을 생략합니다. 운영 및 기존 개발 환경에서 사용하는 클라이언트 ID를 확인한 뒤 설정하고 FastAPI를 재시작합니다. 일반 HTTP 인증, 위치 인증, 파티 인증에서 허용된 클라이언트의 로그인과 다른 클라이언트 토큰의 401 응답을 확인합니다.

DB 구조는 [백엔드의 platform_db.sql](https://github.com/eft-library/eft-library-back/blob/main/platform_db.sql)을 기준으로 준비합니다. 접근 기록에는 `user_footprint`, 알림에는 `user_notifications`와 수신자 조회용 `user_follows`, `community_posts`, `community_comments`, `user_info`가 필요합니다. 중복 방지 및 재처리를 위해 아래 마이그레이션도 적용해야 합니다. 이 저장소는 테이블을 자동 생성하지 않습니다.

Kafka broker와 두 topic, PostgreSQL, 알림용 Redis를 준비한 뒤 프로젝트 루트에서 각각 별도 터미널로 실행합니다.

```bash
python main_log_consumer.py
```

```bash
python main_notification_consumer.py
```

두 프로세스는 시작 시 PostgreSQL 연결을 생성합니다. 시작에 실패하면 DB 접속 설정과 스키마부터 확인합니다. `earliest` 설정도 이미 커밋된 오프셋을 처음으로 되돌리지는 않습니다.

기존 Python 의존성을 설치한 환경에서 아래 명령으로 알림 전달, 오프셋 커밋 및 DB 복구 회귀 테스트를 실행할 수 있습니다. `pgserver`, `redislite`가 설치되어 있으면 임시 PostgreSQL·Redis 통합 테스트도 실행합니다. 운영 DB, Redis, Kafka에는 연결하지 않습니다.

```bash
python -m unittest discover -s tests -v
```

## 운영 실행과 확인

[consumer.sh](consumer.sh)는 `/home/kafka/eft-library-kafka`와 그 아래 `venv`를 사용하는 기존 운영 스크립트입니다. 위 개발 예시의 `.venv`와 경로가 다르므로 실제 배치 경로와 가상환경을 맞춰야 합니다. 작업 디렉토리를 바꾸지 않으므로 프로젝트 루트에서 실행합니다.

```bash
cd /home/kafka/eft-library-kafka
bash consumer.sh start
bash consumer.sh stop
bash consumer.sh restart
```

`start`는 두 consumer를 백그라운드로 실행하고 `log.pid`, `notification.pid`를 생성합니다. 표준 출력·오류는 각각 `logs/log.log`, `logs/notification.log`에 기록합니다. 공통 로거는 `LOG_DIR/consumer.log`에 기록하며 자정마다 회전하고 백업 파일 30개를 유지합니다. 두 프로세스가 공통 파일을 사용하므로 운영 시 로그 회전과 파일 상태도 확인합니다.

[kafka.sh](kafka.sh)는 `/home/kafka/kafka_2.13-4.1.1/config/server.properties`로 broker를 KRaft 모드에서 실행합니다.

```bash
bash kafka.sh start
bash kafka.sh status
bash kafka.sh stop
bash kafka.sh restart
```

이 스크립트는 Kafka 설치, KRaft 저장소 초기화, topic 생성까지 수행하지 않습니다. `status`도 PID의 프로세스 존재 여부만 확인합니다. consumer 시작 메시지만으로 정상 처리를 판단하지 말고 구독 로그, 실제 DB 적재와 Redis·WebSocket 전달 결과를 함께 확인합니다.

## 메시지 처리 및 장애 복구

[공통 consumer](consumer/consumer_base.py)는 자동 오프셋 커밋을 끄고 메시지 처리에 성공한 후 동기적으로 커밋합니다. 처리 또는 커밋이 실패하면 최대 3회 시도하고, 실패 사이에 1초와 2초를 기다립니다. 끝까지 실패하면 해당 consumer가 종료되므로 오류를 해결한 후 기존 운영 스크립트로 다시 실행합니다. 잘못된 JSON, 필수 필드 누락 및 지원하지 않는 알림 종류는 원문 없이 경고를 남기고 커밋합니다.

PostgreSQL의 `kafka_consumer_checkpoint` 테이블은 consumer group, topic, partition별 마지막 처리 오프셋을 기록합니다. 접근 기록 또는 알림 INSERT와 처리 위치 기록을 같은 트랜잭션에 저장하므로 같은 Kafka 메시지가 재전달되어도 DB에 중복 INSERT되지 않습니다. 알림의 경우 아직 Redis 발행을 완료하지 않은 수신자 목록도 같은 트랜잭션에 저장하고 완료 후 비웁니다. DB 연결 오류 시 rollback 및 재연결을 시도합니다.

알림은 DB 커밋 후 수신자별 Redis Lua 스크립트에서 LPUSH, EXPIRE, PUBLISH와 중복 발행 확인을 처리합니다. 기존 알림 목록과 채널, payload 및 7일 TTL을 사용합니다. 일부 수신자 발행이 실패하더라도 나머지 수신자를 처리하고 전체 메시지를 재시도합니다. Redis에 동일 전달 식별자의 확인 키가 남아 있으면 이미 발행한 수신자에게 다시 발행하지 않습니다. 확인 키는 7일 후 만료되므로 Redis 데이터가 삭제되거나 7일 넘게 미완료된 메시지는 Redis 알림이 중복될 수 있습니다. 실시간 WebSocket 수신 확인까지 보장하는 구조는 아닙니다.

중복 방지 기준은 같은 consumer group·topic·partition·offset입니다. Producer가 동일한 이벤트를 서로 다른 오프셋으로 발행하면 각각 처리합니다. 기존 consumer group과 topic을 유지하는 일반적인 재시작에는 별도 조치가 필요 없습니다. 미완료 알림을 재발행하려면 원본 Kafka 메시지가 보관되어 있어야 합니다. Kafka 보관 기간을 넘긴 장애, topic 삭제 후 재생성, consumer group 변경, 과거 오프셋으로 의도적으로 재처리하는 작업은 처리 위치 테이블과 함께 검토해야 합니다.

메시지별 정상 저장 로그는 `DEBUG`에서 확인할 수 있습니다. 기본 `INFO` 수준에서는 연결 상태와 오류 위주로 확인합니다. PostgreSQL 연결 시도와 Redis 연결 및 응답에는 5초 timeout을 설정합니다.

05번 패치 적용 후에는 consumer의 수신 메시지 본문을 기록하지 않으며, 알림 처리 로그에는 지원되는 알림 종류와 실패 시 예외 클래스만 기록합니다. 지원하지 않는 종류의 원문도 기록하지 않습니다. DB와 Redis에 저장하는 알림 payload 및 수신자 정보는 기존 알림 전달에 사용합니다.

### 재시도 및 중복 방지 배포 순서

1. 기존 DB 접속 방법으로 [처리 위치 테이블 마이그레이션](sql/migrations/20261224_kafka_consumer_checkpoint.sql)을 실행합니다. 기존 테이블의 데이터를 수정하지 않으며 consumer DB 계정에는 새 테이블의 SELECT, INSERT, UPDATE 권한이 필요합니다.
2. Redis 계정에서 기존 LPUSH, EXPIRE, PUBLISH 외에 EVAL, EXISTS, SET 명령과 `kafka:notification:delivered:*` 확인 키를 사용할 수 있는지 확인합니다. 기존 Redis standalone 구성에서 동작합니다.
3. 새 코드를 배포하고 기존 `GROUP_ID` 및 topic 설정을 유지한 상태에서 `bash consumer.sh restart`를 실행합니다. 추가 환경 변수는 필요 없습니다.
4. 접근 기록 저장과 다섯 가지 알림 종류의 DB 저장, Redis 목록 및 WebSocket 전달을 확인합니다. consumer가 종료되거나 Kafka lag가 늘면 오류를 확인하고 원인 해결 후 재시작합니다.

롤백 시에는 이전 코드로 재시작할 수 있지만, 이전 코드가 아직 미완료인 오프셋을 자동 커밋하거나 중복 저장할 수 있으므로 먼저 미완료 수신자 상태를 확인해야 합니다. 기존 로그 및 이전 버전에서 이미 커밋된 오프셋은 이 마이그레이션에서 수정하지 않습니다.

## 개발 기록

구현 과정은 [접근 기록·Kafka 개발 기록](https://github.com/eft-library/eft-library-history/blob/main/kafka/user_footprint.md)에 정리하고 있습니다.

카프카는 좀 빈약해서 ;;;

다른 내용도 많으니 많이 놀러와주세용 !
