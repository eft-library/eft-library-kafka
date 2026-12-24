# 타르코프 도서관 · Kafka Consumers

[타르코프 도서관](https://eftlibrary.com)의 **접근 기록과 사용자 알림 이벤트를 처리하는 Python consumer 프로젝트**입니다. FastAPI가 Kafka에 보낸 메시지를 받아 PostgreSQL에 저장하고, 사용자 알림은 Redis를 통해 백엔드의 WebSocket으로 전달합니다.

접근 기록과 알림은 각각 별도 프로세스로 실행합니다. Kafka broker 자체의 구현이나 게임 데이터 수집 코드는 이 저장소에 포함되어 있지 않습니다.

## 전체 서비스에서 맡은 역할

<img width="1344" height="1178" alt="261029_detail_arch" src="https://github.com/user-attachments/assets/b995e80f-8827-49a1-9d35-13d3db581014" />

Airflow는 게임 데이터 수집·정기 갱신과 화면용 JSON 생성을, FastAPI는 API와 실시간 연결을, Next.js·React는 웹 화면을 담당합니다. 이 저장소는 백엔드에서 발생한 접근 기록과 커뮤니티 알림을 비동기로 처리합니다.

```mermaid
flowchart LR
    Front[Next.js · React] -->|HTTP 요청| API[FastAPI]
    API -->|접근 기록| LogTopic[Kafka · 접근 기록]
    API -->|사용자 알림 이벤트| NotiTopic[Kafka · 사용자 알림]
    LogTopic --> LogConsumer[Log Consumer]
    NotiTopic --> NotiConsumer[Notification Consumer]
    LogConsumer -->|user_footprint| DB[(PostgreSQL)]
    NotiConsumer -->|user_notifications| DB
    NotiConsumer -->|대기 목록 · Pub/Sub| Redis[(Redis)]
    Redis --> API
    API -->|WebSocket · /ws| Front
```

관련 저장소: [Frontend](https://github.com/eft-library/eft-library-front), [Airflow](https://github.com/eft-library/eft-library-airflow), [Backend](https://github.com/eft-library/eft-library-back).

## 개발 환경

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install confluent-kafka psycopg2-binary redis python-dotenv
```

## 실행

PostgreSQL·Kafka·Redis를 준비한 뒤 두 consumer를 각각 실행합니다.

```bash
python main_log_consumer.py
python main_notification_consumer.py
```

테스트는 `python -m unittest discover -s tests -v`로 실행합니다.

[개발 기록 · Velog](https://velog.io/@poeynus)
