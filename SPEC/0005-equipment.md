# SPEC-0005 · FPGA 보드 예약

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md), [SPEC-0001](./0001-club-record-db.md)
- Owner: 저장소 책임자

## 사용자 시나리오·범위·제외 범위

- 부원이 사이트에서 FPGA 보드를 하루 단위로 예약한다. 사물함에서 꺼내면 받았다고 누르고, 되돌려 놓으면 돌려주었다고 누른다. 승인은 없다. 규칙은 DB가 판단한다.
- owner 이상은 보드의 상태를 고치고, 한 대 넘게 배정하고, 예약을 취소하거나 대신 돌려받는다. admin 이상은 사물함의 위치와 번호를 넣는다. ax-server는 일어난 일을 읽어 Slack으로 알린다.
- 범위: 표 네 개와 처음 넣는 보드 열 대(`migrations/0008_equipment.sql`), 함수 열한 개(`functions/equipment.sql`).
- 제외: 사이트의 화면, 알림 발송, 사물함을 여는 사람을 기록하는 장치.

기계의 예약([SPEC-0002](./0002-machine-reservations.md))과는 표와 함수를 나눈다. 기계는 자리와 메모리를 분 단위로 나누고, 보드는 한 대를 며칠 동안 통째로 빌려준다.

## 규칙

1. **활성 부원이면 누구나 예약한다.** PC 계정은 필요 없다.
2. **한 번에 7일까지, 오늘부터 28일 안에 시작한다.** 받는 날과 끝나는 날을 모두 센다. 월요일에 받으면 일요일까지다. 한 보드의 두 예약은 같은 날을 나누지 않는다.
3. **한 사람이 한 대다.** 기다리는 예약과 가지고 있는 보드를 함께 센다. owner 이상이 이유를 적으면 한 대 넘게 배정한다. 배정은 한 번에 182일까지 할 수 있다. 28일, 겹침, 보드의 상태, 늦은 부원은 똑같이 본다.
4. **받는 기한은 시작한 날의 다음 날까지다.** 지나면 예약이 풀리고 `no_show`가 된다. 예약의 마지막 날보다 늦어지지는 않는다.
5. **앞사람이 늦으면 다음 사람은 기다린다.** 받는 기한은 앞사람이 돌려준 날의 다음 날까지로 늘어난다. 예약의 마지막 날까지 돌아오지 않으면 `cancelled`가 되고 이유가 남는다. 이때는 `no_show`가 아니다.
6. **늦은 부원은 새로 예약하거나, 늘리거나, 다른 보드를 받을 수 없다.** 받는 기한은 그동안에도 지나간다. 그 보드도 돌아올 때까지 아무도 새로 예약할 수 없다.
7. **늘리기는 끝나기 하루 전부터 끝나는 날까지, 지금의 끝에서 7일까지다.** 그 사이에 다른 예약이 있으면 안 된다. 횟수는 세지 않는다.
8. **보드가 고장, 분실, 회수가 되면 기다리는 예약이 모두 취소된다.** 부원이 쓸 수 없다고 돌려주면 보드가 `broken`이 되고, 부원이 적은 글이 보드의 메모가 된다. 누가 가지고 있는 보드의 상태는 바꾸지 않는다.
9. **부원이 비활성이 되면 기다리는 예약이 취소된다.** 가지고 있는 보드의 예약은 남고 `inactive_holder`가 남는다. PC 계정만 잃으면 아무것도 바뀌지 않는다.
10. **사물함의 위치와 번호는 본인에게만, 받을 수 있는 날부터 돌려줄 때까지 보인다.** 받을 수 있는지는 "받았음"을 누를 때와 같은 함수가 정한다. 그래서 앞사람이 보드를 가지고 있으면 보이지 않는다. 운영자의 함수, 기록, ax-server의 함수에는 나오지 않는다. 번호가 비어 있는 동안 보드는 `unavailable`이다.
11. **날은 한국의 날이다.** `_today()` 하나가 정한다. 시험은 이 함수를 바꿔 날을 옮긴다.

규칙의 숫자는 한 곳에만 있다.

| 숫자 | 있는 곳 |
| --- | --- |
| 28일 안에 시작, 한 번에 7일, 배정은 182일 | 함수 `_equipment_reserve` |
| 늘리는 7일, 끝나기 하루 전 | 함수 `web_equipment_extend` |
| 받는 기한 | 함수 `_equipment_pickup_until` |
| 하루 알림을 만드는 09:00 | 함수 `ax_equipment_events` |

## 데이터·권한 계약

표의 권한, RLS, 함수 이름의 접두사는 [SPEC-0001](./0001-club-record-db.md)의 계약을 따른다.

| 표 | 담는 것 |
| --- | --- |
| `equipment_lockers` | 사물함의 위치와 번호. 값이 있는 곳은 이 표 하나다. `0008`은 빈 줄 `main`만 넣는다 |
| `equipment_items` | 보드. 처음에 열 대를 넣었고 지금은 열한 대다. 모델, 케이스의 이름, 자산 번호, 케이블, 상태(`available`, `broken`, `lost`, `retired`), 메모 |
| `equipment_reservations` | 예약. 상태는 `reserved`, `picked_up`, `returned`, `cancelled`, `no_show`, `lost`다. 늘려도 같은 줄이 이어진다. 한 대를 가진 예약은 하나다 |
| `equipment_events` | 일어난 일. 넣기만 한다. `on_date`는 하루 알림에만 있다 |

- `equipment_lockers`의 위치와 번호에는 `check`를 두지 않는다. PostgreSQL은 `check`를 어긴 줄의 값을 로그에 적는다.
- `equipment_events`의 `member_id`와 `actor_id`는 `members`를 참조하지 않는다. 참조가 있으면 기록을 넣을 때 보드 뒤에 부원을 잠근다. 잠그는 순서가 뒤집힌다.

## 함수 계약

답은 모두 `result`가 든 `jsonb` 하나다. `web_`과 `op_`의 첫 인자는 세션 토큰의 해시(`p_token_hash bytea`)다. 세션이 없거나 단계가 모자라면 오류 코드 `42501`이다. 아래의 인자는 첫 인자를 뺀 나머지다.

| 함수 | 부르는 사람 | 인자 | `result` |
| --- | --- | --- | --- |
| `web_equipment` | 부원 | `p_from date`, `p_to date` | `ok`(`today`, `refusal`, `my_reservations`, `items`) |
| `web_equipment_reserve` | 부원 | `p_id uuid`, `p_item`, `p_starts_on date`, `p_ends_on date` | `booked`, `unchanged`, `id_conflict`, `not_found`, `out_of_range`, `has_overdue`, `limit_reached`, `unavailable`, `item_overdue`, `overlap` |
| `web_equipment_cancel` | 본인 | `p_id` | `cancelled`, `unchanged`, `already_picked_up`, `not_found` |
| `web_equipment_pickup` | 본인 | `p_id` | `picked_up`, `unchanged`, `too_early`, `expired`, `previous_not_returned`, `has_overdue`, `not_found` |
| `web_equipment_return` | 본인 | `p_id`, `p_has_cable boolean`, `p_usable boolean`, `p_note` | `returned`, `unchanged`, `not_picked_up`, `note_required`, `not_found` |
| `web_equipment_extend` | 본인 | `p_id`, `p_ends_on date` | `extended`, `unchanged`, `not_picked_up`, `too_early`, `has_overdue`, `overlap`, `out_of_range`, `not_found` |
| `op_equipment_update_item` | owner 이상 | `p_item`, `p_condition`, `p_has_cable`, `p_note`, `p_asset_code`, `p_updated_at` | `updated`, `unchanged`, `changed`, `has_active_loan`, `not_found` |
| `op_equipment_reserve` | owner 이상 | `p_id uuid`, `p_member_id`, `p_item`, `p_starts_on`, `p_ends_on`, `p_reason` | `web_equipment_reserve`의 결과에서 `limit_reached`를 빼고 `reason_required`를 더한 것 |
| `op_equipment_resolve` | owner 이상 | `p_id`, `p_action`, `p_has_cable`, `p_reason` | `resolved`, `unchanged`, `not_allowed`, `reason_required`, `not_found` |
| `op_equipment_set_locker` | admin 이상 | `p_locker`, `p_location`, `p_passcode` | `updated`, `not_found`, `bad_request` |
| `ax_equipment_events` | ax-server | `p_after bigint`, `p_limit int` | `ok`(`events`) |

- **`web_equipment`.** 보드 하나는 `id`, `model`, `case_label`, `has_cable`, `condition`, `refusal`, `note`, `asset_code`, `updated_at`, `reservations`다. `note`, `asset_code`, `updated_at`은 owner 이상에게만 온다. `reservations`는 기간 안에서 보드를 쓰는 예약이다. 돌려주지 않은 보드의 예약은 오늘까지 쓰는 것으로 본다. 예약 하나는 `starts_on`, `ends_on`, `mine`, `id`, `status`, `name`이다. 남의 예약이면 뒤의 셋이 `null`이고, owner 이상에게는 모두 온다. 기간이 비었거나 거꾸로면 `22023`이다.
- **`refusal`.** 두 곳에 있다. 답의 맨 위에 있는 것은 이 부원이 지금 어느 보드도 예약할 수 없는 이유다(`has_overdue`, `limit_reached`). 보드 안에 있는 것은 그 보드를 지금 아무도 예약할 수 없는 이유다(`unavailable`, `item_overdue`). 예약할 때와 같은 함수의 답이고, 막는 것이 없으면 `null`이다.
- **`my_reservations`.** 끝나지 않은 내 예약이다. `id`, `item_id`, `starts_on`, `ends_on`, `status`, `pickup_until`, `pickup_refusal`, `locker`다. `pickup_until`은 받는 기한이다. `pickup_refusal`은 지금 받을 수 없는 이유이고 `too_early`, `previous_not_returned`, `has_overdue` 가운데 하나다. `locker`는 `location`과 `passcode`이거나 `null`이다.
- **`web_equipment_reserve`.** ID는 브라우저가 만든다. 비면 `22023`이다. 같은 내용을 다시 보내면 `unchanged`다. 다른 내용이거나 이미 끝난 예약의 ID면 `id_conflict`다.
- **`web_equipment_cancel`, `web_equipment_pickup`.** 이미 취소되거나 풀린 예약은 앞의 것이 `unchanged`, 뒤의 것이 `expired`다. 돌려준 뒤에 온 "받았음"은 `unchanged`다.
- **`web_equipment_return`.** 두 물음의 답이 비면 `22023`이다. 쓸 수 없는데 글이 비면 `note_required`다.
- **`op_equipment_update_item`.** 네 값을 모두 보낸다. 빈 메모와 빈 자산 번호는 그 칸을 비운다. `p_updated_at`은 화면을 그릴 때 받은 그 보드의 `updated_at`이다. 그 뒤에 보드가 바뀌었으면 `changed`이고, 사이트는 화면을 새로 그린다. 그래서 오래 열어 둔 화면이 부원의 고장 신고를 지우지 않는다. 모르는 상태나 빈 값은 `22023`이다. `has_active_loan`이면 아무것도 바뀌지 않는다.
- **`op_equipment_resolve`.** `p_action`은 `cancel`, `return`, `lost`다. `cancel`은 기다리는 예약에, 나머지 둘은 가지고 있는 보드에만 된다. `lost`는 보드도 `lost`로 바꾼다. `return`은 `p_has_cable`이 있어야 하고, 보드는 쓸 수 있는 것으로 본다. 모르는 동작은 `22023`이다.
- **`op_equipment_set_locker`.** 두 값은 앞뒤 빈칸을 뺀 200자까지다. 빈 값은 `bad_request`다. 기록에는 바꾼 사람과 시각만 남는다. 사이트는 NUL 문자(`U+0000`)가 든 값을 보내지 않는다. 그런 요청은 함수에 닿기 전에 `400`이 되고 PostgreSQL이 요청의 글을 로그에 적는다.
- **`ax_equipment_events`.** 받지 않은 예약을 모두 닫고, 한국 시각 09:00부터 그날의 하루 알림을 만들고, ID가 `p_after`보다 큰 일을 1건부터 500건까지 준다. 한 건은 `id`, `at`, `event`, `on_date`, `model`, `case_label`, `reservation_id`, `starts_on`, `ends_on`, `slack_user_id`, `display_name`, `detail`이다. 사람은 그 일의 부원이다. 이메일과 Google ID는 없다. 지나간 날의 하루 알림은 만들지 않는다.

`event`는 아래와 같다.

| `event` | 언제 | `detail` |
| --- | --- | --- |
| `booked`, `picked_up`, `returned`, `extended` | 예약하고, 받고, 돌려주고, 늘렸다 | `extended`에만 `old_ends_on`, `new_ends_on` |
| `cancelled` | 본인이 취소했거나 비활성이 되었다 | 비활성이면 `cause`가 `member_inactive` |
| `no_show` | 받지 않아 예약이 풀렸다 | |
| `cancelled_by_club` | 본인의 뜻이 아닌데 예약이 없어졌다 | `cause`는 `broken`, `lost`, `retired`, `previous_not_returned`, `operator`. `operator`면 `reason`도 있다 |
| `cable_missing` | 있던 케이블이 돌아오지 않았다 | |
| `returned_unusable` | 쓸 수 없는 상태로 돌아왔다 | `note` |
| `marked_lost` | 분실로 정했다 | `reason` |
| `inactive_holder` | 비활성이 된 부원이 보드를 가지고 있다 | |
| `item_updated`, `locker_updated` | 보드를 고쳤다. 사물함을 고쳤다 | `item_updated`에만 `condition`, `has_cable` |
| `due_tomorrow` | 내일이 돌려주는 날이다. 하루 알림 | |
| `overdue` | 돌려주는 날이 지났다. 하루 알림 | |
| `previous_overdue` | 앞사람이 돌려주지 않아 오늘 받을 수 없다. 하루 알림 | |

## 정상 흐름·장애·충돌·복구

- 쓰는 함수는 모두 `_equipment_lock`으로 시작한다. 부원을 먼저 잠그고, 보드를 ID 순서로 잠근다. 그 부원이 기다리거나 가지고 있는 보드도 함께 잠근다. 그래서 한 보드의 날이 겹치지 않고, 한 사람이 두 대를 잡지 못하고, 서로를 기다리다 멈추지 않는다.
- 부원을 바꾸는 함수는 `machines`, 부원, 보드 순서로 잠근다. 명단의 부원을 모두 쓴 뒤에 보드를 잠근다.
- 잠근 다음에는 `_equipment_settle`이 기한이 지난 예약을 닫는다. ax-server가 멈춰 있어도 보드는 풀린다. 화면은 아직 닫지 않은 지난 예약을 보여 주지 않는다.
- 일어난 일은 보드를 잠근 동안에만 적는다. `ax_equipment_events`는 모든 보드를 잠그므로, 더 작은 ID의 일이 나중에 나타나지 않는다.
- 답을 받지 못한 요청은 그대로 다시 보낸다. 예약, 받기, 돌려주기, 늘리기, 취소는 두 번째에 `unchanged`이고 바뀌는 것이 없다.
- 한 번 본 사람은 돌려준 뒤에도 번호를 안다. DB가 막지 못한다. 분실이 생기면 admin 이상이 사물함의 번호를 바꾸고 새 값을 넣는다.

## 수락 기준

증거는 `tests/test_equipment.py`다. 번호가 테스트 옆에 있다. 2026-12-29에 일회용 PostgreSQL 16과 PostgREST에서 통과했다. 운영 DB에서 확인한 것은 아니다.

| ID | Given / When | Then |
| --- | --- | --- |
| 01 | PC 계정이 없는 부원이 예약한다. 같은 요청을 다시 보내고, 한 칸씩 바꿔 같은 ID로 보낸다 | 바로 `booked`이고 다시 보내면 `unchanged`다. 바꾸면 `id_conflict`다 |
| 02 | 하루, 7일, 8일 예약과 28일, 29일 뒤에 시작하는 예약, 빈 날짜, 거꾸로 된 날짜 | 하루, 7일, 28일 뒤는 되고 나머지는 `out_of_range`다 |
| 03 | 예약이 있거나 보드를 가진 부원이 다른 보드를 예약한다 | `limit_reached`. 취소하거나 돌려주면 된다 |
| 04 | 한 보드에 첫날이나 마지막 날이 겹치는 예약 | `overlap`. 바로 앞날과 뒷날은 된다 |
| 05 | 없는 보드, 고장, 분실, 회수, 번호가 빈 사물함의 보드 | `not_found`, `unavailable` |
| 06 | 남이 취소한다. 본인이 두 번 취소한다. 받은 뒤에 취소한다 | `not_found`, `cancelled`, `unchanged`, `already_picked_up` |
| 07 | 비활성 부원과 세션이 없는 사람이 `web_` 함수를 부른다 | 모두 403, code `42501` |
| 08 | 부원과 owner가 화면을 본다 | 부원에게 남의 예약은 날만 보인다. owner에게는 이름, 메모, 자산 번호도 보인다 |
| 09 | 받는 날 전, 받는 날, 그다음 날, 이틀 뒤에 받는다. 하루 예약도 한다 | `too_early`, `picked_up`, `picked_up`, `expired`. 하루 예약은 그날만 된다. 시계는 한국의 시각이다 |
| 10 | 받지 않은 예약의 기한이 지난다. ax-server는 부르지 않는다 | 다른 부원이 그 보드를 예약한다. 앞 예약은 `no_show`다 |
| 11 | 앞사람이 늦게 돌려준다 | 다음 사람의 예약이 살아 있고 돌려준 날의 다음 날까지 받는다. 자기 예약의 마지막 날을 넘지는 않는다 |
| 12 | 다음 사람의 마지막 날까지 돌아오지 않는다 | `cancelled`이고 `previous_not_returned`가 남는다. `no_show`는 없다 |
| 13 | 늦은 부원이 예약하고, 늘리고, 배정받은 다른 보드를 받는다. 다른 부원이 늦은 보드를 예약한다 | `has_overdue`, `item_overdue`. 늦은 동안 배정받은 보드의 사물함도 보이지 않는다. 돌려주면 모두 된다 |
| 14 | 일찍 돌려준다. 두 번 돌려준다. 받지 않은 것을 돌려준다. 물음에 답하지 않는다 | 그날부터 비고, `unchanged`, `not_picked_up`, `22023`이다 |
| 15 | 케이블 없이 돌려준다. 그 보드를 다시 케이블 없이 돌려준다 | `cable_missing`은 처음 한 번이다 |
| 16 | 쓸 수 없다고 돌려준다 | 글이 없으면 `note_required`. 있으면 보드가 `broken`이 되고 기다리던 예약이 모두 취소된다 |
| 17 | 끝나기 이틀 전, 하루 전, 끝나는 날에 늘린다. 하루에 두 번 늘린다 | `too_early` 뒤로는 된다. 7일은 되고 8일은 `out_of_range`다. 같은 줄이 이어진다 |
| 18 | 다음 예약이 있는 날로, 받지 않은 채, 늦은 뒤에 늘린다 | `overlap`, `not_picked_up`, `has_overdue` |
| 19 | 여섯 부원이 열흘 동안 날마다 화면을 본다. 그사이에 받고, 늘리고, 돌려주고, 취소한다 | 사물함의 값은 본인이 받을 수 있는 날부터 돌려줄 때까지만 온다. 앞사람이 가지고 있으면 오지 않는다 |
| 20 | owner가 이유를 적어 두 번째, 세 번째 보드와 182일짜리를 배정한다 | `booked`. 이유가 없으면 `reason_required`다. 겹침, 상태, 183일, 28일, 늦은 부원은 막힌다 |
| 21 | owner가 보드를 고장, 분실, 회수로 바꾼다. 누가 가지고 있을 때도 바꾼다 | 기다리던 예약이 취소되고 이유가 남는다. 가지고 있으면 `has_active_loan`이고 다른 칸은 고칠 수 있다 |
| 22 | owner가 취소, 대신 돌려받기, 분실을 한다. 맞지 않는 상태에도 한다 | `resolved`, 다시 하면 `unchanged`, 맞지 않으면 `not_allowed`다 |
| 23 | admin이 사물함의 값을 바꾼다. 빈 값과 너무 긴 값도 넣는다 | 본인의 화면이 바로 바뀐다. 틀린 값은 `bad_request`이고 그대로다. 기록에 값이 없다 |
| 24 | 네 단계와 세션이 없는 사람이 `op_` 함수 네 개를 부른다 | owner부터 된다. 사물함은 admin부터다. 나머지는 `42501`이다 |
| 25 | 하루에 다섯 번, 09:00 앞뒤로 `ax_equipment_events`를 부른다 | 하루 알림은 09:00부터 한 번이다. 다음 날에는 다시 온다. 지나간 날의 것은 오지 않는다 |
| 26 | 기한이 지난 예약이 있는 채로 `ax_equipment_events`를 부른다 | 모두 닫히고 같은 답에 나온다 |
| 27 | 일어난 일을 나누어 읽는다. 느린 쓰기가 끝나지 않았을 때 읽는다 | 빠지는 것이 없다. 이메일이 없다 |
| 28 | 예약과 보드가 있는 부원이 비활성이 된다. 명단으로 여럿이, 예약과 같은 순간에도 된다 | 기다리는 예약이 남지 않는다. 가진 보드는 남고 `inactive_holder`가 한 번 남는다 |
| 29 | 표시한 값을 사물함에 넣고 함수 열한 개를 모두 부른다. 거절되는 값도 보낸다 | 그 값은 본인의 화면에만 있다. 다른 답, `equipment_lockers`가 아닌 표, PostgreSQL의 로그에는 0건이다 |
| 30 | 스무 명이 한 보드의 겹치는 날을 동시에 예약한다. 한 명이 스무 번 동시에 예약한다. 다섯 번 되풀이한다 | 하나만 `booked`이고 나머지는 `overlap`이나 `limit_reached`다. 잠금을 뺀 복사본에서는 둘 다 `booked`다 |
| 31 | 부원의 행을 다른 연결이 잠근 동안 쓰는 함수를 부른다 | 부원을 기다리는 동안 보드를 잠그지 않는다. 남의 지난 예약을 닫을 때는 그 부원을 기다리지 않는다 |
| 32 | 예약 1,000건(끝나지 않은 것 285건)과 일 1,000건이 있는 DB에서 50번씩 부른다 | DB 안의 실행 시간 p95가 `web_equipment`, `web_equipment_reserve`, `ax_equipment_events` 모두 20 ms 이하다 |

권한은 `tests/test_contract.py`가 본다. `0007`까지 적용한 DB에 새 표가 한 번 생기는 것은 `tests/test_migrate.py`의 `test_a_database_of_0007_gets_the_ten_boards_once`가 본다. nginx를 지나는 호출과 백업, 복구는 `deploy/test.sh`가 본다.

## rollout·rollback·관측

- rollout: [SPEC-0001](./0001-club-record-db.md)의 순서를 따른다. 적용 전에 백업을 뜬다. admin이 사물함의 값을 넣을 때까지 보드는 모두 `unavailable`이다.
- rollback: 새 migration과 함수 파일로 고친다. 급하면 적용 전의 덤프로 복구한다.
- 관측: `ssc.equipment_events`. 백업의 덤프에는 사물함의 값이 들어 있다.
