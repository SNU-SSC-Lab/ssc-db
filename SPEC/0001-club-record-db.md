# SPEC-0001 · 동아리 기록 DB

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md)
- Owner: 저장소 책임자

## 사용자 시나리오·범위·제외 범위

- 부원이 Slack에서 가입하면 ax-server가 부원을 등록한다. 부원은 사이트에 Google 계정으로 로그인한다. 운영자는 사이트에서 부원의 역할과 활성 여부를 바꾼다.
- 범위: 스키마 `ssc`, 역할 `ssc_web`과 `ssc_ax`, `functions/members.sql`의 함수 여덟 개.
- 제외: 예약과 서버 측정값은 [SPEC-0002](./0002-machine-reservations.md), 요청 기록은 [SPEC-0003](./0003-requests-and-limits.md)에 있다. 문서 사본과 파일 목록은 아래 구조 표에 자리만 있고 migration은 아직 없다. DB 서버의 설치와 백업도 이 문서의 범위가 아니다.

## 전제·미결정 사항

- 전제: PostgreSQL 16. HTTP 전송은 PostgREST 16.8.
- 미결정: DB 인터페이스의 형태(ADR-0001)는 승인 전이다.
- 미결정: 사이트가 DB에 닿는 길, 사이트를 옮기는 시점.

## API·데이터·권한 계약

- 스키마는 `ssc` 하나다. 표, 역할, 처음 넣는 행은 `migrations/NNNN_이름.sql`에 있다. 번호는 빈틈 없이 이어지고, 적용한 파일은 고치지 않는다.
- 함수와 실행 권한은 `functions/`에 있다. 실행기가 migration 뒤에 한 트랜잭션에서 매번 다시 넣는다.
- 어떤 역할도 표 권한을 받지 않는다. 부원 자료가 든 표 세 개(`members`, `sessions`, `member_events`)에 RLS가 켜져 있고 정책은 없다. 실행기의 기록 표 `schema_migrations`에는 RLS가 없고, 권한을 주지 않는 것으로 막는다. 읽기와 쓰기는 `SECURITY DEFINER` 함수뿐이다.
- 스키마 `ssc`의 함수는 `PUBLIC`에 실행 권한이 없다. migration을 적용하는 역할이 새로 만드는 함수도 처음에는 `PUBLIC`, `ssc_web`, `ssc_ax`가 부를 수 없다. 부를 역할에는 `functions/`의 파일이 `grant execute`로 권한을 준다. 이 기본값은 그 역할이 이 DB의 어느 스키마에 만드는 함수에나 닿고, 나중에 설치하는 확장의 함수도 같다. 다른 역할이 만드는 함수에는 닿지 않는다.
- 함수 이름의 접두사가 부르는 쪽을 말한다: `web_`(사이트), `op_`(사이트의 운영자 화면), `ax_`(ax-server), `tcad_`(TCAD 에이전트, [SPEC-0002](0002-machine-reservations.md)).
- 로그인 역할과 비밀번호는 Git 밖에서 만든다.
- 세션 토큰은 DB에 SHA-256만 저장한다. 수명은 최대 30일이다.

지금 있는 함수.

| 함수 | 역할 | 하는 일 |
| --- | --- | --- |
| `ax_register_member` | `ssc_ax` | 부원을 등록하거나 고친다. 결과는 `created`, `updated`, `unchanged` 등 |
| `ax_set_active` | `ssc_ax` | 부원을 활성 또는 비활성으로 바꾼다. 비활성이 되면 세션과 예약도 끝난다 |
| `ax_members` | `ssc_ax` | 부원 목록 |
| `web_login` | `ssc_web` | 등록된 이메일이면 세션을 만든다 |
| `web_session` | `ssc_web` | 세션 토큰의 해시로 부원을 찾는다. 없거나 만료면 빈 결과 |
| `web_logout` | `ssc_web` | 세션을 지운다 |
| `op_members` | `ssc_web` | 운영자의 세션이면 부원 목록 |
| `op_update_member` | `ssc_web` | 운영자의 세션이면 역할, 서버 계정, 활성 여부를 바꾼다. 비활성이 되면 세션과 예약도 끝난다 |

DB 구조. 굵은 묶음만 지금 migration이 있다.

| 묶음 | 담는 것 | 규칙 |
| --- | --- | --- |
| **사람** | 부원, 역할, 서버별 계정, 변경 이력 | 종류마다 쓰기 경로 하나. 변경 이력은 같은 트랜잭션 |
| **만료 데이터** | 로그인 세션, 예약 임시 점유 | `expires_at`과 정리 작업 |
| **예약** | 서버, 점검 시간, 예약, 이어받기 | 서버 행 잠금으로 순서를 지킨다 |
| **시계열** | 서버 측정값, 요청 기록 | 넣기만 한다. 묶음마다 보관 기간 |
| **감사** | 변경 기록 | 넣기만 한다. 지우지 않는다 |
| 문서 | Notion과 Slack에서 온 기록의 사본 | 개정 번호, 출처, 내용 해시, 삭제 표시. 이메일과 전화번호는 복사하지 않는다 |
| 합의 결과 | 대회 팀, 계획, 결과 | 그때의 명단을 함께 저장한다 |
| 파일 목록 | 업로드 ID, 해시, 제목, 공개 여부, 연결된 기록 | 원본 파일은 파일 저장소에 둔다 |

## 정상 흐름·장애·충돌·복구

- 등록과 로그인은 한 함수 호출이 한 트랜잭션이다. 같은 등록을 다시 보내면 `unchanged`가 온다.
- 실행기 둘이 동시에 돌면 하나가 기다린다. 파일은 한 번만 적용된다.
- 한 번의 실행은 한 트랜잭션이다. migration이든 함수 파일이든 하나가 실패하면 표, 함수, 적용 기록이 모두 실행 전 그대로다. 그래서 새 표에 옛 함수가 남는 일이 없다.
- 같은 실행 안에서는 `alter type ... add value`로 더한 값을 쓸 수 없다. 값을 더할 때는 형을 새로 만들어 바꾼다.
- 실행할 권한은 파일이 정한다. 실행기가 스키마 `ssc`의 실행 권한을 모두 거두고 `functions/`의 `grant`를 다시 돌린다.
- `functions/`에 없는 함수가 스키마 `ssc`에 있으면 실행기가 그 이름을 말하고 멈춘다. 이때도 아무것도 바뀌지 않는다. 없앤 함수나 인자를 바꾼 함수의 옛 모양이 남았거나, 더 새 커밋의 함수라는 뜻이다. 옛 함수는 새 migration이 `drop function if exists`로 지운다. 새 DB에는 그 함수가 아직 없기 때문이다.
- migration이나 함수 파일의 최상위에 `begin`, `commit`, `rollback`, `end`가 있으면 실행기는 어떤 파일도 적용하지 않고 멈춘다. 파일이 트랜잭션을 끝내면 위의 되돌리기가 깨지기 때문이다. `--plan`도 같은 오류를 낸다.
- 적용 기록에 있는 이름이 `migrations/`에 없으면 실행기가 멈춘다. 다른 목록으로 만든 DB라는 뜻이다.

## 수락 기준

01~16은 HTTP(PostgREST)로 확인한다. 증거는 `tests/test_contract.py`의 테스트 이름이다. 2026-12-25에 일회용 PostgreSQL 16에서 통과했다. 17~20은 소유자의 SQL 연결로 확인한다. 2026-12-26에 같은 환경에서 통과했다. 운영 DB에서 확인한 것은 아니다.

| ID | Given / When | Then | 검증 증거 |
| --- | --- | --- | --- |
| 01 | `ssc_ax`가 `ax_register_member`를 부른다 | 200, `"created"` | `test_register_login_session` |
| 02 | 같은 인자로 다시 부른다 | 200, `"unchanged"` | `test_register_twice_is_unchanged` |
| 03 | 앞뒤 공백과 대문자가 섞인 이메일로 등록하고 소문자로 로그인한다 | 200, `"ok"` | `test_email_is_normalised` |
| 04 | `ssc_web`이 `web_session`을 부른다 | 200, 한 행, `role`이 `"member"` | `test_register_login_session` |
| 05 | `ssc_web`이 `ax_members`를 부른다 | 403, code `42501` | `test_roles_cannot_call_each_others_functions` |
| 06 | `ssc_ax`가 `op_members`를 부른다 | 403, code `42501` | `test_roles_cannot_call_each_others_functions` |
| 07 | `ssc_web`이나 `ssc_ax`가 `GET /members`를 부른다 | 403, code `42501` | `test_tables_are_not_readable` |
| 08 | 토큰 없이 부른다 | 401 | `test_requests_without_a_valid_token_are_refused` |
| 09 | 다른 비밀키로 서명한 토큰 | 401, code `PGRST301` | `test_requests_without_a_valid_token_are_refused` |
| 10 | 만료된 토큰 | 401, code `PGRST303` | `test_requests_without_a_valid_token_are_refused` |
| 11 | 역할을 `postgres`라고 적은 토큰 | 403, code `42501` | `test_requests_without_a_valid_token_are_refused` |
| 12 | `p_ttl`이 `1 second`인 로그인 뒤 1.6초 | `web_session`이 200, `[]` | `test_expired_session_is_not_valid` |
| 13 | 1바이트짜리 `p_token_hash` 또는 31일짜리 `p_ttl` | 400, code `22023` | `test_malformed_login_is_rejected` |
| 14 | 등록되지 않은 이메일로 로그인 | 200, `"not_registered"` | `test_unknown_email_cannot_log_in` |
| 15 | 운영자가 부원을 비활성으로 바꾼다 | 200, `"updated"`. 그 부원의 `web_session`이 `[]` | `test_operator_deactivates_a_member` |
| 16 | 하나뿐인 운영자를 비활성으로 바꾼다 | 200, `"last_operator"` | `test_operator_deactivates_a_member` |
| 17 | 모든 migration을 적용한 뒤 스키마 `ssc`의 함수를 모두 본다 | `PUBLIC`이 실행할 수 있는 함수가 없다 | `test_public_can_execute_no_function` |
| 18 | migration을 적용한 역할이 스키마 `ssc`에 함수를 새로 만든다 | `PUBLIC`에도, 슈퍼유저가 아닌 어느 역할에도 실행 권한이 없다. 역할은 19와 같은 방식으로 센다 | `test_a_new_function_starts_with_no_caller` |
| 19 | 모든 migration을 적용한 뒤 스키마 `ssc`의 함수마다 실행할 수 있는 역할을 모두 본다. 슈퍼유저는 뺀다. 로그인할 수 있는 역할은 직접 받은 권한만 센다. 로그인할 수 없는 역할은 권한을 받은 역할의 멤버이기만 해도 센다. 상속이 꺼져 있어도 `SET ROLE`로 닿기 때문이다 | 접두사가 말하는 역할과 정확히 같다. `web_`과 `op_`는 `ssc_web`, `ax_`는 `ssc_ax`, `tcad_`는 `ssc_tcad`, `_`는 없음. 다른 접두사는 실패다. 다시 줄 수 있게 받은 권한(`WITH GRANT OPTION`)이 없다. 함수의 소유자는 스키마의 소유자다 | `test_each_function_is_executable_by_its_prefix_role_only` |
| 20 | 모든 migration을 적용한 뒤 `ssc` 밖의 스키마를 본다. DB를 만든 뒤에 생긴 함수만 보고, 확장이 만든 함수는 뺀다 | 함수가 없다 | `test_no_function_is_outside_the_schema` |

## rollout·rollback·관측

- rollout: `python -m ssc_db.migrate --plan`으로 적용할 파일을 먼저 본다. 그 뒤 `--plan` 없이 적용한다.
- rollback: 적용한 migration을 되돌리는 파일은 두지 않는다. 되돌릴 것은 다음 번호의 새 migration으로 쓴다. 함수는 파일을 고쳐서 다시 적용한다. 적용 전에 덤프를 뜬다.
- 관측: `ssc.schema_migrations`의 행이 적용된 파일과 시각이다.
