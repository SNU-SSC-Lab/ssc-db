# ssc-db

SSC 동아리 기록 DB의 스키마와 계약이다. 이 저장소에는 네 가지가 있다.

- `migrations/`: PostgreSQL 스키마 `ssc`를 만드는 SQL 파일 목록
- `ssc_db/migrate.py`: 그 목록을 DB에 적용하는 실행기
- `tests/`: 계약을 지키는 테스트
- `deploy/`: DB 기계에 설치하는 스크립트

결정의 배경은 [ADR-0001](ADR/0001-sql-functions-are-the-contract.md), 수락 기준은 [SPEC-0001](SPEC/0001-club-record-db.md), [SPEC-0002](SPEC/0002-machine-reservations.md), [SPEC-0003](SPEC/0003-requests-and-limits.md)에 있다.

## 계약

어떤 역할도 표를 직접 읽거나 쓰지 못한다. 모든 읽기와 쓰기는 `SECURITY DEFINER` 함수를 거친다. 함수 이름의 접두사가 부르는 쪽을 말한다.

| 부르는 쪽 | 역할 | 부를 수 있는 함수 |
| --- | --- | --- |
| 사이트 | `ssc_web` | `web_login`, `web_session`, `web_logout`, `web_machines`, `web_reserve`, `web_change_end`, `web_cancel`, `web_free_seat`, `op_members`, `op_update_member`, `op_cancel`, `op_set_open`, `op_set_resource` |
| ax-server | `ssc_ax` | `ax_register_member`, `ax_set_active`, `ax_members`, `ax_machines`, `ax_reserve`, `ax_cancel`, `ax_my_reservations`, `ax_reservation_events`, `ax_begin_request`, `ax_finish_request` |
| TCAD 에이전트 | `ssc_tcad` | `tcad_machines`, `tcad_reserve`, `tcad_cancel`, `tcad_free_seat`, `tcad_sync` |
| migration 실행기 | 소유자 | 전부 |

- `ssc_web`, `ssc_ax`, `ssc_tcad`는 로그인할 수 없는 역할이다. 로그인 역할과 비밀번호는 Git 밖에서 만든다.
- 운영자 권한은 `members.role = 'operator'`다. `op_*` 함수가 세션에서 확인한다.
- 캠퍼스 안의 서비스는 PostgreSQL 프로토콜로, 사이트는 PostgREST가 내보내는 HTTP로 같은 함수를 부른다.

## 실행

Python 3.12와 [uv](https://docs.astral.sh/uv/)가 필요하다. DB가 필요한 테스트는 Docker도 필요하다.

```bash
uv sync --frozen

# 일회용 PostgreSQL 16과 PostgREST를 띄우고, migration을 적용하고, 테스트를 돌리고, 치운다
bash dev/run.sh uv run --frozen python -m unittest discover -s tests -v

# Docker 없이: DB가 필요한 테스트는 건너뛴다
uv run --frozen python -m unittest discover -s tests
```

DB에 적용할 때는 소유자 연결을 `DATABASE_URL`로 준다. 값을 화면이나 파일에 남기지 않는다.

```bash
uv run --frozen python -m ssc_db.migrate --plan   # 적용할 파일만 본다. DB를 바꾸지 않는다
uv run --frozen python -m ssc_db.migrate          # 파일마다 트랜잭션 하나로 적용한다
```

## DB 기계에 설치

`deploy/install.sh`가 PostgreSQL 16과 PostgREST를 설치하고 migration을 적용한다. 순서와 설치 뒤의 상태는 [deploy/README.md](deploy/README.md)에 있다.

## migration 규칙

- 새 migration은 다음 번호의 새 파일이다. 이름은 `migrations/NNNN_이름.sql`이고 번호는 빈틈 없이 이어진다.
- 적용한 파일은 고치지 않는다. `migrations.lock`이 파일마다 sha256을 적고 테스트가 비교한다.
- 파일 안에 `begin`, `commit`, `rollback`을 쓰지 않는다. 실행기가 파일마다 트랜잭션을 열고 닫는다. 최상위에 있으면 실행기가 적용 전에 멈춘다.
- 파일을 더하면 잠금 파일에 한 줄을 더한다.

```bash
(cd migrations && sha256sum NNNN_이름.sql | sed 's/ \*/  /') >> migrations.lock
```

- `0001_members.sql`은 사이트 저장소(`ssc_website`)에서 그대로 가져온 파일이다. 사이트 저장소의 사본은 동결이고, 사이트가 이 DB로 옮겨 올 때 지운다.
