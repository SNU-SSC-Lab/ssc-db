# SPEC-0003 · 요청 기록과 부원별 하루 한도

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md), [SPEC-0001](./0001-club-record-db.md)
- Owner: 저장소 책임자

## 사용자 시나리오·범위·제외 범위

- AX 서버(Slack 질문 봇과 부원 AI 세션 MCP 서버)는 도구를 실행하기 전에 `ax_begin_request`를 불러 부원 활성 여부·권한·하루 한도를 검사하고 요청을 기록한 뒤, 실행이 끝나면 `ax_finish_request`로 결과를 남긴다.
- 범위: migration `0004_requests_and_limits.sql`, 표 세 개(`request_limits`, `tools`, `requests`), 함수 두 개(`ax_begin_request`, `ax_finish_request`).
- 제외: MCP 서버·Slack 봇 구현, 별도 정리 타이머, `op_*` 한도 관리 함수(필요 시 후속 migration으로 추가).

## 규칙

1. **한도는 묶음 단위다.** `request_limits`가 묶음별 하루 한도를 갖고, `tools`가 각 도구를 묶음에 연결한다.
   - `mcp` 묶음(하루 100회): `machine_status`, `my_reservations`, `reserve`, `cancel_reservation`, `notion_search`, `github_repo`, `slack_search` 일곱 도구가 부원 한 명의 하루 100회를 함께 쓴다.
   - `ask` 묶음(하루 10회): `ask_bot`이 따로 하루 10회를 쓴다.
   - 별도 `enabled` 열은 두지 않는다. 묶음을 끄려면 `daily_limit`을 `0`으로 둔다.
2. **하루의 경계는 한국 시각(`Asia/Seoul`) 자정**이다. 쓴 횟수는 별도 카운터 표를 두지 않고 `ssc.requests`의 당일 행을 센다.
3. **활성 여부는 매 요청마다 DB에서 직접 본다.** 캐시를 쓰지 않는다.
4. **동시 요청 직렬화:** `ax_begin_request`는 해당 부원의 `ssc.members` 행을 `FOR UPDATE`로 먼저 잠근 뒤 집계하고 삽입한다. 99회를 쓴 부원이 동시에 20건을 보내도 1건만 `ok`이고 19건은 `rate_limited`다.
5. **멱등성 (`repeat`):** 같은 `p_id`가 같은 `(member_id, channel, tool)`로 다시 오면 **`outcome`이 `running`일 때도 `repeat`를 돌려준다.** 부르는 쪽은 `repeat`이면 언제나 도구를 다시 실행하지 않는다. 답을 받기 전에 죽은 요청을 다시 시도하려면 새 UUID `p_id`로 보낸다. 다른 부원·채널·도구가 이미 쓴 `p_id`에는 `id_taken`을 돌려준다.
6. **90일 보관:** 별도 정리 함수·타이머를 두지 않고 `ax_begin_request`가 호출될 때마다 90일이 지난 `requests` 행을 한 번에 최대 100건씩(`FOR UPDATE SKIP LOCKED`) 지운다.
7. **프라이버시:** `ssc.requests`에는 질문 내용이나 인자 원문을 저장하지 않는다.

## 데이터·권한 계약

- 세 표(`request_limits`, `tools`, `requests`)는 스키마 `ssc`에 두고 RLS를 켠다(정책 0개). 어떤 역할에도 표 권한을 주지 않는다.
- `channel`은 `'slack'`과 `'mcp'`만 허용한다(웹 사이트는 DB 함수를 직접 호출하며 이 기록을 지나지 않는다).
- `ax_begin_request`와 `ax_finish_request`는 `ssc_ax`만 실행할 수 있다. `ssc_web`(PostgREST), `ssc_tcad`, `PUBLIC`은 실행할 수 없다(`42501`).

## 함수 계약

| 함수 | 인자 | `result`와 부가 필드 |
| --- | --- | --- |
| `ax_begin_request` | `(p_id uuid, p_channel text, p_tool text, p_slack_user_id text default null, p_linux_account text default null)` | `p_slack_user_id`와 `p_linux_account` 중 정확히 하나만 받는다. 반환: `ok`(`member_id`, `limit_group`, `used`, `limit`, `resets_at`), `repeat`(`outcome`, `finished_at` — `running` 포함, 재실행 금지), `id_taken`, `rate_limited`(`limit_group`, `used`, `limit`, `resets_at`, 미삽입), `not_found`, `inactive`, `unknown_tool`, `forbidden`(운영자 전용 도구), `bad_request`. |
| `ax_finish_request` | `(p_id uuid, p_outcome text)` | `p_outcome`은 `'ok'`, `'error'`, `'timeout'`. 반환: `ok`(`outcome`, `finished_at`), `unchanged`(`outcome`, `finished_at`, 이미 끝난 요청), `not_found`, `bad_request`. |

## 수락 기준

| ID | Given / When | Then | 검증 증거 |
| --- | --- | --- | --- |
| 01 | 부원이 MCP 7개 도구에 합산 100회 요청 후 101회째 요청, 이어서 `ask_bot` 10회 요청 후 11회째 요청 | MCP 100건 `ok`·101건 `rate_limited`, `ask_bot` 10건 `ok`·11건 `rate_limited` | `tests/test_requests.py` |
| 02 | `23:59:59 KST` 요청 100건 후 다음 날 `00:00:00 KST` 요청 | 한도가 초기화되어 `ok`(`used=1`) | `tests/test_requests.py` |
| 03 | `daily_limit = 0`으로 묶음 중지 | 첫 요청부터 `rate_limited`, `requests` 0건 삽입 | `tests/test_requests.py` |
| 04 | 같은 `p_id`를 `running` 상태·완료 상태·한도 도달 상태에서 재전송, 다른 주체/도구로 재전송 | 동일 요청은 항상 `repeat`, 다른 주체/도구는 `id_taken` | `tests/test_requests.py` |
| 05 | 99회 사용 상태에서 20개 동시 `ssc_ax` 연결이 `ax_begin_request` 호출 | 매 회 정확히 1건 `ok`·19건 `rate_limited`; `FOR UPDATE`를 뺀 복사본에서는 초과 통과 | `tests/test_requests.py` |
| 06 | 91일 지난 행 150건 + 89일 지난 행 5건 상태에서 `ax_begin_request` 2회 호출 | 1회차에 100건, 2회차에 50건 삭제, 89일 행 5건 유지 | `tests/test_requests.py` |
| 07 | PostgREST(`ssc_web`, `ssc_tcad`)로 호출 및 세 표 직접 조회 | 모두 `403`(`42501`) | `tests/test_contract.py`, `tests/test_requests.py` |
| 08 | `requests` 1,000행 상태에서 `ax_begin_request`·`ax_finish_request` 50회 DB 실행 시간(`EXPLAIN ANALYZE`) 측정 및 지연 주입 대조군 | DB 실행 p95 <= 20 ms (25 ms 지연 복사본은 20 ms 초과 실패) | `tests/test_requests.py` |
