# SPEC-0002 · 기계 예약·상태·자리 비우기

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md), [SPEC-0001](./0001-club-record-db.md)
- Owner: 저장소 책임자

## 사용자 시나리오·범위·제외 범위

- 부원은 웹 사이트, AX 서버(부원의 AI 세션), 또는 PC 터미널의 TCAD 에이전트를 통해 TCAD PC 현황을 보고 라이선스 자리와 메모리를 예약·연장·조기 종료·취소한다.
- 자리가 모두 찼을 때 내 예약 시간이거나 쥔 사람이 3시간 넘게 쓰지 않았으면 창 자리에 대해 "자리 비우기"를 요청할 수 있다.
- PC의 TCAD 에이전트는 30초마다 측정값과 자리 상태를 올리고 진행 중·24시간 이내 예약과 끝나지 않은 자리 비우기 명령을 받아간다.
- 운영자는 예약 받기를 멈추거나 다시 열고, 자원 용량과 예약 한 건의 최대를 바꾸고, 이유를 적어 예약을 취소한다.
- 범위: migration `0003_machine_reservations.sql`, 새 역할 `ssc_tcad`, 표 여덟 개, 함수 열여덟 개(`web_*` 5, `op_*` 3, `ax_*` 5, `tcad_*` 5).
- 제외: TCAD 에이전트 구현, 웹 사이트 화면, Slack 알림 발송, 대기열, GPU·과열 대응.

## 규칙

1. 모든 순간에, 모든 자원에서, 겹치는 예약의 합은 용량(`capacity`)을 넘지 못한다. CPU는 예약하지 않는다.
2. 예약 길이와 미래 날짜 제한은 없다. **아직 시작하지 않은 예약(`starts_at > now()`)은 한 사람이 2건까지**다. 진행 중인 예약은 세지 않는다.
3. 저장하는 예약 상태는 `booked`와 `cancelled`뿐이다. 진행 중(`starts_at <= now() < ends_at`)과 끝남(`ends_at <= now()`)은 시각으로 계산한다.
4. 자리가 비어 있으면 예약 없이 써도 된다.
5. 창인 자원(`is_window = true`: `swb`, `svisual`, `sde`)에 대해 다음 두 경우에만 다른 사람의 자리를 비울 수 있다. **자리가 모두 찼을 때(`사용 중인 자리 >= capacity`)에만** 가능하며, 빈 자리가 있으면 `free`를 돌려주고 `can_free`는 `false`다.
   - `my_time`: 내 예약 시간인데 내가 아직 예약한 수만큼의 자리를 쥐고 있지 않고, 지금 그 자원의 예약이 없는 사람이 자리를 쥐고 있다.
   - `idle`: 쥔 사람이 3시간 이상 쓰지 않았다(예약이 있어도 같다).
   - 둘 다 맞으면 `my_time`이 우선한다. 이미 열린 지시가 있는 자리는 `can_free = false`이고 새 대상에서 뺀다. 고르는 순서는 열린 지시가 없는 `my_time` 대상 가운데 가장 오래 쓰지 않은 창, 없으면 열린 지시가 없는 `idle` 대상 가운데 가장 오래 쓰지 않은 창이다. 본인의 창은 대상이 아니다.
   - 같은 부원이 그 자원에 낸 지시가 아직 열려 있으면 `already_ordered`를 돌려준다(중복 클릭으로 두 번째 자리를 비우지 않는다). 남은 대상이 없고 열린 지시가 있으면 `already_ordered`를 돌려준다.
   - 명령의 `why`는 비우기를 누른 순간의 값으로 저장하고 바꾸지 않는다. 상태는 `ordered` < `warned` < `waiting` < 끝난 상태(`closed`, `withdrawn`, `gone`) 순서로 앞으로만 가고, `closes_at`은 비어 있을 때만 채운다. `withdrawn`(10분 안에 다시 쓰기 시작함)은 `why = 'idle'`일 때만 받는다.
   - 자리를 비워도 그 사람의 예약은 줄이거나 취소하지 않는다.
6. 다른 부원에게는 시간과 자원만 보인다. 이름(`name`, `holder_name`)은 본인과 운영자만 본다(쥔 사람이 부원 명단에 없으면 운영자에게 계정 이름이 온다).
7. 서버 계정(`linux_account`)이 없거나 비활성인 부원은 예약·자리 비우기를 할 수 없다(`no_account`).

## 데이터·권한 계약

- 새 표 여덟 개(`machines`, `resources`, `reservations`, `reservation_amounts`, `reservation_events`, `machine_state`, `machine_samples`, `machine_orders`)는 모두 스키마 `ssc`에 두고 RLS를 켠다(정책 0개). 어떤 역할에도 표 권한을 주지 않는다.
- 새 비로그인 역할 `ssc_tcad`는 스키마 `ssc`의 `USAGE`와 `tcad_` 접두사 함수의 `EXECUTE`만 갖는다.
- PostgREST 로그인 역할(`ssc_rest`)은 `ssc_tcad`와 `ssc_ax`의 멤버가 아니다. `deploy/verify.py`가 `ssc_tcad` JWT로 `403`이 오는지 확인한다.
- 함수 이름 접두사 계약: `web_`·`op_`는 `ssc_web`, `ax_`는 `ssc_ax`, `tcad_`는 `ssc_tcad`, `_`는 실행자 0명.
- 초기 행은 `0003`에 한 번만 넣는다: 기계 `pc`(`TCAD PC`), 자원 `swb`(1/1/창), `sdevice`(1/1), `sprocess`(1/1), `svisual`(1/1/창), `sparallel`(1/1), `sde`(3/1/창), `ram_gib`(36/36). 이후 용량 변경은 `op_set_resource`로만 한다.
- `machine_orders.linux_account`와 `machine_state.seats`는 `ssc.members`에 없는 계정(관리자 계정 등)도 받아들여 저장한다.

## 함수 계약

시각은 UTC(`2026-12-28T05:20:00.123456+00:00` 형식)로 주고받으며 유한한 9999년 이하 값만 받는다(`infinity`, 10000년 이상은 `bad_time` 또는 표 제약으로 거절). `web_*`와 `op_*`는 첫 인자로 세션 토큰 SHA-256(`p_token_hash bytea`)을 받으며 세션이 없거나 만료·비활성이면 오류 코드 `42501`로 실패한다. 운영자가 아닌 세션이 `op_*`를 불러도 `42501`이다. 모든 함수는 `jsonb`를 돌려주며 최상위에 `"result"`가 있다.

### 웹 사이트 (`ssc_web`)

| 함수 | 인자 | `result`와 부가 필드 |
| --- | --- | --- |
| `web_machines` | `(p_token_hash bytea, p_from timestamptz, p_to timestamptz)` | `ok`(`now`, `my_waiting`, `my_waiting_max`, `my_reservations`, `machines`), `bad_time`. `my_reservations`는 기간과 무관한 본인의 끝나지 않은 예약 전부(`id`, `machine`, `starts_at`, `ends_at`, `amounts`). `machines[].state`는 측정값이 없으면 `null`, `sampled_at`이 5분보다 오래되면 모든 자리의 `can_free=false`, `why=null`. 자리에 열린 지시가 있으면 `can_free=false`이고 `why`에 그 지시의 이유가 온다(`closes_at`은 에이전트가 경고하기 전에는 `null`, 화면에는 "비우는 중" 표시). |
| `web_reserve` | `(p_token_hash bytea, p_id uuid, p_machine text, p_starts_at timestamptz, p_ends_at timestamptz, p_amounts jsonb)` | `booked`, `unchanged`, `short`(`resource`, `at`, `missing`), `too_many`, `out_of_range`(`resource`), `bad_time`, `closed`(`reason`), `no_account`, `not_found`, `id_taken`. `p_starts_at < now()`이면 `now()`로 맞춰 저장하며, 같은 `p_id`와 같은 내용 재전송은 `unchanged`를 돌려준다(`booked`/`unchanged` 뒤 다음 신청에는 새 `p_id` 생성). |
| `web_change_end` | `(p_token_hash bytea, p_id uuid, p_ends_at timestamptz)` | `changed`, `unchanged`, `short`(`resource`, `at`, `missing`), `bad_time`, `finished`, `closed`(`reason`), `not_found`. 진행 중 예약에 지금이나 이전 시각을 보내면 지금 끝낸다. 연장할 때만 `open`과 `short`를 검사한다. 남의 예약은 `not_found`. |
| `web_cancel` | `(p_token_hash bytea, p_id uuid)` | `cancelled`, `unchanged`, `started`, `finished`, `not_found`. 남의 예약은 `not_found`. |
| `web_free_seat` | `(p_token_hash bytea, p_machine text, p_resource text)` | `ordered`(`closes_at`), `already_ordered`(`closes_at`), `free`, `not_allowed`, `not_a_window`, `no_news`, `no_account`, `not_found`. |
| `op_cancel` | `(p_token_hash bytea, p_id uuid, p_reason text)` | `cancelled`, `unchanged`, `finished`, `reason_required`, `not_found`. 진행 중인 예약도 취소할 수 있다. |
| `op_set_open` | `(p_token_hash bytea, p_machine text, p_open boolean, p_reason text)` | `updated`, `unchanged`, `reason_required`, `not_found`. |
| `op_set_resource` | `(p_token_hash bytea, p_machine text, p_resource text, p_capacity int, p_per_reservation int)` | `updated`(`over`: 용량을 넘친 예약 목록 `[{id, name, starts_at, ends_at, resource}]`; `per_reservation` 초과는 포함하지 않음), `unchanged`, `out_of_range`, `not_found`. 기존 예약은 자동으로 취소하지 않는다. |

### AX 서버 (`ssc_ax`)

없거나 비활성인 `p_linux_account`에는 `{"result": "no_account"}`를 돌려준다.

| 함수 | 인자 | 하는 일 |
| --- | --- | --- |
| `ax_machines` | `(p_linux_account text, p_from timestamptz, p_to timestamptz)` | `web_machines`와 같은 내부 함수·같은 응답 모양 |
| `ax_reserve` | `(p_linux_account text, p_id uuid, p_machine text, p_starts_at timestamptz, p_ends_at timestamptz, p_amounts jsonb)` | `web_reserve`와 같은 내부 함수·같은 응답 모양 |
| `ax_cancel` | `(p_linux_account text, p_id uuid)` | `web_cancel`과 같은 내부 함수·같은 응답 모양 |
| `ax_my_reservations` | `(p_linux_account text)` | `ok`(`now`, `my_waiting`, `my_waiting_max`, `reservations`) |
| `ax_reservation_events` | `(p_after bigint, p_limit int)` | `id > p_after`인 이벤트 최대 `p_limit`(1~500)건(`id`, `at`, `machine`, `reservation_id`, `slack_user_id`, `display_name`, `linux_account`, `actor`, `action`, `detail`). 이메일과 Google ID는 포함하지 않는다 |

### TCAD 에이전트 (`ssc_tcad`)

`tcad_machines`, `tcad_reserve`, `tcad_cancel`, `tcad_free_seat`는 `p_linux_account`로 활성 부원을 찾아 `web_*`와 같은 내부 함수를 부른다(없거나 비활성이면 `no_account`).

- `tcad_sync(p_machine text, p_sample jsonb) returns jsonb`
  - 입력 `p_sample`: `{"taken_at", "cpu_percent", "ram_used_gib", "ram_total_gib", "disk_free_gib", "accounts": [{"linux_account", "cpu_percent", "ram_gib"}], "seats": [{"resource", "linux_account", "since", "last_used_at"}], "orders": [{"id", "state", "at", "closes_at"}]}`. `accounts`, `seats`, 자리마다의 `since`·`last_used_at`, 지시마다의 `state`는 필수이며 `orders`만 생략할 수 있다. 모든 시각은 시간대가 붙은 유한한 값이어야 하고 `closes_at` 외에는 지금보다 5분 넘게 앞설 수 없다(위반 시 `22023`).
  - `orders[].state` 허용 값: `warned`, `waiting`, `closed`, `withdrawn`(`why = 'idle'`일 때만 반영), `gone`. 상태는 앞으로만 전이하며 `closes_at`은 비어 있을 때만 채운다.
  - `machine_state`는 `taken_at >= sampled_at`일 때만 덮어쓴다. `machine_samples`는 약 1분 간격(±55초 이내 중복 생략)으로 넣고 호출마다 30일 넘은 행을 최대 500개씩 지운다.
  - 응답: `{"result": "ok", "now", "reservations": [{"id", "linux_account", "starts_at", "ends_at", "amounts"}], "orders": [{"id", "resource", "linux_account", "why", "ordered_at", "state", "closes_at"}]}`. `reservations`는 진행 중이거나 24시간 이내 시작하는 `booked` 예약, `orders`는 끝나지 않은 명령(`ordered`, `warned`, `waiting`)이다. 없는 기계면 `{"result": "not_found"}`.

## 정상 흐름·장애·충돌·복구

- 모든 예약 쓰기·변경·취소·자리 비우기는 `ssc.machines` 행을 `FOR UPDATE`로 먼저 잠가 동시 초과 예약을 막고 잠금 순서를 하나로 유지한다.
- 호출자가 `p_id`를 생성하므로 네트워크 재시도나 중복 클릭 시 두 번째 호출은 `unchanged`로 끝나고 예약은 하나만 생긴다.
- 같은 `tcad_sync` 표본을 두 번 보내도 중복 표본과 중복 이벤트가 생기지 않고 같은 응답을 돌려준다.
- `deploy/backup_lib.py`는 `0003`이 적용된 DB에서는 `ssc_tcad` 권한을 검사하고, `0002`까지만 적용된 이전 덤프의 복구 대조에서는 `ssc_tcad` 스키마 권한 부재로 실패하지 않는다.

## 수락 기준

| ID | Given / When | Then | 검증 증거 |
| --- | --- | --- | --- |
| 01 | 며칠짜리 예약을 섞은 무작위 요청 1,500건(예약·연장·취소 포함) | 느린 슬롯별 기준 구현과 1,500건 모두 일치 | `tests/test_reservations.py` (`test_random_1500_matches_slot_reference`) |
| 02 | 24개 동시 연결이 1자리 자원(`swb`)을 5회 반복 예약 | 매 회 정확히 1건만 `booked`, 나머지 23건은 `short`. 행 잠금을 뺀 복사본에서는 초과 예약 발생 | `tests/test_reservations.py` (`test_concurrent_24_threads_book_single_seat`, `test_removing_machine_lock_allows_overbooking`) |
| 03 | 예약 250건이 들어 있는 상태에서 `ax_reserve`(공통 `_reserve`·`_shortage` 경로) 50회 DB 실행 시간(`EXPLAIN ANALYZE`) 측정 및 지연 주입 대조군 | DB 실행 p95 <= 20 ms (25 ms 지연 복사본은 20 ms 초과 실패) | `tests/test_reservations.py` (`test_reserve_p95_under_20ms_with_250_live_reservations`) |
| 04 | `web_*`, `op_*`, `ax_*`, `tcad_*` 정상·오류·멱등성·권한·마스킹 경로 | 명세의 모든 `result`와 `42501`·이름 마스킹이 일치 | `tests/test_reservations.py` |
| 05 | 역할 간 교차 호출 및 11개 표 직접 조회 | 모두 `403`(`42501`), 접두사 계약 일치 | `tests/test_contract.py` |
| 06 | PostgREST에 `ssc_tcad` JWT로 호출 | `403` | `deploy/verify.py`, `deploy/test.sh` |
| 07 | `0002`까지만 적용된 옛 덤프에 `restore-check.sh`와 `restore.sh --replace` 실행 | `restore-check.sh` 종료 코드 0, `restore.sh --replace`는 `0003` 적용 뒤 권한 검사 통과 | `deploy/test.sh` |

## rollout·rollback·관측

- rollout: `python -m ssc_db.migrate --plan`으로 `0003_machine_reservations.sql`을 확인한 뒤 적용한다. 적용 전 수동 백업을 뜬다.
- rollback: `0003`은 되돌리는 파일을 두지 않고, 필요 시 새 migration으로 고치거나 직전 덤프로 복구한다.
- 관측: `ssc.schema_migrations`, `ssc.reservation_events`, `ssc.machine_state.sampled_at`.
