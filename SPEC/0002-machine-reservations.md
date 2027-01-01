# SPEC-0002 · 기계 예약·상태·이어받기

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md), [SPEC-0001](./0001-club-record-db.md)
- Owner: 저장소 책임자

예약 규칙의 원본은 TCAD 모듈의 README다. 이 문서는 규칙을 옮겨 적지 않는다. DB가 그 규칙을 어떤 표와 함수로 지키는지만 적는다.

## 사용자 시나리오·범위·제외 범위

- 부원은 사이트와 PC의 명령 `ssc-tcad`로 TCAD PC의 현황을 본다. 부원의 AI도 PC의 명령을 쓴다. 묶음 하나를 예약하고, 끝 시각을 바꾸고, 취소한다. 쓰지 않는 예약을 이어받는다.
- PC의 프로그램(TCAD 에이전트)은 측정값을 올리고, 예약과 할 일을 받아 간다. 예약을 이어받을 수 있는지는 DB가 판단한다.
- 운영자(`owner` 이상, [SPEC-0001](0001-club-record-db.md))는 예약 받기를 멈추거나 다시 열고, 자원의 한도를 바꾼다. 이유를 적고 예약을 끝내거나, 예약 시간을 넘긴 계산을 끊어 달라고 PC에 요청한다.
- 범위: 역할 `ssc_tcad`와 표 여덟 개(`migrations/0003_machine_reservations.sql`), 함수(`functions/`의 `reservations.sql`, `takeovers.sql`, `machines.sql`, `machine_sync.sql`).
- 제외: PC의 프로그램, 사이트의 화면, 알림 발송.

## 규칙을 지키려고 DB가 정한 것

1. **상태는 시각으로 계산한다.** 저장하는 예약의 상태는 `booked`와 `cancelled` 둘이다. 진행 중은 `starts_at <= now() < ends_at`이고 끝남은 `ends_at <= now()`다. 지난 시각부터 예약하면 지금부터로 저장한다.
2. **묶음은 표의 한 줄이다.** 예약의 자리는 `bundles`의 한 줄과 똑같아야 한다. 메모리는 1 이상, `resources.per_reservation` 이하의 정수다. 아니면 `out_of_range`다.
3. **겹침은 기계마다 본다.** 한 부원의 예약은 같은 기계에서 겹칠 수 없다. 자기가 연 이어받기도 요청한 때부터 예약으로 센다.
4. **열린 이어받기는 시간을 잡아 둔다.** 앞 예약과 새 예약 가운데 하나만 돌게 된다. 그래서 둘이 겹치는 동안은 자원마다 큰 쪽을 세고, 앞 예약이 끝난 뒤는 새 예약의 양을 센다. 앞 예약을 늘릴 때는 이 몫을 세지 않는다.
5. **쓴 기록은 늦게 와도 센다.** 쓰지 않은 시간은 예약의 시작과 `last_used_at` 가운데 늦은 쪽부터 센다. 요청한 뒤에 쓴 기록이 오면 이어받기는 `withdrawn`이 된다. 요청할 때 이미 `in_use`였어야 하는 기록이 뒤늦게 와도 같다. 자기 예약의 자리를 남의 계산 때문에 받지 못하고 기다린 시간도 쓴 것으로 센다. PC가 `waiting`으로 알린다.
6. **PC가 말하기 전에는 예약을 빼앗지 않는다.** 앞사람의 10분은 PC가 이어받기를 안 때부터 센다. PC가 꺼져 있어 10분이 지나도록 몰랐으면, 돌아온 첫 `tcad_sync`에서 `closes_at`을 10분 뒤로 다시 정한다. 앞 예약은 `closes_at`이거나 그 뒤에 잰 표본이 와야 끝난다. 앞 예약이 먼저 끝나거나 취소되면 새 예약을 바로 넣는다. 끝 시각이 되어 저절로 끝났으면 다음 `tcad_sync`가 넣는다.
7. **새 예약을 넣지 못하면 앞 예약이 이어진다.** 그사이 운영자가 한도를 낮췄거나, 새 예약의 끝이 이미 지났을 때다. 이어받기는 `done`이 되고 이유는 `takeover_refused` 기록에 남는다.
8. **예약은 활성이고 PC 계정이 있는 부원만 갖는다.** 부원이 비활성이 되거나 계정을 잃으면 진행 중인 예약은 지금 끝나고, 앞으로의 예약은 취소되고, 그 부원이 연 이어받기는 `withdrawn`이 된다. 부원을 바꾸는 함수가 한다([SPEC-0001](0001-club-record-db.md)).
9. **이름은 본인과 운영자에게만 보인다.** 자리를 쥔 사람의 이름도 같다. 부원 명단에 없는 계정은 운영자에게 계정 이름으로 보인다.
10. **길이는 시작부터 끝까지 센다.** 예약하거나 늘리거나 이어받을 때 본다. 지금부터 하는 예약은 DB의 시각부터 센다. 사이트와 `ssc-tcad`는 DB가 준 시각에 길이를 더해 끝을 보낸다. 그사이 브라우저의 시계가 앞으로 고쳐지면 "지금부터 3일"이 3일을 조금 넘을 수 있어서, 5분까지는 받는다. 줄이거나 끝내는 것은 길이를 보지 않는다. 그래서 이 규칙이 생기기 전에 더 길게 잡은 예약도 줄일 수 있다. 늘릴 수는 없다.

규칙의 숫자는 한 곳에만 있다.

| 숫자 | 있는 곳 |
| --- | --- |
| 자원의 용량과 예약 한 건의 최대 | 표 `resources`. 운영자가 `op_set_resource`로 바꾼다 |
| 묶음과 기본 메모리 | 표 `bundles`. 바꾸는 함수는 없다. 새 migration으로 바꾼다 |
| 시작 전 예약의 수 | 함수 `_waiting` |
| 예약 한 건의 최대 길이 | 함수 `_max_days`. 시계의 차이로 봐주는 5분은 함수 `_too_long` |
| 이어받기까지의 시간 | 함수 `_in_use` |
| 앞사람이 돌아올 시간 | 함수 `_take_over`, `_begin_the_ten_minutes`, `_takeover_refusal` |
| 표본이 끊겼다고 보는 시간(5분) | 함수 `_no_news` |
| 기다린다고 알리기까지의 시간 | 함수 `_note_waiting` |

## 데이터·권한 계약

표의 권한, RLS, 함수 이름의 접두사는 [SPEC-0001](./0001-club-record-db.md)의 계약을 따른다. 역할마다 부를 수 있는 함수의 목록은 `ssc_db/contract.py`에 있다.

| 표 | 담는 것 |
| --- | --- |
| `machines` | 기계의 이름, 예약을 받는지, 받지 않는 이유 |
| `resources` | 기계의 자원마다 용량과 예약 한 건의 최대 |
| `bundles` | 예약할 수 있는 묶음과 그 자원의 양 |
| `reservations` | 예약. `last_used_at`은 한 번도 쓰지 않았으면 비어 있다 |
| `takeovers` | 이어받기. 상태는 `open`, `done`, `withdrawn`이고 예약 하나에 열린 것은 하나다 |
| `stop_requests` | 계산을 끊어 달라는 운영자의 요청. 계정 하나에 끝나지 않은 것은 하나다 |
| `reservation_events` | 누가 무엇을 왜 바꿨는지. 넣기만 한다 |
| `machine_samples` | PC의 측정값. 1분에 한 줄, 30일 동안 둔다. 가장 새 줄이 지금 상태다 |

- `ssc_tcad`는 로그인할 수 없는 역할이다. PostgREST의 로그인 역할(`ssc_rest`)은 `ssc_tcad`와 `ssc_ax`의 멤버가 아니다.
- `0003`은 기계 `pc`와 그 자원, 묶음을 한 번 넣는다.
- 표본의 자리와 `stop_requests`에는 부원 명단에 없는 계정도 올 수 있다. 관리자 계정이 그렇다.

## 함수 계약

- 시각은 UTC로 주고받고 9999년까지만 받는다. 그 밖의 값은 `bad_time`이다.
- 답은 모두 `jsonb` 하나이고 `result`가 들어 있다.
- `web_*`와 `op_*`의 첫 인자는 세션 토큰의 해시(`p_token_hash bytea`)다. 세션이 없거나 만료됐거나 부원이 비활성이면 오류 코드 `42501`이다. 운영자가 아닌 세션이 `op_*`를 불러도 같다.
- `tcad_*`의 첫 인자는 서버 계정(`p_linux_account text`)이다. `tcad_sync`만 다르다. 활성 부원의 계정이 아니면 `no_account`다. 서버 계정이 없는 부원은 사이트에서 예약하거나 이어받을 때 같은 답을 받는다.

### 두 곳이 함께 쓰는 함수

`web_`과 `tcad_`가 같은 내부 함수를 부르고 같은 답을 받는다. 인자는 첫 인자를 뺀 나머지다.

| 함수 | 인자 | `result` |
| --- | --- | --- |
| `*_machines` | `p_from`, `p_to` | `ok`(`now`, `my_waiting`, `my_waiting_max`, `max_days`, `my_reservations`, `machines`), `bad_time`, `no_account` |
| `*_reserve` | `p_id uuid`, `p_machine`, `p_starts_at`, `p_ends_at`, `p_amounts jsonb` | `booked`, `unchanged`, `id_taken`, `not_found`, `no_account`, `closed`(`reason`), `bad_time`, `too_long`(`max_days`), `out_of_range`(`resource`), `too_many`, `overlaps`(`id`), `short`(`resource`, `at`, `missing`) |
| `*_change_end` | `p_id`, `p_ends_at` | `changed`, `unchanged`, `not_found`, `no_account`, `finished`, `bad_time`, `closed`(`reason`), `too_long`(`max_days`), `overlaps`(`id`), `short`(`resource`, `at`, `missing`) |
| `*_cancel` | `p_id` | `cancelled`, `unchanged`, `not_found`, `no_account`, `started`, `finished` |
| `*_take_over` | `p_target uuid`, `p_id uuid`, `p_ends_at`, `p_amounts jsonb` | `asked`(`closes_at`), `already_asked`(`closes_at`), `booked`, `in_use`(`last_used_at`), `mine`, `not_running`, `no_news`, 그리고 `*_reserve`의 다른 결과 |

- 예약의 ID는 부르는 쪽이 만든다. 같은 내용을 다시 보내면 `unchanged`이고, 다른 내용이 쓴 ID면 `id_taken`이다.
- 남의 예약은 `not_found`다. 진행 중인 예약에 지난 시각을 보내면 지금 끝난다. 예약을 받지 않는 기계에서도 줄이거나 취소할 수 있다.
- `out_of_range`의 `resource`는 양이 틀린 자원이다. 자리가 묶음과 다르면 `null`이다.
- `too_long`의 `max_days`는 예약 한 건의 최대 길이(일)다. `*_machines`의 답에도 같은 값이 있어서, 화면은 더 긴 길이를 고르지 못하게 할 수 있다.
- `short`는 처음으로 들어가지 않는 자원, 때, 모자란 양을 준다.
- `*_take_over`는 새 예약이 그대로 들어가면 `booked`이고 앞 예약을 건드리지 않는다. 들어가지 않을 때만 이어받기를 연다. 새 예약의 끝이 `closes_at`보다 늦지 않으면 `bad_time`이다.
- 예약 하나는 `id`, `starts_at`, `ends_at`, `bundle`, `amounts`다. `my_reservations`에는 `machine`이 더 있다. `machines[].reservations`에는 `mine`, `name`, `can_take_over`, `takeover_closes_at`이 더 있다. `can_take_over`는 `*_take_over`가 묻는 것과 같은 함수의 답이다.
- 기계 하나는 `id`, `name`, `open`, `closed_reason`, `resources`(`name`, `capacity`, `per_reservation`), `bundles`(`name`, `amounts`), `state`, `reservations`다.
- `state`는 가장 새 표본이고 없으면 `null`이다. `sampled_at`, `cpu_percent`, `ram_used_gib`, `ram_total_gib`, `seats`가 있다. 자리 하나는 `resource`, `holder`(`me` 또는 `other`), `holder_name`, `linux_account`, `can_stop`, `idle_minutes`다. `can_stop`은 보는 사람이 운영자이고 그 계정에 진행 중인 예약이 없으면 참이다. 화면은 이 값으로만 계산을 끊는 단추를 보인다. `linux_account`는 운영자에게만 오고 다른 부원에게는 `null`이다.

### 운영자의 함수

| 함수 | 인자 | `result` |
| --- | --- | --- |
| `op_cancel` | `p_id`, `p_reason` | `cancelled`, `unchanged`, `finished`, `reason_required`, `not_found`. 진행 중인 예약도 끝낸다 |
| `op_set_open` | `p_machine`, `p_open`, `p_reason` | `updated`, `unchanged`, `reason_required`, `not_found`. 이미 있는 예약은 그대로다 |
| `op_set_resource` | `p_machine`, `p_resource`, `p_capacity`, `p_per_reservation` | `updated`(`over`), `unchanged`, `out_of_range`, `not_found`. `over`는 용량을 넘게 된 예약의 목록이다. DB가 취소하지는 않는다 |
| `op_stop_calculation`, `tcad_stop_calculation` | `p_machine`, `p_account`, `p_reason` | `asked`, `already_asked`, `has_reservation`, `nothing_runs`, `reason_required`, `no_news`, `not_found` |

`tcad_stop_calculation`은 운영자가 아니면 오류 대신 `forbidden`을 준다. PC의 프로그램은 DB의 오류를 모두 "닿지 않음"으로 읽기 때문이다.

### ax-server의 함수

봇은 읽기만 한다. 예약을 만들거나 바꾸는 `ax_` 함수는 없다.

| 함수 | 인자 | `result` |
| --- | --- | --- |
| `ax_reservation_events` | `p_after bigint`, `p_limit int` | `ok`(`events`). ID가 `p_after`보다 큰 것을 1건부터 500건까지 준다. 이메일과 Google ID는 없다 |
| `ax_upcoming_reservations` | `p_minutes int` | `ok`(`now`, `reservations`). 앞으로 1분부터 1,440분 안에 시작하거나 끝나는 예약이다. `id`, `machine`, `slack_user_id`, `starts_at`, `ends_at`을 준다. 이메일과 Google ID는 없다 |

기록의 `action`은 아래와 같다. `actor`는 부른 곳과 사람이다. 예를 들면 `web:7`은 사이트에서 부원 7이 한 일이고, `takeover:3`은 이어받기 3이 정해져서 DB가 한 일이다.

| `action` | 언제 | 기록의 부원 |
| --- | --- | --- |
| `booked`, `end_changed`, `cancelled` | 예약하거나 끝 시각을 바꾸거나 취소했다 | 예약한 부원 |
| `operator_cancelled` | 운영자가 예약을 끝냈다 | 예약한 부원 |
| `takeover_asked` | 이어받기를 눌렀다 | 앞사람 |
| `taken_over` | 앞 예약이 끝나고 새 예약이 시작했다 | 앞사람 |
| `takeover_withdrawn` | 앞사람이 다시 썼거나, 누른 부원이 비활성이 되거나 계정을 잃었다 | 누른 부원 |
| `takeover_refused` | 새 예약을 넣지 못했다 | 누른 부원 |
| `waiting_for_calculation` | 예약이 시작했는데 남의 계산을 오래 기다린다. 예약마다 한 번이다 | 기다리는 부원 |
| `calculation_stop_asked` | 운영자가 계산을 끊어 달라고 했다 | 계정의 부원. 명단에 없으면 비어 있다 |
| `machine_open_changed`, `resource_changed` | 운영자가 기계나 한도를 바꿨다 | 운영자 |

### PC의 함수

`tcad_sync(p_machine text, p_sample jsonb)`는 표본을 저장하고, 마지막으로 쓴 때를 예약에 옮기고, 열린 이어받기를 정하고, 할 일을 준다.

- `p_sample`에 꼭 있어야 하는 것: `taken_at`, `cpu_percent`, `ram_used_gib`, `ram_total_gib`, `disk_free_gib`, `accounts`, `seats`. 자리 하나는 `resource`, `linux_account`, `last_used_at`이다.
- 없어도 되는 것: `stopped`(끊기를 마친 요청의 ID)와 `waiting`(자리를 받지 못한 예약). `waiting` 하나는 `reservation_id`, 막고 있는 `linux_account`, 기다리기 시작한 때 `since`다.
- 시각에는 시간대가 있어야 하고 지금보다 5분 넘게 앞설 수 없다. 틀린 표본은 오류 코드 `22023`이고 아무것도 저장하지 않는다. `taken_at`이 5분 안에서 앞서면 지금으로 본다.
- 답은 `not_found`(기계가 없음)이거나 `ok`다. `ok`에는 아래가 있다.

| 항목 | 내용 |
| --- | --- |
| `now` | DB의 시각 |
| `reservations` | 진행 중이거나 24시간 안에 시작할 예약. `linux_account`가 더 있다 |
| `capacity` | 자원마다의 용량 |
| `takeovers` | 열린 이어받기. `id`, `reservation_id`, 앞사람의 `linux_account`, `requested_at`, `closes_at` |
| `stop_requests` | 끝나지 않은 요청. `id`, `linux_account`, `reason`, `requested_at`. 그 계정의 예약이 시작하면 요청은 끝난다 |

## 정상 흐름·장애·충돌·복구

- 예약을 바꾸는 함수는 모두 `machines`의 행을 먼저 잠그고 `members`를 나중에 잠근다. 그래서 동시에 온 요청이 같은 자리를 받지 못하고, 서로를 기다리다 멈추지 않는다.
- 답을 받지 못한 요청은 같은 ID로 다시 보낸다. 예약은 하나만 생긴다. 같은 표본을 두 번 보내도 바뀌는 것이 없다.
- PC가 5분 넘게 소식이 없으면 이어받기와 계산 끊기는 `no_news`다. 예약은 계속 된다. 열린 이어받기는 PC가 돌아올 때까지 기다린다.
- `0002`까지만 적용한 때의 덤프도 복구 대조를 통과한다. 그 덤프에는 `ssc_tcad`의 권한이 없는 것이 맞다.

## 수락 기준

증거는 `tests/`의 테스트 이름이다. 일회용 PostgreSQL 16과 PostgREST에서 돈다. 운영 DB에서 확인한 것은 아니다.

| ID | Given / When | Then | 검증 증거 |
| --- | --- | --- | --- |
| 01 | 부원 여덟 명의 무작위 요청 1,500건. 시간이 흐르고 쓰는 사람이 바뀐다 | 모든 답이 느린 기준 구현과 같다. 요청마다 표의 행이 아래의 일곱 가지를 지킨다 | `test_1500_requests_get_the_answers_of_the_rules` |
| 02 | 3시간 넘게 쓰지 않은 예약을 이어받는다. 한 번도 쓰지 않은 예약도 같다 | `asked`. PC가 알고 10분 뒤의 표본에서 앞 예약이 끝나고 새 예약이 시작한다. PC의 시계가 앞서도 10분은 줄지 않는다 | `test_defect_1_an_idle_holder_kept_the_pc_for_three_weeks`, `test_defect_2_a_holder_who_never_came_could_not_be_replaced`, `test_the_one_before_is_told_and_has_ten_minutes`, `test_the_ten_minutes_begin_when_the_pc_hears_of_it`, `test_a_pc_whose_clock_is_ahead_ends_nothing_early` |
| 03 | 그 10분 안에 앞사람이 다시 쓴다. 또는 늘리기만 한다 | 쓰면 `withdrawn`이고 앞 예약이 이어진다. 늘리기만 하면 이어받기가 그대로 간다 | `test_who_uses_tcad_again_keeps_the_reservation`, `test_extending_is_no_use` |
| 04 | 이어받기가 열린 동안 다른 부원이 그 시간을 예약한다 | `short`. 앞 예약과 새 예약이 모두 쓰지 않는 양은 예약된다 | `test_nobody_else_gets_the_time_while_it_is_open`, `test_what_neither_of_the_two_needs_stays_free` |
| 05 | 화면이 보여 준 예약마다 이어받기를 누른다 | `can_take_over`가 참인 것만 `asked`다 | `test_defect_4_the_page_offered_what_the_action_refused`, `test_a_closed_machine_takes_no_questions`, `test_the_page_offers_nothing_to_who_has_a_reservation_now` |
| 06 | 예약이 있는 부원이 비활성이 되거나 계정을 잃는다. 예약이나 연장과 비활성이 같은 순간에 온다 | 남는 예약이 없다 | `test_defect_3_a_deactivated_member_kept_the_reservations`, `test_a_member_deactivated_at_the_same_moment_keeps_no_reservation`, `test_an_extension_that_waited_for_the_deactivation_gets_nothing`, `test_who_loses_the_account_leaves_the_place_too` |
| 07 | 24명이 같은 순간에 PC 전체를 예약한다. 다섯 번 되풀이한다 | 한 명만 `booked`이고 23명은 `short`다. 잠금을 뺀 복사본에서는 여럿이 `booked`다 | `test_one_of_24_who_reserve_at_once_gets_the_pc`, `test_without_the_lock_more_than_one_gets_the_pc` |
| 08 | 묶음이 아닌 자리, 한도를 넘는 메모리, 말이 안 되는 시각, 겹치는 예약, 세 번째 시작 전 예약 | `out_of_range`, `bad_time`, `overlaps`, `too_many` | `test_only_a_bundle_can_be_reserved`, `test_times_that_make_no_sense`, `test_the_reservations_of_one_member_never_overlap`, `test_two_reservations_may_wait_and_the_running_one_does_not_count` |
| 09 | 다른 부원과 운영자가 화면을 본다 | 이름과 계정은 본인과 운영자에게만 온다 | `test_names_are_for_the_member_and_for_owners`, `test_who_holds_a_seat_is_for_the_holder_and_for_owners` |
| 10 | 운영자가 계산 끊기를 요청하고 PC가 답한다. 부원이 요청한다 | `asked`, 다음 `tcad_sync`에 요청이 온다. PC가 `stopped`로 답하거나 그 계정이 다시 예약하면 사라진다. 부원은 거절된다 | `test_an_owner_asks_and_the_pc_answers`, `test_a_new_reservation_ends_the_request`, `test_only_an_owner_may` |
| 11 | 자리를 받지 못한 예약이 1시간을 넘긴다 | 기록 `waiting_for_calculation`이 예약마다 한 번 남는다. 기다린 예약은 이어받을 수 없다 | `test_an_hour_of_waiting_for_a_calculation_is_told_once`, `test_waiting_is_told_of_reservations_that_run`, `test_who_waits_for_a_calculation_does_not_lose_the_reservation` |
| 12 | 틀린 표본과 같은 표본 두 번 | `22023`이고 저장하지 않는다. 두 번째는 바꾸는 것이 없다 | `test_a_malformed_sample_is_refused`, `test_the_same_sample_twice_changes_nothing` |
| 13 | 예약 250건이 있는 DB에서 함수를 50번씩 부른다 | DB 안의 실행 시간 p95가 `tcad_reserve`와 `tcad_take_over`는 20 ms 이하, `tcad_sync`는 50 ms 이하다 | `test_p95_with_250_reservations_is_under_20_ms`, `test_p95_with_250_reservations_is_under_50_ms` |
| 14 | 역할이 자기 것이 아닌 함수를 부르거나 표를 읽는다. 설치한 PostgREST에 `ssc_tcad`의 토큰을 보낸다 | 모두 403이다 | `tests/test_contract.py`, `deploy/verify.py` |
| 15 | `0002`까지만 적용한 DB의 덤프를 `restore.sh`로 복구한다. 이어서 실행기를 다시 돌린다 | 부원이 남고 새 표와 함수가 생긴다. 다시 돌린 뒤의 덤프는 똑같다. 함수 파일의 한 줄을 고치고 돌리면 덤프에서 그 줄만 다르다 | `deploy/test.sh` |
| 16 | 곧 시작하는 예약, 곧 끝나는 예약, 먼 예약, 취소한 예약이 있을 때 앞으로의 예약을 묻는다 | 시작이나 끝이 그 시간 안에 있는 것만 시작 순으로 나온다. 분이 1부터 1,440이 아니면 `22023`이다 | `test_what_begins_or_ends_soon` |
| 17 | 3일을 넘게 예약하거나, 늘리거나, 이어받는다. 브라우저의 시계가 4분 앞선다. 규칙보다 긴 옛 예약을 줄인다 | 넘으면 `too_long`과 `max_days` 3이다. 꼭 3일, 4분 앞선 시계의 "지금부터 3일", 끝나는 시각에 이어서 하는 예약은 된다. 줄이기와 끝내기는 언제나 된다 | `test_a_reservation_lasts_three_days_at_most`, `test_an_extension_counts_from_the_start`, `test_three_days_by_a_clock_that_is_ahead`, `test_a_longer_one_from_before_the_rule_can_only_get_shorter`, `test_a_takeover_lasts_three_days_at_most` |

01이 언제나 확인하는 일곱 가지.

- 겹치는 예약의 합이 용량을 넘지 않는다.
- 3시간 안에 쓴 예약은 남의 요청으로 끝나지 않는다.
- 3시간 넘게 쓰지 않은 예약은 PC가 이어받기를 알고 10분 뒤의 `tcad_sync`에서 끝난다. 그사이에 쓰면 끝나지 않는다.
- 이어받기가 `done`이면 요청한 부원의 예약이 시작했거나, 넣지 못한 이유가 기록에 있다.
- 이어받기가 열린 동안 다른 부원의 예약과 연장은 잡아 둔 시간에 들어가지 못한다.
- 한 부원의 예약은 한 번에 하나만 진행된다.
- 예약 한 건은 시작부터 끝까지 3일 5분을 넘지 않는다.

## rollout·rollback·관측

- rollout: [SPEC-0001](./0001-club-record-db.md)의 순서를 따른다. 적용 전에 백업을 뜬다.
- rollback: 새 migration과 함수 파일로 고친다. 급하면 적용 전의 덤프로 복구한다.
- 관측: `ssc.reservation_events`, `ssc.machine_samples`의 가장 새 `sampled_at`.
