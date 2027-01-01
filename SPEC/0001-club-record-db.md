# SPEC-0001 · 동아리 기록 DB

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md)
- Owner: 저장소 책임자

## 사용자 시나리오·범위·제외 범위

- 부원이 Slack에서 가입하면 ax-server가 부원을 등록한다. 부원은 사이트에 Google 계정으로 로그인한다. 운영자는 사이트에서 부원의 단계, 계정, 분과, 기수, 활성 여부를 바꾼다. 처음 등록하는 사람은 DB 기계에서 `deploy/members.sh`로 넣는다.
- 범위: 스키마 `ssc`, 역할 `ssc_web`과 `ssc_ax`, `functions/members.sql`의 함수 여덟 개, 바뀐 일을 읽는 함수 두 개(`functions/history.sql`), 부원을 바꾸는 규칙(`functions/member_changes.sql`).
- 제외: 예약과 서버 측정값은 [SPEC-0002](./0002-machine-reservations.md), 요청 기록은 [SPEC-0003](./0003-requests-and-limits.md), 활동 기록의 사본은 [SPEC-0004](./0004-records.md), FPGA 보드의 예약은 [SPEC-0005](./0005-equipment.md), 논문과 포스터는 [SPEC-0007](./0007-papers.md)에 있다. DB 서버의 설치와 백업도 이 문서의 범위가 아니다.

## 전제·미결정 사항

- 전제: PostgreSQL 16. HTTP 전송은 PostgREST 16.8.
- 미결정: DB 인터페이스의 형태(ADR-0001)는 승인 전이다.
- 사이트는 이 DB로 운영한다. 요청은 Tailscale Funnel, nginx(`deploy/nginx-ssc-db.conf`), PostgREST를 차례로 지난다.

## API·데이터·권한 계약

- 스키마는 `ssc` 하나다. 표, 역할, 처음 넣는 행은 `migrations/NNNN_이름.sql`에 있다. 번호는 빈틈 없이 이어지고, 적용한 파일은 고치지 않는다.
- 함수와 실행 권한은 `functions/`에 있다. 실행기가 migration 뒤에 한 트랜잭션에서 매번 다시 넣는다.
- 어떤 역할도 표 권한을 받지 않는다. 부원 자료가 든 표 세 개(`members`, `sessions`, `member_events`)에 RLS가 켜져 있고 정책은 없다. 실행기의 기록 표 `schema_migrations`에는 RLS가 없고, 권한을 주지 않는 것으로 막는다. 읽기와 쓰기는 `SECURITY DEFINER` 함수뿐이다.
- 스키마 `ssc`의 함수는 `PUBLIC`에 실행 권한이 없다. migration을 적용하는 역할이 새로 만드는 함수도 처음에는 `PUBLIC`, `ssc_web`, `ssc_ax`가 부를 수 없다. 부를 역할에는 `functions/`의 파일이 `grant execute`로 권한을 준다. 이 기본값은 그 역할이 이 DB의 어느 스키마에 만드는 함수에나 닿고, 나중에 설치하는 확장의 함수도 같다. 다른 역할이 만드는 함수에는 닿지 않는다.
- 함수 이름의 접두사가 부르는 쪽을 말한다: `web_`(사이트), `op_`(사이트의 운영자 화면), `ax_`(ax-server), `tcad_`(TCAD 에이전트, [SPEC-0002](0002-machine-reservations.md)), `control_`(컨트롤 모듈의 기계 담당, [SPEC-0006](0006-cockpit.md)).
- 로그인 역할과 비밀번호는 Git 밖에서 만든다.
- 세션 토큰은 DB에 SHA-256만 저장한다. 수명은 최대 30일이다.

지금 있는 함수.

| 함수 | 역할 | 하는 일 |
| --- | --- | --- |
| `ax_register_member` | `ssc_ax` | 부원을 등록하거나 `member`의 이메일과 이름을 고친다. 결과는 `created`, `updated`, `reactivated`, `unchanged`, `email_taken` |
| `ax_set_active` | `ssc_ax` | `member`를 활성 또는 비활성으로 바꾼다. 결과는 `updated`, `unchanged`, `not_found` |
| `ax_members` | `ssc_ax` | 부원 목록. 이메일은 없다 |
| `ax_member_events` | `ssc_ax` | `owner` 이상의 권한이 바뀐 일. 아래의 [바뀐 일을 읽기](#바뀐-일을-읽기) |
| `web_login` | `ssc_web` | 등록된 이메일이면 세션을 만든다 |
| `web_session` | `ssc_web` | 세션 토큰의 해시로 부원을 찾는다. 답은 `member_id`, `display_name`, `email`, `role`, `linux_account`, `division`, `generation`이고 자기 것만 온다. 없거나 만료면 빈 결과 |
| `web_logout` | `ssc_web` | 세션을 지운다 |
| `op_members` | `ssc_web` | 운영자의 세션이면 부원 목록 |
| `op_update_member` | `ssc_web` | 운영자의 세션이면 단계, 서버 계정, 활성 여부, 분과, 기수를 바꾼다. 다섯 값을 모두 보내고, 빈 값은 그 칸을 비운다. 마지막 인자 `p_updated_at`은 보내지 않아도 된다. 화면을 만들 때 `op_members`가 준 `updated_at`을 글자 그대로 보내면, 그 뒤에 바뀐 부원은 바꾸지 않고 `changed`라고 답한다. 결과는 `updated`, `unchanged`, `not_found`, `changed`, `account_taken`, `last_operator` |
| `op_history` | `ssc_web` | 운영자의 세션이면 최근에 바뀐 일. 아래의 [바뀐 일을 읽기](#바뀐-일을-읽기) |

### 부원의 단계

`members.role`은 네 단계이고 `member`, `owner`, `admin`, `superadmin` 순서로 커진다. 이 저장소에서 운영자는 `owner` 이상이다.

| 할 수 있는 일 | superadmin | admin | owner | member |
| --- | --- | --- | --- | --- |
| 자기 예약 | O | O | O | O |
| 예약 관리, 계산 끊기, 부원 목록, 새 부원을 `member`로 등록 | O | O | O | X |
| `member`의 계정, 분과, 기수, 활성 여부, 이름 바꾸기 | O | O | O | X |
| `member`와 `owner`의 단계를 바꾸고 `owner`의 나머지도 바꾸기 | O | O | X | X |
| `admin`과 `superadmin`을 바꾸고 정하기 | O | X | X | X |

### 부원을 바꾸는 규칙

사이트, AX, `deploy/members.sh`가 모두 `ssc._change_members` 하나를 부른다.

- **자기보다 낮은 단계만 바꾼다.** 그 사람의 지금 단계와 새 단계가 모두 바꾸는 사람보다 낮아야 한다. 그래서 자기 단계를 스스로 올릴 수 없다. superadmin은 모두를 바꾼다. 허락되지 않은 변경은 오류 코드 `42501`이다.
- **활성인 superadmin이 한 명 이상 남는다.** 없어질 변경은 `last_operator`다. 이름은 단계가 둘이던 때의 것이다.
- **`ax_register_member`와 `ax_set_active`의 `p_actor`는 단추를 누른 사람의 Slack ID다.** 활성인 운영자가 아니면 `42501`이다. DB는 봇이 적은 ID가 맞는지 모른다. 그래서 **누구의 ID든 `owner`의 권한까지만 쳐 준다.** 봇은 `member`만 바꾼다. `owner` 이상은 사이트나 `deploy/members.sh`로 바꾸고, 그 이메일은 `deploy/members.sh`로만 바뀐다.
- `deploy/members.sh`는 DB 기계의 root가 돌린다. superadmin이 할 수 있는 일을 모두 할 수 있고, 활성인 superadmin이 남아야 하는 것도 같다. 그래서 빈 DB에 처음 넣는 명단에는 superadmin이 있어야 한다.
- 이메일과 서버 계정은 한 사람의 것이다. 한 명단 안에서 두 사람이 서로 맞바꾸는 것은 된다. 한 명단에 같은 사람은 한 번만 나온다.
- 비활성이 되면 세션이 지워진다. 비활성이 되거나 서버 계정을 잃으면 예약도 끝난다. 비활성이 되면 아직 받지 않은 FPGA 보드의 예약도 취소된다. 이메일이 바뀌어도 세션이 지워지고, 다음 로그인에서 Google 계정을 다시 연결한다. 이메일은 그대로인데 Google 계정만 새로 만든 부원에게는 `deploy/members.sh set <Slack_ID> --unlink-google`이 같은 일을 한다. 사이트와 봇은 이 연결을 풀 수 없다.
- 변경은 한 번에 하나씩 된다. 모두 `machines`의 행을 먼저 잠근다. 바꾸는 사람의 단계는 잠근 뒤에 다시 읽는다.
- 분과(`division`, 50자까지)와 기수(`generation`, 1부터 99)는 비어 있어도 된다.
- 바뀔 때마다 `member_events`에 한 줄이 남는다. `action`은 `registered`, `updated`, `activated`, `deactivated`이고 `detail.fields`가 바뀐 열의 이름이다. `detail.old_role`과 `detail.role`은 바뀌기 전과 뒤의 단계다. 새 부원이면 `old_role`이 `null`이고, 2026-12-31보다 오래된 줄에는 `old_role`이 없다. 이메일과 이름의 값은 적지 않는다. 첫 로그인은 `google_linked`로 남는다.

### 봇의 로그인을 가진 사람이 할 수 있는 일

`ax_` 함수에는 세션이 없다. 사람은 봇이 적은 이름으로만 안다. 봇의 로그인을 손에 넣은 사람은 아무의 이름이나 적을 수 있다.

| 함수 | 이름을 적는 인자 | 그 이름으로 되는 일 |
| --- | --- | --- |
| `ax_register_member`, `ax_set_active` | `p_actor` | 새 부원을 등록하고 `member`의 이메일, 이름, 활성 여부를 바꾼다 |
| `ax_begin_request` | `p_slack_user_id`, `p_linux_account` | 그 부원의 하루 한도를 쓴다 |
| `ax_find_records`, `ax_read_record` | `p_asker` | 서버 계정을 적으면 그 부원이 보는 기록을 읽는다. 운영자의 계정이면 모든 기록이다. Slack ID를 적으면 모두가 보는 기록만 나오고 대화는 빠진다 |
| `ax_open_source`, `ax_drop_source` | `p_linux_account` | admin의 계정을 적으면 `import` 묶음을 넣고 통째로 뺀다 |

예약을 만들거나 바꾸는 `ax_` 함수는 없다.

### 바뀐 일을 읽기

- **`op_history(p_token_hash bytea, p_limit int default 100)`**: 답은 `jsonb`이고 `result`는 `ok`다. `members`, `records`, `papers`에 가장 새 줄부터 저마다 `p_limit`개까지 있다. `p_limit`은 1부터 500까지이고 밖이면 `22023`이다. 운영자의 세션이 아니면 `42501`이다.
  - `members`의 한 줄은 `id`, `at`, `actor`, `actor_name`, `member_id`, `display_name`, `action`, `detail`이다. `actor`는 `web:<부원 번호>`, `ax:<Slack ID>`, `cli:<DB 기계의 계정>`, `web:login`이고, 앞의 둘만 `actor_name`이 있다.
  - `records`의 한 줄은 `id`, `at`, `actor_name`, `action`, `target`, `detail`이다([SPEC-0004](./0004-records.md)).
  - `papers`의 한 줄은 `id`, `at`, `actor`, `actor_name`, `action`, `paper_id`, `detail`이다([SPEC-0007](./0007-papers.md)).
- **`ax_member_events(p_after bigint, p_limit int)`**: `ax_reservation_events`와 같은 모양이다. 답은 `ok`(`events`)이고 ID가 `p_after`보다 큰 것을 ID 순으로 `p_limit`개까지 준다. `p_limit`은 1부터 500까지다. 한 줄은 `id`, `at`, `slack_user_id`, `display_name`, `actor`, `actor_slack_user_id`, `action`, `detail`이다. 이메일과 Google ID는 없다.
  - 바뀌기 전이나 뒤의 단계가 `owner` 이상이고, 새로 등록했거나 단계, 이메일, 활성 여부가 바뀐 줄만 준다. 분과나 서버 계정만 바뀐 줄과 `member`의 줄은 주지 않는다.

DB 구조.

| 묶음 | 담는 것 | 규칙 |
| --- | --- | --- |
| **사람** | 부원, 단계, 서버 계정, 분과, 기수, 변경 이력 | 종류마다 쓰기 경로 하나. 변경 이력은 같은 트랜잭션 |
| **만료 데이터** | 로그인 세션 | `expires_at`과 정리 작업 |
| **예약** | 서버, 예약, 이어받기 | 서버 행 잠금으로 순서를 지킨다 |
| **장비** | FPGA 보드, 사물함, 예약, 일어난 일 | 부원, 보드 순서의 행 잠금으로 순서를 지킨다. 사물함의 값은 표 하나에만 둔다 |
| **시계열** | 서버 측정값, 요청 기록 | 넣기만 한다. 묶음마다 보관 기간 |
| **감사** | 변경 기록 | 넣기만 한다. 지우지 않는다 |
| **Paper** | 논문, 포스터, 보고서, 댓글, 사이트의 사진 | 올린 부원만 고친다. 확인하지 않은 파일은 저장소에 들어가지 않는다 |
| **활동 기록** | Notion과 Slack에서 온 글의 사본, 대회 팀과 끝난 날 | 지난 판은 두지 않는다. 이메일과 전화번호는 저장하지 않는다. 내린 것은 다시 들어오지 않는다 |
| **파일 목록** | 내용의 해시, 크기, 형식, 붙은 기록과 Paper | 파일은 DB 기계의 디스크에 둔다. 같은 파일은 한 번만 둔다 |

## 정상 흐름·장애·충돌·복구

- 등록과 로그인은 한 함수 호출이 한 트랜잭션이다. 같은 등록을 다시 보내면 `unchanged`가 온다.
- 실행기 둘이 동시에 돌면 하나가 기다린다. 파일은 한 번만 적용된다.
- 한 번의 실행은 한 트랜잭션이다. migration이든 함수 파일이든 하나가 실패하면 표, 함수, 적용 기록이 모두 실행 전 그대로다. 그래서 새 표에 옛 함수가 남는 일이 없다.
- 같은 실행 안에서는 `alter type ... add value`로 더한 값을 쓸 수 없다. 값을 더할 때는 형을 새로 만들어 바꾼다.
- 실행할 권한은 파일이 정한다. 실행기가 스키마 `ssc`의 실행 권한을 모두 거두고 `functions/`의 `grant`를 다시 돌린다.
- `functions/`에 없는 함수가 스키마 `ssc`에 있으면 실행기가 그 이름을 말하고 멈춘다. 이때도 아무것도 바뀌지 않는다. 없앤 함수나 인자를 바꾼 함수의 옛 모양이 남았거나, 더 새 커밋의 함수라는 뜻이다. 옛 함수는 `functions/removed.sql`이 `drop function if exists`로 지운다. 새 DB에는 그 함수가 없기 때문이다.
- migration이나 함수 파일의 최상위에 `begin`, `commit`, `rollback`, `end`가 있으면 실행기는 어떤 파일도 적용하지 않고 멈춘다. 파일이 트랜잭션을 끝내면 위의 되돌리기가 깨지기 때문이다. `--plan`도 같은 오류를 낸다.
- 적용 기록에 있는 이름이 `migrations/`에 없으면 실행기가 멈춘다. 다른 목록으로 만든 DB라는 뜻이다.

## 수락 기준

01~16은 HTTP(PostgREST)로 확인한다. 증거는 `tests/test_contract.py`의 테스트 이름이다. 2026-12-25에 일회용 PostgreSQL 16에서 통과했다. 17~20은 소유자의 SQL 연결로 확인한다. 2026-12-26에 같은 환경에서 통과했다. 15, 16과 21~28은 `tests/test_members.py`와 `tests/test_members_cli.py`에도 있고 2026-12-29에 통과했다. 29~34는 2026-12-31에, 35는 2027-01-01에 통과했다. 운영 DB에서 확인한 것은 아니다.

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
| 15 | superadmin이 부원을 비활성으로 바꾼다 | 200, `"updated"`. 그 부원의 `web_session`이 `[]` | `test_a_superadmin_deactivates_a_member_but_not_the_last_superadmin` |
| 16 | 하나뿐인 superadmin을 비활성으로 바꾸거나 단계를 낮춘다 | 200, `"last_operator"` | 15의 테스트, `test_the_last_active_superadmin_stays` |
| 17 | 모든 migration을 적용한 뒤 스키마 `ssc`의 함수를 모두 본다 | `PUBLIC`이 실행할 수 있는 함수가 없다 | `test_public_can_execute_no_function` |
| 18 | migration을 적용한 역할이 스키마 `ssc`에 함수를 새로 만든다 | `PUBLIC`에도, 슈퍼유저가 아닌 어느 역할에도 실행 권한이 없다. 역할은 19와 같은 방식으로 센다 | `test_a_new_function_starts_with_no_caller` |
| 19 | 모든 migration을 적용한 뒤 스키마 `ssc`의 함수마다 실행할 수 있는 역할을 모두 본다. 슈퍼유저는 뺀다. 로그인할 수 있는 역할은 직접 받은 권한만 센다. 로그인할 수 없는 역할은 권한을 받은 역할의 멤버이기만 해도 센다. 상속이 꺼져 있어도 `SET ROLE`로 닿기 때문이다 | 접두사가 말하는 역할과 정확히 같다. `web_`과 `op_`는 `ssc_web`, `ax_`는 `ssc_ax`, `tcad_`는 `ssc_tcad`, `control_`은 `ssc_control`, `_`는 없음. 다른 접두사는 실패다. 다시 줄 수 있게 받은 권한(`WITH GRANT OPTION`)이 없다. 함수의 소유자는 스키마의 소유자다 | `test_each_function_is_executable_by_its_prefix_role_only` |
| 20 | 모든 migration을 적용한 뒤 `ssc` 밖의 스키마를 본다. DB를 만든 뒤에 생긴 함수만 보고, 확장이 만든 함수는 뺀다 | 함수가 없다 | `test_no_function_is_outside_the_schema` |
| 21 | 네 단계가 저마다 네 단계의 사람을 다른 단계로 바꾼다. 자기 자신도 바꿔 본다 | 위 표대로 `updated`이거나 `42501` | `test_a_role_changes_only_below_an_admin_or_by_a_superadmin`, `test_nobody_raises_themselves` |
| 22 | 네 단계가 저마다 사이트에서 네 단계의 사람의 분과, 계정, 활성 여부를 바꾼다 | 위 표대로 `updated`이거나 `42501` | `test_anything_else_changes_only_from_a_tier_above` |
| 23 | 네 단계가 저마다 새 부원을 등록하고 예약을 관리한다 | `owner`부터 된다. 새 부원은 `member`다 | `test_owners_and_above_register_new_people_as_members`, `test_owners_and_above_manage_reservations` |
| 24 | `p_actor`가 부원, 비활성인 운영자, 모르는 ID, 빈 값이다 | 403, code `42501` | `test_a_button_counts_only_from_an_active_owner_or_above` |
| 25 | superadmin 둘이 동시에 서로를 `member`로 바꾼다. 20번 | 언제나 한 명이 남는다 | `test_one_of_two_who_demote_each_other_stays` |
| 26 | 부원 30명의 명단을 `import --plan`, `import`, `import`로 넣는다 | 미리보기는 등록과 같은 줄을 보이고 DB를 바꾸지 않는다. 두 번째 등록은 아무것도 바꾸지 않는다 | `test_thirty_members_go_through_plan_and_import_once` |
| 27 | 한 명단에서 두 부원의 이메일과 서버 계정을 맞바꾼다 | 둘 다 바뀌고 예약은 남는다 | `test_two_members_swap_their_emails_and_accounts` |
| 28 | `members.sh set`이 부원을 비활성으로 바꾸거나 서버 계정을 뺀다 | 그 부원의 예약이 끝난다 | `test_set_ends_the_reservations_and_the_sessions_of_a_member_who_leaves` |
| 29 | 봇의 로그인만 가진 사람이 superadmin의 Slack ID를 누른 사람과 바꿀 사람 양쪽에 적고 자기 이메일을 넣은 뒤 로그인한다 | `42501`. 로그인은 `not_registered`이고 세션이 없다 | `test_the_login_of_the_bot_does_not_open_the_account_of_a_superadmin` |
| 30 | 네 단계의 이름으로 봇이 네 단계의 사람의 이메일, 이름, 활성 여부를 바꾼다 | 운영자의 이름으로 `member`를 바꿀 때만 `updated`이고 나머지는 `42501`이다. 거절되면 그 부원의 행은 그대로다 | `test_the_bot_changes_plain_members_only_whoever_it_names` |
| 31 | 화면을 연 뒤에 바뀐 부원을 그 화면의 `updated_at`으로 저장한다. 두 사람이 같은 화면을 동시에 저장한다 | `changed`이고 바뀌는 것이 없다. 동시에 저장하면 한 명만 `updated`다. `updated_at` 없이 보내면 전과 같다 | `test_an_old_page_does_not_undo_what_changed_since`, `test_one_of_two_who_fill_in_the_same_page_is_told` |
| 32 | 앞 커밋의 함수가 남은 DB에 실행기를 돌린다. `op_update_member`를 옛 인자로도 새 인자로도 부른다 | 옛 함수가 없어지고 두 가지 모두 같은 함수에 닿는다 | `test_the_functions_of_earlier_commits_go_and_the_callers_of_then_still_work` |
| 33 | 여러 단계의 사람이 바뀐 뒤 `ax_member_events`를 처음부터, 한 줄씩 읽는다. `operator`가 적힌 옛 줄도 있다 | 운영자의 권한에 닿은 일만 빠짐없이 온다 | `test_the_bot_hears_of_every_change_to_the_rights_of_an_owner_or_above`, `test_events_from_before_do_not_stop_the_feed` |
| 34 | 운영자, 부원, 모르는 세션이 `op_history`를 부른다 | 운영자에게만 새 줄부터 온다. 나머지는 `42501` | `test_owners_and_above_read_the_last_changes_of_members_and_records` |
| 35 | 다른 Google 계정으로 로그인하면 `account_mismatch`인 부원에게 `members.sh set --unlink-google`을 돌린다 | 전 세션이 끝난다. 새 계정의 로그인은 `ok`이고 그 뒤로 전 계정이 `account_mismatch`다. 예약은 남는다 | `test_a_member_with_a_new_google_account_comes_in_again` |
| 36 | 분과와 기수가 있는 부원과 없는 부원이 `web_session`을 부른다 | 전의 다섯 열이 같은 순서로 오고 `division`과 `generation`이 뒤에 온다. 비면 `null`이다 | `test_a_session_tells_the_division_and_the_generation` |

## rollout·rollback·관측

- rollout: `python -m ssc_db.migrate --plan`으로 적용할 파일을 먼저 본다. 그 뒤 `--plan` 없이 적용한다.
- rollback: 적용한 migration을 되돌리는 파일은 두지 않는다. 되돌릴 것은 다음 번호의 새 migration으로 쓴다. 함수는 파일을 고쳐서 다시 적용한다. 적용 전에 덤프를 뜬다.
- 관측: `ssc.schema_migrations`의 행이 적용된 파일과 시각이다.
