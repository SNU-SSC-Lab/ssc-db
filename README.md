# ssc-db

SSC 동아리 기록 DB의 스키마와 계약이다. 이 저장소에는 일곱 가지가 있다.

- `migrations/`: PostgreSQL 스키마 `ssc`의 표, 역할, 처음 넣는 행을 만드는 SQL 파일 목록. 한 번씩만 적용한다
- `functions/`: 함수와 실행 권한. 실행기가 돌 때마다 모두 다시 넣는다
- `ssc_db/migrate.py`: 두 폴더를 DB에 적용하는 실행기
- `ssc_db/contract.py`: 역할마다 부를 수 있는 함수의 목록
- `ssc_db/file_link.py`: 활동 기록과 Paper의 파일을 여는 주소에 서명하는 법. 사이트가 같은 서명을 만든다
- `tests/`: 계약을 지키는 테스트
- `deploy/`: DB 기계에 설치하는 스크립트

결정의 배경은 [ADR-0001](ADR/0001-sql-functions-are-the-contract.md), 수락 기준은 [SPEC-0001](SPEC/0001-club-record-db.md), [SPEC-0002](SPEC/0002-machine-reservations.md), [SPEC-0003](SPEC/0003-requests-and-limits.md), [SPEC-0004](SPEC/0004-records.md), [SPEC-0005](SPEC/0005-equipment.md), [SPEC-0006](SPEC/0006-cockpit.md), [SPEC-0007](SPEC/0007-papers.md)에 있다.

## 계약

어떤 역할도 표를 직접 읽거나 쓰지 못한다. 모든 읽기와 쓰기는 `SECURITY DEFINER` 함수를 거친다. 함수 이름의 접두사가 부르는 쪽을 말한다.

| 부르는 쪽 | 역할 | 접두사 |
| --- | --- | --- |
| 사이트 | `ssc_web` | `web_`, 운영자 화면은 `op_` |
| ax-server | `ssc_ax` | `ax_` |
| TCAD 에이전트 | `ssc_tcad` | `tcad_` |
| 컨트롤 모듈의 기계 담당 | `ssc_control` | `control_` |
| 없음. 다른 함수가 안에서 부른다 | 없음 | `_` |

- 함수의 목록은 `ssc_db/contract.py`에 있고, 인자와 답은 SPEC에 있다. 테스트가 DB와 사이트 앞의 nginx를 이 목록과 비교한다.
- `ssc_web`, `ssc_ax`, `ssc_tcad`, `ssc_control`은 로그인할 수 없는 역할이다. 로그인 역할과 비밀번호는 Git 밖에서 만든다.
- 부원은 `member`, `owner`, `admin`, `superadmin` 네 단계다. 운영자는 `owner` 이상이다. `op_*` 함수는 세션에서, `ax_*`의 단추는 누른 사람의 Slack ID로 확인한다. Slack ID는 봇이 적은 것이라서, 누구의 ID든 봇을 거치면 `member`만 바꾼다. 부원을 바꾸는 규칙은 `functions/member_changes.sql` 한 곳에 있다.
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
uv run --frozen python -m ssc_db.migrate          # 새 migration과 functions/를 한 트랜잭션으로 적용한다. 하나라도 실패하면 아무것도 바뀌지 않는다
```

## DB 기계에 설치

동아리의 DB 기계에는 `ssc-infra`의 `machines/db-vm/deploy.sh`로 설치한다. 이 저장소의 `deploy/push.sh`는 시험 기계에만 쓴다. 두 가지 모두 `deploy/install.sh`를 돌린다. 이것이 PostgreSQL 16, PostgREST, nginx를 설치하고 실행기를 돌린다. 순서와 설치 뒤의 상태는 [deploy/README.md](deploy/README.md)에 있다.

## migration 규칙

- 새 migration은 다음 번호의 새 파일이다. 이름은 `migrations/NNNN_이름.sql`이고 번호는 빈틈 없이 이어진다. 함수는 넣지 않는다.
- 적용한 파일은 고치지 않는다. `migrations.lock`이 파일마다 sha256을 적고 테스트가 비교한다.
- 파일 안에 `begin`, `commit`, `rollback`을 쓰지 않는다. 실행기가 실행 전체를 한 트랜잭션으로 묶는다. 최상위에 있으면 실행기가 적용 전에 멈춘다.
- 파일을 더하면 잠금 파일에 한 줄을 더한다.

```bash
(cd migrations && sha256sum NNNN_이름.sql | sed 's/ \*/  /') >> migrations.lock
```

- `0001_members.sql`은 사이트 저장소(`ssc-website`)에서 그대로 가져온 파일이다. 사이트 저장소의 사본은 지웠다. 이 파일에는 함수도 들어 있다. 지금 쓰는 것은 `functions/members.sql`이다.

## 함수 규칙

- 함수는 `functions/`의 파일에서 바로 고친다. 형태는 `create or replace function`이다.
- 부를 역할이 있는 함수는 같은 파일에서 `grant execute`로 권한을 주고 `ssc_db/contract.py`에 이름을 더한다. 사이트가 부르는 함수는 `deploy/nginx-ssc-db.conf`에도 더한다. `deploy/`를 바꾸지 않는 커밋이면 이름을 `CLOSED_TO_THE_SITE`에 두고 다음에 연다.
- 함수를 없애거나 인자의 모양을 바꾸면 `functions/removed.sql`에 옛 함수의 `drop function if exists`를 넣는다. `if exists`가 없으면 새 DB에서 실패한다. 빠뜨리면 이미 쓰던 DB에서 실행기가 멈춘다. 답의 모양을 바꾸면 새 migration에 넣는다. migration이 든 커밋은 책임자의 단추로 설치할 수 없다.

## 라이선스

[MIT](LICENSE)
